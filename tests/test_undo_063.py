"""v1.0.63 roadmap #3: undo/checkpoints for approved file changes.

Every approved write/delete through ``mitsu.tools.files`` first snapshots
the prior state (content blob, or "did not exist"). Undo — approval-gated
like every other mutation — restores the most recent restorable change:
prior content back, or the file removed if it is new. Terminal/shell
writes are out of scope (they cannot be snapshotted honestly).
"""
import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mitsu.permissions import policy
from mitsu.tools import checkpoints as cp_tools
from mitsu.tools import files as file_tools


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    import mitsu.core.paths as paths_mod
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(paths_mod, "data_dir", lambda: data)
    monkeypatch.setenv("MITSU_DATA_DIR", str(data))
    policy.reset_kill()
    yield


_seq = [0]


def _tok() -> str:
    _seq[0] += 1
    token = f"undo-test-{_seq[0]}"
    policy.grant(token)
    return token


def _ws(tmp_path) -> Path:
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    return root


def _write(root, rel, content):
    return file_tools.write(str(root), rel, content, _tok())


def _undo(root):
    return cp_tools.undo_latest(_tok(), allowed_roots=[root])


# ---------------------------------------------------------------------------
# Recording + undo semantics
# ---------------------------------------------------------------------------

def test_write_new_file_checkpoint_then_undo_deletes(tmp_path):
    root = _ws(tmp_path)
    _write(root, "a.txt", "hello\n")
    entries = cp_tools.list_entries()
    assert len(entries) == 1
    e = entries[0]
    assert e["path"] == "a.txt" and e["existed"] is False
    assert e["restorable"] is True and e["undone"] is False

    out = _undo(root)
    assert out["ok"] is True and out["path"] == "a.txt"
    assert not (root / "a.txt").exists()
    assert cp_tools.list_entries()[0]["undone"] is True


def test_overwrite_undo_restores_prior_content_stack(tmp_path):
    root = _ws(tmp_path)
    _write(root, "a.txt", "one\n")
    _write(root, "a.txt", "two\n")

    _undo(root)
    assert (root / "a.txt").read_text() == "one\n"
    _undo(root)  # first change: file did not exist yet
    assert not (root / "a.txt").exists()
    with pytest.raises(cp_tools.CheckpointError):
        _undo(root)


def test_delete_undo_restores_content(tmp_path):
    root = _ws(tmp_path)
    _write(root, "a.txt", "keep me\n")
    file_tools.remove(str(root), "a.txt", _tok())
    assert not (root / "a.txt").exists()

    _undo(root)
    assert (root / "a.txt").read_text() == "keep me\n"


def test_denied_write_records_no_checkpoint(tmp_path):
    root = _ws(tmp_path)
    with pytest.raises(PermissionError):
        file_tools.write(str(root), "a.txt", "x", "")
    assert cp_tools.list_entries() == []


def test_undo_requires_grant(tmp_path):
    root = _ws(tmp_path)
    _write(root, "a.txt", "x")
    with pytest.raises(PermissionError):
        cp_tools.undo_latest("", allowed_roots=[root])
    with pytest.raises(PermissionError):
        cp_tools.undo_latest("bogus-token", allowed_roots=[root])
    assert (root / "a.txt").exists()  # untouched
    assert cp_tools.list_entries()[0]["undone"] is False


def test_undo_empty_stack_errors(tmp_path):
    root = _ws(tmp_path)
    with pytest.raises(cp_tools.CheckpointError):
        _undo(root)


