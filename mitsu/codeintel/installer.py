"""User-local, approval-gated language-server installs (no sudo).

Plans install into ``<data>/lsp-bin/`` with fixed argv (never a shell):

* npm packages → one shared ``npm`` prefix (``node_modules/.bin``);
* pip packages → ``pip install --target <key>/pylib``;
* Go tools → ``go install`` with a managed ``GOBIN``;
* rust-analyzer → ``rustup component add`` (binary lands in
  ``~/.cargo/bin``).

Servers with no clean user-local install (clangd, jdtls, solargraph,
lua-language-server, marksman) intentionally have no plan — the manual
hint in the spec remains the guidance. Downloads execute third-party
package code, so the API layer requires an approval grant before
:func:`install` is ever reached; installs are also serialized per key.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

from ..core.paths import lsp_bin_dir

__all__ = ["InstallError", "plan_for_key", "install_hint", "installable",
           "managed_candidates", "install"]


class InstallError(RuntimeError):
    """Install cannot proceed, or the installer command failed."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_TIMEOUT = 600.0

# key -> plan. "binaries" are the executable names the spec candidates use.
_PLANS: dict[str, dict] = {
    "python": {"kind": "pip", "packages": ["pyright"],
               "binaries": ["pyright-langserver", "basedpyright-langserver"]},
    "typescript": {"kind": "npm",
                   "packages": ["typescript-language-server", "typescript"],
                   "binaries": ["typescript-language-server"]},
    "json": {"kind": "npm", "packages": ["vscode-langservers-extracted"],
             "binaries": ["vscode-json-language-server"]},
    "html": {"kind": "npm", "packages": ["vscode-langservers-extracted"],
             "binaries": ["vscode-html-language-server"]},
    "css": {"kind": "npm", "packages": ["vscode-langservers-extracted"],
            "binaries": ["vscode-css-language-server"]},
    "yaml": {"kind": "npm", "packages": ["yaml-language-server"],
             "binaries": ["yaml-language-server"]},
    "shell": {"kind": "npm", "packages": ["bash-language-server"],
              "binaries": ["bash-language-server"]},
    "php": {"kind": "npm", "packages": ["intelephense"],
            "binaries": ["intelephense"]},
    "go": {"kind": "go", "packages": ["golang.org/x/tools/gopls"],
           "binaries": ["gopls"]},
    "sql": {"kind": "go", "packages": ["github.com/sqls-server/sqls"],
            "binaries": ["sqls"]},
    "rust": {"kind": "rustup", "packages": ["rust-analyzer"],
             "binaries": ["rust-analyzer"]},
}

_VIA = {"npm": "npm (user-local)", "pip": "pip (user-local)",
        "go": "go install (user-local)", "rustup": "rustup component"}


def plan_for_key(key: str) -> dict | None:
    plan = _PLANS.get(str(key or "").strip())
    return dict(plan) if plan else None


def installable(key: str) -> bool:
    return (key or "") in _PLANS


def install_hint(key: str) -> str:
    plan = _PLANS.get(str(key or "").strip())
    return _VIA.get(plan["kind"], "") if plan else ""


def _binary_paths(plan: dict, key: str, name: str) -> list[Path]:
    kind = plan["kind"]
    suffixes = ["", ".cmd"] if os.name == "nt" else [""]
    if kind == "npm":
        base = lsp_bin_dir() / "npm" / "node_modules" / ".bin"
    elif kind == "pip":
        base = lsp_bin_dir() / key / "pylib" / ("Scripts" if os.name == "nt" else "bin")
    elif kind == "go":
        base = lsp_bin_dir() / key / "bin"
    elif kind == "rustup":
        base = Path.home() / ".cargo" / "bin"
    else:
        return []
    return [base / (name + sfx) for sfx in suffixes]


def _is_usable(p: Path) -> bool:
    if not p.is_file():
        return False
    if p.suffix.lower() == ".cmd":
        return True
    return os.access(p, os.X_OK)


def managed_candidates(spec) -> list[tuple[str, ...]]:
    """Existing managed-install commands for ``spec`` (binary + its args)."""
    plan = _PLANS.get(getattr(spec, "key", ""))
    if not plan:
        return []
    out: list[tuple[str, ...]] = []
    for name in plan["binaries"]:
        args: tuple[str, ...] = ()
        for cand in spec.candidates:
            if Path(str(cand[0])).name == name:
                args = tuple(cand[1:])
                break
        for path in _binary_paths(plan, spec.key, name):
            if _is_usable(path):
                out.append((str(path), *args))
                break
    return out


