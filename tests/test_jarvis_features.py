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


# ------------------------------------------------------- autonomous work loop

def test_workloop_detects_goals_not_questions():
    assert agent._looks_like_task("download the invoice from gmail and save it")
    assert agent._looks_like_task("set up a reminder for 9am standup")
    assert agent._looks_like_task("organize my screenshots into folders")
    assert not agent._looks_like_task("what is the capital of France?")
    assert not agent._looks_like_task("explain how transformers work")
    assert not agent._looks_like_task("hello there")
    # Question-lead with a real task verb still counts as a goal.
    assert agent._looks_like_task("how do I set up two-factor on github")


def test_workloop_starts_deskwork_with_work_subject(monkeypatch):
    from mitsu.agents import deskwork

    seen = {}

    async def fake_begin(req, profile, provider_name=None, model=None):
        seen.update(req)
        return {"ok": True, "text": "queued", "route": "agent: desk approval"}

    monkeypatch.setattr(deskwork, "begin", fake_begin)
    out = asyncio.run(agent._workloop_action(
        "download the invoice from gmail and save it to Documents",
        UserProfile(), None, None, None, None, []))
    assert out is not None and out["ok"] is True
    assert seen["subject"] == "work"
    assert "invoice" in seen["goal"]
    # Plain chat is not hijacked.
    assert asyncio.run(agent._workloop_action(
        "what is the capital of France?", UserProfile(), None,
        None, None, None, [])) is None


