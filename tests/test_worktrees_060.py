"""v1.0.60 roadmap #2: managed git worktrees.

Worktrees live beside the repo in ``<repo>.mitsu-worktrees/<name>``,
are approval-gated like every other git mutation, and can be bound to
the active conversation session so resumed sessions restore their
workspace folder.
"""
import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mitsu.permissions import policy
from mitsu.tools import git as git_tools


def _git(argv, cwd=".", check=True):
    env = os.environ.copy()
    env.update({"LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0"})
    return subprocess.run(["git", *argv], cwd=str(cwd), env=env, check=check,
                          capture_output=True, text=True)


@pytest.fixture(autouse=True)
def _isolated_git_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    # test_doit.py permanently replaces paths.data_dir; pin it here too.
    import mitsu.core.paths as paths_mod
    monkeypatch.setattr(paths_mod, "data_dir", lambda: tmp_path)
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    policy.reset_kill()
    yield


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.name", "Mitsu Test"], path)
    _git(["config", "user.email", "mitsu@example.test"], path)
    (path / "a.txt").write_text("one\n")
    _git(["add", "a.txt"], path)
    _git(["commit", "-q", "-m", "initial"], path)
    return path


def _managed_root(repo: Path) -> Path:
    return repo.parent / (repo.name + ".mitsu-worktrees")


# ---------------------------------------------------------------------------
# Listing / parsing
# ---------------------------------------------------------------------------

