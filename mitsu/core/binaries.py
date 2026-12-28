"""Locate bundled helper binaries (ffmpeg/ffprobe) in packaged builds.

Packaged desktop builds ship ffmpeg/ffprobe next to the app
(DIST/mitsu/ffmpeg/), so end users never install them by hand.
Resolution order: $MITSU_<NAME> env, PyInstaller bundle dir, exe dir,
dev dist/ folder, then PATH.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def _exe_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def bundled_dirs() -> list[Path]:
    dirs: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        dirs.append(Path(meipass))
    try:
        dirs.append(Path(__file__).resolve().parents[2] / "dist" / "mitsu")
    except Exception:
        pass
    try:
        dirs.append(Path(sys.executable).resolve().parent)
    except Exception:
        pass
    return dirs


def find_binary(name: str) -> str | None:
    env_key = f"MITSU_{name.upper()}"
    override = os.environ.get(env_key, "").strip()
    if override:
        return override
    exe = _exe_name(name)
    for base in bundled_dirs():
        for cand in (base / "ffmpeg" / exe, base / "bin" / exe, base / exe):
            try:
                if cand.is_file() and os.access(cand, os.X_OK):
                    return str(cand)
            except OSError:
                continue
    return shutil.which(name)


def ffmpeg() -> str | None:
    return find_binary("ffmpeg")


def ffprobe() -> str | None:
    return find_binary("ffprobe")
