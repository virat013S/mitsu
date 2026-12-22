"""Local desk-work agent: real diagnostics, approvals, model loop, status.

Covers the failure mode where Mitsu answered local hardware problems with a
generic checklist, denied having terminal access, or narrated fake actions.
Every investigative command is approval-gated; its actual output feeds the
next step (model tool call or deterministic diagnostic plan), and every final
answer is based on what really ran.
"""
import asyncio
import json

import pytest

from mitsu.agents import deskwork, pipeline
from mitsu.brain import agent
from mitsu.brain.memory.store import MemoryStore
from mitsu.brain.personality import PERSONALITIES, system_prompt
from mitsu.core.profile import UserProfile
from mitsu.permissions import policy
from mitsu.providers.base import ChatResult
from mitsu.tools import shell as shell_module

ORIGINAL_BLUETOOTH = (
    "solve my computer problem actually I use ours but I don't know why "
    "but my blue tooth doesn't work with my ear"
)
RFKILL_SOFT_BLOCKED = (
    "0: hci0: Bluetooth\n"
    "\tSoft blocked: yes\n"
    "\tHard blocked: no"
)
RFKILL_CLEAR = (
    "0: hci0: Bluetooth\n"
    "\tSoft blocked: no\n"
    "\tHard blocked: no"
)


class ScriptProvider:
    def __init__(self, replies, provider="fake"):
        self.replies = list(replies)
        self.calls = []
        self.provider = provider

    async def chat(self, messages, model, **kw):
        self.calls.append({"messages": list(messages), "model": model, "kw": kw})
        if not self.replies:
            raise RuntimeError("no scripted reply left")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages, model)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, (dict, list)):
            reply = json.dumps(reply)
        return ChatResult(text=reply, model=model, provider=self.provider)


def _profile(workspace, provider="fake", model="m1") -> UserProfile:
    return UserProfile(display_name="Test", default_provider=provider,
                       default_model=model, workspace_dir=str(workspace))


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    agent._PENDING.clear()
    deskwork.clear_last()
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    policy.reset_kill()
    yield
    agent._PENDING.clear()
    deskwork.clear_last()
    policy.reset_kill()


def _fake_shell(monkeypatch, outputs=None):
    calls = []
    outputs = outputs or {}

    async def run(cmd, cwd=".", granted_token=None, password_provider=None,
                  timeout=None, allowed_roots=None):
        calls.append(cmd)
        return {"rc": 0, "stdout": outputs.get(cmd, f"ran {cmd}"),
                "stderr": "", "elevated": False}

    monkeypatch.setattr(shell_module, "run", run)
    return calls


def _approve(pid, token, profile):
    policy.grant(token)
    return asyncio.run(agent.execute_pending(pid, token, profile))


def _run_chain(profile, first_approval, limit=12):
    results = []
    current = first_approval
    for index in range(limit):
        if not current:
            break
        pid = current["id"]
        assert pid in agent._PENDING, f"approval {pid} is not pending"
        result = _approve(pid, f"tok-{index}", profile)
        results.append(result)
        current = result.get("approval")
        if not current:
            break
    return results


def _recv_until_idle(ws, limit=40):
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "idle":
            return frames
    raise AssertionError(f"never saw idle after {len(frames)} frames: {frames}")


# ---------------------------------------------------------------------------
# personality prompt
# ---------------------------------------------------------------------------

def test_system_prompts_claim_local_tools_and_forbid_fake_actions():
    for preset in PERSONALITIES:
        prompt = system_prompt(preset, "Test",
                               custom_instructions="Be brief.")
        assert "approval-gated terminal" in prompt, preset
        assert "Never say you are a cloud AI" in prompt, preset
        assert "Never write fake stage directions" in prompt, preset
        assert "never tell the user to run" in prompt.lower(), preset
    minimal = system_prompt("minimal", "")
    assert "as few words as possible" in minimal
    assert "approval-gated terminal" in minimal
    assert "Never say you are a cloud AI" in minimal


# ---------------------------------------------------------------------------
# request routing, memory follow-ups, and pending approvals
# ---------------------------------------------------------------------------

