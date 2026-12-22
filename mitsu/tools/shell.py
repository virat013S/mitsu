"""Terminal tool. CONFIRM for run, SENSITIVE for destructive/sudo.

Never silently destructive: destructive commands require a grant token
issued from the UI approve button. Sudo flows through permissions/sudo.py which
always prompts for the password out-of-band when no unprivileged way exists.
"""
from __future__ import annotations

import asyncio
import shlex
import time

from ..core import activity
from ..permissions import policy
from ..permissions.sudo import plan_privilege, request_sudo, run_elevated

DESTRUCTIVE_HINTS = ("rm -rf", "mkfs", "dd if=", "> /dev/", "format", ":(){:|:&};:")


def needs_approval(cmd: str) -> bool:
    return True  # every exec is at least CONFIRM


def is_destructive(cmd: str) -> bool:
    c = cmd.lower()
    return any(h in c for h in DESTRUCTIVE_HINTS) or "sudo" in c


async def run(cmd: str, cwd: str = ".", granted_token: str = "",
              password_provider=None, timeout: float = 120) -> dict:
    level = policy.SENSITIVE if is_destructive(cmd) else policy.CONFIRM
    if not granted_token or not policy.is_granted(granted_token):
        policy.log("terminal", f"{cmd} (denied: no grant)", level, granted=False)
        raise PermissionError(f"running commands needs approval ({level}). Approve in Mitsu UI first.")
    argv = shlex.split(cmd)
    plan = plan_privilege(argv)
    started = time.monotonic()
    activity.record("exec", f"$ {cmd}", detail="running…", ok=None)
    if plan.mode == "sudo-required" or (argv and argv[0] == "sudo"):
        inner = argv[1:] if argv and argv[0] == "sudo" else argv
        pw = await request_sudo("terminal command needs elevation", inner, password_provider)
        cp = await run_elevated(inner, pw, timeout)
        policy.log("terminal", f"sudo {cmd} → rc={cp.returncode}", policy.SENSITIVE)
        out_s, err_s = _dec(cp.stdout), _dec(cp.stderr)
        elapsed = time.monotonic() - started
        activity.record("exec", f"$ {cmd}",
                        detail=f"exit {cp.returncode} · {elapsed:.1f}s · elevated",
                        ok=cp.returncode == 0, output=_preview(out_s, err_s))
        return {"rc": cp.returncode, "stdout": out_s, "stderr": err_s, "elevated": True}
    proc = await asyncio.create_subprocess_shell(
        cmd, cwd=cwd or ".",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        activity.record("exec", f"$ {cmd}",
                        detail=f"timed out after {timeout:g}s",
                        ok=False, output="")
        raise TimeoutError(f"command timed out after {timeout}s")
    out_s, err_s = out.decode(errors="replace")[-8000:], err.decode(errors="replace")[-8000:]
    elapsed = time.monotonic() - started
    policy.log("terminal", f"{cmd} → rc={proc.returncode}", level)
    lines = len([ln for ln in (out_s + err_s).splitlines() if ln.strip()])
    activity.record("exec", f"$ {cmd}",
                    detail=f"exit {proc.returncode or 0} · {elapsed:.1f}s · {lines} line(s)",
                    ok=(proc.returncode or 0) == 0, output=_preview(out_s, err_s))
    return {"rc": proc.returncode or 0, "stdout": out_s, "stderr": err_s, "elevated": False}


def _preview(stdout: str, stderr: str, limit: int = 1200) -> str:
    text = (stdout or "").strip()
    if (stderr or "").strip():
        text = (text + "\n" + stderr.strip()).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _dec(b) -> str:
    if isinstance(b, (bytes, bytearray)):
        return bytes(b).decode(errors="replace")[-8000:]
    return str(b or "")