def test_worktree_list_parses_main_and_linked(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    _git(["worktree", "add", "-q", "-b", "linked", str(tmp_path / "repo-linked")], repo)

    out = asyncio.run(git_tools.worktree_list(repo, allowed_roots=[tmp_path]))
    assert out["ok"] is True and out["count"] == 2
    entries = {e["path"]: e for e in out["worktrees"]}
    main = entries[str(repo)]
    assert main["main"] is True and main["branch"] == "main"
    assert main["managed"] is False
    linked = entries[str(tmp_path / "repo-linked")]
    assert linked["main"] is False and linked["branch"] == "linked"
    assert linked["managed"] is False  # manual path, not Mitsu-managed


# ---------------------------------------------------------------------------
# Create / remove / prune (approval-gated)
# ---------------------------------------------------------------------------

def test_worktree_create_new_branch_and_requires_grant(tmp_path):
    repo = _make_repo(tmp_path / "repo")

    async def go():
        with pytest.raises(PermissionError):
            await git_tools.worktree_create(
                repo, name="feat-x", branch="feat-x", token="",
                allowed_roots=[tmp_path])
        policy.grant("wt-create-1")
        return await git_tools.worktree_create(
            repo, name="feat-x", branch="feat-x", token="wt-create-1",
            allowed_roots=[tmp_path])

    out = asyncio.run(go())
    wt = out["worktree"]
    assert wt["path"] == str(_managed_root(repo) / "feat-x")
    assert wt["branch"] == "feat-x" and wt["managed"] is True
    assert (Path(wt["path"]) / "a.txt").read_text() == "one\n"
    cur = _git(["symbolic-ref", "--short", "HEAD"], wt["path"]).stdout.strip()
    assert cur == "feat-x"
    # Main checkout untouched.
    assert _git(["symbolic-ref", "--short", "HEAD"], repo).stdout.strip() == "main"


def test_worktree_create_existing_branch(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    _git(["branch", "pre-made"], repo)
    policy.grant("wt-create-2")
    out = asyncio.run(git_tools.worktree_create(
        repo, name="pre-wt", branch="pre-made", token="wt-create-2",
        allowed_roots=[tmp_path]))
    assert out["worktree"]["branch"] == "pre-made"
    assert Path(out["worktree"]["path"]).is_dir()


def test_worktree_create_validation(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    for bad in ("../evil", "a/b", "-x", "", ".", "has space"):
        policy.grant("wt-bad")
        with pytest.raises(git_tools.GitError):
            asyncio.run(git_tools.worktree_create(
                repo, name=bad, token="wt-bad", allowed_roots=[tmp_path]))
    # Duplicate name/path is refused.
    policy.grant("wt-dup-1")
    asyncio.run(git_tools.worktree_create(
        repo, name="dup", token="wt-dup-1", allowed_roots=[tmp_path]))
    policy.grant("wt-dup-2")
    with pytest.raises(git_tools.GitError):
        asyncio.run(git_tools.worktree_create(
            repo, name="dup", token="wt-dup-2", allowed_roots=[tmp_path]))


def test_worktree_remove_dirty_needs_force_and_main_refused(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    policy.grant("wt-rm-1")
    created = asyncio.run(git_tools.worktree_create(
        repo, name="feat-y", token="wt-rm-1", allowed_roots=[tmp_path]))
    wt_path = created["worktree"]["path"]
    (Path(wt_path) / "a.txt").write_text("dirty\n")

    async def go():
        policy.grant("wt-rm-2")
        with pytest.raises(git_tools.GitError):
            await git_tools.worktree_remove(
                repo, wt_path, token="wt-rm-2", allowed_roots=[tmp_path])
        policy.grant("wt-rm-3")
        with pytest.raises(git_tools.GitError):  # main worktree: never
            await git_tools.worktree_remove(
                repo, str(repo), token="wt-rm-3", force=True,
                allowed_roots=[tmp_path])
        policy.grant("wt-rm-4")
        return await git_tools.worktree_remove(
            repo, wt_path, token="wt-rm-4", force=True,
            allowed_roots=[tmp_path])

    out = asyncio.run(go())
    assert out["ok"] is True
    assert not Path(wt_path).exists()
    assert all(e["path"] != wt_path for e in out["worktrees"])


def test_worktree_prune_stale_registrations(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    policy.grant("wt-prune-1")
    created = asyncio.run(git_tools.worktree_create(
        repo, name="gone", token="wt-prune-1", allowed_roots=[tmp_path]))
    shutil.rmtree(created["worktree"]["path"])
    policy.grant("wt-prune-2")
    out = asyncio.run(git_tools.worktree_prune(
        repo, token="wt-prune-2", allowed_roots=[tmp_path]))
    assert out["ok"] is True
    assert all(e["path"] != created["worktree"]["path"] for e in out["worktrees"])


def test_worktree_ops_from_linked_cwd_use_main_repo(tmp_path):
    """Regression (live v1.0.60): panel cwd becomes the linked worktree.

    Listing from there must still mark managed/main correctly, creating
    must land beside the MAIN repo, and removing the very worktree you
    are standing in must succeed (commands run from the main checkout).
    """
    repo = _make_repo(tmp_path / "repo")
    policy.grant("wt-link-1")
    created = asyncio.run(git_tools.worktree_create(
        repo, name="inner", token="wt-link-1", allowed_roots=[tmp_path]))
    linked = Path(created["worktree"]["path"])

    out = asyncio.run(git_tools.worktree_list(linked, allowed_roots=[tmp_path]))
    entries = {e["path"]: e for e in out["worktrees"]}
    assert entries[str(repo)]["main"] is True
    assert entries[str(linked)]["managed"] is True
    assert entries[str(linked)]["current"] is True
    assert out["managed_root"] == str(_managed_root(repo))

    policy.grant("wt-link-2")
    second = asyncio.run(git_tools.worktree_create(
        linked, name="second", token="wt-link-2", allowed_roots=[tmp_path]))
    assert second["worktree"]["path"] == str(_managed_root(repo) / "second")

    # Remove the folder we are currently standing in (the UI's cwd).
    policy.grant("wt-link-3")
    out = asyncio.run(git_tools.worktree_remove(
        linked, str(linked), token="wt-link-3", allowed_roots=[tmp_path]))
    assert out["ok"] is True and not linked.exists()
    assert all(e["path"] != str(linked) for e in out["worktrees"])


# ---------------------------------------------------------------------------
# Sessions: workspace binding
# ---------------------------------------------------------------------------

def test_session_workspace_binding_persists(tmp_path):
    from mitsu.brain.memory.sessions import SessionStore

    store = SessionStore.load()
    sess = store.create("Coding", workspace_dir="/tmp/somewhere/repo-wt")
    assert store.get(sess["id"])["workspace_dir"] == "/tmp/somewhere/repo-wt"
    from mitsu.brain.memory.sessions import meta
    assert meta(sess)["workspace_dir"] == "/tmp/somewhere/repo-wt"

    assert store.set_workspace(sess["id"], "/tmp/other") is True
    assert SessionStore.load().get(sess["id"])["workspace_dir"] == "/tmp/other"
    assert store.set_workspace("missing", "/tmp/x") is False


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


def test_api_worktree_lifecycle_and_session_binding(tmp_path, monkeypatch):
    api = _fresh_api(tmp_path, monkeypatch)
    repo = _make_repo(tmp_path / "repo")
    client = TestClient(api.app)

    sess = client.post("/api/sessions", json={"title": "Coding"}).json()["session"]
    # No grant -> approval required (403).
    r = client.post("/api/git/worktrees", json={
        "cwd": str(repo), "name": "api-wt", "session_id": sess["id"]})
    assert r.status_code == 403

    policy.grant("api-wt-1")
    r = client.post("/api/git/worktrees", json={
        "cwd": str(repo), "name": "api-wt", "session_id": sess["id"],
        "token": "api-wt-1"})
    assert r.status_code == 200, r.text
    wt = r.json()["worktree"]
    assert wt["managed"] is True and Path(wt["path"]).is_dir()
    assert policy.is_granted("api-wt-1") is False  # token consumed

    bound = client.get(f"/api/sessions/{sess['id']}").json()["session"]
    assert bound["workspace_dir"] == wt["path"]

    listing = client.get("/api/git/worktrees",
                         params={"cwd": str(repo)}).json()
    assert any(e["path"] == wt["path"] for e in listing["worktrees"])

    # Invalid name -> 400 (after grant check passes).
    policy.grant("api-wt-2")
    r = client.post("/api/git/worktrees", json={
        "cwd": str(repo), "name": "../evil", "token": "api-wt-2"})
    assert r.status_code == 400

    policy.grant("api-wt-3")
    r = client.post("/api/git/worktrees/remove", json={
        "cwd": str(repo), "path": wt["path"], "token": "api-wt-3"})
    assert r.status_code == 200, r.text
    assert not Path(wt["path"]).exists()
    # Session workspace binding cleared with its worktree.
    bound = client.get(f"/api/sessions/{sess['id']}").json()["session"]
    assert bound["workspace_dir"] == ""


def test_api_session_workspace_endpoint(tmp_path, monkeypatch):
    api = _fresh_api(tmp_path, monkeypatch)
    client = TestClient(api.app)
    sess = client.post("/api/sessions", json={"title": "W"}).json()["session"]
    r = client.post(f"/api/sessions/{sess['id']}/workspace",
                    json={"workspace_dir": "/tmp/wt-one"})
    assert r.status_code == 200
    assert r.json()["session"]["workspace_dir"] == "/tmp/wt-one"
    assert client.post("/api/sessions/missing/workspace",
                       json={"workspace_dir": "/tmp/x"}).status_code == 404


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_worktrees_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()
    for needle in ('id="git-wt-name"', 'id="git-wt-create"',
                   'id="git-wt-prune"', 'id="git-wt-force"',
                   'id="git-worktrees"'):
        assert needle in html, needle
    for needle in ("refreshWorktrees", "useWorktree", "worktrees/remove",
                   "case 'worktree'", "workspace_dir"):
        assert needle in js, needle
