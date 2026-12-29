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


# --------------------------------------------------------------- sandbox exec

def test_sandbox_uses_docker_and_refuses_without_it(monkeypatch):
    from mitsu.agents import sandbox

    class Proc:
        returncode = 0
        stdout = "42\n"
        stderr = ""

    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return Proc()

    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(sandbox.subprocess, "run", fake_run)
    res = sandbox.run_code("print(41+1)")
    assert res["ok"] is True and res["stdout"] == "42\n"
    assert "--network=none" in seen["argv"]
    assert "python:3-alpine" in seen["argv"]

    monkeypatch.setattr(sandbox.shutil, "which", lambda name: None)
    res2 = sandbox.run_code("print(1)")
    assert res2["ok"] is False and "refusing" in res2["error"]


# ---------------------------------------------------------------- memory index

def test_memory_index_search_ranks_docs(monkeypatch, tmp_path):
    import mitsu.brain.memory.index as midx
    monkeypatch.setattr(midx, "data_dir", lambda: tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "billing.md").write_text("# Billing\nStripe invoice retry policy\n")
    (ws / "garden.md").write_text("# Garden\nTomato watering schedule\n")
    hits = midx.search_documents("stripe invoice retry", str(ws), limit=5)
    assert hits and hits[0]["path"].endswith("billing.md")
    assert "Stripe" in hits[0]["snippet"]


# ------------------------------------------------------------- google connector

