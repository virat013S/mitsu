"""UI polish v1.0.58: profile looks, activity feed, context meter, memory
actions, themed dropdowns, terminal views and settings tabs."""
import json
import re
from pathlib import Path

from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "ui" / "index.html").read_text()
JS = (ROOT / "ui" / "app.js").read_text()
CSS = (ROOT / "ui" / "styles.css").read_text()


# ---------------------------------------------------------------------------
# profile fields
# ---------------------------------------------------------------------------

def test_profile_new_look_fields_round_trip(tmp_path, monkeypatch):
    from mitsu.core import profile as P
    f = tmp_path / "profile.json"
    monkeypatch.setattr(P, "profile_path", lambda: f)
    p = P.UserProfile(theme="paper", accent="violet", ui_density="compact",
                      reduce_motion=True, show_timestamps=True,
                      enter_to_send=False, voice_replies=False,
                      use_server_voice=True)
    p.save()
    loaded = P.UserProfile.load()
    assert loaded.theme == "paper"
    assert loaded.accent == "violet"
    assert loaded.ui_density == "compact"
    assert loaded.reduce_motion is True
    assert loaded.show_timestamps is True
    assert loaded.enter_to_send is False
    assert loaded.voice_replies is False
    assert loaded.use_server_voice is True


def test_profile_in_schema_has_look_fields():
    from mitsu.server.api import ProfileIn
    p = ProfileIn(accent="emerald", ui_density="comfortable",
                  reduce_motion=True, show_timestamps=True,
                  enter_to_send=False, voice_replies=False,
                  use_server_voice=True)
    assert p.accent == "emerald"
    assert p.ui_density == "comfortable"
    assert p.reduce_motion is True
    assert p.show_timestamps is True
    assert p.enter_to_send is False
    assert p.voice_replies is False
    assert p.use_server_voice is True


def test_profile_endpoint_saves_new_fields(tmp_path, monkeypatch):
    from mitsu.core import profile as P
    from mitsu.server import api
    f = tmp_path / "profile.json"
    monkeypatch.setattr(P, "profile_path", lambda: f)
    prof = P.UserProfile()
    monkeypatch.setattr(api, "_profile", prof)
    client = TestClient(api.app)

    r = client.get("/api/profile")
    assert r.status_code == 200
    assert r.json()["accent"] == "blue"

    r = client.post("/api/profile", json={"accent": "rose", "theme": "paper",
                                           "ui_density": "compact",
                                           "reduce_motion": True,
                                           "show_timestamps": True})
    assert r.status_code == 200
    body = r.json()
    assert body["accent"] == "rose"
    assert body["theme"] == "paper"
    assert body["ui_density"] == "compact"
    assert body["reduce_motion"] is True
    assert body["show_timestamps"] is True

    saved = json.loads(f.read_text())
    assert saved["accent"] == "rose"
    assert saved["theme"] == "paper"
    assert saved["ui_density"] == "compact"


# ---------------------------------------------------------------------------
# activity feed
# ---------------------------------------------------------------------------

def test_activity_record_tail_and_clear():
    from mitsu.core import activity
    old = activity.tail(activity.MAX_ENTRIES)
    try:
        activity.clear()
        seen = []
        activity.subscribe(lambda e: seen.append(e))
        a = activity.record("exec", "ran   ls\n -la", detail="cwd /tmp", ok=True,
                            output="total 0\nfile")
        b = activity.record("denied", "blocked rm -rf /", ok=False)
        assert a["text"] == "ran ls -la"
        assert a["detail"] == "cwd /tmp"
        assert a["kind"] == "exec" and a["ok"] is True
        assert b["ok"] is False
        assert [e["id"] for e in activity.tail(10)] == [a["id"], b["id"]]
        assert len(activity.tail(1)) == 1 and activity.tail(1)[0]["id"] == b["id"]
        assert seen and seen[-1]["id"] == b["id"]
        assert activity.one_line("x" * 50, 10).endswith("…")
        assert len(activity.one_line("x" * 50, 10)) == 10
        activity.clear()
        assert activity.tail(10) == []
    finally:
        activity.clear()
        for e in old:
            activity._entries.append(e)