def test_original_bluetooth_requests_queue_real_approval_and_honest_followups(tmp_path):
    profile = _profile(tmp_path)
    mem = MemoryStore()

    first = asyncio.run(agent.handle(
        ORIGINAL_BLUETOOTH, profile, mem, "fake", "m1"))
    assert first is not None
    assert first.route == "agent: desk approval"
    assert first.approval["action"] == "run_command"
    assert "rfkill" in first.approval["summary"]
    assert "*(running" not in first.text.lower()
    assert "cloud ai" not in first.text.lower()
    pid = first.approval["id"]
    assert agent._PENDING[pid]["args"]["cmd"].startswith("rfkill")

    mem.remember_turn("user", ORIGINAL_BLUETOOTH)
    mem.remember_turn("assistant", first.text)

    # Typo'd "look at it yourself" resolves to the Bluetooth topic and points
    # at the existing pending approval instead of adding a duplicate.
    mem.remember_turn("user", "you can look that by yourseld")
    second = asyncio.run(agent.handle(
        "you can look that by yourseld", profile, mem, "fake", "m1"))
    assert second is not None
    assert second.route == "agent: desk waiting approval"
    assert second.approval["id"] == pid
    assert len(agent._PENDING) == 1
    assert "cloud ai" not in second.text.lower()

    mem.remember_turn("assistant", second.text)

    done = asyncio.run(agent.handle("done?", profile, mem))
    assert done is not None
    assert done.route == "agent: status waiting approval"
    assert done.approval["id"] == pid
    assert "Not yet" in done.text
    assert len(agent._PENDING) == 1

    mem.remember_turn("user", "you have access to terminal do t by yourself")
    third = asyncio.run(agent.handle(
        "you have access to terminal do t by yourself", profile, mem, "fake", "m1"))
    assert third is not None
    assert third.route == "agent: desk waiting approval"
    assert third.approval["id"] == pid
    assert "cloud ai" not in third.text.lower()
    assert "can't reach" not in third.text.lower()
    assert len(agent._PENDING) == 1


def test_chat_reply_memory_flow_keeps_desk_approval_context(tmp_path):
    import mitsu.brain.chat as chat

    profile = _profile(tmp_path)
    mem = MemoryStore()

    async def go():
        first = await chat.reply(ORIGINAL_BLUETOOTH, profile, mem,
                                 "fake", "m1", False)
        assert first.approval is not None
        pid = first.approval["id"]

        # The second reply only knows the subject from saved conversation.
        second = await chat.reply("you can look that by yourseld", profile, mem,
                                  "fake", "m1", False)
        assert second.route_reason == "agent: desk waiting approval"
        assert second.approval["id"] == pid

        # The UI's streaming path keeps the same pending approval for status.
        events = [event async for event in chat.reply_stream(
            "done?", profile, mem, "fake", "m1", False)]
        message = events[-1]
        assert message["type"] == "message"
        assert message["route"] == "agent: status waiting approval"
        assert message["approval"]["id"] == pid
        assert len(agent._PENDING) == 1

    asyncio.run(go())


def test_subject_inference_uses_recent_user_turns(tmp_path):
    mem = MemoryStore()
    mem.remember_turn("user", ORIGINAL_BLUETOOTH)
    mem.remember_turn("assistant", "Which check should I run?")
    req = deskwork.plan_request("you can look that by yourseld", mem)
    assert req is not None
    assert req["subject"] == "bluetooth"
    assert "blue tooth" in req["goal"]

    req = deskwork.plan_request(
        "you have access to terminal do t by yourself", mem)
    assert req is not None
    assert req["subject"] == "bluetooth"

    # With no history, a terminal hint still starts a real system check.
    req = deskwork.plan_request(
        "you have access to terminal do t by yourself", None)
    assert req is not None and req["subject"] == "system"
    assert req["goal"] == "you have access to terminal do t by yourself"

    # Ordinary chat must not be claimed by the desk-work router.
    assert deskwork.plan_request("tell me a joke", mem) is None
    assert deskwork.plan_request("open terminal", mem) is None
    assert deskwork.plan_request("what is the capital of France?", mem) is None


def test_denied_approval_cancels_without_running_and_bad_token_keeps_pending(
        monkeypatch, tmp_path):
    calls = _fake_shell(monkeypatch)
    profile = _profile(tmp_path)
    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    pid = first.approval["id"]

    bad = asyncio.run(agent.execute_pending(pid, "not-a-real-token", profile))
    assert bad["route"] == "agent: invalid approval"
    assert pid in agent._PENDING
    assert calls == []

    denied = asyncio.run(agent.execute_pending(pid, "", profile))
    assert denied["ok"] is False
    assert denied["route"] == "agent: approval denied"
    assert "won't do that" in denied["text"]
    assert pid not in agent._PENDING
    assert calls == []


