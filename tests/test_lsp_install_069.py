"""v1.0.69 roadmap #7: managed LSP auto-install.

Missing language servers can be installed user-locally (no sudo) into
``<data>/lsp-bin/`` — npm prefix installs, ``pip --target``, ``go
install`` with a managed GOBIN, or ``rustup component add`` — behind the
usual approval gate. Resolution order: ``MITSU_LSP_*`` env override,
then the managed install, then PATH. Servers with no clean user-local
install (clangd, jdtls, …) stay manual-hint only.
"""
import asyncio
import os
import stat
from pathlib import Path

import pytest

from mitsu.codeintel import installer
from mitsu.codeintel.lsp import SERVER_SPECS, detect_servers, resolve_server
from mitsu.permissions import policy


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path, monkeypatch):
    import mitsu.core.paths as paths_mod
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(paths_mod, "data_dir", lambda: data)
    monkeypatch.setenv("MITSU_DATA_DIR", str(data))
    policy.reset_kill()
    yield


def _spec(key):
    return next(s for s in SERVER_SPECS if s.key == key)


def _fake_npm_binary(name="typescript-language-server"):
    from mitsu.core.paths import lsp_bin_dir
    p = lsp_bin_dir() / "npm" / "node_modules" / ".bin" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\nexit 0\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

def test_plans_cover_user_local_kinds():
    ts = installer.plan_for_key("typescript")
    assert ts["kind"] == "npm"
    assert "typescript-language-server" in ts["packages"]
    assert "typescript-language-server" in ts["binaries"]

    py = installer.plan_for_key("python")
    assert py["kind"] == "pip" and py["packages"] == ["pyright"]
    assert "pyright-langserver" in py["binaries"]

    go = installer.plan_for_key("go")
    assert go["kind"] == "go" and go["packages"] == ["golang.org/x/tools/gopls"]

    assert installer.plan_for_key("json")["packages"] == ["vscode-langservers-extracted"]
    assert installer.plan_for_key("rust")["kind"] == "rustup"


def test_no_plan_for_manual_only_servers():
    for key in ("c-cpp", "java", "lua", "ruby", "markdown"):
        assert installer.plan_for_key(key) is None, key
    assert installer.plan_for_key("nope") is None


# ---------------------------------------------------------------------------
# Managed resolution
# ---------------------------------------------------------------------------

def test_managed_binary_wins_over_path(tmp_path, monkeypatch):
    managed = _fake_npm_binary()
    # Also put a fake on PATH — managed must still win.
    pathbin = tmp_path / "bin"
    pathbin.mkdir()
    fake = pathbin / "typescript-language-server"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(pathbin) + os.pathsep + os.environ.get("PATH", ""))

    resolved = resolve_server(tmp_path / "x.ts")
    assert resolved.command[0] == str(managed)
    assert resolved.command[1:] == ["--stdio"]

    entry = next(s for s in detect_servers() if s["key"] == "typescript")
    assert entry["available"] is True
    assert entry["source"] == "managed"
    assert entry["managed_path"] == str(managed)
    assert entry["auto_installable"] is True


def test_detect_reports_installable_flags():
    by_key = {s["key"]: s for s in detect_servers()}
    assert by_key["typescript"]["auto_installable"] is True
    assert by_key["typescript"]["install_via"]
    assert by_key["c-cpp"]["auto_installable"] is False


# ---------------------------------------------------------------------------
# Install execution (fake runner)
# ---------------------------------------------------------------------------

def _npm_runner(calls):
    async def run(argv, env, cwd, timeout):
        calls.append((list(argv), dict(env), cwd))
        # Simulate npm: create the expected .bin binary under the prefix.
        prefix = Path(argv[argv.index("--prefix") + 1])
        b = prefix / "node_modules" / ".bin" / "typescript-language-server"
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_text("#!/bin/sh\n")
        b.chmod(0o755)
        return 0, "added 3 packages"
    return run


def test_install_npm_end_to_end(tmp_path):
    calls = []
    out = asyncio.run(installer.install("typescript", runner=_npm_runner(calls)))
    assert out["ok"] is True and out["installed"] is True and out["already"] is False
    assert out["command"].endswith("typescript-language-server")
    argv, env, _cwd = calls[0]
    assert argv[0] == "npm" and "install" in argv
    assert "--prefix" in argv
    assert "typescript-language-server" in argv
    # Now resolvable as managed.
    resolved = resolve_server(tmp_path / "x.ts")
    assert resolved.command[0] == out["command"]

    # Second install is a no-op report.
    out2 = asyncio.run(installer.install("typescript", runner=_npm_runner(calls)))
    assert out2["already"] is True and len(calls) == 1


