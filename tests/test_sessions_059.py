"""v1.0.59 roadmap #1: conversation sessions + resume.

A session owns its conversation turns (``short``). Remembered facts and
project memory stay shared across sessions — switching chats must isolate
transcripts, not amnesia about the user.
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """Point the data dir at this test's tmp_path.

    Must patch ``paths.data_dir`` itself, not just the env var:
    ``tests/test_doit.py`` permanently replaces ``paths.data_dir`` with a
    fixed temp dir (bypassing ``MITSU_DATA_DIR``), which leaks state
    between tests when the whole suite runs in one process.
    """
    import mitsu.core.paths as paths_mod

    monkeypatch.setattr(paths_mod, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))


# ---------------------------------------------------------------------------
# SessionStore unit behaviour
# ---------------------------------------------------------------------------

def test_session_store_crud_and_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    from mitsu.brain.memory.sessions import SessionStore

    store = SessionStore.load()
    assert store.sessions == [] and store.active() is None

    alpha = store.create("Alpha project")
    assert store.active()["id"] == alpha["id"]
    store.sync_active([
        {"role": "user", "content": "help with Alpha", "ts": 1.0},
        {"role": "assistant", "content": "Alpha plan ready", "ts": 2.0},
    ])
    beta = store.create("Beta")
    assert store.active()["id"] == beta["id"]

    assert store.rename(alpha["id"], "Alpha renamed") is True
    assert store.get(alpha["id"])["title"] == "Alpha renamed"

    reloaded = SessionStore.load()
    assert reloaded.active_id == beta["id"]
    assert reloaded.get(alpha["id"])["turns"][0]["content"] == "help with Alpha"
    assert reloaded.rename("nope", "x") is False
    assert reloaded.delete("nope") is False


def test_session_store_delete_active_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    from mitsu.brain.memory.sessions import SessionStore

    store = SessionStore.load()
    one = store.create("One")
    store.sync_active([{"role": "user", "content": "first chat", "ts": 1.0}])
    two = store.create("Two")
    store.sync_active([{"role": "user", "content": "second chat", "ts": 2.0}])

    assert store.delete(two["id"]) is True
    assert store.active()["id"] == one["id"]
    assert store.active()["turns"][0]["content"] == "first chat"

    # Deleting the last session leaves a usable fresh default, not a void.
    assert store.delete(one["id"]) is True
    assert store.active() is not None
    assert store.active()["id"] not in (one["id"], two["id"])
    assert store.active()["turns"] == []


def test_session_store_auto_title_from_first_user_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    from mitsu.brain.memory.sessions import SessionStore

    store = SessionStore.load()
    sess = store.create()
    store.sync_active([
        {"role": "assistant", "content": "boot greeting", "ts": 1.0},
        {"role": "user", "content": "please help me design a tiny weather bot "
                                   "that lives on my VPS and caches forecasts",
         "ts": 2.0},
    ])
    title = store.get(sess["id"])["title"]
    assert "weather bot" in title.lower()
    assert len(title) <= 64


# ---------------------------------------------------------------------------
# API behaviour (active-session switching)
# ---------------------------------------------------------------------------

def _fresh_api(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    from mitsu.brain.memory.sessions import SessionStore
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.server import api

    mem = MemoryStore()
    mem._save_hook = lambda _m: api._sync_active_session()
    api._mem = mem
    api._sessions = SessionStore.load()
    api._ensure_active_session()
    return api, mem


def test_api_create_syncs_current_then_resume_restores(tmp_path, monkeypatch):
    api, mem = _fresh_api(tmp_path, monkeypatch)
    first_id = api._sessions.active_id
    mem.long_term.append({"fact": "User lives in Ghaziabad", "ts": 1.0, "slot": "location"})
    mem.remember_turn("user", "my project is a weather bot in Rust")
    mem.remember_turn("assistant", "Sounds useful — where does it poll?")

    client = TestClient(api.app)
    r = client.post("/api/sessions", json={"title": "Infra chat"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["session"]["title"] == "Infra chat"
    assert d["session"]["id"] != first_id
    assert api._sessions.active_id == d["session"]["id"]
    # New session starts empty; the old one's turns were synced, not lost.
    assert client.get("/api/memory").json()["short"] == []
    old = client.get(f"/api/sessions/{first_id}").json()
    assert [t["content"] for t in old["turns"]] == [
        "my project is a weather bot in Rust",
        "Sounds useful — where does it poll?",
    ]

    # Shared memory survives the switch.
    assert client.get("/api/memory").json()["long_term"][0]["fact"] == \
        "User lives in Ghaziabad"

    r = client.post(f"/api/sessions/{first_id}/resume")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert [t["content"] for t in r.json()["turns"]] == [
        "my project is a weather bot in Rust",
        "Sounds useful — where does it poll?",
    ]
    assert client.get("/api/memory").json()["short"][-1]["content"] == \
        "Sounds useful — where does it poll?"

    # The resumed history is what the next chat actually sees.
    from mitsu.brain.chat import _history
    hist = _history(mem, False)
    assert hist and "weather bot in Rust" in hist[0].content


def test_api_sessions_list_rename_delete_and_404s(tmp_path, monkeypatch):
    api, mem = _fresh_api(tmp_path, monkeypatch)
    client = TestClient(api.app)

    listing = client.get("/api/sessions").json()
    assert listing["active"] == api._sessions.active_id
    assert len(listing["sessions"]) == 1 and listing["sessions"][0]["turns"] == 0

    sid = listing["active"]
    r = client.post(f"/api/sessions/{sid}/rename", json={"title": "Renamed chat"})
    assert r.status_code == 200 and r.json()["session"]["title"] == "Renamed chat"

    assert client.post("/api/sessions/missing/resume").status_code == 404
    assert client.get("/api/sessions/missing").status_code == 404
    assert client.delete("/api/sessions/missing").status_code == 404
    assert client.post(f"/api/sessions/{sid}/rename",
                       json={"title": "   "}).status_code == 400

    r = client.delete(f"/api/sessions/{sid}")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["session"]["id"] != sid
    assert client.get("/api/sessions").json()["active"] == r.json()["session"]["id"]


def test_api_chat_session_id_switches_and_persists(tmp_path, monkeypatch):
    import types
    api, mem = _fresh_api(tmp_path, monkeypatch)
    client = TestClient(api.app)

    first_id = api._sessions.active_id
    other = client.post("/api/sessions", json={"title": "Other"}).json()["session"]

    async def fake_reply(text, profile, mem_arg, *a, **kw):
        mem_arg.remember_turn("user", text)
        mem_arg.remember_turn("assistant", "noted in other session")
        return types.SimpleNamespace(
            text="noted in other session", provider="ollama", model="fake",
            route_reason="test", approval=None, image=None, question=None)

    monkeypatch.setattr(api, "reply", fake_reply)
    r = client.post("/api/chat", json={
        "text": "hello other", "session_id": other["id"], "speak": False})
    assert r.status_code == 200 and r.json()["text"] == "noted in other session"
    assert api._sessions.active_id == other["id"]
    saved = api._sessions.get(other["id"])
    assert [t["content"] for t in saved["turns"]] == [
        "hello other", "noted in other session"]
    assert api._sessions.get(first_id)["turns"] == []

    assert client.post("/api/chat", json={
        "text": "hi", "session_id": "missing", "speak": False}).status_code == 404


def test_api_compact_only_affects_active_session(tmp_path, monkeypatch):
    api, mem = _fresh_api(tmp_path, monkeypatch)
    client = TestClient(api.app)
    first_id = api._sessions.active_id
    turns = []
    for i in range(3):
        turns.append(("user", f"old question {i} about " + "forecast caching " * 10))
        turns.append(("assistant", f"old answer {i} about " + "sqlite polling " * 10))
    for role, text in turns:
        mem.remember_turn(role, text)

    r = client.post("/api/context/compact", json={"keep": 4})
    assert r.status_code == 200 and r.json()["compacted"] == 2
    assert mem.short[0].get("compacted") is True

    created = client.post("/api/sessions", json={"title": "Fresh"}).json()["session"]
    assert mem.short == []
    client.post(f"/api/sessions/{first_id}/resume")
    assert mem.short[0].get("compacted") is True
    assert len(mem.short) == 5
    assert api._sessions.get(created["id"])["turns"] == []


def test_legacy_memory_short_migrates_into_default_session(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    legacy = tmp_path / "memory.json"
    legacy.write_text(json.dumps({
        "short": [{"role": "user", "content": "legacy hello", "ts": 1.0},
                  {"role": "assistant", "content": "legacy reply", "ts": 2.0}],
        "project": {}, "long_term": [{"fact": "keep me", "ts": 0, "slot": None}],
    }))
    from mitsu.brain.memory.sessions import SessionStore
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.server import api

    mem = MemoryStore.load()
    assert mem.short[0]["content"] == "legacy hello"  # sanity: legacy loaded
    api._mem = mem
    api._sessions = SessionStore.load()
    api._ensure_active_session()

    active = api._sessions.active()
    assert active is not None and len(active["turns"]) == 2
    assert mem.short[0]["content"] == "legacy hello"
    assert "legacy hello" in active["title"]
    assert Path(tmp_path / "sessions.json").exists()


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_sessions_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()

    for needle in ('id="sessions-btn"', 'id="sessionlabel"',
                   'id="sessionpanel"', 'id="sessionlist"',
                   'id="session-new"', 'id="session-close"'):
        assert needle in html, needle
    for needle in ("loadSessions", "renderSessions", "activateSession",
                   "newSession", "session.changed", "/api/sessions",
                   "case 'new'", "case 'sessions'", "case 'resume'"):
        assert needle in js, needle
    assert "/new" in html and "/sessions" in html  # help text mentions both
