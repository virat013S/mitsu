"""v1.0.66 roadmap #5: structured diff review.

``git diff`` responses carry a per-file summary (adds/dels, binary,
renames) parsed from ``git diff --numstat -z`` alongside the existing
unified text, so the Git panel can render a real review UI: file list
with counts, colored hunks with line numbers, click-to-filter.
"""
import asyncio
import os
import subprocess
from pathlib import Path

import pytest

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
def _isolated_git_env(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    policy.reset_kill()
    yield


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.name", "Mitsu Test"], path)
    _git(["config", "user.email", "mitsu@example.test"], path)
    (path / "a.txt").write_text("one\ntwo\nthree\n")
    (path / "b.txt").write_text("alpha\n")
    _git(["add", "."], path)
    _git(["commit", "-q", "-m", "initial"], path)
    return path


def test_diff_files_summary_counts(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\nTWO changed\nthree\nfour added\n")
    out = asyncio.run(git_tools.diff(repo, allowed_roots=[tmp_path]))
    assert out["ok"] is True and out["empty"] is False
    assert out["text"]  # unified text still present for compat
    by_path = {f["path"]: f for f in out["files"]}
    assert set(by_path) == {"a.txt"}
    assert by_path["a.txt"]["adds"] == 2 and by_path["a.txt"]["dels"] == 1
    assert by_path["a.txt"]["binary"] is False
    assert by_path["a.txt"]["old_path"] == ""
    assert out["total_adds"] == 2 and out["total_dels"] == 1
    assert out["file_count"] == 1


def test_diff_staged_vs_unstaged(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\nthree\nfour\n")
    (repo / "b.txt").write_text("beta\n")
    _git(["add", "b.txt"], repo)  # stage only b

    unstaged = asyncio.run(git_tools.diff(repo, allowed_roots=[tmp_path]))
    assert {f["path"] for f in unstaged["files"]} == {"a.txt"}

    staged = asyncio.run(git_tools.diff(repo, staged=True,
                                        allowed_roots=[tmp_path]))
    assert {f["path"] for f in staged["files"]} == {"b.txt"}
    assert staged["files"][0]["adds"] == 1 and staged["files"][0]["dels"] == 1


def test_diff_binary_and_rename(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02binary\x00")
    _git(["add", "blob.bin"], repo)
    _git(["commit", "-q", "-m", "add blob"], repo)
    (repo / "blob.bin").write_bytes(b"\x00\x09\x08changed\x00\x00")
    _git(["mv", "a.txt", "renamed.txt"], repo)
    (repo / "renamed.txt").write_text("one\ntwo\nthree\nfour\n")

    out = asyncio.run(git_tools.diff(repo, allowed_roots=[tmp_path]))
    by_path = {f["path"]: f for f in out["files"]}
    assert by_path["blob.bin"]["binary"] is True
    assert by_path["blob.bin"]["adds"] is None
    # The rename itself is staged; unstaged sees only the content change.
    ren = by_path["renamed.txt"]
    assert ren["old_path"] == "" and ren["adds"] == 1 and ren["dels"] == 0
    # Binary files contribute nothing to the totals.
    assert out["total_adds"] == 1 and out["total_dels"] == 0

    staged = asyncio.run(git_tools.diff(repo, staged=True,
                                        allowed_roots=[tmp_path]))
    sby = {f["path"]: f for f in staged["files"]}
    assert sby["renamed.txt"]["old_path"] == "a.txt"
    assert sby["renamed.txt"]["adds"] == 0 and sby["renamed.txt"]["dels"] == 0


def test_diff_path_filter(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("changed a\n")
    (repo / "b.txt").write_text("changed b\n")
    out = asyncio.run(git_tools.diff(repo, path="a.txt",
                                     allowed_roots=[tmp_path]))
    assert [f["path"] for f in out["files"]] == ["a.txt"]


def test_diff_clean_repo_empty_summary(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    out = asyncio.run(git_tools.diff(repo, allowed_roots=[tmp_path]))
    assert out["empty"] is True
    assert out["files"] == [] and out["file_count"] == 0
    assert out["total_adds"] == 0 and out["total_dels"] == 0


def test_diff_api_returns_files(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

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

    repo = _make_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("one\ntwo\nthree\nfour\n")
    client = TestClient(api.app)
    r = client.get("/api/git/diff", params={"cwd": str(repo)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["file_count"] == 1
    assert body["files"][0]["path"] == "a.txt"
    assert body["files"][0]["adds"] == 1


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_diff_review_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()
    css = (root / "ui" / "styles.css").read_text()
    for needle in ('id="git-diffview"', 'id="git-difffiles"', 'id="git-diffbody"'):
        assert needle in html, needle
    for needle in ("renderGitDiff", "dl-add", "dl-del"):
        assert needle in js or needle in css, needle
    assert ".dl-add" in css and ".dl-del" in css and ".dl-hunk" in css
