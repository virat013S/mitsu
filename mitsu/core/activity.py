"""Live activity feed for the Mitsu terminal (Terminal 1).

Mirrors what Mitsu is doing — messages, routes, approvals, commands and
results — into a small in-memory ring buffer that the UI shows like a
read-only terminal. Entries are broadcast to connected clients as
``activity.log`` websocket events so the terminal updates live.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import time
import uuid
from collections import deque

MAX_ENTRIES = 400
_entries: deque[dict] = deque(maxlen=MAX_ENTRIES)
_subscribers: list = []


def one_line(text: str, limit: int = 300) -> str:
    """Collapse whitespace and clip for a terminal line."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) > limit:
        return clean[: max(1, limit - 1)].rstrip() + "…"
    return clean


def subscribe(fn) -> None:
    """Register a callback invoked with each new entry."""
    if fn not in _subscribers:
        _subscribers.append(fn)


def _notify(entry: dict) -> None:
    for fn in list(_subscribers):
        try:
            res = fn(entry)
            if inspect.isawaitable(res):
                try:
                    asyncio.get_running_loop().create_task(res)
                except RuntimeError:
                    pass
        except Exception:
            pass


def record(kind: str, text: str, detail: str = "", ok: bool | None = None,
           output: str = "", *, broadcast: bool = True) -> dict:
    """Append one activity entry. ``kind`` is a short tag the UI styles."""
    entry = {
        "id": uuid.uuid4().hex[:10],
        "ts": time.time(),
        "kind": str(kind or "info")[:16],
        "text": one_line(text, 400),
        "detail": one_line(detail, 240),
        "ok": ok,
        "output": str(output or "")[:2000],
    }
    _entries.append(entry)
    if broadcast:
        _notify(entry)
    return entry


def tail(limit: int = 250) -> list[dict]:
    limit = max(1, min(int(limit or 250), MAX_ENTRIES))
    return list(_entries)[-limit:]


def clear() -> None:
    _entries.clear()


def hook_policy() -> None:
    """Record permission / approval / file / terminal-send events.

    Raw command executions are recorded by the shell tool and the coding
    agent themselves (with output previews), so their duplicate policy lines
    are filtered out for readability.
    """
    from ..permissions import policy

    def _on_policy(entry: dict) -> None:
        tool = str(entry.get("tool") or "")
        action = str(entry.get("action") or "")
        low = action.lower()
        granted = bool(entry.get("granted", True))
        # Agent approvals publish their own, richer activity lines from the
        # action layer; skip the raw policy duplicates here.
        if tool == "agent" and low.startswith("queued "):
            return
        if low.startswith("approved agent action"):
            return
        if not granted or "denied" in low:
            record("denied", action, detail=tool, ok=False)
            return
        if low.startswith("blocked "):
            record("denied", action, detail=tool, ok=False)
            return
        if action.startswith("approved"):
            record("approval", action, detail=tool, ok=True)
            return
        if tool == "terminal" and ("→ rc=" in action or action.startswith("sudo ")
                                   or "→ build workspace" in action
                                   or "(blocked inside build)" in action):
            return
        if tool == "agent" and (action.startswith("ran ")
                                or action.startswith("sent ")):
            return
        record("agent", action, detail=tool, ok=granted)

    policy.set_listener(_on_policy)