def test_activity_policy_hook_records_denials_and_skips_duplicates(monkeypatch):
    from mitsu.core import activity
    from mitsu.permissions import policy
    prev = policy._listener
    old = activity.tail(activity.MAX_ENTRIES)
    try:
        activity.clear()
        activity.hook_policy()
        policy.log("agent", "queued browser click", policy.CONFIRM)
        policy.log("agent", "approved agent action: click", policy.CONFIRM)
        policy.log("terminal", "ran: ls → rc=0", policy.SAFE)
        policy.log("terminal", "rm -rf /tmp/x", policy.SENSITIVE, granted=False)
        activity.clear()
        policy.log("terminal", "ran: ls → rc=0", policy.SAFE)
        policy.log("shell", "wrote file", policy.CONFIRM, granted=True)
        policy.log("system", "STOP EVERYTHING", policy.RESTRICTED, granted=False)
        kinds = [(e["kind"], e["ok"]) for e in activity.tail(10)]
        assert ("exec", True) not in kinds  # shell tool records its own line
        assert ("denied", False) in kinds
        assert ("agent", True) in kinds
        # raw duplicates were skipped above; only the three post-clear lines remain
        texts = [e["text"] for e in activity.tail(10)]
        assert "queued browser click" not in texts
        assert "approved agent action: click" not in texts
        assert "ran: ls → rc=0" not in texts
    finally:
        policy._listener = prev
        activity.clear()
        for e in old:
            activity._entries.append(e)


def test_activity_api_list_and_clear():
    from mitsu.core import activity
    from mitsu.server import api
    old = activity.tail(activity.MAX_ENTRIES)
    try:
        activity.clear()
        activity.record("chat", "you: hello")
        activity.record("reply", "mitsu: hi", detail="ollama/qwen", ok=True)
        client = TestClient(api.app)
        r = client.get("/api/activity?limit=10")
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 2
        assert [e["kind"] for e in d["entries"]] == ["chat", "reply"]

        r = client.post("/api/activity/clear")
        assert r.status_code == 200 and r.json()["ok"] is True
        r = client.get("/api/activity")
        assert r.json() == {"entries": [], "total": 0}
    finally:
        activity.clear()
        for e in old:
            activity._entries.append(e)


# ---------------------------------------------------------------------------
# context meter
# ---------------------------------------------------------------------------