def _precondition(plan: dict) -> str | None:
    """Return an error message when the toolchain for ``kind`` is missing."""
    kind = plan["kind"]
    if kind == "npm" and not shutil.which("npm"):
        return ("npm was not found on PATH — install Node.js first, "
                "or install the language server manually.")
    if kind == "go" and not shutil.which("go"):
        return ("go was not found on PATH — install Go first, "
                "or install the language server manually.")
    if kind == "rustup" and not shutil.which("rustup"):
        return ("rustup was not found on PATH — install Rust via rustup first, "
                "or add the component manually: "
                "rustup component add rust-analyzer.")
    if kind == "pip":
        import importlib.util
        if importlib.util.find_spec("pip") is None:
            return ("pip is not available in this Python — install pyright "
                    "manually (pip install pyright) instead.")
    return None


def _build_argv(plan: dict, key: str) -> tuple[list[str], dict[str, str], Path]:
    """Fixed argv + extra env + cwd for a plan (no shell anywhere)."""
    kind = plan["kind"]
    env = dict(os.environ)
    if kind == "npm":
        prefix = lsp_bin_dir() / "npm"
        prefix.mkdir(parents=True, exist_ok=True)
        argv = ["npm", "install", "--prefix", str(prefix),
                "--no-fund", "--no-audit", *plan["packages"]]
        cwd = prefix
    elif kind == "pip":
        target = lsp_bin_dir() / key / "pylib"
        target.mkdir(parents=True, exist_ok=True)
        argv = [sys.executable, "-m", "pip", "install", "--target",
                str(target), "--disable-pip-version-check", *plan["packages"]]
        cwd = target
    elif kind == "go":
        gobin = lsp_bin_dir() / key / "bin"
        gobin.mkdir(parents=True, exist_ok=True)
        env["GOBIN"] = str(gobin)
        argv = ["go", "install", *[p + "@latest" for p in plan["packages"]]]
        cwd = gobin
    elif kind == "rustup":
        cwd = lsp_bin_dir()
        argv = ["rustup", "component", "add", *plan["packages"]]
    else:  # pragma: no cover - plans are closed over _PLANS
        raise InstallError(f"Unsupported install kind for {key!r}.")
    return argv, env, cwd


async def _run_subprocess(argv, env, cwd, timeout):
    """Default runner: fixed argv, captured output, hard timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError as exc:
        raise InstallError(f"Install command not found: {argv[0]} ({exc}).",
                           status=400) from exc
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.communicate()
        except Exception:
            pass
        return -1, f"install timed out after {int(timeout)}s"
    return int(proc.returncode or 0), out.decode("utf-8", "replace")


_locks: dict[str, asyncio.Lock] = {}


def _lock_for(key: str) -> asyncio.Lock:
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    return lock


def _existing_binary(plan: dict, key: str) -> Path | None:
    for name in plan["binaries"]:
        for path in _binary_paths(plan, key, name):
            if _is_usable(path):
                return path
    return None


async def install(key: str, runner=None, timeout: float | None = None) -> dict:
    """Install the language server for ``key`` user-locally.

    ``runner`` is injectable for tests: an async callable
    ``(argv, env, cwd, timeout) -> (rc, combined_output)``.
    """
    key = str(key or "").strip()
    plan = _PLANS.get(key)
    if plan is None:
        raise InstallError(
            f"No auto-install available for {key!r}. "
            "Install it manually (see the server's install hint).", status=400)
    existing = _existing_binary(plan, key)
    if existing is not None:
        return {"ok": True, "key": key, "kind": plan["kind"],
                "installed": True, "already": True,
                "command": str(existing), "output_tail": ""}
    problem = _precondition(plan)
    if problem:
        raise InstallError(problem, status=400)
    run = runner if runner is not None else _run_subprocess
    async with _lock_for(key):
        existing = _existing_binary(plan, key)
        if existing is not None:
            return {"ok": True, "key": key, "kind": plan["kind"],
                    "installed": True, "already": True,
                    "command": str(existing), "output_tail": ""}
        argv, env, cwd = _build_argv(plan, key)
        rc, output = await run(argv, env, cwd,
                               timeout if timeout is not None else _TIMEOUT)
        tail = str(output or "")[-2000:]
        if rc != 0:
            raise InstallError(
                f"Installing {key} failed (exit {rc}): {tail.strip()[:800]}",
                status=502)
        found = _existing_binary(plan, key)
        if found is None:
            raise InstallError(
                f"Install of {key} finished but no server binary appeared "
                f"where Mitsu expects it. Output: {tail.strip()[:800]}",
                status=502)
        return {"ok": True, "key": key, "kind": plan["kind"],
                "installed": True, "already": False,
                "command": str(found), "output_tail": tail}
