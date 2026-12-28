"""Mitsu's OWN browser profile — its own window, its own logins.

Mitsu drives a Chromium-family browser through Playwright with a
dedicated profile under the data dir (browser-profile/), like Claude's
browser: Mitsu opens it when a web task needs it, the user signs in
inside it once, and Mitsu then works in that same signed-in session.
It never hijacks the person's everyday browser profile/process.

Set MITSU_BROWSER_REAL_PROFILE=1 to use the real Brave/Chrome profile
instead (legacy behavior), or MITSU_BROWSER_PROFILE=<path> for an
explicit directory (tests, unusual setups).

Chromium allows one process per profile. When the browser is already open,
Mitsu asks before closing it; it never guesses that a running browser is
disposable.
"""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

_BRANDS = (
    ("brave", "BraveSoftware/Brave-Browser"),
    ("chrome", "google-chrome"),
    ("chromium", "chromium"),
    ("edge", "microsoft-edge"),
    ("msedge", "microsoft-edge"),
    ("vivaldi", "vivaldi"),
    ("opera", "opera"),
)


def _config_home() -> Path:
    value = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".config"


def profile_dir(name: str = "", exe: str = "") -> Path:
    """The real user-data directory for this browser, or a private fallback.

    ``MITSU_BROWSER_PROFILE`` still overrides everything, which keeps tests
    and unusual setups explicit.
    """
    override = os.environ.get("MITSU_BROWSER_PROFILE", "").strip()
    if override:
        path = Path(override).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        return path
    if os.environ.get("MITSU_BROWSER_REAL_PROFILE", "").strip().lower() not in (
            "1", "true", "yes", "on"):
        # Default: Mitsu's own dedicated profile.
        from ..core.paths import data_dir
        path = data_dir() / "browser-profile"
        path.mkdir(parents=True, exist_ok=True)
        return path
    key = f"{name} {exe}".lower()
    for needle, relative in _BRANDS:
        if needle in key:
            candidate = _config_home() / relative
            if candidate.exists():
                return candidate
            break
    # No recognizable installed profile: keep Mitsu's logins in its own
    # directory instead of writing into a path that does not exist.
    from ..core.paths import data_dir
    path = data_dir() / "browser"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A killed child can stay visible as a zombie until its parent reaps it.
    # Chromium is not running at that point.
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def lock_pid(profile: Path) -> int | None:
    """PID of the browser that owns this profile, if one is still alive.

    Chromium writes ``SingletonLock`` as a symlink to ``host-pid``. A stale
    link from a crash is removed so a fresh launch can proceed.
    """
    lock = Path(profile) / "SingletonLock"
    try:
        target = os.readlink(lock)
    except OSError:
        return None
    pid_text = target.rsplit("-", 1)[-1]
    try:
        pid = int(pid_text)
    except ValueError:
        return None
    if _alive(pid):
        return pid
    for stale in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        try:
            (Path(profile) / stale).unlink()
        except OSError:
            pass
    return None


def stop(pid: int, timeout: float = 8.0) -> bool:
    """Ask the browser to close and wait for it. Never claims a kill worked."""
    if not _alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.2)
    return not _alive(pid)