def test_workloop_executes_web_and_browser_tools(monkeypatch):
    from mitsu.agents import deskwork
    from mitsu.research import engine as research_engine
    from mitsu.browser import control as browser_control

    async def fake_search(query, limit=5):
        return [SimpleNamespace(title="Result One",
                                url="https://example.com/one", snippet="s")]

    opened = []

    async def fake_browser_run(action, **kwargs):
        opened.append((action, kwargs))
        return {"ok": True, "url": "https://example.com/one",
                "title": "Result One"}

    monkeypatch.setattr(research_engine, "web_search", fake_search)
    monkeypatch.setattr(browser_control, "run", fake_browser_run)

    decisions = [
        {"tool": "web_search", "args": {"query": "example one"}},
        {"tool": "open_url", "args": {"url": "https://example.com/one"}},
        {"tool": "finish", "args": {"summary": "Opened the top result."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("look up example one and open it",
                                 "work", "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "Opened the top result." in result.get("text", "")
    assert opened and opened[0][0] == "goto"
    obs = " ".join(str(o.get("text", "")) for o in state.get("observations", []))
    assert "example.com/one" in obs


# ------------------------------------------------------------ redaction/trace

def test_redact_strips_secrets():
    from mitsu.core.redact import redact
    out = redact("token=abc123secret Bearer xyz987654 password: hunter2 "
                 "normal text AKIAIOSFODNN7EXAMPLE")
    assert "abc123secret" not in out
    assert "xyz987654" not in out
    assert "hunter2" not in out
    assert "AKIAIOSFODNN7EXAMPLE" not in out
    assert "normal text" in out and "[REDACTED]" in out


def test_deskwork_observations_are_redacted():
    state = deskwork.start_state("check", "system", "", "", "/tmp")
    deskwork._add_observation(state, "run_command", "api_key=supersecretvalue")
    assert "supersecretvalue" not in state["observations"][-1]["text"]


def test_final_result_records_trace(monkeypatch, tmp_path):
    import json as _json
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    state = deskwork.start_state("check wifi", "wifi", "", "", str(tmp_path))
    deskwork._add_observation(state, "run_command nmcli", "connected")
    deskwork._final_result(state, "Wi-Fi looks connected.")
    trace = tmp_path / "traces" / "deskwork.jsonl"
    assert trace.exists()
    line = _json.loads(trace.read_text().strip().splitlines()[-1])
    assert line["subject"] == "wifi"
    assert "Wi-Fi looks connected" in line["summary"]


# ------------------------------------------------------------------ reminders

def test_remind_in_minutes_sets_once_rule(monkeypatch):
    from mitsu.server import api
    calls = {}

    class FakeSched:
        def add(self, **kw):
            calls.update(kw)
            return SimpleNamespace(id="x")

    monkeypatch.setattr(api, "_sched", FakeSched())
    import time
    before = time.time()
    reply = agent._remind_action("remind me in 30 minutes to stretch")
    assert reply is not None and "Reminder set" in reply.text
    assert calls["kind"] == "once"
    assert before + 1700 < calls["payload"]["run_at"] < before + 1900
    assert "stretch" in calls["payload"]["body"]


def test_scheduler_once_rules_fire_once(monkeypatch, tmp_path):
    import time
    import mitsu.core.paths as paths
    from mitsu.automation.scheduler import Scheduler
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    sched = Scheduler()
    rule = sched.add("stretch", "once", "notify",
                     {"body": "stretch", "run_at": time.time() - 1})
    assert rule in sched.due()
    sched.mark_ran(rule)
    assert rule not in sched.due()


# ----------------------------------------------------------------- operatives

def test_operative_crud_and_tick(monkeypatch, tmp_path):
    import mitsu.agents.operative as opmod
    import mitsu.core.paths as paths
    from mitsu.research import engine as research_engine
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)

    op = opmod.add("gh-watch", "check example releases", every_sec=3600)
    assert opmod.get("gh-watch") is not None
    assert opmod.due(now=op["created"] + 7200)

    async def fake_search(query, limit=5):
        return [SimpleNamespace(title="v2 released",
                                url="https://example.com/v2", snippet="s")]

    monkeypatch.setattr(research_engine, "web_search", fake_search)
    decisions = [
        {"tool": "web_search", "args": {"query": "example latest release"}},
        {"tool": "update_state", "args": {"notes": "v2 released upstream"}},
        {"tool": "finish", "args": {"summary": "v2 is out."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    res = asyncio.run(opmod.run_tick(op, UserProfile()))
    assert res["ok"] is True and "v2 is out" in res["summary"]
    stored = opmod.get("gh-watch")
    assert stored["state"]["runs"] == 1
    assert any("v2 released" in n for n in stored["state"]["notes"])
    assert opmod.remove("gh-watch") is True


def test_operative_refuses_writes_on_tick(monkeypatch, tmp_path):
    import mitsu.agents.operative as opmod
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    op = opmod.add("watcher", "watch the thing", every_sec=60)
    decisions = [
        {"tool": "run_command", "args": {"command": "rm -rf /tmp/x"}},
        {"tool": "finish", "args": {"summary": "Refused the command."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0)

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    res = asyncio.run(opmod.run_tick(op, UserProfile()))
    assert res["ok"] is True


# --------------------------------------------------------------- skill install

def test_skill_install_from_local_folder(monkeypatch, tmp_path):
    from mitsu.skills import loader
    src = tmp_path / "my-skill"
    src.mkdir()
    (src / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: Does a thing\n---\nBe helpful.\n")
    monkeypatch.setattr(loader, "_USER", tmp_path / "skills-root")
    res = loader.install_from(str(src))
    assert res["ok"] is True and res["name"] == "my-skill"
    assert (tmp_path / "skills-root" / "my-skill" / "SKILL.md").exists()
    again = loader.install_from(str(src))
    assert again["ok"] is False  # refuse overwrite


def test_skill_install_chat_queues_approval():
    reply = agent._skills_action("install skill from /tmp/some-skill")
    assert reply is not None and reply.approval is not None
    assert reply.approval["action"] == "skill_install"


# ------------------------------------------------------------- calendar brief

def test_briefing_includes_calendar_ics(monkeypatch, tmp_path):
    import datetime as _dt
    import mitsu.core.paths as paths
    from mitsu.agents import sysinfo
    from mitsu.browser import control
    from mitsu.research import engine
    from mitsu.server import api

    tomorrow = (_dt.datetime.now() + _dt.timedelta(days=1)).strftime("%Y%m%dT090000")
    (tmp_path / "calendar.ics").write_text(
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        f"DTSTART:{tomorrow}\nSUMMARY:Dentist appointment\n"
        "END:VEVENT\nEND:VCALENDAR\n")
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)

    async def fake_run(action, **kwargs):
        return {"ok": True, "total": 0, "emails": []}

    async def fake_search(query, limit=5):
        return []

    monkeypatch.setattr(control, "run", fake_run)
    monkeypatch.setattr(engine, "web_search", fake_search)
    monkeypatch.setattr(sysinfo, "memory_info", lambda: {"ok": False})
    monkeypatch.setattr(api, "_sched", SimpleNamespace(rules={}))

    reply = asyncio.run(agent._briefing_action(
        "morning briefing", UserProfile(), None, None, []))
    assert reply is not None
    assert "Dentist appointment" in reply.text


# ------------------------------------------------------------- browser outline

def test_workloop_browser_outline_tool(monkeypatch):
    from mitsu.browser import control as browser_control

    async def fake_run(action, **kwargs):
        assert action == "outline"
        return {"ok": True, "title": "Example", "url": "https://example.com/",
                "headings": ["Welcome"],
                "links": [{"text": "Docs", "href": "https://example.com/docs"}],
                "controls": [{"tag": "button", "label": "Sign in"}]}

    monkeypatch.setattr(browser_control, "run", fake_run)
    decisions = [
        {"tool": "browser_outline", "args": {}},
        {"tool": "finish", "args": {"summary": "Saw the page outline."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("outline the page", "work", "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "Saw the page outline." in result.get("text", "")
    obs = " ".join(str(o.get("text", "")) for o in state.get("observations", []))
    assert "Welcome" in obs and "Sign in" in obs


def test_workloop_browser_click_and_type_tools(monkeypatch):
    from mitsu.browser import control as browser_control

    calls = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "url": "https://example.com/", "title": "Example"}

    monkeypatch.setattr(browser_control, "run", fake_run)
    decisions = [
        {"tool": "browser_click", "args": {"text": "Sign in"}},
        {"tool": "browser_type", "args": {"text": "hello", "submit": True}},
        {"tool": "finish", "args": {"summary": "Clicked and typed."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("sign in and search hello", "work",
                                 "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "Clicked and typed." in result.get("text", "")
    assert calls[0][0] == "click" and calls[0][1].get("target") == "Sign in"
    assert calls[1][0] == "panel_type" and calls[1][1].get("enter") is True