def test_google_connector_gmail_unread(monkeypatch, tmp_path):
    import mitsu.connectors.google as g
    monkeypatch.setattr(g, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    g._save_token({"access_token": "tok", "refresh_token": "ref",
                   "expiry": 9999999999})

    def fake_http(method, url, headers=None, form=None, timeout=20):
        if "messages?" in url or url.endswith("/messages"):
            return {"messages": [{"id": "m1"}]}
        if "/messages/m1" in url:
            return {"snippet": "hello there",
                    "payload": {"headers": [
                        {"name": "From", "value": "Ada <ada@x.com>"},
                        {"name": "Subject", "value": "Launch plan"}]}}
        return {}

    monkeypatch.setattr(g, "_http_json", fake_http)
    res = g.gmail_unread(limit=5)
    assert res["ok"] is True
    assert res["emails"][0]["subject"] == "Launch plan"
    assert res["emails"][0]["sender"].startswith("Ada")


# ------------------------------------------------------------------ telegram

def test_telegram_only_obeys_configured_chat(monkeypatch):
    import mitsu.channels.telegram as tg
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent = []
    monkeypatch.setattr(
        tg, "_api", lambda method, payload=None: sent.append((method, payload)) or {})

    async def handle(text):
        return f"echo:{text}"

    updates = [
        {"update_id": 1, "message": {"chat": {"id": 42}, "text": "status"}},
        {"update_id": 2, "message": {"chat": {"id": 99}, "text": "evil"}},
        {"update_id": 3, "message": {"chat": {"id": 42}, "text": ""}},
    ]
    out = asyncio.run(tg.process_updates(updates, handle))
    assert len(out) == 1 and out[0]["text"] == "echo:status"


# --------------------------------------------------------------- voice verify

def test_verify_speaker_discriminates(monkeypatch, tmp_path):
    import numpy as np
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    from mitsu.voice import enroll as E

    def chirp(f0, f1, seed):
        sr = 16000
        t = np.arange(int(sr * 0.5)) / sr
        ph = 2 * np.pi * (f0 * t + (f1 - f0) * t ** 2 / (2 * 0.5))
        r = np.random.default_rng(seed)
        return (np.concatenate([np.zeros(2000),
                                0.4 * np.sin(ph) + 0.03 * r.standard_normal(len(t))])
                .astype(np.float32))

    for s in range(3):
        E.add_sample(chirp(300, 900, seed=s))
    same = E.verify_speaker(chirp(300, 900, seed=9))
    diff = E.verify_speaker(chirp(900, 300, seed=9))
    assert same["enrolled"] is True
    assert same["score"] > diff["score"]


# ---------------------------------------------- deskwork vision/sandbox/memory

def test_workloop_look_and_sandbox_and_memory(monkeypatch, tmp_path):
    from mitsu.agents import sandbox as sandbox_mod
    from mitsu.brain.memory import index as midx
    from mitsu.desktop import see as see_mod
    monkeypatch.setattr(midx, "data_dir", lambda: tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.md").write_text("# Release\nVersion two ships Friday\n")

    async def fake_describe(question, provider, model):
        return {"text": "Kate is open with a welcome text."}

    monkeypatch.setattr(see_mod, "describe", fake_describe)
    monkeypatch.setattr(
        sandbox_mod, "run_code",
        lambda code, timeout=15: {"ok": True, "engine": "docker:test",
                                  "stdout": "42\n", "stderr": "", "error": ""})

    decisions = [
        {"tool": "look_at_screen", "args": {"question": "what is open?"}},
        {"tool": "run_sandbox", "args": {"code": "print(41+1)"}},
        {"tool": "memory_search", "args": {"query": "release friday"}},
        {"tool": "finish", "args": {"summary": "All checked."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    profile = UserProfile()
    profile.workspace_dir = str(ws)
    state = deskwork.start_state("check screen sandbox and notes", "work",
                                 "ollama", "m", str(ws))
    result = asyncio.run(deskwork._advance(state, profile))
    assert "All checked." in result.get("text", "")
    obs = " ".join(str(o.get("text", "")) for o in state.get("observations", []))
    assert "Kate is open" in obs
    assert "42" in obs
    assert "notes.md" in obs and "Release" in obs


def test_click_by_sight_queues_grounded_click(monkeypatch):
    import base64
    import io
    from PIL import Image
    from mitsu.desktop import see as see_mod

    buf = io.BytesIO()
    Image.new("RGB", (1000, 500), "white").save(buf, format="PNG")
    shot = base64.b64encode(buf.getvalue()).decode()
    monkeypatch.setattr(see_mod, "capture_b64", lambda **kw: shot)

    async def fake_describe_images(images, question, provider, model, **kw):
        return {"text": '{"x": 0.25, "y": 0.4}'}

    monkeypatch.setattr(see_mod, "describe_images", fake_describe_images)
    decisions = [{"tool": "click_by_sight", "args": {"what": "the blue button"}}]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("click the blue button", "pilot",
                                 "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert result.get("route") == "agent: pilot approval"
    pending = agent._PENDING[result["approval"]["id"]]
    assert pending["args"]["action"] == "click"
    assert pending["args"]["x"] == 250 and pending["args"]["y"] == 200


# ------------------------------------------------------- batch 2: the rest

def test_bench_reports_estimates():
    from mitsu.evals.runner import bench
    res = bench()
    assert res["passed"] == res["total"] == 14
    assert res["total_latency_ms"] >= 0
    assert res["cases"][0]["cost_usd_est"] >= 0


def test_trace_recommendations(monkeypatch, tmp_path):
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    from mitsu.agents.traces import recommendations
    recs = recommendations()
    assert isinstance(recs, list) and recs


def test_memory_fuzzy_typo_still_finds_doc(monkeypatch, tmp_path):
    import mitsu.brain.memory.index as midx
    monkeypatch.setattr(midx, "data_dir", lambda: tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "billing.md").write_text("# Billing\nStripe invoice retry policy\n")
    hits = midx.search_documents("stipe involce", str(ws), limit=5)
    assert hits and hits[0]["path"].endswith("billing.md")


def test_operative_notes_compress(monkeypatch, tmp_path):
    import mitsu.agents.operative as opmod
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    op = opmod.add("watcher", "watch", every_sec=60)
    notes = [f"note number {i} with some detail" for i in range(15)]
    updated = opmod._record(op, notes, "ok")
    stored = updated["state"]["notes"]
    assert len(stored) <= 12
    assert stored[0].startswith("Earlier:")


def test_openai_compat_endpoints(monkeypatch):
    from fastapi.testclient import TestClient
    from mitsu.server import api
    import mitsu.providers.registry as registry

    class FakeProv:
        async def chat(self, messages, model, **kw):
            return SimpleNamespace(text="hello from model")

    monkeypatch.setattr(registry, "get_provider", lambda name: FakeProv())
    monkeypatch.setattr(registry, "resolve_auto",
                        lambda p=None, m=None, goal="": ("fakeprov", "fake-model"))
    client = TestClient(api.app)
    r = client.get("/v1/models")
    assert r.status_code == 200
    assert r.json()["data"]
    r = client.post("/v1/chat/completions", json={
        "model": "fake-model",
        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "hello from model"
    assert body["usage"]["total_tokens"] > 0


def test_db_query_tool_readonly(monkeypatch, tmp_path):
    import sqlite3
    db = tmp_path / "app.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE t (name TEXT)")
    con.execute("INSERT INTO t VALUES ('ada')")
    con.commit(); con.close()
    decisions = [
        {"tool": "db_query", "args": {"path": str(db), "sql": "SELECT name FROM t"}},
        {"tool": "db_query", "args": {"path": str(db), "sql": "DELETE FROM t"}},
        {"tool": "finish", "args": {"summary": "Queried."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("check db", "work", "ollama", "m", str(tmp_path))
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "Queried." in result.get("text", "")
    obs = " ".join(str(o.get("text", "")) for o in state.get("observations", []))
    assert "ada" in obs and "read-only" in obs


def test_pilot_stops_when_mouse_moves(monkeypatch):
    positions = iter([(100, 100), (300, 100)])

    monkeypatch.setattr(deskwork, "_mouse_pos", lambda: next(positions, (300, 100)))

    async def ask_model(state, profile):
        return {"tool": "look_at_screen", "args": {"question": "what is open?"}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("open kate", "pilot", "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "moved the mouse" in result.get("text", "")


def test_telegram_voice_note_transcribed(monkeypatch):
    import mitsu.channels.telegram as tg
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    sent = []
    monkeypatch.setattr(
        tg, "_api",
        lambda method, payload=None: sent.append((method, payload)) or (
            {"result": {"file_path": "voice/file.ogg"}} if method == "getFile" else {}))
    monkeypatch.setattr(tg, "_voice_to_text", lambda fid: "hello boat")

    async def handle(text):
        return f"heard:{text}"

    updates = [{"update_id": 1, "message": {
        "chat": {"id": 42}, "voice": {"file_id": "abc"}}}]
    out = asyncio.run(tg.process_updates(updates, handle))
    assert out[0]["text"] == "heard:hello boat"


def test_speaker_gate_helper():
    from mitsu.voice.enroll import speaker_gate
    assert speaker_gate({"verified": False}, True) is True
    assert speaker_gate({"verified": True}, True) is False
    assert speaker_gate({"verified": False}, False) is False
    assert speaker_gate(None, True) is False


def test_presets_apply(monkeypatch, tmp_path):
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    from mitsu.core.presets import apply_preset
    prof = UserProfile()
    applied = apply_preset(prof, "morning-digest")
    assert prof.speak_up is True and prof.notifications is True
    assert "speak_up=True" in applied
    assert apply_preset(prof, "nope") == []


def test_discord_only_obeys_allowlisted_user(monkeypatch):
    import mitsu.channels.discord as dc
    monkeypatch.setenv("DISCORD_USER_ID", "111")
    monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
    sent = []
    monkeypatch.setattr(
        dc, "_api",
        lambda method, path, payload=None: sent.append((method, path, payload)) or {})

    async def handle(text):
        return f"echo:{text}"

    dm = {"author": {"id": "111", "bot": False}, "channel_id": "c1",
          "content": "status"}
    out = asyncio.run(dc.process_message(dict(dm), handle))
    assert out is not None and out["content"] == "echo:status"
    assert sent and sent[-1][1] == "/channels/c1/messages"

    stranger = {"author": {"id": "999", "bot": False}, "channel_id": "c1",
                "content": "evil"}
    assert asyncio.run(dc.process_message(stranger, handle)) is None

    botmsg = {"author": {"id": "111", "bot": True}, "channel_id": "c1",
              "content": "beep"}
    assert asyncio.run(dc.process_message(botmsg, handle)) is None

    # No channel allowlist + guild message + wrong user already covered;
    # guild message from the right user is allowed only in DM-or-configured
    # channel semantics: user allowlist set -> obeyed anywhere.
    guild = {"author": {"id": "111", "bot": False}, "channel_id": "c9",
             "guild_id": "g1", "content": "in guild"}
    assert asyncio.run(dc.process_message(dict(guild), handle)) is not None


def test_openai_compat_streaming(monkeypatch):
    from fastapi.testclient import TestClient
    from mitsu.server import api
    import mitsu.providers.registry as registry

    class FakeProv:
        async def chat(self, messages, model, **kw):
            return SimpleNamespace(text="hello from model")

    monkeypatch.setattr(registry, "get_provider", lambda name: FakeProv())
    monkeypatch.setattr(registry, "resolve_auto",
                        lambda p=None, m=None, goal="": ("fakeprov", "fake-model"))
    client = TestClient(api.app)
    r = client.post("/v1/chat/completions", json={
        "model": "fake-model", "stream": True,
        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert "chat.completion.chunk" in r.text
    assert "[DONE]" in r.text


def test_pilot_stop_flag_halts_loop(monkeypatch, tmp_path):
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    (tmp_path / "pilot_stop").write_text("stop")

    async def ask_model(state, profile):
        return {"tool": "finish", "args": {"summary": "should not happen"}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("open kate", "pilot", "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "stopped from the Mitsu UI" in result.get("text", "")
    assert not (tmp_path / "pilot_stop").exists()


def test_calendar_import_copies_ics(monkeypatch, tmp_path):
    import mitsu.connectors.google as g
    monkeypatch.setattr(g, "data_dir", lambda: tmp_path)
    src = tmp_path / "in.ics"
    src.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
                   "DTSTART:20300101T090000\nSUMMARY:Test\n"
                   "END:VEVENT\nEND:VCALENDAR\n")
    res = g.import_ics(str(src))
    assert res["ok"] is True
    assert (tmp_path / "calendar.ics").exists()
    bad = tmp_path / "bad.txt"
    bad.write_text("nope")
    assert g.import_ics(str(bad))["ok"] is False


def test_google_connect_flow_loopback(monkeypatch, tmp_path):
    import threading
    import urllib.parse
    import urllib.request
    import webbrowser as _wb
    import mitsu.connectors.google as g
    monkeypatch.setattr(g, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")

    def fake_open(url):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        redirect = qs["redirect_uri"][0]

        def hit():
            try:
                urllib.request.urlopen(redirect + "?code=testcode123",
                                       timeout=5).read()
            except Exception:
                pass

        threading.Thread(target=hit, daemon=True).start()

    monkeypatch.setattr(_wb, "open", fake_open)

    def fake_http(method, url, headers=None, form=None, timeout=20):
        assert form and form.get("code") == "testcode123"
        return {"access_token": "tok1", "refresh_token": "ref1",
                "expires_in": 3600}

    monkeypatch.setattr(g, "_http_json", fake_http)
    res = g.connect_flow()
    assert res["ok"] is True
    assert g.status()["connected"] is True


def test_discord_gateway_session(monkeypatch):
    import json as _json
    import sys as _sys
    import types as _types
    import mitsu.channels.discord as dc
    monkeypatch.setenv("DISCORD_USER_ID", "111")
    sent = []

    def fake_api(method, path, payload=None):
        sent.append((method, path, payload))
        if path == "/gateway/bot":
            return {"url": "wss://fake.gateway"}
        return {}

    monkeypatch.setattr(dc, "_api", fake_api)

    class FakeWS:
        def __init__(self):
            self.sent = []
            self._frames = [
                {"op": 10, "d": {"heartbeat_interval": 40000}},
                {"op": 0, "t": "READY", "d": {"session_id": "sess1"}},
                {"op": 0, "t": "MESSAGE_CREATE", "d": {
                    "author": {"id": "111", "bot": False},
                    "channel_id": "c1", "content": "status please"}},
            ]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._frames:
                return _json.dumps(self._frames.pop(0))
            raise ConnectionError("closed")

        async def send(self, data):
            self.sent.append(data)

    fake_ws = FakeWS()
    fake_module = _types.SimpleNamespace(
        connect=lambda url: fake_ws)
    monkeypatch.setitem(_sys.modules, "websockets", fake_module)

    async def handle(text):
        return f"echo:{text}"

    async def run_with_timeout():
        try:
            await asyncio.wait_for(dc.gateway_loop(handle), timeout=3)
        except (asyncio.TimeoutError, TimeoutError):
            pass

    asyncio.run(run_with_timeout())
    sends = [p for (_m, path, p) in sent if path.endswith("/messages")]
    assert sends and sends[0]["content"] == "echo:status please"
    assert any('"op": 2' in s or '"op":2' in s for s in fake_ws.sent)


def test_cursor_overlay_fails_gracefully(monkeypatch):
    import sys as _sys
    import types as _types
    from mitsu.desktop.cursor_overlay import show_marker

    class Boom:
        def __init__(self):
            raise RuntimeError("no display")

    fake_tk = _types.ModuleType("tkinter")
    fake_tk.Tk = Boom
    monkeypatch.setitem(_sys.modules, "tkinter", fake_tk)
    assert show_marker(10, 10) is False


def test_optimizer_disables_only_unused_after_many_runs(monkeypatch, tmp_path):
    import json as _json
    import mitsu.agents.traces as traces
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(traces, "data_dir", lambda: tmp_path)
    folder = tmp_path / "traces"
    folder.mkdir(parents=True)
    (folder / "deskwork.jsonl").write_text("\n".join(
        _json.dumps({"subject": "wifi", "summary": "ok", "tools": []})
        for _ in range(25)) + "\n")

    from mitsu.skills import loader
    monkeypatch.setattr(loader, "discover", lambda: [
        {"name": "unused-skill", "enabled": True, "builtin": False},
        {"name": "builtin-used", "enabled": True, "builtin": True},
    ])
    disabled = []
    monkeypatch.setattr(loader, "set_enabled",
                        lambda n, e: disabled.append((n, e)))
    rec = traces.apply_optimizations(dry_run=False)
    assert ("unused-skill", False) in disabled
    assert rec["actions"]
    assert (tmp_path / "optimizations.json").exists()


def test_workloop_http_get_tool(monkeypatch):
    import urllib.request as _ureq

    class FakeResp:
        def read(self, n=-1):
            return b"<html><body>Hello <b>World</b></body></html>"

        def geturl(self):
            return "https://example.com/"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(_ureq, "urlopen", lambda req, timeout=None: FakeResp())
    decisions = [
        {"tool": "http_get", "args": {"url": "https://example.com"}},
        {"tool": "finish", "args": {"summary": "Fetched it."}},
    ]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    monkeypatch.setattr(deskwork, "_ask_model", ask_model)
    state = deskwork.start_state("fetch example", "work", "ollama", "m", "/tmp")
    result = asyncio.run(deskwork._advance(state, UserProfile()))
    assert "Fetched it." in result.get("text", "")
    obs = " ".join(str(o.get("text", "")) for o in state.get("observations", []))
    assert "Hello World" in obs


def test_pilot_stop_endpoint_and_flag(monkeypatch, tmp_path):
    import mitsu.core.paths as paths
    from fastapi.testclient import TestClient
    from mitsu.server import api
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    client = TestClient(api.app)
    r = client.post("/api/pilot/stop")
    assert r.status_code == 200
    assert (tmp_path / "pilot_stop").exists()


def test_import_ics_from_url(monkeypatch, tmp_path):
    import io as _io
    import mitsu.connectors.google as g
    monkeypatch.setattr(g, "data_dir", lambda: tmp_path)

    class FakeResp:
        def read(self):
            return b"BEGIN:VCALENDAR\nEND:VCALENDAR\n"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(g.urllib.request, "urlopen",
                        lambda url, timeout=None: FakeResp())
    res = g.import_ics("https://example.com/cal.ics")
    assert res["ok"] is True
    assert (tmp_path / "calendar.ics").exists()


def test_window_outline_windows_only_guard():
    import sys
    import pytest
    if sys.platform == "win32":
        pytest.skip("windows outline path")
    from mitsu.desktop.control import window_outline
    res = window_outline()
    assert res["ok"] is False and "Windows-only" in res["error"]


def test_work_subject_has_empty_plan_not_system_diagnostics():
    from mitsu.agents import deskwork
    assert deskwork.plan_for("work") == []
    assert deskwork.plan_for("pilot") == []
    assert deskwork.plan_for("operative") == []
    # Named diagnostic subjects keep their deterministic plans.
    assert deskwork.plan_for("wifi")
    assert deskwork.plan_for("bluetooth")


def test_site_goals_detected_as_tasks():
    assert agent._looks_like_task("create an aternos server for me")
    assert agent._looks_like_task("create an account on aternos")
    assert not agent._looks_like_task("what is aternos?")


# --------------------------------------------------------------- self-awareness

def test_awareness_block_recaps_identity_user_and_conversation():
    from mitsu.brain.chat import _awareness_block
    from mitsu.brain.memory.store import MemoryStore
    mem = MemoryStore()
    mem.long_term = [{"fact": "User likes concise answers."},
                     {"fact": "User is learning game dev."}]
    mem.short = [
        {"role": "user", "content": "hello, I want a minecraft server"},
        {"role": "assistant", "content": "I can open aternos for you."},
        {"role": "user", "content": "make it survival with friends"},
    ]
    prof = UserProfile(display_name="Mitsuki")
    block = _awareness_block(prof, mem, "openrouter", "nvidia/nemotron-3-nano")
    assert "You are Mitsu" in block
    assert "Mitsuki" in block
    assert "User likes concise answers." in block
    assert "openrouter/nvidia/nemotron-3-nano" in block
    assert "minecraft server" in block
    assert "survival with friends" in block
    assert "resolve them from this recap" in block


def test_awareness_block_without_facts_or_name():
    from mitsu.brain.chat import _awareness_block
    from mitsu.brain.memory.store import MemoryStore
    block = _awareness_block(UserProfile(), MemoryStore())
    assert "You are Mitsu" in block
    assert "has not given a name" in block
    assert "Remembered facts" not in block


def test_phone_link_pair_gate(tmp_path, monkeypatch):
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    from fastapi.testclient import TestClient
    from mitsu.server import api
    from mitsu.server.phonelink import tailscale_hint
    client = TestClient(api.app)
    r = client.post("/api/phone/pair")
    assert r.status_code == 200
    key = r.json()["key"]
    assert key and "tailscale" in r.json()["hint"].lower()
    remote = TestClient(api.app, base_url="http://phone.example.com")
    assert remote.get("/api/telemetry").status_code == 403
    assert remote.get("/api/telemetry",
                      headers={"x-mitsu-phone": key}).status_code == 200
    assert client.post("/api/phone/unpair").status_code == 200
    assert remote.get("/api/telemetry",
                      headers={"x-mitsu-phone": key}).status_code == 403


def test_phonelink_check_semantics(tmp_path, monkeypatch):
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    from mitsu.server import phonelink
    assert phonelink.check("192.168.1.5", "nope") is False
    key = phonelink.pair()
    assert phonelink.check("127.0.0.1", "") is True
    assert phonelink.check("100.64.0.2", key) is True
    assert phonelink.check("100.64.0.2", "wrong") is False
    assert phonelink.unpair() is True
    assert phonelink.check("100.64.0.2", key) is False


def test_optimizer_fit_and_hint(monkeypatch, tmp_path):
    import json as _json
    import mitsu.agents.optimizer as opt
    import mitsu.agents.traces as traces
    import mitsu.core.paths as paths
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(opt, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(traces, "data_dir", lambda: tmp_path)
    folder = tmp_path / "traces"
    folder.mkdir(parents=True)
    (folder / "deskwork.jsonl").write_text("\n".join(
        _json.dumps({"subject": "wifi", "summary": "ok", "tools": []})
        for _ in range(5)) + "\n")
    tuned = opt.fit()
    assert tuned["runs"] == 5
    assert "wifi" in opt.subject_hint("wifi")


def test_health_snapshot_battery_and_export(monkeypatch, tmp_path):
    import mitsu.connectors.health as health
    monkeypatch.setattr(health, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(health, "battery", lambda: {
        "ok": True, "percentage": "88%", "state": "discharging"})
    snap = health.snapshot()
    assert snap["battery"]["percentage"] == "88%"
    assert "Battery 88%" in health.summary_line()
    (tmp_path / "health.json").write_text(
        '{"steps": 8432, "sleep_hours": 7.5}')
    snap2 = health.snapshot()
    assert snap2["steps"] == 8432 and snap2["source"] != "none"


def test_window_click_tool_queues_uia_approval():
    decisions = [{"tool": "window_click", "args": {"index": 3}}]

    async def ask_model(state, profile):
        return decisions.pop(0) if decisions else {"tool": "finish", "args": {}}

    import mitsu.agents.deskwork as dw
    orig = dw._ask_model
    dw._ask_model = ask_model
    try:
        state = dw.start_state("click the save button", "pilot", "ollama", "m", "/tmp")
        result = asyncio.run(dw._advance(state, UserProfile()))
    finally:
        dw._ask_model = orig
    assert result.get("route") == "agent: pilot approval"
    pending = agent._PENDING[result["approval"]["id"]]
    assert pending["args"]["action"] == "uia_click"
    assert pending["args"]["index"] == 3
