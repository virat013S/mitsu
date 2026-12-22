"""v1.0.71 roadmap #8: isolation profiles (standard / strict / readonly).

Enforced at the existing choke points, not by trust:
* readonly — every write path refuses (files, git mutations via
  ``_require_grant``, shell exec, checkpoint undo, LSP install,
  coder toolbox commands), while reads/chat keep working;
* strict — shell commands confined to allowed roots, secret-looking
  env vars stripped, sudo/elevation refused;
* a project config may only *tighten* the profile's isolation mode,
  never loosen it.
"""
import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from mitsu.core.profile import UserProfile
from mitsu.permissions import isolation, policy
from mitsu.tools import checkpoints as cp_tools
from mitsu.tools import files as file_tools
from mitsu.tools import git as git_tools
from mitsu.tools import shell as shell_tools


@pytest.fixture(autouse=True)
def _standard_mode(tmp_path, monkeypatch):
    import mitsu.core.paths as paths_mod
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(paths_mod, "data_dir", lambda: data)
    monkeypatch.setenv("MITSU_DATA_DIR", str(data))
    policy.reset_kill()
    isolation.set_mode("standard")
    yield
    isolation.set_mode("standard")


_seq = [0]


def _tok() -> str:
    _seq[0] += 1
    token = f"iso-test-{_seq[0]}"
    policy.grant(token)
    return token


def _git(argv, cwd):
    env = os.environ.copy()
    env.update({"LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"})
    return subprocess.run(["git", *argv], cwd=str(cwd), env=env, check=True,
                          capture_output=True, text=True)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q", "-b", "main"], path)
    _git(["config", "user.name", "Mitsu Test"], path)
    _git(["config", "user.email", "mitsu@example.test"], path)
    (path / "a.txt").write_text("one\n")
    _git(["add", "."], path)
    _git(["commit", "-q", "-m", "initial"], path)
    return path


# ---------------------------------------------------------------------------
# Mode core
# ---------------------------------------------------------------------------

def test_normalize_and_tighten():
    assert isolation.normalize("strict") == "strict"
    assert isolation.normalize("READONLY") == "readonly"
    assert isolation.normalize("yolo") == "standard"
    assert isolation.normalize("") == "standard"
    assert isolation.tighten("standard", "strict") == "strict"
    assert isolation.tighten("readonly", "standard") == "readonly"
    assert isolation.tighten("strict", "readonly") == "readonly"


def test_scrubbed_env_drops_secrets():
    env = {"PATH": "/usr/bin", "HOME": "/home/x",
           "OPENAI_API_KEY": "sk-x", "MY_TOKEN": "t", "DB_PASSWORD": "p",
           "AWS_SECRET_ACCESS_KEY": "s", "NORMAL_FLAG": "1"}
    clean = isolation.scrubbed_env(env)
    assert clean["PATH"] == "/usr/bin" and clean["NORMAL_FLAG"] == "1"
    for gone in ("OPENAI_API_KEY", "MY_TOKEN", "DB_PASSWORD",
                 "AWS_SECRET_ACCESS_KEY"):
        assert gone not in clean


# ---------------------------------------------------------------------------
# Readonly enforcement
# ---------------------------------------------------------------------------

