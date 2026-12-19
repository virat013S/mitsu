"""Deep git workflows: structured reads, approval-gated mutations, API routes.

All repositories are throwaway temp repos (plus a bare local remote); the
user's real repositories and global git config are never touched.
"""
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mitsu.agents import coder
from mitsu.permissions import policy
from mitsu.server import api
from mitsu.tasks.manager import TaskManager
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
    (path / "a.txt").write_text("one\n")
    _git(["add", "a.txt"], path)
    _git(["commit", "-q", "-m", "initial"], path)
    return path


def _make_bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "--bare", "-b", "main"], path)
    return path


def test_status_diff_log_and_input_validation(tmp_path):
    repo = _make_repo(tmp_path / "repo")

    async def go():
        st = await git_tools.status(repo)
        assert st["ok"] and st["clean"] is True
        assert st["branch"] == "main" and st["oid"]
        assert st["head"]["subject"] == "initial"
        assert st["staged"] == [] and st["unstaged"] == [] and st["stash_count"] == 0

        (repo / "a.txt").write_text("two\n")
        (repo / "new.txt").write_text("fresh\n")
        st = await git_tools.status(repo)
        assert st["clean"] is False
        assert [(e["path"], e["status"]) for e in st["unstaged"]] == [("a.txt", "M")]
        assert st["untracked"] == ["new.txt"] and st["staged"] == []

        d = await git_tools.diff(repo)
        assert not d["empty"] and not d["truncated"]
        assert "-one" in d["text"] and "+two" in d["text"]
        assert (await git_tools.diff(repo, path="new.txt"))["empty"] is True
        assert (await git_tools.diff(repo, staged=True))["empty"] is True

        # Mutations without a live grant are refused and audited as denied.
        with pytest.raises(PermissionError):
            await git_tools.stage(repo, paths=["a.txt"], token="")
        assert any(h["tool"] == "git" and h["granted"] is False
                   for h in policy.history())

        token = "stage-1"
        policy.grant(token)
        res = await git_tools.stage(repo, paths=["a.txt"], token=token)
        assert res["ok"] and "Staged a.txt" in res["message"]
        assert [e["path"] for e in res["status"]["staged"]] == ["a.txt"]
        assert [p for p in res["status"]["untracked"]] == ["new.txt"]
        ds = await git_tools.diff(repo, staged=True)
        assert "+two" in ds["text"] and "-one" in ds["text"]
        policy.revoke(token)

        # Hostile pathspecs, revisions and branch names are rejected pre-exec.
        token = "bad-args"
        policy.grant(token)
        try:
            with pytest.raises(git_tools.GitError):
                await git_tools.stage(repo, paths=["../etc/passwd"], token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.stage(repo, paths=["--all"], token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.stage(repo, token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.stage(repo, paths=["a.txt"], all=True, token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.diff(repo, ref="--output=/tmp/pwn")
            with pytest.raises(git_tools.GitError):
                await git_tools.diff(repo, ref="HEAD:../../etc/passwd")
            with pytest.raises(git_tools.GitError):
                await git_tools.diff(repo, path="-p")
            with pytest.raises(git_tools.GitError):
                await git_tools.branch_create(repo, "-evil", token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.branch_create(repo, "bad name", token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.commit(repo, "   ", token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.stash(repo, action="drop", token=token)  # no stash
            with pytest.raises(git_tools.GitError):
                await git_tools.stash(repo, action="explode", token=token)
            with pytest.raises(git_tools.GitError):
                await git_tools.push(repo, remote="--upload-pack=evil", token=token)
        finally:
            policy.revoke(token)
        # Nothing above committed or changed HEAD.
        assert _git(["rev-list", "--count", "HEAD"], repo).stdout.strip() == "1"
        assert (repo / "a.txt").read_text() == "two\n"

    import asyncio
    asyncio.run(go())


def test_commit_branch_stash_push_and_log_on_temp_repo(tmp_path):
    repo = _make_repo(tmp_path / "repo")
    bare = _make_bare(tmp_path / "origin.git")
    _git(["remote", "add", "origin", str(bare)], repo)

    async def go():
        token = "workflow-1"
        policy.grant(token)

        res = await git_tools.push(repo, remote="origin", branch="", set_upstream=True,
                                   token=token)
        assert res["ok"] and res["branch"] == "main" and res["set_upstream"]
        assert "Pushed main to origin" in res["message"]
        assert "refs/heads/main" in _git(
            ["--git-dir", str(bare), "show-ref", "refs/heads/main"]).stdout

        (repo / "a.txt").write_text("two\n")
        res = await git_tools.commit(repo, "second commit", stage_all=True, token=token)
        assert res["ok"] and res["commit"] and res["subject"] == "second commit"
        assert res["status"]["clean"] is True
        assert _git(["rev-list", "--count", "HEAD"], repo).stdout.strip() == "2"

        res = await git_tools.branch_create(repo, "feature/x", token=token)
        assert res["ok"] and res["branch"] == "feature/x"
        st = await git_tools.status(repo)
        assert st["branch"] == "feature/x"

        (repo / "a.txt").write_text("three\n")
        res = await git_tools.stash(repo, action="push", message="wip", token=token)
        assert res["ok"] and "Stashed" in res["message"]
        st = await git_tools.status(repo)
        assert st["clean"] is True and st["stash_count"] == 1
        assert st["stashes"][0]["subject"].startswith("On feature/x: wip")

        listed = await git_tools.stashes(repo)
        assert listed["count"] == 1
        res = await git_tools.stash(repo, action="pop", index=0, token=token)
        assert res["ok"] and "Popped" in res["message"]
        st = await git_tools.status(repo)
        assert st["stash_count"] == 0 and st["unstaged"]
        assert (repo / "a.txt").read_text() == "three\n"

        lg = await git_tools.log(repo, limit=10)
        assert [c["subject"] for c in lg["commits"]] == ["second commit", "initial"]
        assert (await git_tools.log(repo, limit=1))["count"] == 1
        pathlog = await git_tools.log(repo, limit=10, path="a.txt")
        assert [c["subject"] for c in pathlog["commits"]] == ["second commit", "initial"]

        br = await git_tools.branches(repo)
        assert br["current"] == "feature/x"
        names = {b["name"] for b in br["locals"]}
        assert {"main", "feature/x"} <= names
        current = next(b for b in br["locals"] if b["current"])
        assert current["name"] == "feature/x"

        # Commit the restored change on the feature branch and push it.
        res = await git_tools.commit(repo, "third on feature", stage_all=True, token=token)
        assert res["ok"] and res["commit"]
        res = await git_tools.push(repo, remote="origin", branch="feature/x", token=token)
        assert res["ok"]
        assert "refs/heads/feature/x" in _git(
            ["--git-dir", str(bare), "show-ref", "refs/heads/feature/x"]).stdout

        # An unborn branch log must be empty, not an error.
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        _git(["init", "-q", "-b", "main"], fresh)
        empty = await git_tools.log(fresh, limit=5)
        assert empty["ok"] and empty["commits"] == []
        st = await git_tools.status(fresh)
        assert st["clean"] is True and st["branch"] == "main" and st["oid"] == ""

        policy.revoke(token)

    import asyncio
    asyncio.run(go())


def test_git_workflows_refuse_folders_outside_allowed_roots(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    outside = _make_repo(tmp_path / "outside")

    import asyncio

    async def go():
        res = await git_tools.status(outside, allowed_roots=[home])
        assert res  # pragma: no cover - must not be reached
    with pytest.raises(PermissionError):
        asyncio.run(go())
    with pytest.raises(PermissionError):
        asyncio.run(git_tools.status(tmp_path, allowed_roots=[home]))
    with pytest.raises(git_tools.GitError):
        asyncio.run(git_tools.status(home, allowed_roots=[home]))


def test_git_rest_routes_approval_single_use_and_legacy_readonly(monkeypatch, tmp_path):
    home = tmp_path / "home"
    ws = _make_repo(home / "ws")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(api, "_profile", SimpleNamespace(workspace_dir=str(ws)))
    outside = _make_repo(tmp_path / "outside")
    client = TestClient(api.app)

    r = client.get("/api/git/status", params={"cwd": str(ws)})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["branch"] == "main" and r.json()["clean"]

    r = client.get("/api/git/diff", params={"cwd": str(ws)})
    assert r.status_code == 200 and r.json()["empty"] is True
    r = client.get("/api/git/log", params={"cwd": str(ws), "limit": 1})
    assert r.status_code == 200 and r.json()["commits"][0]["subject"] == "initial"
    r = client.get("/api/git/branches", params={"cwd": str(ws)})
    assert r.status_code == 200 and r.json()["current"] == "main"
    r = client.get("/api/git/stashes", params={"cwd": str(ws)})
    assert r.status_code == 200 and r.json()["count"] == 0

    # Out-of-root folders are rejected before git even runs.
    r = client.get("/api/git/status", params={"cwd": str(outside)})
    assert r.status_code == 403

    # Legacy /api/git only dispatches read-only subcommands.
    r = client.post("/api/git", json={"args": ["status"], "cwd": str(ws)})
    assert r.status_code == 200 and r.json()["action"] == "status"
    r = client.post("/api/git", json={"args": ["push"], "cwd": str(ws)})
    assert r.status_code == 400 and "approval-gated" in r.json()["detail"]
    assert _git(["rev-list", "--count", "HEAD"], ws).stdout.strip() == "1"

    # Stage all via REST needs approval; token is consumed on the call.
    (ws / "new.txt").write_text("hello\n")
    r = client.post("/api/git/stage", json={"cwd": str(ws), "all": True, "token": ""})
    assert r.status_code == 403 and "approval" in r.json()["detail"].lower()
    assert _git(["diff", "--cached", "--name-only"], ws).stdout.strip() == ""

    policy.grant("rest-stage-1")
    r = client.post("/api/git/stage", json={"cwd": str(ws), "all": True,
                                            "token": "rest-stage-1"})
    assert r.status_code == 200, r.text
    assert [e["path"] for e in r.json()["status"]["staged"]] == ["new.txt"]
    assert not policy.is_granted("rest-stage-1")

    r = client.post("/api/git/stage", json={"cwd": str(ws), "all": True,
                                            "token": "rest-stage-1"})
    assert r.status_code == 403

    # Bad commit message -> 400 and token is still revoked.
    policy.grant("rest-commit-bad")
    r = client.post("/api/git/commit", json={"cwd": str(ws), "message": "  ",
                                             "token": "rest-commit-bad"})
    assert r.status_code == 400 and "Commit message" in r.json()["detail"]
    assert not policy.is_granted("rest-commit-bad")

    policy.grant("rest-commit-1")
    r = client.post("/api/git/commit", json={
        "cwd": str(ws), "message": "add new file", "token": "rest-commit-1"})
    assert r.status_code == 200, r.text
    assert r.json()["commit"] and r.json()["subject"] == "add new file"
    assert r.json()["status"]["clean"] is True
    assert not policy.is_granted("rest-commit-1")
    assert _git(["rev-list", "--count", "HEAD"], ws).stdout.strip() == "2"

    # Branch + stash REST routes.
    policy.grant("rest-branch-1")
    r = client.post("/api/git/branch", json={"cwd": str(ws), "name": "topic",
                                             "token": "rest-branch-1"})
    assert r.status_code == 200 and r.json()["branch"] == "topic"
    assert not policy.is_granted("rest-branch-1")

    (ws / "new.txt").write_text("changed\n")
    policy.grant("rest-stash-1")
    r = client.post("/api/git/stash", json={"cwd": str(ws), "action": "push",
                                            "message": "wip", "token": "rest-stash-1"})
    assert r.status_code == 200 and r.json()["status"]["stash_count"] == 1
    policy.grant("rest-stash-2")
    r = client.post("/api/git/stash", json={"cwd": str(ws), "action": "pop",
                                            "token": "rest-stash-2"})
    assert r.status_code == 200 and r.json()["status"]["stash_count"] == 0
    assert not policy.is_granted("rest-stash-2")


def test_git_push_route_and_pr_with_fake_gh(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ws = _make_repo(home / "ws")
    bare = _make_bare(tmp_path / "origin.git")
    _git(["remote", "add", "origin", str(bare)], ws)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(api, "_profile", SimpleNamespace(workspace_dir=str(ws)))
    client = TestClient(api.app)

    r = client.post("/api/git/push", json={"cwd": str(ws), "remote": "origin",
                                           "branch": "main", "set_upstream": True,
                                           "token": ""})
    assert r.status_code == 403

    policy.grant("rest-push-1")
    r = client.post("/api/git/push", json={"cwd": str(ws), "remote": "origin",
                                           "branch": "main", "set_upstream": True,
                                           "token": "rest-push-1"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] and r.json()["branch"] == "main"
    assert not policy.is_granted("rest-push-1")
    assert "refs/heads/main" in _git(
        ["--git-dir", str(bare), "show-ref", "refs/heads/main"]).stdout

    # Fake gh logs argv and returns JSON for list, a URL for create.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    logfile = tmp_path / "gh.log"
    gh = bindir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{logfile}"\n'
        'if [ "$2" = "list" ]; then\n'
        "  echo '[{\"number\":3,\"title\":\"Fix bug\",\"state\":\"OPEN\","
        "\"headRefName\":\"feature/x\",\"baseRefName\":\"main\","
        "\"url\":\"https://github.com/example/repo/pull/3\","
        "\"author\":{\"login\":\"mitsu\"},\"updatedAt\":\"2026-12-19T00:00:00Z\"}]'\n"
        "else\n"
        '  echo "https://github.com/example/repo/pull/7"\n'
        "fi\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    r = client.get("/api/git/prs", params={"cwd": str(ws)})
    assert r.status_code == 200, r.text
    prs = r.json()
    assert prs["count"] == 1 and prs["prs"][0]["number"] == 3
    assert prs["prs"][0]["author"] == "mitsu"
    assert "pr list --state open --limit 10" in logfile.read_text()

    # Creating a PR is SENSITIVE and uses a live token.
    pr_body = {"cwd": str(ws), "title": "Fix bug", "body": "Details", "base": "main",
               "head": "feature/x", "draft": False, "token": ""}
    r = client.post("/api/git/pr", json=pr_body)
    assert r.status_code == 403
    policy.grant("rest-pr-1")
    r = client.post("/api/git/pr", json={**pr_body, "token": "rest-pr-1"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["ok"] and res["url"] == "https://github.com/example/repo/pull/7"
    assert not policy.is_granted("rest-pr-1")
    log = logfile.read_text()
    assert "pr create --title Fix bug --body Details --base main --head feature/x" in log

    # Missing gh reports a clear install hint via module and API.
    monkeypatch.setattr(git_tools.shutil, "which", lambda name: None)
    r = client.get("/api/git/prs", params={"cwd": str(ws)})
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
    policy.grant("rest-pr-2")
    r = client.post("/api/git/pr", json={**pr_body, "token": "rest-pr-2"})
    assert r.status_code == 400 and "not installed" in r.json()["detail"]
    assert not policy.is_granted("rest-pr-2")


def test_toolbox_git_tools_read_write_and_grant_discipline(tmp_path):
    ws = _make_repo(tmp_path / "ws")
    bare = _make_bare(tmp_path / "origin.git")
    _git(["remote", "add", "origin", str(bare)], ws)
    token = "toolbox-git-token"
    policy.grant(token)
    tm = TaskManager()
    box = coder.ToolBox(str(ws), token, coder.Control(tm, tm.create("git tool")))

    import asyncio

    async def go():
        res = await box.execute({"tool": "git_status", "args": {}})
        assert res["ok"] and "branch main" in res["text"]
        assert "working tree clean" in res["text"]

        (ws / "new.txt").write_text("hello\n")
        res = await box.execute({"tool": "git_status", "args": {}})
        assert res["ok"] and "untracked (1)" in res["text"] and "new.txt" in res["text"]

        # Alias normalisation reaches the git handler too.
        res = await box.execute({"tool": "git_add", "args": {"paths": ["new.txt"]}})
        assert res["ok"] and "Staged new.txt" in res["text"]

        res = await box.execute({"tool": "git_commit", "args": {"message": "add new file"}})
        assert res["ok"] and "add new file" in res["text"]
        assert res["text"].splitlines()[1] == "Working tree clean."

        res = await box.execute({"tool": "git_log", "args": {"limit": 5}})
        assert res["ok"] and "add new file" in res["text"] and "initial" in res["text"]

        res = await box.execute({"tool": "git_diff", "args": {}})
        assert res["ok"] and "No working tree diff" in res["text"]
        (ws / "new.txt").write_text("changed\n")
        res = await box.execute({"tool": "git_diff", "args": {"staged": False}})
        assert res["ok"] and "+changed" in res["text"]

        res = await box.execute({"tool": "git_branch", "args": {"name": "dev"}})
        assert res["ok"] and "Created and switched to branch dev" in res["text"]
        res = await box.execute({"tool": "git_branch", "args": {}})
        assert res["ok"] and "current branch: dev" in res["text"]

        res = await box.execute({"tool": "git_stash", "args": {
            "action": "push", "message": "wip"}})
        assert res["ok"] and "Stashed" in res["text"]
        res = await box.execute({"tool": "git_stash", "args": {"action": "list"}})
        assert res["ok"] and "stash@{0}" in res["text"]
        res = await box.execute({"tool": "git_stash", "args": {"action": "pop"}})
        assert res["ok"] and "Popped" in res["text"]

        res = await box.execute({"tool": "git_stage", "args": {"all": True}})
        assert res["ok"] and "Staged all changes" in res["text"]
        res = await box.execute({"tool": "git_commit", "args": {"message": "on dev"}})
        assert res["ok"] and "Committed" in res["text"]
        res = await box.execute({"tool": "git_push", "args": {
            "remote": "origin", "branch": "dev", "set_upstream": True}})
        assert res["ok"] and "Pushed dev to origin" in res["text"]
        assert "refs/heads/dev" in _git(
            ["--git-dir", str(bare), "show-ref", "refs/heads/dev"]).stdout

        # PR listing via ToolBox needs gh; point PATH at an empty dir so the
        # failure is an honest install hint, not an unhandled exception.
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(tmp_path)
        try:
            res = await box.execute({"tool": "git_pr", "args": {"list": True}})
            assert not res["ok"] and "not installed" in res["text"]
        finally:
            os.environ["PATH"] = old_path

        # After the grant is revoked, reads still work but mutations refuse.
        policy.revoke(token)
        res = await box.execute({"tool": "git_status", "args": {}})
        assert res["ok"] and "branch dev" in res["text"]
        res = await box.execute({"tool": "git_stage", "args": {"all": True}})
        assert not res["ok"] and "approval" in res["text"].lower()

    try:
        asyncio.run(go())
    finally:
        policy.revoke(token)