def test_install_pip_uses_venv_steps(tmp_path):
    """Regression (live v1.0.69): pip --target scripts cannot import their
    package — pip installs must go into a venv so the interpreter
    carries the right sys.path."""
    calls = []

    async def fake(argv, env, cwd, timeout):
        calls.append(list(argv))
        if "venv" in argv:
            return 0, "created"
        # pip step: argv[0] is the venv python; drop the server beside it.
        b = Path(argv[0]).parent / "pyright-langserver"
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_text("#!/bin/sh\n")
        b.chmod(0o755)
        return 0, "installed pyright"

    out = asyncio.run(installer.install("python", runner=fake))
    assert out["installed"] is True
    assert out["command"].endswith(os.path.join("venv", "bin", "pyright-langserver")) \
        or out["command"].endswith("pyright-langserver")
    assert len(calls) == 2
    assert "venv" in calls[0]
    assert "pip" in calls[1] and "pyright" in calls[1]
    assert "--target" not in calls[1]


def test_install_requires_toolchain(tmp_path, monkeypatch):
    monkeypatch.setattr(installer.shutil, "which",
                        lambda name: None if name == "npm" else "/usr/bin/" + name)
    with pytest.raises(installer.InstallError) as ei:
        asyncio.run(installer.install("typescript", runner=_npm_runner([])))
    assert "npm" in str(ei.value)
    assert ei.value.status == 400


def test_install_unknown_key_and_runner_failure(tmp_path):
    with pytest.raises(installer.InstallError):
        asyncio.run(installer.install("c-cpp", runner=_npm_runner([])))

    async def fail(argv, env, cwd, timeout):
        return 3, "npm ERR! network exploded"
    with pytest.raises(installer.InstallError) as ei:
        asyncio.run(installer.install("yaml", runner=fail))
    assert ei.value.status == 502
    assert "network exploded" in str(ei.value)


def test_install_serializes_same_key(tmp_path):
    state = {"active": 0, "max": 0, "calls": 0}

    async def slow(argv, env, cwd, timeout):
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        state["calls"] += 1
        await asyncio.sleep(0.05)
        prefix = Path(argv[argv.index("--prefix") + 1])
        b = prefix / "node_modules" / ".bin" / "yaml-language-server"
        b.parent.mkdir(parents=True, exist_ok=True)
        b.write_text("#!/bin/sh\n")
        b.chmod(0o755)
        state["active"] -= 1
        return 0, "ok"

    async def go():
        return await asyncio.gather(
            installer.install("yaml", runner=slow),
            installer.install("yaml", runner=slow))
    results = asyncio.run(go())
    assert state["max"] == 1
    assert all(r["ok"] for r in results)


# ---------------------------------------------------------------------------
# API behaviour
# ---------------------------------------------------------------------------

def test_api_install_approval_and_flow(tmp_path, monkeypatch):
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

    calls = []
    monkeypatch.setattr(installer, "_run_subprocess", _npm_runner(calls))
    client = TestClient(api.app)

    # No grant -> 403.
    r = client.post("/api/codeintel/install",
                    json={"key": "typescript"})
    assert r.status_code == 403

    # Unknown/manual-only key -> 400.
    policy.grant("lsp-api-1")
    r = client.post("/api/codeintel/install",
                    json={"key": "c-cpp", "token": "lsp-api-1"})
    assert r.status_code == 400

    policy.grant("lsp-api-2")
    r = client.post("/api/codeintel/install",
                    json={"key": "typescript", "token": "lsp-api-2"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["installed"] is True
    assert body["command"].endswith("typescript-language-server")
    assert policy.is_granted("lsp-api-2") is False  # token consumed

    servers = client.get("/api/codeintel/servers").json()["servers"]
    ts = next(s for s in servers if s["key"] == "typescript")
    assert ts["available"] is True and ts["source"] == "managed"


# ---------------------------------------------------------------------------
# UI wiring
# ---------------------------------------------------------------------------

def test_ui_lsp_install_wiring():
    root = Path(__file__).resolve().parent.parent
    js = (root / "ui" / "app.js").read_text()
    css = (root / "ui" / "styles.css").read_text()
    assert "/api/codeintel/install" in js
    assert "auto_installable" in js
    assert ".ci-install" in css
