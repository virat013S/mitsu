"""Clarifying questions and mid-task model switching.

These pin the behaviour of pausing a real agent loop on ``ask_user`` (no
approval token spent), resuming it with the user's answer, and switching the
model of live coding / desk-work loops mid-task.
"""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from mitsu.agents import coder, deskwork, live, pipeline, questions as qmod
from mitsu.brain import agent
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.permissions import policy
from mitsu.providers.base import ChatResult
from mitsu.tasks.manager import TaskManager
from mitsu.tools import shell as shell_module


class ScriptProvider:
    def __init__(self, replies, provider="fake"):
        self.replies = list(replies)
        self.calls = []
        self.provider = provider

    async def chat(self, messages, model, **kw):
        self.calls.append({"model": model, "messages": list(messages), "kw": kw})
        if not self.replies:
            raise RuntimeError("no scripted reply left")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages, model)
        if isinstance(reply, dict):
            reply = json.dumps(reply)
        return ChatResult(text=reply, model=model, provider=self.provider)


def _profile(workspace, provider="fake", model="m1") -> UserProfile:
    return UserProfile(display_name="Test", default_provider=provider,
                       default_model=model, workspace_dir=str(workspace))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    agent._PENDING.clear()
    qmod.clear()
    live.clear()
    deskwork.clear_last()
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    policy.reset_kill()
    yield
    agent._PENDING.clear()
    qmod.clear()
    live.clear()
    deskwork.clear_last()
    policy.reset_kill()


async def _wait_for(predicate, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not reached in time")


def test_coder_ask_user_pauses_waits_and_resumes_with_answer(monkeypatch, tmp_path):
    async def go():
        token = "clarify-grant"
        policy.grant(token)
        provider = ScriptProvider([
            {"tool": "ask_user", "args": {
                "question": "Should the greeting be formal or casual?",
                "options": ["formal", "casual"], "why": "changes the wording"}},
            {"tool": "write_file", "args": {
                "path": "greet.py", "content": "def greet():\n    return 'hi'\n"}},
            {"tool": "finish", "args": {"summary": "Wrote greet.py"}},
        ])
        monkeypatch.setattr(coder, "get_provider", lambda name: provider)
        monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])
        tm = TaskManager()
        task = tm.create("Build greet", agent="coding", model="fake/m1")
        session = coder.CoderSession(
            "build a greeting module", str(tmp_path), _profile(tmp_path), None,
            tm, "fake", "m1", kind="python", base=str(tmp_path),
            grant=token)
        session.task = task
        events = []

        async def on_event(ev):
            events.append(ev)

        session.on_event = on_event
        run = asyncio.create_task(session.run())
        try:
            pending = await _wait_for(lambda: qmod.list_pending())
            assert len(pending) == 1
            q = pending[0]
            assert q["question"].startswith("Should the greeting")
            assert q["options"] == ["formal", "casual"]
            assert q["task"] == task.id and q["kind"] == "coder"
            assert agent._PENDING == {}, "asking a question must not queue approval"
            assert any(e.get("type") == "question" and e.get("id") == q["id"]
                       for e in events)
            assert not run.done(), "session must wait for the answer"

            res = await agent.answer_question(q["id"], "casual", _profile(tmp_path))
            assert res["ok"] and res["kind"] == "coder"
            final = await asyncio.wait_for(run, timeout=5)
            assert final == "completed"
            assert qmod.list_pending() == []
        finally:
            if not run.done():
                run.cancel()
            policy.revoke(token)
        # The answer was fed to the model as an observation before it wrote.
        assert len(provider.calls) == 3
        second = "\n".join(m.content for m in provider.calls[1]["messages"])
        assert "User answered: casual" in second
        assert "Wrote greet.py" in task.output
        assert (tmp_path / "greet.py").exists()
        assert live.get(task.id) is None

    asyncio.run(go())


def test_coder_question_cancelled_when_task_is_cancelled(monkeypatch, tmp_path):
    async def go():
        token = "clarify-cancel-grant"
        policy.grant(token)
        provider = ScriptProvider([
            {"tool": "ask_user", "args": {"question": "Which colour?"}},
        ])
        monkeypatch.setattr(coder, "get_provider", lambda name: provider)
        monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])
        tm = TaskManager()
        task = tm.create("Build colour", agent="coding", model="fake/m1")
        session = coder.CoderSession(
            "build a colour page", str(tmp_path), _profile(tmp_path), None,
            tm, "fake", "m1", kind="python", base=str(tmp_path), grant=token)
        session.task = task
        run = asyncio.create_task(session.run())
        try:
            await _wait_for(lambda: qmod.list_pending())
            tm.cancel(task.id)
            final = await asyncio.wait_for(run, timeout=5)
            assert final == "cancelled"
            assert qmod.list_pending() == []
        finally:
            if not run.done():
                run.cancel()
            policy.revoke(token)

    asyncio.run(go())