def test_context_usage_estimates_and_windows(monkeypatch):
    from mitsu.brain import context as C
    # Deterministic windows: no live provider lookups in tests.
    monkeypatch.setattr(C, "_fetch_openrouter_contexts", lambda: {})
    monkeypatch.setattr(C, "_ollama_native_context", lambda model: None)
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.core.profile import UserProfile

    mem = MemoryStore()
    mem.long_term = [{"fact": "Likes concise answers."}]
    mem.short = [{"role": "user", "content": "hello there"},
                 {"role": "assistant", "content": "hi"}]
    prof = UserProfile(display_name="Test")
    d = C.usage(prof, mem, "ollama", "qwen3.5:9b")
    assert d["limit"] == 8192
    assert d["window"] == "ollama num_ctx"
    assert d["used"] > d["system"] and d["history"] > 0 and d["memory"] > 0
    assert d["facts"] == 1
    assert 0 < d["percent"] < 100
    assert d["estimated"] is True

    assert C.window_for("ollama", "qwen2.5:7b") == (4096, "ollama num_ctx")
    assert C.window_for("gemini", "gemini-2.5-pro")[0] == 1_000_000
    assert C.window_for("openrouter", "anthropic/claude-sonnet-4")[0] == 200_000
    assert C.window_for("openrouter", "deepseek/deepseek-chat")[0] == 128_000
    # Nemotron family (was wrongly shown as the 32K default).
    assert C.window_for(
        "openrouter",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free")[0] == 256_000
    assert C.window_for(
        "openrouter", "nvidia/nemotron-3.5-super-vl:free")[0] == 1_048_576
    assert C.window_for(
        "openrouter", "nvidia/llama-3.1-nemotron-70b-instruct")[0] == 128_000
    assert C.estimate_tokens("") == 0
    assert C.estimate_tokens("abcd") == 1


def test_context_endpoint(monkeypatch):
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.core.profile import UserProfile
    from mitsu.server import api
    monkeypatch.setattr(api, "_profile", UserProfile(display_name="Test"))
    monkeypatch.setattr(api, "_mem", MemoryStore())
    client = TestClient(api.app)
    r = client.get("/api/context?provider=ollama&model=qwen3.5:9b")
    assert r.status_code == 200
    d = r.json()
    assert d["provider"] == "ollama" and d["model"] == "qwen3.5:9b"
    assert d["limit"] == 8192
    assert "used" in d and "percent" in d and "system" in d
    assert "data_dir" in d
    r = client.get("/api/context?provider=gemini&model=gemini-2.5-flash")
    assert r.json()["limit"] == 1_000_000


# ---------------------------------------------------------------------------
# remember endpoint
# ---------------------------------------------------------------------------

def test_memory_remember_endpoint_and_secret_rejection(monkeypatch):
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.server import api
    mem = MemoryStore()
    monkeypatch.setattr(api, "_mem", mem)
    client = TestClient(api.app)

    r = client.post("/api/memory/remember", json={"fact": "  "})
    assert r.json()["ok"] is False

    secret = client.post("/api/memory/remember",
                         json={"fact": "api key sk-abcdefghijklmnopqrstuvwxyz"})
    assert secret.json()["ok"] is False
    assert "credential" in secret.json()["error"].lower()
    assert not mem.long_term

    r = client.post("/api/memory/remember",
                    json={"fact": "Prefers Rust for CLI tools"})
    d = r.json()
    assert d["ok"] is True and d["duplicate"] is False
    assert any(f["fact"] == "Prefers Rust for CLI tools" for f in mem.long_term)

    r = client.post("/api/memory/remember",
                    json={"fact": "Prefers Rust for CLI tools"})
    d = r.json()
    assert d["ok"] is False and d["duplicate"] is True


# ---------------------------------------------------------------------------
# system terminal launcher
# ---------------------------------------------------------------------------

def test_terminal_system_launches_emulator(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from mitsu.core import activity
    from mitsu.core.profile import UserProfile
    from mitsu.server import api

    prof = UserProfile(workspace_dir=str(tmp_path))
    monkeypatch.setattr(api, "_profile", prof)
    monkeypatch.setattr(shutil, "which",
                        lambda name: "/usr/bin/kitty" if name == "kitty" else None)
    calls = []

    class FakeProc:
        pid = 4242

    def fake_popen(args, **kw):
        calls.append((args, kw))
        return FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    activity.clear()
    client = TestClient(api.app)
    r = client.post("/api/terminal/system", json={"cwd": str(tmp_path)})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["terminal"] == "kitty"
    assert d["cwd"] == str(tmp_path.resolve())
    assert d["pid"] == 4242
    args, kw = calls[0]
    assert args[:2] == ["/usr/bin/kitty", "--directory"]
    assert kw["cwd"] == str(tmp_path.resolve())
    assert kw["start_new_session"] is True
    assert any(e["kind"] == "terminal" and "kitty" in e["text"]
               for e in activity.tail(5))


def test_terminal_system_rejects_outside_cwd_and_missing_emulator(
        tmp_path, monkeypatch):
    import shutil
    import subprocess
    from mitsu.core.profile import UserProfile
    from mitsu.server import api

    monkeypatch.setattr(api, "_profile", UserProfile(workspace_dir=str(tmp_path)))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    client = TestClient(api.app)
    r = client.post("/api/terminal/system", json={"cwd": "/"})
    d = r.json()
    assert d["ok"] is False
    assert "No desktop terminal" in d["error"]

    calls = []
    monkeypatch.setattr(shutil, "which",
                        lambda name: "/usr/bin/foot" if name == "foot" else None)

    class FakeProc:
        pid = 7

    monkeypatch.setattr(subprocess, "Popen",
                        lambda args, **kw: calls.append((args, kw)) or FakeProc())
    # cwd "/" is outside HOME + workspace → falls back to HOME
    r = client.post("/api/terminal/system", json={"cwd": "/"})
    d = r.json()
    assert d["ok"] is True and d["terminal"] == "foot"
    assert d["cwd"] == str(Path.home())
    assert calls[0][1]["cwd"] == str(Path.home())


# ---------------------------------------------------------------------------
# UI markup / wiring regressions
# ---------------------------------------------------------------------------

def test_no_visible_native_selects_in_ui():
    assert "<select" in HTML
    for m in re.finditer(r"<select\b([^>]*)>", HTML):
        attrs = m.group(1)
        assert "hidden" in attrs, f"native select visible: {m.group(0)}"
        idm = re.search(r'id="([^"]+)"', attrs)
        assert idm, m.group(0)
        sid = idm.group(1)
        assert f'id="{sid}-btn"' in HTML, f"missing themed button for {sid}"
        assert f'id="{sid}-list"' in HTML, f"missing themed list for {sid}"


def test_new_ui_elements_and_handlers_exist():
    for el in ("ctxmeter", "ctxlabel", "ctxfill", "suggest", "membar",
               "memchips", "membar-open", "toast", "tab-mitsu", "tab-personal",
               "mitsuview", "personalview", "actout", "actcount",
               "act-refresh", "act-clear", "term-system", "term-ask",
               "c-close-x", "c-save", "c-rate", "c-vtest", "c-memlist",
               "c-memrefresh", "c-memforget", "c-datadir", "c-ctxinfo",
               "c-reduce", "c-showts", "c-enter", "setup-open", "c-compact"):
        assert f'id="{el}"' in HTML, el

    tabs = re.findall(r'class="cfgtab[^"]*"\s+data-tab="([^"]+)"', HTML)
    assert tabs == ["general", "looks", "voice", "memory", "advanced"]
    panels = re.findall(r'class="cfgpanel[^"]*"\s+data-panel="([^"]+)"', HTML)
    assert panels == tabs

    for snippet in ("/api/memory/remember", "/api/context", "/api/activity",
                    "/api/activity/clear", "/api/terminal/system",
                    "activity.log", "msgAction", "openSettings",
                    "applyProfileUI", "updateContext", "setTermView",
                    "showToast", "/api/context/compact", "doCompact",
                    "case 'compact'"):
        assert snippet in JS, snippet

    for rule in (".dd-list div.on", ".dd-btn", "rgba(var(--accent-rgb)",
                 ".ctxmeter", ".membar", ".msgactions", ".settingscard",
                 ".cfgtab", ".maintabs", ".actline", ".toast",
                 "body.reduce-motion", "body.density-compact",
                 ".actkind.context"):
        assert rule in CSS, rule


def test_every_themed_dropdown_is_initialised():
    # Every native select is replaced by a ddBuild-wired button + list.
    for sid in ("c-theme", "c-density", "c-accent", "c-lang", "c-voice",
                "akind", "mcp-transport", "fleet-max"):
        assert f"ddBuild('{sid}')" in JS, sid
    # Static selects are filled from their inline options at startup.
    assert "['akind', 'mcp-transport', 'fleet-max'].forEach" in JS
    # Settings changes go through saveProfile / /api/profile.
    assert "async function saveProfile" in JS or "function saveProfile" in JS
    assert "ddPaint('c-theme')" in JS and "ddPaint('c-accent')" in JS


# ---------------------------------------------------------------------------
# /compact
# ---------------------------------------------------------------------------

def _mem_with_turns(pairs):
    from mitsu.brain.memory.store import MemoryStore
    mem = MemoryStore()
    mem.save = lambda: None
    for role, text in pairs:
        mem.remember_turn(role, text)
    return mem


def test_compact_folds_older_turns_keeps_recent_verbatim():
    from mitsu.brain.context import COMPACT_PREFIX, compact_memory
    mem = _mem_with_turns([
        ("user", "my project is a weather bot written in Rust on a small VPS"),
        ("assistant", "A Rust weather bot on a VPS — caching forecasts would help."),
        ("user", "it polls hourly and caches forecasts in sqlite kept for a day"),
        ("assistant", "Hourly polling with a one-day cache keeps provider calls low."),
        ("user", "what should I name the cache table?"),
        ("assistant", "Something boring like forecasts with a fetched_at column."),
    ])
    facts_before = list(mem.long_term)

    r = compact_memory(mem, keep=4)
    assert r["compacted"] == 2 and r["kept"] == 4
    assert len(mem.short) == 5
    summary = mem.short[0]
    assert summary["role"] == "assistant" and summary.get("compacted") is True
    assert summary["content"].startswith(COMPACT_PREFIX)
    assert "weather bot written in Rust" in summary["content"]
    assert "caching forecasts" in summary["content"]
    # The kept tail stays byte-for-byte verbatim.
    assert [t["content"] for t in mem.short[1:]] == [
        "it polls hourly and caches forecasts in sqlite kept for a day",
        "Hourly polling with a one-day cache keeps provider calls low.",
        "what should I name the cache table?",
        "Something boring like forecasts with a fetched_at column.",
    ]
    assert mem.long_term == facts_before

    # Compacting again merges the previous summary instead of nesting it.
    r2 = compact_memory(mem, keep=4)
    assert r2["compacted"] == 1
    assert len(mem.short) == 5
    assert mem.short[0]["content"].count(COMPACT_PREFIX) == 1
    assert "weather bot written in Rust" in mem.short[0]["content"]
    # The hourly-polling turn is in the verbatim tail, not the summary.
    assert "polls hourly" in mem.short[1]["content"]


def test_compact_noop_when_short_and_keep_clamps_to_pairs():
    from mitsu.brain.context import compact_memory
    mem = _mem_with_turns([("user", "hi"), ("assistant", "hello")])
    r = compact_memory(mem)
    assert r["compacted"] == 0 and r["kept"] == 2 and r["summary"] == ""
    assert [t["content"] for t in mem.short] == ["hi", "hello"]

    mem = _mem_with_turns([(r, f"turn {i}") for i, r in enumerate(
        ["user", "assistant"] * 3)])
    # keep=3 clamps up to a whole pair (4) so no orphan assistant turn leads.
    r = compact_memory(mem, keep=3)
    assert r["kept"] == 4 and r["compacted"] == 2
    assert mem.short[1]["role"] == "user"


def test_compact_excludes_action_echoes_and_caps_summary():
    from mitsu.brain.context import SUMMARY_MAX_CHARS, compact_memory
    pairs = [
        ("user", "build me a game"),
        ("assistant", "I'll build that here with my own coding agents — "
                     "no OpenCode window.\n\nTask: a game"),
    ]
    for i in range(6):
        pairs.append(("user", f"long question {i} " + "filler " * 60))
        pairs.append(("assistant", f"long answer {i} " + "filler " * 60))
    mem = _mem_with_turns(pairs)

    r = compact_memory(mem, keep=2)
    assert r["compacted"] == 12 and r["kept"] == 2
    summary = mem.short[0]["content"]
    assert "no OpenCode window" not in summary
    assert "build me a game" in summary
    assert len(summary) <= SUMMARY_MAX_CHARS + 200  # prefix + capped lines
    # Newest older turns survive the cap; recent tail is untouched verbatim.
    assert "long answer 4" in summary
    assert mem.short[-1]["content"].startswith("long answer 5")


def test_compact_summary_survives_history_filter():
    from mitsu.brain.chat import _history
    from mitsu.brain.context import compact_memory
    mem = _mem_with_turns([
        ("user", "my project is a weather bot in Rust"),
        ("assistant", "Sounds useful."),
        ("user", "it polls hourly"),
        ("assistant", "Good cadence."),
        ("user", "and caches in sqlite"),
        ("assistant", "Sensible."),
    ])
    compact_memory(mem, keep=4)
    hist = _history(mem, False)
    assert hist and "weather bot in Rust" in hist[0].content
    # Local models only replay the last 4 turns — the summary must still lead.
    local_hist = _history(mem, True)
    assert "weather bot in Rust" in local_hist[0].content
    assert [m.content for m in local_hist[1:]] == [
        t["content"] for t in mem.short[1:]]


def test_context_compact_endpoint(monkeypatch):
    from mitsu.core import activity
    from mitsu.core.profile import UserProfile
    from mitsu.server import api
    pairs = []
    for i in range(4):
        pairs.append(("user", f"old question {i} " + "detail " * 40))
        pairs.append(("assistant", f"old answer {i} " + "detail " * 40))
    mem = _mem_with_turns(pairs)
    monkeypatch.setattr(api, "_mem", mem)
    monkeypatch.setattr(api, "_profile", UserProfile(display_name="Test"))
    activity.clear()
    client = TestClient(api.app)

    r = client.post("/api/context/compact",
                    json={"provider": "gemini", "model": "gemini-2.5-flash",
                          "keep": 4})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["compacted"] == 4 and d["kept"] == 4
    assert d["after"]["used"] < d["before"]["used"]
    assert d["provider"] == "gemini" and d["model"] == "gemini-2.5-flash"
    assert len(mem.short) == 5

    entries = activity.tail(5)
    assert entries and entries[-1]["kind"] == "context"
    assert "compacted 4" in entries[-1]["text"]

    # Defaults work with an empty body too.
    r = client.post("/api/context/compact", json={})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_chat_compact_command_needs_no_model():
    import asyncio
    from mitsu.brain.chat import reply
    from mitsu.core.profile import UserProfile
    mem = _mem_with_turns([
        ("user", "my project is a weather bot in Rust"),
        ("assistant", "Sounds useful."),
        ("user", "it polls hourly"),
        ("assistant", "Good cadence."),
        ("user", "and caches in sqlite"),
        ("assistant", "Sensible."),
    ])
    prof = UserProfile(display_name="Test")
    r = asyncio.run(reply("/compact", prof, mem, "ollama", "qwen3.5:9b"))
    assert "Compacted 2 older turn(s)" in r.text
    assert "remembered facts were not changed" in r.text
    assert r.route_reason == "context compact"
    assert mem.short[0]["content"].startswith("[Compacted earlier conversation")

    # Prose mentioning compact stays ordinary chat input (handled elsewhere);
    # only the bare command triggers compaction.
    from mitsu.brain.chat import _compact_command
    assert _compact_command("/compact") == 4
    assert _compact_command("/Compact 2") == 2
    assert _compact_command("please compact this") is None
    assert _compact_command("/compact now please") is None


def test_reply_stream_compact_command():
    import asyncio
    from mitsu.brain.chat import reply_stream
    from mitsu.core.profile import UserProfile
    mem = _mem_with_turns([
        ("user", "one"), ("assistant", "two"),
        ("user", "three"), ("assistant", "four"),
        ("user", "five"), ("assistant", "six"),
    ])

    async def collect():
        return [ev async for ev in reply_stream(
            "/compact", UserProfile(), mem, "ollama", "qwen2.5:7b")]

    events = asyncio.run(collect())
    assert len(events) == 1 and events[0]["type"] == "message"
    assert "Compacted" in events[0]["text"]


def test_context_window_prefers_provider_reported(monkeypatch):
    from mitsu.brain import context as C
    monkeypatch.setattr(C, "_fetch_openrouter_contexts", lambda: {
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": 256000})
    limit, source = C.window_for(
        "openrouter", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free")
    assert limit == 256_000
    assert "OpenRouter" in source


def test_context_window_ollama_native(monkeypatch):
    from mitsu.brain import context as C
    monkeypatch.setattr(C, "_ollama_native_context", lambda model: 131072)
    assert C.window_for("ollama", "llama3.1:8b") == (
        131072, "model native context (Ollama)")
    monkeypatch.setattr(C, "_ollama_native_context", lambda model: None)
    assert C.window_for("ollama", "llama3.1:8b") == (8192, "ollama num_ctx")