def test_too_large_prior_skipped_and_reported(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    monkeypatch.setattr(cp_tools, "MAX_BLOB_BYTES", 3)
    _write(root, "a.txt", "123456")   # prior: missing (restorable)
    _write(root, "a.txt", "xy")       # prior: 6 bytes > 3 (unrestorable)
    entries = cp_tools.list_entries()
    unrestorable = [e for e in entries if not e["restorable"]]
    assert len(unrestorable) == 1 and unrestorable[0]["reason"] == "too-large"

    out = _undo(root)
    assert out["skipped"] == 1
    assert not (root / "a.txt").exists()  # fell back to the create-checkpoint


def test_directory_delete_not_restorable(tmp_path):
    root = _ws(tmp_path)
    (root / "sub").mkdir()
    (root / "sub" / "f.txt").write_text("inside")
    file_tools.remove(str(root), "sub", _tok())
    e = cp_tools.list_entries()[0]
    assert e["restorable"] is False and e["reason"] == "directory"
    with pytest.raises(cp_tools.CheckpointError):
        _undo(root)


def test_entry_cap_prunes_oldest_and_blobs(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    monkeypatch.setattr(cp_tools, "MAX_ENTRIES", 3)
    for i in range(5):
        _write(root, "a.txt", f"v{i}")
    entries = cp_tools.list_entries()
    assert len(entries) == 3
    blob_dir = cp_tools.blob_dir()
    blobs = [p for p in blob_dir.iterdir() if p.is_file()] if blob_dir.exists() else []
    assert len(blobs) <= 3


def test_undo_confined_to_allowed_roots(tmp_path):
    root = _ws(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _write(root, "a.txt", "one")
    _write(root, "a.txt", "two")
    with pytest.raises(PermissionError):
        cp_tools.undo_latest(_tok(), allowed_roots=[elsewhere])
    assert (root / "a.txt").read_text() == "two"
    assert cp_tools.list_entries()[0]["undone"] is False


def test_undo_refuses_when_prior_now_directory(tmp_path):
    root = _ws(tmp_path)
    _write(root, "a.txt", "one")
    (root / "a.txt").unlink()
    (root / "a.txt").mkdir()
    with pytest.raises(cp_tools.CheckpointError):
        _undo(root)
    assert (root / "a.txt").is_dir()


# ---------------------------------------------------------------------------
# API behaviour
# ---------------------------------------------------------------------------

def _fresh_api(tmp_path, monkeypatch):
    from mitsu.brain.memory.sessions import SessionStore
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.core.profile import UserProfile
    from mitsu.server import api

    monkeypatch.setattr(api, "_profile",
                        UserProfile(workspace_dir=str(tmp_path)))
    mem = MemoryStore()
    mem._save_hook = lambda _m: api._sync_active_session()
    api._mem = mem
    api._sessions = SessionStore.load()
    api._ensure_active_session()
    return api


def test_api_checkpoint_list_and_undo(tmp_path, monkeypatch):
    api = _fresh_api(tmp_path, monkeypatch)
    root = _ws(tmp_path)
    client = TestClient(api.app)

    # Write through the editor endpoint (records a checkpoint).
    policy.grant("api-ws-1")
    r = client.post("/api/workspace/write", json={
        "root": str(root), "path": "a.txt", "content": "one", "token": "api-ws-1"})
    assert r.status_code == 200, r.text
    policy.grant("api-ws-2")
    r = client.post("/api/workspace/write", json={
        "root": str(root), "path": "a.txt", "content": "two", "token": "api-ws-2"})
    assert r.status_code == 200, r.text

    listing = client.get("/api/checkpoints").json()
    assert listing["ok"] is True and len(listing["checkpoints"]) == 2
    assert listing["checkpoints"][0]["path"] == "a.txt"

    # No grant -> 403, nothing restored.
    r = client.post("/api/checkpoints/undo", json={})
    assert r.status_code == 403
    assert (root / "a.txt").read_text() == "two"

    policy.grant("api-undo-1")
    r = client.post("/api/checkpoints/undo", json={"token": "api-undo-1"})
    assert r.status_code == 200, r.text
    assert (root / "a.txt").read_text() == "one"
    assert policy.is_granted("api-undo-1") is False  # token consumed

    # Undo the create -> file gone; third undo -> 400 (nothing left).
    policy.grant("api-undo-2")
    r = client.post("/api/checkpoints/undo", json={"token": "api-undo-2"})
    assert r.status_code == 200, r.text
    assert not (root / "a.txt").exists()
    policy.grant("api-undo-3")
    r = client.post("/api/checkpoints/undo", json={"token": "api-undo-3"})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_undo_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()
    for needle in ('id="cp-undo"', 'id="cp-list"'):
        assert needle in html, needle
    for needle in ("refreshCheckpoints", "checkpoints/undo", "case 'undo'"):
        assert needle in js, needle
