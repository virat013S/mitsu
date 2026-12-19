"""Keep child processes on a UTF-8 locale.

The server can inherit a non-UTF-8 locale such as ``LANG=en_IN`` even when
no such locale is generated on the machine. TUI tools (btop) refuse to
start and terminal emulators (alacritty, kitty, vitro) fail or drop their
Compose table under it. When the effective locale is not UTF-8, force
``C.UTF-8`` for the child only; a real UTF-8 setting is preserved.
"""
from __future__ import annotations

import os

UTF8_LOCALE = "C.UTF-8"


def is_utf8(value: str) -> bool:
    normalized = (value or "").lower().replace("-", "").replace("_", "")
    return "utf8" in normalized


def active_locale(env: dict[str, str]) -> tuple[str, str]:
    for key in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = (env.get(key) or "").strip()
        if value:
            return key, value
    return "", ""


def utf8_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment whose effective locale is UTF-8."""
    env = dict(os.environ if base is None else base)
    _, value = active_locale(env)
    if value and is_utf8(value):
        return env
    env["LANG"] = UTF8_LOCALE
    for key in ("LC_ALL", "LC_CTYPE"):
        if env.get(key):
            env[key] = UTF8_LOCALE
    return env