# ---------------------------------------------------------------------------
# deterministic fallback: real commands, findings, suggested fix
# ---------------------------------------------------------------------------

def test_deterministic_plan_runs_real_commands_and_queues_approved_fix(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    plan = deskwork.plan_for("bluetooth")
    assert len(plan) == 6
    outputs = {plan[0]: RFKILL_SOFT_BLOCKED}
    calls = _fake_shell(monkeypatch, outputs)

    class Dead:
        def __init__(self):
            self.calls = 0

        async def chat(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("402 Insufficient balance")

    dead = Dead()
    monkeypatch.setattr(deskwork, "get_provider", lambda name: dead)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        ORIGINAL_BLUETOOTH, profile, MemoryStore(), "fake", "m1"))
    assert first.approval["summary"].startswith("run diagnostic check")
    results = _run_chain(profile, first.approval)

    # Six read-only checks, then a queued fix, then the final summary.
    assert len(results) == 7
    assert calls == plan + ["rfkill unblock bluetooth"]
    assert [r["approval"]["action"] for r in results[:6]] == ["run_command"] * 6
    assert all(r["route"] == "agent: desk approval" for r in results[:6])
    # Fix suggestion comes from actual rfkill output, not blind guessing.
    assert results[5]["approval"]["summary"] == "run `rfkill unblock bluetooth`"
    assert "soft-blocked" in results[5]["text"]
    final = results[-1]
    assert final["route"] == "agent: desk work"
    assert "approval" not in final
    assert "soft-blocked" in final["text"]
    assert "Changes I made" in final["text"]
    assert "rfkill unblock bluetooth" in final["text"]
    assert "succeeded" in final["text"]
    assert agent._PENDING == {}
    assert dead.calls == 1  # model tried once, then deterministic fallback

    last = deskwork.last_result()
    assert last is not None
    state = last["state"]
    assert state["subject"] == "bluetooth"
    assert len(state["ran"]) == 7
    assert state["changes"] == [{
        "kind": "command", "detail": "rfkill unblock bluetooth", "ok": True}]

    status = asyncio.run(agent.handle("did you fix it?", profile, MemoryStore()))
    assert status is not None
    assert status.route == "agent: status done"
    assert "Yes" in status.text
    assert "rfkill unblock bluetooth" in status.text
    assert "succeeded" in status.text


def test_read_only_plan_reports_no_changes_and_status_is_honest(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    # Use a subject with a short plan for clarity.
    monkeypatch.setattr(deskwork, "PLANS", {"wifi": ["echo wifi-ok"]})
    calls = _fake_shell(monkeypatch, {"echo wifi-ok": "wifi-ok"})

    class Dead:
        async def chat(self, *args, **kwargs):
            raise RuntimeError("503 temporarily unavailable")

    monkeypatch.setattr(deskwork, "get_provider", lambda name: Dead())
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        "check my wifi", profile, MemoryStore(), "fake", "m1"))
    assert first.route == "agent: desk approval"
    results = _run_chain(profile, first.approval)
    assert len(results) == 1
    final = results[0]
    assert final["route"] == "agent: desk work"
    assert "No changes were made" in final["text"]
    assert calls == ["echo wifi-ok"]

    status = asyncio.run(agent.handle("done?", profile, MemoryStore()))
    assert status is not None
    assert status.route == "agent: status not changed"
    assert "Not yet" in status.text
    assert "haven't changed anything" in status.text
    assert "read-only" in status.text


