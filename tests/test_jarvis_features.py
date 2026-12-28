"""Jarvis-style upgrades: loop guard, pilot mode, deep research, briefing."""
import asyncio
from types import SimpleNamespace

from mitsu.agents import deskwork, loopguard
from mitsu.brain import agent
from mitsu.core.profile import UserProfile


# ---------------------------------------------------------------- loop guard

def test_loopguard_warns_then_blocks_identical_calls():
    state: dict = {}
    v1, _ = loopguard.check(state, "read_file", {"path": "a.txt"})
    v2, _ = loopguard.check(state, "read_file", {"path": "a.txt"})
    v3, reason = loopguard.check(state, "read_file", {"path": "a.txt"})
    assert v1 == "ok"
    assert v2 == "warn"
    assert v3 == "block" and "read_file" in reason
    # Different args are a different call.
    v4, _ = loopguard.check(state, "read_file", {"path": "b.txt"})
    assert v4 == "ok"


def test_loopguard_detects_ping_pong():
    state: dict = {}
    verdicts = []
    for tool in ["read_file", "list_files", "read_file", "list_files",
                 "read_file", "list_files"]:
        verdict, _ = loopguard.check(state, tool, {"n": tool})
        verdicts.append(verdict)
    assert "warn" in verdicts
    assert verdicts[-1] == "block"


# ---------------------------------------------------------------- pilot mode

def test_pilot_phrases_route_to_pilot_subject():
    req = deskwork.plan_request("pilot mode: open Kate and type hello")
    assert req is not None
    assert req["subject"] == "pilot"
    assert "Kate" in req["goal"]
    req2 = deskwork.plan_request("drive my computer to open the calculator")
    assert req2["subject"] == "pilot"
    # Ordinary diagnose requests are untouched.
    req3 = deskwork.plan_request("fix my wifi, it keeps dropping")
    assert req3 is not None and req3["subject"] == "wifi"


def test_pilot_desktop_step_queues_approval():
    state = deskwork.start_state("type hello into Kate", "pilot", "", "", "/tmp")
    out = deskwork._queue_desktop(
        state, "desktop_type", {"text": "hello"}, UserProfile())
    assert out["route"] == "agent: pilot approval"
    approval = out["approval"]
    assert approval["action"] == "desktop"
    pending = agent._PENDING[approval["id"]]
    assert pending["args"]["action"] == "type"
    assert pending["args"]["text"] == "hello"
    assert pending["args"]["loop"]["subject"] == "pilot"


# ------------------------------------------------------------------ research

def test_research_action_cites_sources(monkeypatch):
    from mitsu.research import engine

    async def fake_research(question, profile=None, mem=None, provider="auto",
                            model="auto", on_step=None, **kw):
        if on_step:
            await on_step("Searching sources…")
        return SimpleNamespace(
            summary="Nemotron 3 Nano has a 256K context [1].",
            sources=[{"title": "OpenRouter models",
                      "url": "https://openrouter.ai/models/x"}],
            findings=[{"status": "supported"}],
        )

    monkeypatch.setattr(engine, "research", fake_research)
    reply = asyncio.run(agent._research_action(
        "research nemotron context window", UserProfile(), None,
        None, None, None, []))
    assert reply is not None
    assert "256K context" in reply.text
    assert "openrouter.ai" in reply.text
    assert reply.route == "agent: research"


def test_research_action_ignores_plain_search():
    reply = asyncio.run(agent._research_action(
        "search for cats", UserProfile(), None, None, None, None, []))
    assert reply is None


# ------------------------------------------------------------------ briefing

def test_briefing_combines_email_schedule_news_system(monkeypatch):
    from mitsu.agents import sysinfo
    from mitsu.browser import control
    from mitsu.research import engine
    from mitsu.server import api

    async def fake_run(action, **kwargs):
        assert action == "email_unread"
        return {"ok": True, "total": 2, "emails": [
            {"sender": "Ada", "subject": "Launch plan"},
            {"sender": "Bob", "subject": "Hi"}]}

    async def fake_search(query, limit=5):
        return [SimpleNamespace(title="Big story today")]

    monkeypatch.setattr(control, "run", fake_run)
    monkeypatch.setattr(engine, "web_search", fake_search)
    monkeypatch.setattr(sysinfo, "memory_info",
                        lambda: {"ok": True, "total": 16_000_000_000,
                                 "available": 9_000_000_000})
    monkeypatch.setattr(api, "_sched", SimpleNamespace(
        rules={"r1": SimpleNamespace(name="Morning backup")}))

    reply = asyncio.run(agent._briefing_action(
        "give me my morning briefing", UserProfile(display_name="Test"),
        None, None, []))
    assert reply is not None
    assert "Ada" in reply.text and "Launch plan" in reply.text
    assert "Morning backup" in reply.text
    assert "Big story today" in reply.text
    assert "GB RAM free" in reply.text
    assert reply.route == "agent: briefing"


def test_briefing_ignores_unrelated_chat():
    reply = asyncio.run(agent._briefing_action(
        "hello how are you", UserProfile(), None, None, []))
    assert reply is None
