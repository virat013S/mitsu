"""Sandboxed code execution: untrusted snippets run in Docker or not at all.

``run_code`` executes a Python snippet in a throwaway container with
no network, capped memory/CPU/PIDs and a hard timeout. If Docker is
unavailable it refuses rather than falling back to running the code
on the host — a sandbox that silently degrades to host execution is
worse than no sandbox.
"""
from __future__ import annotations

import os
import shutil
import subprocess

DEFAULT_IMAGE = "python:3-alpine"


def docker_available() -> bool:
    return bool(shutil.which("docker"))


def run_code(code: str, timeout: int = 15, image: str | None = None) -> dict:
    if not (code or "").strip():
        return {"ok": False, "error": "empty code", "engine": "none"}
    docker = shutil.which("docker")
    if not docker:
        return {"ok": False, "engine": "none",
                "error": "docker is not installed; refusing to run "
                         "untrusted code on the host"}
    img = image or os.environ.get("MITSU_SANDBOX_IMAGE") or DEFAULT_IMAGE
    timeout = max(1, min(120, int(timeout or 15)))
    argv = [docker, "run", "--rm", "-i", "--network=none",
            "--memory=256m", "--cpus=0.5", "--pids-limit=64",
            img, "python3", "-c", code]
    try:
        proc = subprocess.run(argv, input="", capture_output=True,
                              text=True, timeout=timeout + 60)
    except subprocess.TimeoutExpired:
        return {"ok": False, "engine": f"docker:{img}", "rc": None,
                "stdout": "", "stderr": "",
                "error": f"timed out after {timeout}s"}
    except Exception as exc:
        return {"ok": False, "engine": f"docker:{img}", "rc": None,
                "stdout": "", "stderr": "",
                "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": proc.returncode == 0, "rc": proc.returncode,
            "engine": f"docker:{img}",
            "stdout": (proc.stdout or "")[:4000],
            "stderr": (proc.stderr or "")[:2000],
            "error": "" if proc.returncode == 0 else
                     f"exit {proc.returncode}"}
