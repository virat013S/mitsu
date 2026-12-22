"""Conversation sessions: resumable, switchable chat threads.

One JSON file (``sessions.json``, 0600) holds every session's turns plus
which one is active. A session owns only its transcript (the ``short``
window); remembered facts and project memory stay shared in
``memory.json`` — see :mod:`store`. The server mirrors the active
session's turns into ``MemoryStore.short`` so the existing chat/context
paths need no changes.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from ...core.paths import sessions_path

MAX_TURNS = 50           # matches MemoryStore's short-window cap
DEFAULT_TITLE = "New conversation"
_TITLE_MAX = 64


def _title_from_turns(turns: list) -> str:
    """First user turn, collapsed to one line and clipped — the auto-title."""
    for turn in turns or []:
        if isinstance(turn, dict) and turn.get("role") == "user":
            text = " ".join(str(turn.get("content") or "").split()).strip()
            if text:
                if len(text) > _TITLE_MAX:
                    text = text[: _TITLE_MAX - 1].rstrip() + "…"
                return text
    return ""


def meta(session: dict) -> dict:
    """List-view shape for one session (no transcript payload)."""
    return {
        "id": session.get("id", ""),
        "title": (session.get("title") or DEFAULT_TITLE),
        "created": session.get("created", 0),
        "updated": session.get("updated", 0),
        "turns": len(session.get("turns") or []),
        "workspace_dir": session.get("workspace_dir") or "",
    }


@dataclass
class SessionStore:
    sessions: list[dict] = field(default_factory=list)
    active_id: str = ""

    # -- persistence --------------------------------------------------------
    @classmethod
    def load(cls) -> "SessionStore":
        p = sessions_path()
        if p.exists():
            try:
                d = json.loads(p.read_text())
                sessions = [s for s in d.get("sessions", [])
                            if isinstance(s, dict) and s.get("id")]
                store = cls(sessions=sessions,
                            active_id=str(d.get("active", "")))
                store.active()  # validates active_id against what loaded
                return store
            except Exception:
                return cls()
        return cls()

    def save(self) -> None:
        p = sessions_path()
        p.write_text(json.dumps({"active": self.active_id,
                                 "sessions": self.sessions}, indent=2))
        try:
            p.chmod(0o600)
        except OSError:
            pass

    # -- lookup -------------------------------------------------------------
    def get(self, sid: str) -> dict | None:
        for s in self.sessions:
            if s.get("id") == sid:
                return s
        return None

    def active(self) -> dict | None:
        sess = self.get(self.active_id) if self.active_id else None
        if sess is None and self.sessions:
            sess = max(self.sessions, key=lambda s: s.get("updated", 0))
            self.active_id = sess["id"]
        return sess

    # -- lifecycle ----------------------------------------------------------
    def create(self, title: str = "", workspace_dir: str = "") -> dict:
        """New empty session, made active. Returns the session dict."""
        now = time.time()
        sess = {"id": uuid.uuid4().hex[:12],
                "title": " ".join(str(title or "").split())[:80],
                "created": now, "updated": now, "turns": [],
                "workspace_dir": str(workspace_dir or "").strip()}
        self.sessions.append(sess)
        self.active_id = sess["id"]
        self.save()
        return sess

    def sync_active(self, turns: list) -> dict | None:
        """Mirror the live ``short`` window into the active session."""
        sess = self.active()
        if sess is None:
            sess = self.create()
        sess["turns"] = [dict(t) for t in (turns or [])
                         if isinstance(t, dict)][-MAX_TURNS:]
        sess["updated"] = time.time()
        if not sess.get("title"):
            auto = _title_from_turns(sess["turns"])
            if auto:
                sess["title"] = auto
        self.save()
        return sess

    def activate(self, sid: str) -> bool:
        if self.get(sid) is None:
            return False
        self.active_id = sid
        self.save()
        return True

    def set_workspace(self, sid: str, workspace_dir: str) -> bool:
        """Bind (or, with '', unbind) a session to a workspace folder."""
        sess = self.get(sid)
        if sess is None:
            return False
        sess["workspace_dir"] = str(workspace_dir or "").strip()
        sess["updated"] = time.time()
        self.save()
        return True

    def rename(self, sid: str, title: str) -> bool:
        sess = self.get(sid)
        clean = " ".join(str(title or "").split())[:80]
        if sess is None or not clean:
            return False
        sess["title"] = clean
        sess["updated"] = time.time()
        self.save()
        return True

    def delete(self, sid: str) -> bool:
        sess = self.get(sid)
        if sess is None:
            return False
        was_active = self.active_id == sid
        self.sessions = [s for s in self.sessions if s.get("id") != sid]
        if was_active:
            if self.sessions:
                # Most recently touched remaining session takes over.
                self.active_id = max(
                    self.sessions, key=lambda s: s.get("updated", 0))["id"]
            else:
                # Never leave the app session-less: fall back to a fresh one.
                now = time.time()
                fresh = {"id": uuid.uuid4().hex[:12], "title": "",
                         "created": now, "updated": now, "turns": [],
                         "workspace_dir": ""}
                self.sessions.append(fresh)
                self.active_id = fresh["id"]
        self.save()
        return True