def test_switch_model_mid_coder_task_updates_live_session(monkeypatch, tmp_path):
    async def go():
        token = "switch-grant"
        policy.grant(token)
        provider = ScriptProvider([
            {"tool": "ask_user", "args": {"question": "Pick a name"}},
            {"tool": "write_file", "args": {
                "path": "name.py", "content": "NAME = 'picked'\n"}},
            {"tool": "finish", "args": {"summary": "Wrote name.py"}},
        ])
        monkeypatch.setattr(coder, "get_provider", lambda name: provider)
        monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])
        tm = TaskManager()
        task = tm.create("Build name", agent="coding", model="fake/m1")
        session = coder.CoderSession(
            "build a name file", str(tmp_path), _profile(tmp_path), None,
            tm, "fake", "m1", kind="python", base=str(tmp_path), grant=token)
        session.task = task
        run = asyncio.create_task(session.run())
        try:
            pending = await _wait_for(lambda: qmod.list_pending())
            assert live.get(task.id) is session
            switched = live.switch_model(task.id, "other", "om2", _profile(tmp_path))
            assert switched["ok"] and switched["changed"][0]["task"] == task.id
            assert session.provider == "other" and session.model == "om2"
            assert task.model == "other/om2"
            assert any("[model] switched mid-task fake/m1 → other/om2" in line
                       for line in task.logs)
            await agent.answer_question(pending[0]["id"], "Nova", _profile(tmp_path))
            final = await asyncio.wait_for(run, timeout=5)
            assert final == "completed"
        finally:
            if not run.done():
                run.cancel()
            policy.revoke(token)
        # The model call after the switch used the new model name.
        assert provider.calls[1]["model"] == "om2"

    asyncio.run(go())


def test_desk_ask_user_resumes_to_approval_and_switch_reaches_loop_state(
        monkeypatch, tmp_path):
    async def go():
        provider = ScriptProvider([
            {"tool": "ask_user", "args": {
                "question": "Which Bluetooth device should I check?",
                "options": ["earbuds", "speaker"]}},
            {"tool": "run_command", "args": {"command": "echo checking speaker"}},
            {"tool": "finish", "args": {"summary": "Checked the speaker."}},
        ])
        monkeypatch.setattr(deskwork, "get_provider", lambda name: provider)
        monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])
        calls = []

        async def fake_run(cmd, cwd=".", granted_token=None, password_provider=None,
                           timeout=None, allowed_roots=None):
            calls.append(cmd)
            return {"rc": 0, "stdout": "speaker ok", "stderr": "", "elevated": False}

        monkeypatch.setattr(shell_module, "run", fake_run)
        profile = _profile(tmp_path)
        req = {"goal": "fix my bluetooth earbuds", "subject": "bluetooth"}
        first = await deskwork.begin(req, profile)
        assert first.approval is not None and first.question is None
        # Approve the first real diagnostic check; its output feeds the model,
        # which then decides it needs a clarification before going further.
        policy.grant("approve-first")
        q_reply = await agent.execute_pending(first.approval["id"],
                                              "approve-first", profile)
        assert q_reply.get("question") is not None
        assert q_reply.get("approval") is None
        assert agent._PENDING == {}
        q = q_reply["question"]
        assert q["options"] == ["earbuds", "speaker"]

        mem = MemoryStore()
        status = agent._desk_status_action("done?", mem)
        assert status and "waiting for your answer" in status.text.lower()

        # Switching the active model while waiting updates the stored loop state.
        sw = live.switch_model("desk", "newprov", "newmod", profile)
        assert sw["ok"] and sw["changed"]
        rec = qmod._PENDING[q["id"]]
        assert rec["state"]["provider"] == "newprov"
        assert rec["state"]["model"] == "newmod"
        assert provider.calls[0]["model"] == "m1"

        res = await agent.answer_question(q["id"], "speaker", profile)
        assert res["ok"] and res["kind"] == "desk"
        assert res["approval"]["id"] in agent._PENDING
        loop_state = agent._PENDING[res["approval"]["id"]]["args"]["loop"]
        assert "speaker" in "\n".join(
            o["text"] for o in loop_state["observations"])
        assert loop_state["provider"] == "newprov"
        # The model turn after the answer used the switched model.
        assert provider.calls[1]["model"] == "newmod"

        # Approving the queued command chains into the final answer.
        policy.grant("approve-speaker")
        out = await agent.execute_pending(res["approval"]["id"], "approve-speaker",
                                          profile)
        assert "Checked the speaker." in out["text"]
        assert calls[-1] == "echo checking speaker"
        assert len(calls) == 2
        assert out.get("approval") is None
        assert out.get("question") is None

    asyncio.run(go())


