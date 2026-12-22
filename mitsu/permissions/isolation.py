"""Isolation profiles: how much the agent's tools may touch the machine.

* ``standard`` — approval gates are the boundary (the historical behavior).
* ``strict`` — shell commands are additionally confined to allowed
  workspace roots, secret-looking environment variables are stripped
  from command environments, and sudo/elevation is refused outright.
* ``readonly`` — no mutations at all: file writes/deletes, git
  mutations, terminal commands, checkpoint undo and installs are
  refused before any grant is consulted. Reads and chat keep working.

The active mode is process-global (set from the profile at boot/profile
save, tightened per project in chat — see ``api._chat_profile``). A
project config may only *tighten* the mode, never loosen it.

Honest limits: this is policy enforcement at Mitsu's own tool layer,
not an OS sandbox. An approved strict-mode command can still read
anything the confined cwd can reach via absolute paths in a script —
the cwd + env + no-sudo rules shrink the blast radius; they do not
replace OS-level sandboxing (which a future profile could add).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

from . import policy

MODES = ("standard", "strict", "readonly")
_RANK = {"standard": 0, "strict": 1, "readonly": 2}

_mode = "standard"

_SECRET_MARKERS = ("API_KEY", "APIKEY", "_TOKEN", "SECRET", "PASSWORD",
                   "PASSWD", "PRIVATE_KEY", "CREDENTIAL", "_KEY")


def normalize(mode) -> str:
    m = str(mode or "").strip().lower()
    return m if m in _RANK else "standard"


def rank(mode) -> int:
    return _RANK[normalize(mode)]


def tighten(a, b) -> str:
    """The more restrictive of two modes."""
    return a if rank(a) >= rank(b) else normalize(b)


def get_mode() -> str:
    return _mode


def set_mode(mode) -> str:
    global _mode
    _mode = normalize(mode)
    return _mode


def is_readonly() -> bool:
    return _mode == "readonly"


def is_strict() -> bool:
    return _mode == "strict"


def require_writable(action: str) -> None:
    """Refuse mutations outright in readonly mode (before grant checks)."""
    if _mode == "readonly":
        policy.log("isolation", f"{action} (denied: readonly isolation)",
                   policy.RESTRICTED, granted=False)
        raise PermissionError(
            f"{action} is blocked by the readonly isolation profile. "
            "Change it in Settings → General → Isolation to re-enable writes.")


def scrubbed_env(env: dict | None = None) -> dict:
    """Copy of ``env`` (default: process env) minus secret-looking keys."""
    src = dict(os.environ if env is None else env)
    return {k: v for k, v in src.items()
            if not any(m in k.upper() for m in _SECRET_MARKERS)}


def resolve_roots(allowed_roots: Sequence[str | Path] | None) -> list[Path]:
    out: list[Path] = []
    for raw in allowed_roots or ():
        if raw is None or not str(raw).strip():
            continue
        try:
            p = Path(str(raw)).expanduser().resolve()
        except OSError:
            continue
        if p not in out:
            out.append(p)
    return out


def confined_cwd(cwd: str | Path,
                 allowed_roots: Sequence[str | Path] | None) -> Path:
    """Resolve ``cwd`` and require it inside an allowed root (strict mode)."""
    try:
        target = Path(str(cwd or ".")).expanduser().resolve()
    except OSError as exc:
        raise PermissionError(f"Invalid command folder: {cwd!r}") from exc
    roots = resolve_roots(allowed_roots)
    if roots and not any(target == r or r in target.parents for r in roots):
        policy.log("isolation",
                   f"command in {target} (denied: outside workspace, strict)",
                   policy.RESTRICTED, granted=False)
        raise PermissionError(
            "Strict isolation: commands may only run inside the allowed "
            f"workspace folders (got {target}).")
    return target