def test_readonly_blocks_file_writes_and_no_checkpoint(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    isolation.set_mode("readonly")
    with pytest.raises(PermissionError):
        file_tools.write(str(root), "a.txt", "x", _tok())
    assert not (root / "a.txt").exists()
    assert cp_tools.list_entries() == []
    (root / "a.txt").write_text("seed")
    with pytest.raises(PermissionError):
        file_tools.remove(str(root), "a.txt", _tok())
    assert (root / "a.txt").exists()


def test_readonly_blocks_git_mutation_but_reads_work(tmp_path):
    repo = _repo(tmp_path / "repo")
    isolation.set_mode("readonly")
    with pytest.raises(PermissionError):
        asyncio.run(git_tools.stage(repo, all=True, token=_tok(),
                                    allowed_roots=[tmp_path]))
    out = asyncio.run(git_tools.status(repo, allowed_roots=[tmp_path]))
    assert out["ok"] is True


def test_readonly_blocks_shell_and_undo(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    file_tools.write(str(root), "a.txt", "one", _tok())
    file_tools.write(str(root), "a.txt", "two", _tok())
    isolation.set_mode("readonly")
    with pytest.raises(PermissionError):
        asyncio.run(shell_tools.run("echo hi", cwd=str(root),
                                    granted_token=_tok()))
    with pytest.raises(PermissionError):
        cp_tools.undo_latest(_tok(), allowed_roots=[root])
    assert (root / "a.txt").read_text() == "two"


def test_readonly_blocks_coder_toolbox(tmp_path):
    from mitsu.agents import coder

    class _Control:
        async def checkpoint(self):
            pass

    root = tmp_path / "ws"
    root.mkdir()
    toolbox = coder.ToolBox(str(root), _tok(), _Control())
    isolation.set_mode("readonly")
    with pytest.raises(Exception):
        asyncio.run(toolbox._run_command({"command": "echo hi"}))
    assert file_tools.read(str(root), "a.txt") if (root / "a.txt").exists() else True


# ---------------------------------------------------------------------------
# Strict enforcement (shell)
# ---------------------------------------------------------------------------

def test_strict_shell_confines_cwd(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    isolation.set_mode("strict")
    with pytest.raises(PermissionError):
        asyncio.run(shell_tools.run("pwd", cwd=str(outside),
                                    granted_token=_tok(),
                                    allowed_roots=[root]))
    out = asyncio.run(shell_tools.run("pwd", cwd=str(root),
                                      granted_token=_tok(),
                                      allowed_roots=[root]))
    assert out["rc"] == 0


def test_strict_shell_refuses_sudo_and_scrubs_env(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("FAKE_API_KEY", "sk-live-secret")
    isolation.set_mode("strict")
    with pytest.raises(PermissionError):
        asyncio.run(shell_tools.run("sudo true", cwd=str(root),
                                    granted_token=_tok(),
                                    allowed_roots=[root]))
    out = asyncio.run(shell_tools.run(
        "python3 -c \"import os; print(os.environ.get('FAKE_API_KEY', ''))\"",
        cwd=str(root), granted_token=_tok(), allowed_roots=[root]))
    assert "sk-live-secret" not in out["stdout"]


def test_standard_shell_unchanged(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("FAKE_API_KEY", "sk-live-secret")
    out = asyncio.run(shell_tools.run(
        "python3 -c \"import os; print(os.environ.get('FAKE_API_KEY', ''))\"",
        cwd=str(root), granted_token=_tok()))
    assert "sk-live-secret" in out["stdout"]


# ---------------------------------------------------------------------------
# Profile + project-config tightening
# ---------------------------------------------------------------------------

def test_project_isolation_only_tightens():
    from mitsu.core import project_config as pc

    prof = UserProfile(isolation="standard")
    eff, applied = pc.effective(prof, {"isolation": "strict"})
    assert eff.isolation == "strict" and "isolation" in applied

    prof_ro = UserProfile(isolation="readonly")
    eff2, applied2 = pc.effective(prof_ro, {"isolation": "standard"})
    assert eff2.isolation == "readonly" and "isolation" not in applied2

    values, _ignored, errors = pc.validate({"isolation": "readonly"})
    assert values == {"isolation": "readonly"} and errors == []
    values, _i, errors = pc.validate({"isolation": "yolo"})
    assert values == {} and errors


def test_api_profile_isolation_roundtrip_and_validation(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from mitsu.brain.memory.sessions import SessionStore
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.server import api

    monkeypatch.setattr(api, "_profile", UserProfile())
    mem = MemoryStore()
    mem._save_hook = lambda _m: api._sync_active_session()
    api._mem = mem
    api._sessions = SessionStore.load()
    api._ensure_active_session()
    client = TestClient(api.app)

    body = client.get("/api/profile").json()
    body["isolation"] = "readonly"
    r = client.post("/api/profile", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["isolation"] == "readonly"
    assert isolation.get_mode() == "readonly"

    body["isolation"] = "yolo"
    r = client.post("/api/profile", json=body)
    assert r.status_code == 400


def test_chat_profile_syncs_project_tightened_mode(tmp_path, monkeypatch):
    import json as _json

    from mitsu.brain.memory.sessions import SessionStore
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.server import api

    root = tmp_path / "proj"
    (root / ".mitsu").mkdir(parents=True)
    (root / ".mitsu" / "config.json").write_text(
        _json.dumps({"isolation": "strict"}))

    prof = UserProfile(workspace_dir=str(root), isolation="standard")
    monkeypatch.setattr(api, "_profile", prof)
    mem = MemoryStore()
    mem._save_hook = lambda _m: api._sync_active_session()
    api._mem = mem
    api._sessions = SessionStore.load()
    api._ensure_active_session()

    eff = api._chat_profile()
    assert eff.isolation == "strict"
    assert isolation.get_mode() == "strict"
    # Global profile itself is unchanged (overlay is a copy).
    assert prof.isolation == "standard"


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_isolation_wiring():
    root = Path(__file__).resolve().parent.parent
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()
    assert 'id="c-isolation"' in html
    assert "isolation" in js
    assert "c-isolation" in js