def test_desk_continue_after_can_return_a_followup_question(monkeypatch, tmp_path):
    async def go():
        provider = ScriptProvider([
            {"tool": "run_command", "args": {"command": "echo continue speaker"}},
            {"tool": "ask_user", "args": {
                "question": "Did that fix the Bluetooth speaker?",
                "options": ["yes", "no"]}},
            {"tool": "finish", "args": {
                "summary": "Done after your answer: the speaker works."}},
        ])
        monkeypatch.setattr(deskwork, "get_provider", lambda name: provider)
        monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

        async def fake_run(cmd, cwd=".", granted_token=None, password_provider=None):
            return {"rc": 0, "stdout": "probe ok", "stderr": "", "elevated": False}

        monkeypatch.setattr(shell_module, "run", fake_run)
        profile = _profile(tmp_path)
        first = await deskwork.begin(
            {"goal": "fix my bluetooth earbuds", "subject": "bluetooth"}, profile)
        policy.grant("tok-1")
        second = await agent.execute_pending(first.approval["id"], "tok-1", profile)
        assert second.get("approval") is not None
        policy.grant("tok-2")
        mid = await agent.execute_pending(second["approval"]["id"], "tok-2", profile)
        assert mid.get("question") is not None
        assert mid.get("approval") is None
        res = await agent.answer_question(mid["question"]["id"], "yes", profile)
        assert res["ok"] and "Done after your answer" in res["text"]
        assert res.get("approval") is None and res.get("question") is None

    asyncio.run(go())


def test_rest_and_ws_question_and_model_switch_routes(monkeypatch, tmp_path):
    from mitsu.server import api

    seen = {}

    async def fake_answer(qid, text, profile):
        seen["answer"] = (qid, text)
        return {"ok": True, "kind": "desk", "text": "Answer handled.",
                "route": "agent: desk work"}

    def fake_switch(task, provider, model, profile=None):
        seen["switch"] = (task, provider, model)
        return {"ok": True, "provider": provider, "model": model,
                "changed": [{"task": task or "", "kind": "desk-last",
                             "to": f"{provider}/{model}"}]}

    monkeypatch.setattr(api.agent_layer, "answer_question", fake_answer)
    monkeypatch.setattr(api.live_runs, "switch_model", fake_switch)
    client = TestClient(api.app)

    r = client.post("/api/questions/q123/answer", json={"text": "speaker"})
    assert r.status_code == 200 and r.json()["text"] == "Answer handled."
    assert seen["answer"] == ("q123", "speaker")

    r = client.post("/api/tasks/t1/model",
                    json={"provider": "openai", "model": "gpt-x"})
    body = r.json()
    assert body["ok"] and seen["switch"] == ("t1", "openai", "gpt-x")

    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"type": "question.answer", "id": "q9", "text": "left",
                      "speak": False})
        frames = []
        for _ in range(12):
            frame = ws.receive_json()
            frames.append(frame)
            if frame.get("type") == "idle":
                break
        assert any(f.get("type") == "question.answered" and f.get("id") == "q9"
                   for f in frames)
        msg = next(f for f in frames if f.get("type") == "message")
        assert msg["text"] == "Answer handled."

        ws.send_json({"type": "model.switch", "provider": "zen",
                      "model": "free-x", "task": ""})
        frames = []
        for _ in range(12):
            frame = ws.receive_json()
            frames.append(frame)
            if frame.get("type") == "idle":
                break
        msg = next(f for f in frames if f.get("type") == "message")
        assert "Switched" in msg["text"] and "zen/free-x" in msg["text"]
        assert seen["switch"] == ("", "zen", "free-x")