def test_denial_records_cancelled_state_and_status_stays_local(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    plan = deskwork.plan_for("bluetooth")
    calls = _fake_shell(monkeypatch, {plan[0]: RFKILL_SOFT_BLOCKED})

    class Dead:
        async def chat(self, *args, **kwargs):
            raise RuntimeError("402 Insufficient balance")

    monkeypatch.setattr(deskwork, "get_provider", lambda name: Dead())
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])
    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    after_check = _approve(first.approval["id"], "t1", profile)
    assert after_check["route"] == "agent: desk approval"
    denied = _approve(after_check["approval"]["id"], "", profile)
    assert denied["ok"] is False
    assert denied["route"] == "agent: approval denied"
    assert "won't do that" in denied["text"]
    assert "stopped before" in denied["text"]
    assert "ran 1 real check" in denied["text"]
    assert "No changes were made" in denied["text"]
    assert calls == [plan[0]]
    last = deskwork.last_result()
    assert last is not None and last["state"]["cancelled"] is True
    assert agent._PENDING == {}

    def no_model(name):
        raise AssertionError("a status request must not call a chat model")

    monkeypatch.setattr(deskwork, "get_provider", no_model)
    status = asyncio.run(agent.handle(
        "done?", profile, MemoryStore(), "fake", "m1"))
    assert status is not None
    assert status.route == "agent: status cancelled"
    assert "Not done" in status.text
    assert "denied" in status.text
    assert "ran 1 real check" in status.text
    assert "No changes were made" in status.text
    assert "cloud" not in status.text.lower()

    # "fix my bluetooth" still starts fresh work after a cancelled run.
    again = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    assert again is not None
    assert again.route == "agent: desk approval"
    assert again.approval["action"] == "run_command"
    assert agent._PENDING


def test_status_request_with_no_pending_or_result_stays_local(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)

    def no_model(name):
        raise AssertionError("a status request must not call a chat model")

    monkeypatch.setattr(deskwork, "get_provider", no_model)
    status = asyncio.run(agent.handle(
        "done?", profile, MemoryStore(), "fake", "m1"))
    assert status is not None
    assert status.route == "agent: status idle"
    assert "no diagnostic running" in status.text.lower()
    assert "real check" in status.text
    assert "cloud" not in status.text.lower()


# ---------------------------------------------------------------------------
# model-driven tool loop
# ---------------------------------------------------------------------------

def test_model_loop_reads_files_without_approval_and_feeds_observations(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    (tmp_path / "notes.txt").write_text("alpha\nneedle-123\nomega\n")
    calls = _fake_shell(monkeypatch, {
        deskwork.plan_for("bluetooth")[0]: RFKILL_CLEAR})

    fake = ScriptProvider([
        {"tool": "read_file", "args": {"path": "notes.txt"}},
        {"tool": "search", "args": {"pattern": "needle-123", "path": "."}},
        {"tool": "finish", "args": {
            "summary": "Read notes.txt; it contains needle-123 on line 2."}},
    ])
    monkeypatch.setattr(deskwork, "get_provider", lambda name: fake)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    results = _run_chain(profile, first.approval)
    assert len(results) == 1
    final = results[0]
    assert final["route"] == "agent: desk work"
    assert "approval" not in final
    assert "needle-123" in final["text"]
    assert "No changes were made" in final["text"]
    assert calls == [deskwork.plan_for("bluetooth")[0]]
    assert len(fake.calls) == 3

    # System prompt tells the model it has real local tools.
    system = fake.calls[0]["messages"][0].content
    assert "approval-gated terminal" in system
    assert "Never say you are a cloud AI" in system
    # Read-only observation from read_file reached the next model turn.
    second_prompt = "\n".join(m.content for m in fake.calls[1]["messages"])
    assert "alpha" in second_prompt and "needle-123" in second_prompt
    # Search output reached the finish turn.
    third_prompt = "\n".join(m.content for m in fake.calls[2]["messages"])
    assert "notes.txt:2: needle-123" in third_prompt


def test_model_write_and_edit_require_approval_then_verify(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    _fake_shell(monkeypatch, {
        deskwork.plan_for("bluetooth")[0]: RFKILL_CLEAR})
    fake = ScriptProvider([
        {"tool": "write_file",
         "args": {"path": "todo.txt", "content": "hello world"}},
        {"tool": "edit_file",
         "args": {"path": "todo.txt", "old": "world", "new": "there"}},
        {"tool": "finish", "args": {
            "summary": "Created todo.txt and changed it to hello there."}},
    ])
    monkeypatch.setattr(deskwork, "get_provider", lambda name: fake)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    after_check = _approve(first.approval["id"], "t1", profile)
    assert after_check["route"] == "agent: desk approval"
    write_approval = after_check["approval"]
    assert write_approval["action"] == "write_file"
    assert "todo.txt" in write_approval["summary"]
    assert not (tmp_path / "todo.txt").exists()

    after_write = _approve(write_approval["id"], "t2", profile)
    assert after_write["route"] == "agent: desk approval"
    assert (tmp_path / "todo.txt").read_text() == "hello world"
    edit_approval = after_write["approval"]
    assert edit_approval["action"] == "edit_file"
    assert "todo.txt" in edit_approval["summary"]

    final = _approve(edit_approval["id"], "t3", profile)
    assert final["route"] == "agent: desk work"
    assert "approval" not in final
    assert (tmp_path / "todo.txt").read_text() == "hello there"
    assert "Created todo.txt" in final["text"]
    assert "Changes I made" in final["text"]
    assert "todo.txt" in final["text"]
    assert "succeeded" in final["text"]
    assert agent._PENDING == {}


def test_blocked_command_from_model_is_refused_with_error_observation(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    calls = _fake_shell(monkeypatch, {
        deskwork.plan_for("bluetooth")[0]: RFKILL_CLEAR})
    fake = ScriptProvider([
        {"tool": "run_command", "args": {"command": "rm -rf /"}},
        {"tool": "finish", "args": {
            "summary": "That command is blocked, so I didn't run it."}},
    ])
    monkeypatch.setattr(deskwork, "get_provider", lambda name: fake)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    final = _approve(first.approval["id"], "t1", profile)
    assert final["route"] == "agent: desk work"
    assert "approval" not in final
    assert "didn't run it" in final["text"]
    assert calls == [deskwork.plan_for("bluetooth")[0]]
    assert len(fake.calls) == 2
    second_prompt = "\n".join(m.content for m in fake.calls[1]["messages"])
    assert "blocked by the destructive-command blocklist" in second_prompt


def test_model_refusal_falls_back_to_real_plan_without_echoing_denial(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    plan = deskwork.plan_for("bluetooth")
    _fake_shell(monkeypatch, {plan[0]: RFKILL_CLEAR})
    fake = ScriptProvider([
        "I'm an AI running in the cloud and I can't access your computer.",
    ])
    monkeypatch.setattr(deskwork, "get_provider", lambda name: fake)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    after_check = _approve(first.approval["id"], "t1", profile)
    assert after_check["route"] == "agent: desk approval"
    assert "cloud" not in after_check["text"].lower()
    assert "can't access" not in after_check["text"].lower()
    next_pid = after_check["approval"]["id"]
    loop_state = agent._PENDING[next_pid]["args"]["loop"]
    assert loop_state["model_down"] is True
    assert "cloud" in loop_state["model_refused"]
    assert agent._PENDING[next_pid]["args"]["cmd"] == plan[1]
    assert len(fake.calls) == 1


def test_transient_failure_uses_configured_fallback_but_never_silent_ollama(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    plan = deskwork.plan_for("bluetooth")
    _fake_shell(monkeypatch, {plan[0]: RFKILL_CLEAR})

    class Failing:
        def __init__(self):
            self.calls = 0

        async def chat(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("503 Service Unavailable: temporarily overloaded")

    primary = Failing()
    alt = ScriptProvider([{"tool": "finish", "args": {
        "summary": "The alternate configured model read the real output."}}],
        provider="alt")
    requested = []

    def get_provider(name):
        requested.append(name)
        if name == "fake":
            return primary
        if name == "alt":
            return alt
        raise AssertionError(f"unexpected provider {name}")

    monkeypatch.setattr(deskwork, "get_provider", get_provider)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [
        ("alt", "m2"), ("ollama", "qwen2.5-coder:3b")])
    monkeypatch.setattr(deskwork, "RETRY_DELAY", 0)

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    final = _approve(first.approval["id"], "t1", profile)
    assert final["route"] == "agent: desk work"
    assert "alternate configured model" in final["text"]
    assert primary.calls == 2  # retried once on a transient failure
    assert len(alt.calls) == 1
    assert "ollama" not in requested
    last = deskwork.last_result()
    assert last["state"]["provider"] == "alt"
    assert last["state"]["fallback_model"] == "alt/m2"


def test_no_silent_ollama_fallback_when_primary_fails(
        monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    plan = deskwork.plan_for("bluetooth")
    _fake_shell(monkeypatch, {plan[0]: RFKILL_CLEAR})

    class Failing:
        def __init__(self):
            self.calls = 0

        async def chat(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("402 Insufficient balance")

    primary = Failing()
    requested = []

    def get_provider(name):
        requested.append(name)
        if name == "fake":
            return primary
        raise AssertionError(f"must not silently use {name}")

    monkeypatch.setattr(deskwork, "get_provider", get_provider)
    monkeypatch.setattr(pipeline, "_fallback_pairs",
                        lambda p, m: [("ollama", "qwen2.5-coder:3b")])

    first = asyncio.run(agent.handle(
        "fix my bluetooth", profile, MemoryStore(), "fake", "m1"))
    after = _approve(first.approval["id"], "t1", profile)
    assert after["route"] == "agent: desk approval"
    assert requested == ["fake"]
    assert primary.calls == 1
    next_pid = after["approval"]["id"]
    state = agent._PENDING[next_pid]["args"]["loop"]
    assert state["model_down"] is True
    assert "402" in state["model_error"]
    assert "fallback_model" not in state


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------

def test_parse_desk_actions_aliases_bare_json_and_write_maps():
    assert deskwork.parse_desk_actions(
        '{"tool":"shell","args":{"command":"echo hi"}}') == [
        {"tool": "run_command", "args": {"command": "echo hi"}}]
    assert deskwork.parse_desk_actions(
        '{"tool":"done","args":{"summary":"ok"}}') == [
        {"tool": "finish", "args": {"summary": "ok"}}]
    assert deskwork.parse_desk_actions('{"command":"uptime"}') == [
        {"tool": "run_command", "args": {"command": "uptime"}}]
    fenced = '```json\n{"tool":"write_files","args":{"files":{"a.txt":"x"}}}\n```'
    assert deskwork.parse_desk_actions(fenced) == [
        {"tool": "write_file", "args": {"path": "a.txt", "content": "x"}}]
    assert deskwork.parse_desk_actions("just prose") == []


def test_bluetooth_block_detection_ignores_other_rfkill_devices():
    wifi_only = ("0: phy0: Wireless LAN\n"
                 "\tSoft blocked: yes\n\tHard blocked: no\n")
    assert deskwork._bluetooth_blocked(wifi_only, "soft") is False
    assert deskwork._bluetooth_blocked(RFKILL_SOFT_BLOCKED, "soft") is True
    assert deskwork._bluetooth_blocked(RFKILL_SOFT_BLOCKED, "hard") is False
    mixed = wifi_only + RFKILL_SOFT_BLOCKED
    assert deskwork._bluetooth_blocked(mixed, "soft") is True


# ---------------------------------------------------------------------------
# WebSocket approval chaining
# ---------------------------------------------------------------------------

def test_ws_tool_approve_forwards_chained_approval_and_speak(monkeypatch):
    from fastapi.testclient import TestClient
    from mitsu.server import api

    async def fake_stream(*args, **kwargs):
        yield {"type": "message", "text": "First check queued.",
               "provider": "mitsu", "model": "agent",
               "route": "agent: desk approval",
               "approval": {"id": "p1", "summary": "run diagnostic check",
                            "action": "run_command", "level": "confirm"}}

    calls = []

    async def fake_execute(pid, token, profile, password_provider=None):
        calls.append((pid, bool(token)))
        if pid == "p1":
            return {"ok": True, "text": "Ran first, next queued.",
                    "route": "agent: desk approval",
                    "approval": {"id": "p2", "summary": "run second",
                                 "action": "run_command",
                                 "level": "confirm"}}
        return {"ok": True, "text": "All done for real.",
                "route": "agent: desk work"}

    monkeypatch.setattr(api, "reply_stream", fake_stream)
    monkeypatch.setattr(api.agent_layer, "execute_pending", fake_execute)

    client = TestClient(api.app)
    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"type": "chat", "text": "fix my bluetooth",
                      "speak": True})
        frames = _recv_until_idle(ws)
        message = next(f for f in frames if f["type"] == "message")
        assert message["approval"]["id"] == "p1"
        assert any(f["type"] == "speak" for f in frames)

        ws.send_json({"type": "tool.approve", "id": "p1", "approve": True})
        frames = _recv_until_idle(ws)
        message = next(f for f in frames if f["type"] == "message")
        assert message["text"] == "Ran first, next queued."
        assert message["approval"]["id"] == "p2"
        assert any(f["type"] == "speak" for f in frames)

        ws.send_json({"type": "tool.approve", "id": "p2", "approve": True})
        frames = _recv_until_idle(ws)
        message = next(f for f in frames if f["type"] == "message")
        assert "approval" not in message
        assert message["text"] == "All done for real."
        assert any(f["type"] == "speak" for f in frames)

    assert calls == [("p1", True), ("p2", True)]
