"""Full-screen terminal UI for a running Mitsu server.

Layout: header (server + active session + connection), scrollable
transcript, input line, status bar. Keys: Enter send, PgUp/PgDn scroll,
Up/Down input history, Ctrl-U/W clear/delete-word, Ctrl-Q quit. Slash
commands: /help /new /sessions /resume /undo /compact /status /diff
/context /clear /quit.

Agent approvals arrive over the chat socket and are answered y/n inline;
generic approvals (e.g. /undo) prompt first, then mint a one-shot token
via POST /api/approve. Questions from the agent are answered as the next
typed line. HTTP calls run on worker threads so the UI never blocks;
the WebSocket reader runs on its own thread feeding an event queue.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import textwrap
import threading
from urllib.parse import urlparse

HELP_LINES = [
    "Mitsu TUI — commands:",
    "  <text>            chat with Mitsu (streamed reply)",
    "  /help             this help",
    "  /new [title]      start a new conversation session",
    "  /sessions         list sessions (numbered)",
    "  /resume <n|name>  switch session by number, title text, or id prefix",
    "  /undo             undo the last checkpointed file change (asks first)",
    "  /compact [n]      fold older turns (local, no model call)",
    "  /status [dir]     git status for dir (default: workspace)",
    "  /diff [staged]    git diff (default workspace; 'staged' = staged only)",
    "  /context          context-token usage estimate",
    "  /clear            clear the transcript",
    "  /quit             leave (Ctrl-Q also works)",
    "Keys: PgUp/PgDn scroll · Up/Down history · Ctrl-U clear line · "
    "Ctrl-W delete word · y/n answers approvals.",
]

_MAX_LINES = 2000


class ApiError(RuntimeError):
    """A server call failed with a message safe to show the user."""


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------

def parse_slash(text: str):
    """``/cmd arg...`` → ``(cmd, arg)``; anything else → None."""
    t = (text or "").strip()
    if len(t) < 2 or not t.startswith("/"):
        return None
    parts = t[1:].split(None, 1)
    return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")


def approval_decision(key: str):
    """Map one keypress to approve/deny during an approval prompt."""
    if key in ("y", "Y", "\n", "\r"):
        return "approve"
    if key in ("n", "N"):
        return "deny"
    return None


def wrap_text(text: str, width: int) -> list[str]:
    if width <= 1:
        return [text]
    out: list[str] = []
    for para in str(text).split("\n"):
        if para == "":
            out.append("")
            continue
        out.extend(textwrap.wrap(para, width=width, break_long_words=True,
                                 break_on_hyphens=False) or [""])
    return out


def format_event(msg: dict) -> list[tuple[str, str]]:
    """Chat-socket event → transcript ``(kind, text)`` lines."""
    if not isinstance(msg, dict):
        return []
    t = msg.get("type")
    if t == "message":
        text = str(msg.get("text") or "")
        return [("mitsu", text)] if text else []
    if t == "activity":
        text = str(msg.get("text") or "")
        return [("act", text)] if text else []
    return []


def approval_prompt(msg: dict):
    """Pending agent approval in a message event → ``(id, summary)``."""
    if not isinstance(msg, dict):
        return None
    a = msg.get("approval")
    if isinstance(a, dict) and a.get("id"):
        return str(a["id"]), str(a.get("summary") or a.get("action")
                                 or "run an action")
    return None


def question_prompt(msg: dict):
    """Pending agent question in a message event → ``(id, text, options)``."""
    if not isinstance(msg, dict):
        return None
    q = msg.get("question")
    if isinstance(q, dict) and q.get("id"):
        opts = q.get("options") or []
        return (str(q["id"]), str(q.get("text") or q.get("question") or ""),
                [str(o) for o in opts if isinstance(o, (str, int))])
    return None


def resolve_session(query: str, sessions: list[dict]):
    """Find a session by 1-based number, id prefix, or title substring."""
    q = (query or "").strip()
    if not q or not sessions:
        return None
    if q.isdigit():
        n = int(q)
        if 1 <= n <= len(sessions):
            return sessions[n - 1]
        return None
    low = q.lower()
    for s in sessions:
        if str(s.get("id", "")).lower().startswith(low):
            return s
    for s in sessions:
        if low in str(s.get("title") or "").lower():
            return s
    return None


def format_status_lines(d: dict) -> list[str]:
    branch = d.get("branch") or ("(detached)" if d.get("detached") else "?")
    head = (d.get("head") or {}).get("short") or ""
    lines = [f"git: branch {branch}" + (f" · {head}" if head else "")]
    if d.get("clean"):
        lines.append("working tree clean")
        return lines
    lines.append(
        f"staged {len(d.get('staged') or [])} · "
        f"unstaged {len(d.get('unstaged') or [])} · "
        f"untracked {len(d.get('untracked') or [])} · "
        f"conflicted {len(d.get('conflicted') or [])}")
    for label, key in (("staged", "staged"), ("unstaged", "unstaged")):
        for e in (d.get(key) or [])[:20]:
            lines.append(f"  {label[0]} {e.get('path', '?')}")
    for p in (d.get("untracked") or [])[:20]:
        lines.append(f"  ? {p}")
    return lines


def ws_url_for(base_url: str) -> str:
    u = urlparse(base_url or "")
    scheme = "wss" if u.scheme == "https" else "ws"
    netloc = u.netloc or "127.0.0.1:8765"
    return f"{scheme}://{netloc}/ws/chat"


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

class ApiClient:
    """Thin sync client for the Mitsu HTTP API (injectable transport)."""

    def __init__(self, base_url: str, transport=None, timeout: float = 10.0):
        import httpx
        self.base_url = (base_url or "http://127.0.0.1:8765").rstrip("/")
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout,
                                    transport=transport)

    def _req(self, method: str, path: str, **kw):
        try:
            r = self._client.request(method, path, **kw)
        except Exception as exc:
            raise ApiError(
                f"Cannot reach Mitsu at {self.base_url}: {exc}") from exc
        try:
            data = r.json()
        except Exception:
            data = {}
        if r.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            raise ApiError(str(detail or f"HTTP {r.status_code}"))
        return data

    def health(self) -> bool:
        try:
            return bool(self._req("GET", "/api/health").get("ok"))
        except ApiError:
            return False

    def sessions(self):
        d = self._req("GET", "/api/sessions")
        return str(d.get("active") or ""), list(d.get("sessions") or [])

    def new_session(self, title: str = "") -> dict:
        d = self._req("POST", "/api/sessions", json={"title": title})
        return dict(d.get("session") or {})

    def resume(self, sid: str) -> dict:
        d = self._req("POST", f"/api/sessions/{sid}/resume", json={})
        return dict(d.get("session") or d)

    def approve(self, action: str) -> str:
        d = self._req("POST", "/api/approve", json={"action": action})
        return str(d.get("token") or "")

    def undo(self, token: str) -> dict:
        return self._req("POST", "/api/checkpoints/undo",
                         json={"token": token})

    def git_status(self, cwd: str = "") -> dict:
        return self._req("GET", "/api/git/status", params={"cwd": cwd or "."})

    def git_diff(self, cwd: str = "", staged: bool = False) -> dict:
        return self._req("GET", "/api/git/diff",
                         params={"cwd": cwd or ".",
                                 "staged": "true" if staged else "false"})

    def context(self) -> dict:
        return self._req("GET", "/api/context")

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Curses application
# ---------------------------------------------------------------------------

class _Quit(Exception):
    pass


class TuiApp:
    def __init__(self, base_url: str, provider: str | None = None,
                 model: str | None = None):
        self.base_url = (base_url or "http://127.0.0.1:8765").rstrip("/")
        self.api = ApiClient(self.base_url)
        self.provider = provider or None
        self.model = model or None
        self.events: queue.Queue = queue.Queue()
        self.lines: list[tuple[str, str]] = []      # (kind, text)
        self.scroll = 0                              # lines above bottom
        self.input = ""
        self.cursor = 0
        self.history: list[str] = []
        self.hist_idx: int | None = None
        self.active_session_id = ""
        self.session_title = ""
        self.sessions_cache: list[dict] = []
        self.ws = None
        self._ws_lock = threading.Lock()
        self.connected = False
        self.working = False
        self.pending_approval: dict | None = None   # {id, summary, kind, action}
        self.pending_question: dict | None = None   # {id}
        self.status_note = ""

    # -- transcript ---------------------------------------------------------
    def add(self, kind: str, text: str) -> None:
        for para in str(text).split("\n"):
            self.lines.append((kind, para))
        if len(self.lines) > _MAX_LINES:
            del self.lines[: len(self.lines) - _MAX_LINES]
        if self.scroll == 0:
            pass  # pinned to bottom by render logic

    # -- threading helpers --------------------------------------------------
    def spawn(self, tag: str, fn) -> None:
        def run():
            try:
                self.events.put(("done", tag, fn()))
            except Exception as exc:  # ApiError or transport errors
                self.events.put(("error", tag, str(exc)))
        threading.Thread(target=run, daemon=True).start()

    def connect_ws(self) -> bool:
        from websockets.sync.client import connect as ws_connect
        try:
            ws = ws_connect(ws_url_for(self.base_url), open_timeout=5)
        except Exception:
            return False
        with self._ws_lock:
            self.ws = ws
            self.connected = True
        threading.Thread(target=self._recv_loop, args=(ws,),
                         daemon=True).start()
        return True

    def _recv_loop(self, ws) -> None:
        try:
            for raw in ws:
                try:
                    self.events.put(("ws", json.loads(raw)))
                except Exception:
                    continue
        except Exception:
            pass
        finally:
            with self._ws_lock:
                if self.ws is ws:
                    self.ws = None
                    self.connected = False
            self.events.put(("ws_closed", None, None))

    def send_ws(self, payload: dict) -> bool:
        with self._ws_lock:
            ws = self.ws
        if ws is None:
            return False
        try:
            ws.send(json.dumps(payload))
            return True
        except Exception:
            return False

    def send_chat(self, text: str) -> None:
        payload = {"type": "chat", "text": text, "auto_route": True,
                   "speak": False}
        if self.active_session_id:
            payload["session_id"] = self.active_session_id
        if self.provider:
            payload["provider"] = self.provider
        if self.model:
            payload["model"] = self.model
        if self.connected and self.send_ws(payload):
            return

        def go():
            if self.connect_ws():
                return self.send_ws(payload)
            return False
        self.spawn("connect_send", go)

    # -- slash + submit routing ---------------------------------------------
    def submit(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self.history.append(text)
        self.hist_idx = None
        if self.pending_question and not text.startswith("/"):
            qid = self.pending_question["id"]
            self.pending_question = None
            self.add("you", text)
            if not self.send_ws({"type": "question.answer", "id": qid,
                                 "text": text}):
                self.add("err", "Not connected — answer not sent.")
            self.working = True
            return
        parsed = parse_slash(text)
        if parsed is not None:
            self._slash(parsed[0], parsed[1])
            return
        self.add("you", text)
        self.working = True
        self.send_chat(text)

    def _slash(self, cmd: str, arg: str) -> None:
        if cmd in ("quit", "exit"):
            raise _Quit
        if cmd == "help":
            for ln in HELP_LINES:
                self.add("sys", ln)
        elif cmd == "clear":
            self.lines.clear()
            self.scroll = 0
        elif cmd == "new":
            self.spawn("new-session", lambda: self.api.new_session(arg))
        elif cmd == "sessions":
            self.spawn("sessions-list", self.api.sessions)
        elif cmd == "resume":
            if not arg:
                self.spawn("sessions-list", self.api.sessions)
            else:
                self.spawn("resume-list",
                           lambda: (arg, self.api.sessions()))
        elif cmd == "undo":
            self.pending_approval = {
                "id": "", "kind": "generic",
                "action": "undo the last file change",
                "summary": "undo the last file change"}
        elif cmd == "compact":
            keep = arg.strip() or "4"
            self.add("you", f"/compact {keep}")
            self.working = True
            self.send_chat(f"/compact {keep}")
        elif cmd == "status":
            self.spawn("git-status", lambda: self.api.git_status(arg))
        elif cmd == "diff":
            staged = arg.strip().lower() == "staged"
            self.spawn("git-diff",
                       lambda: self.api.git_diff("", staged=staged))
        elif cmd == "context":
            self.spawn("context", self.api.context)
        else:
            self.add("err", f"Unknown command /{cmd} — try /help")

    # -- event handling -------------------------------------------------------
    def drain_events(self) -> None:
        while True:
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                return
            kind = ev[0]
            if kind == "ws":
                self._on_ws(ev[1])
            elif kind == "ws_closed":
                if self.connected or self.ws is not None:
                    self.connected = False
                self.working = False
                self.add("err", "Disconnected from the Mitsu server "
                                "(next message reconnects).")
            elif kind == "done":
                self._on_done(ev[1], ev[2])
            elif kind == "error":
                self.status_note = f"{ev[1]}: {ev[2]}"
                self.add("err", f"{ev[1]} failed: {ev[2]}")
                if ev[1] == "connect_send":
                    self.working = False

    def _on_ws(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        t = msg.get("type")
        if t == "message":
            for kind, text in format_event(msg):
                self.add(kind, text)
            ap = approval_prompt(msg)
            if ap:
                self.pending_approval = {"id": ap[0], "summary": ap[1],
                                         "kind": "agent"}
            q = question_prompt(msg)
            if q:
                self.pending_question = {"id": q[0]}
                self.add("sys", f"Question: {q[1]} (type your answer)")
                for opt in q[2]:
                    self.add("sys", f"  · {opt}")
        elif t == "activity":
            for kind, text in format_event(msg):
                self.add(kind, text)
        elif t == "idle":
            self.working = False
        elif t == "context.compacted":
            self.add("sys", "Context compacted.")
        elif t == "checkpoints.changed":
            self.add("act", "A file changed (checkpoint recorded).")

    def _on_done(self, tag: str, result) -> None:
        if tag == "boot":
            active, sessions = result
            self.active_session_id = active
            self.sessions_cache = sessions
            self._sync_title()
        elif tag == "sessions-list":
            active, sessions = result
            self.active_session_id = active or self.active_session_id
            self.sessions_cache = sessions
            self._sync_title()
            if not sessions:
                self.add("sys", "No sessions yet.")
            for i, s in enumerate(sessions, 1):
                mark = "*" if s.get("id") == self.active_session_id else " "
                self.add("sys", f"{i:>3}. {mark} {s.get('title') or 'New conversation'}"
                                f"  ({s.get('turns', 0)} turns)  [{str(s.get('id',''))[:12]}]")
            self.add("sys", "Switch with /resume <n|name>.")
        elif tag == "resume-list":
            query, (_active, sessions) = result
            self.sessions_cache = sessions
            hit = resolve_session(query, sessions)
            if hit is None:
                self.add("err", f"No session matching {query!r} — /sessions lists them.")
            else:
                self.spawn("resume", lambda: self.api.resume(hit["id"]))
        elif tag == "resume":
            self.spawn("sessions-list", self.api.sessions)
            self.add("sys", "Session switched.")
        elif tag == "new-session":
            sess = result or {}
            if sess.get("id"):
                self.active_session_id = sess["id"]
            self.session_title = sess.get("title") or self.session_title
            self.spawn("sessions-list", self.api.sessions)
            self.add("sys", f"New session: {self.session_title or self.active_session_id}")
        elif tag == "git-status":
            for ln in format_status_lines(result):
                self.add("sys", ln)
        elif tag == "git-diff":
            files = result.get("files") or []
            if result.get("empty"):
                self.add("sys", "(no diff)")
            else:
                for f in files:
                    if f.get("binary"):
                        self.add("sys", f"{f['path']}  binary")
                    else:
                        self.add("sys", f"{f['path']}  +{f.get('adds') or 0} "
                                        f"-{f.get('dels') or 0}")
                for ln in str(result.get("text") or "").split("\n"):
                    if ln.startswith("+") and not ln.startswith("+++"):
                        self.add("add", ln)
                    elif ln.startswith("-") and not ln.startswith("---"):
                        self.add("del", ln)
                    elif ln.startswith("@@") or ln.startswith("diff --git"):
                        self.add("sys", ln)
                if result.get("truncated"):
                    self.add("sys", "… diff truncated …")
        elif tag == "context":
            self.add("sys", f"context: {result.get('used', '?')} / "
                            f"{result.get('limit', '?')} tokens "
                            f"({result.get('provider', '?')}/{result.get('model', '?')})")
        elif tag == "undo":
            msg_text = str(result.get("message") or "Undone.")
            if result.get("skipped"):
                msg_text += f" ({result['skipped']} unrestorable change(s) skipped.)"
            self.add("sys", msg_text)
        elif tag == "connect_send":
            if result:
                self.add("act", "Connected.")
            else:
                self.working = False
                self.add("err", f"Cannot reach Mitsu at {self.base_url} — "
                                "is `mitsu serve` running?")

    def _sync_title(self) -> None:
        for s in self.sessions_cache:
            if s.get("id") == self.active_session_id:
                self.session_title = s.get("title") or ""
                return

    # -- approvals ------------------------------------------------------------
    def resolve_pending_approval(self, approved: bool) -> None:
        pend = self.pending_approval
        self.pending_approval = None
        if not pend:
            return
        if pend.get("kind") == "agent":
            if not self.send_ws({"type": "tool.approve", "id": pend["id"],
                                 "approve": approved}):
                self.add("err", "Not connected — approval not sent.")
            else:
                self.add("sys", "Approved." if approved else "Denied.")
            return
        # generic (HTTP token) flow — currently used by /undo
        if not approved:
            self.add("sys", "Denied.")
            return
        if pend.get("action") == "undo the last file change":
            def go():
                token = self.api.approve(pend["action"])
                if not token:
                    raise ApiError("Approval was refused by the server.")
                return self.api.undo(token)
            self.spawn("undo", go)

    # -- curses loop ------------------------------------------------------------
    def run(self, stdscr) -> int:
        import curses
        self._curses = curses
        self._attrs = {}
        if curses.has_colors():
            try:
                curses.start_color()
                curses.use_default_colors()
                for num, col in ((1, curses.COLOR_CYAN),
                                 (2, curses.COLOR_GREEN),
                                 (3, curses.COLOR_YELLOW),
                                 (4, curses.COLOR_RED),
                                 (5, curses.COLOR_MAGENTA)):
                    curses.init_pair(num, col, -1)
                self._attrs = {
                    "you": curses.color_pair(1),
                    "mitsu": curses.color_pair(2) | curses.A_BOLD,
                    "sys": curses.color_pair(3),
                    "err": curses.color_pair(4) | curses.A_BOLD,
                    "act": curses.color_pair(5),
                    "add": curses.color_pair(2),
                    "del": curses.color_pair(4),
                }
            except Exception:
                self._attrs = {}
        try:
            curses.curs_set(1)
        except Exception:
            pass
        # Raw mode: we read every key ourselves — otherwise the tty eats
        # Ctrl-Q/Ctrl-S as XON/XOFF flow control and echo doubles input.
        try:
            curses.noecho()
            curses.raw()
        except Exception:
            pass
        stdscr.keypad(True)
        stdscr.timeout(100)
        self.spawn("boot", self.api.sessions)
        self.spawn("connect_send", self.connect_ws)
        self.add("sys", "Mitsu TUI — /help for commands, type to chat. "
                        "Start `mitsu serve` first if you are not connected.")
        while True:
            self.drain_events()
            self._draw(stdscr)
            try:
                ch = stdscr.get_wch()
            except Exception:
                continue  # timeout tick — just redraw
            try:
                self._handle_key(ch)
            except _Quit:
                break
        return 0

    def _handle_key(self, ch) -> None:
        curses = self._curses
        if self.pending_approval:
            if isinstance(ch, str) and ch == "\x1b":
                self.resolve_pending_approval(False)
                return
            if isinstance(ch, str):
                decision = approval_decision(ch)
                if decision == "approve":
                    self.resolve_pending_approval(True)
                elif decision == "deny":
                    self.resolve_pending_approval(False)
            return
        if isinstance(ch, str) and ch == "\x11":  # Ctrl-Q
            raise _Quit
        page = 10
        try:
            _h, _w = 24, 80
            page = max(5, _h - 6)
        except Exception:
            pass
        if isinstance(ch, int):
            if ch == curses.KEY_UP:
                self._history(-1)
            elif ch == curses.KEY_DOWN:
                self._history(1)
            elif ch == curses.KEY_LEFT:
                self.cursor = max(0, self.cursor - 1)
            elif ch == curses.KEY_RIGHT:
                self.cursor = min(len(self.input), self.cursor + 1)
            elif ch == curses.KEY_HOME:
                self.cursor = 0
            elif ch == curses.KEY_END:
                self.cursor = len(self.input)
            elif ch in (curses.KEY_BACKSPACE, 263):
                self._backspace()
            elif ch == curses.KEY_DC:
                if self.cursor < len(self.input):
                    self.input = (self.input[:self.cursor]
                                  + self.input[self.cursor + 1:])
            elif ch == curses.KEY_PPAGE:
                self.scroll += page
            elif ch == curses.KEY_NPAGE:
                self.scroll = max(0, self.scroll - page)
            elif ch == curses.KEY_ENTER:
                self._submit_input()
            return
        # string keys
        if ch in ("\n", "\r"):
            self._submit_input()
        elif ch == "\x03":      # Ctrl-C: clear line
            self.input, self.cursor = "", 0
        elif ch == "\x15":      # Ctrl-U
            self.input, self.cursor = "", 0
        elif ch == "\x17":      # Ctrl-W: delete word back
            head = self.input[:self.cursor].rstrip()
            cut = head.rfind(" ")
            self.input = head[:cut + 1] + self.input[self.cursor:] \
                if cut >= 0 else self.input[self.cursor:]
            self.cursor = len(head[:cut + 1]) if cut >= 0 else 0
        elif ch == "\x01":      # Ctrl-A
            self.cursor = 0
        elif ch == "\x05":      # Ctrl-E
            self.cursor = len(self.input)
        elif ch == "\x1b":      # Esc (no pending approval): clear line
            self.input, self.cursor = "", 0
        elif ch == "\x7f":
            self._backspace()
        elif len(ch) == 1 and ord(ch) >= 32:
            self.input = (self.input[:self.cursor] + ch
                          + self.input[self.cursor:])
            self.cursor += 1
            self.hist_idx = None

    def _backspace(self) -> None:
        if self.cursor > 0:
            self.input = self.input[:self.cursor - 1] + self.input[self.cursor:]
            self.cursor -= 1

    def _history(self, delta: int) -> None:
        if not self.history:
            return
        if self.hist_idx is None:
            if delta < 0:
                self.hist_idx = len(self.history) - 1
            else:
                return
        else:
            self.hist_idx = max(0, min(len(self.history) - 1,
                                        self.hist_idx + delta))
            if delta > 0 and self.hist_idx == len(self.history) - 1 \
                    and self.input == self.history[-1]:
                pass
        self.input = self.history[self.hist_idx]
        self.cursor = len(self.input)

    def _submit_input(self) -> None:
        text = self.input
        self.input, self.cursor = "", 0
        self.submit(text)

    # -- drawing ------------------------------------------------------------------
    def _safe_add(self, stdscr, y, x, text, attr=0) -> None:
        try:
            stdscr.addstr(y, x, text, attr)
        except Exception:
            pass

    def _draw(self, stdscr) -> None:
        curses = self._curses
        h, w = stdscr.getmaxyx()
        if h < 6 or w < 20:
            stdscr.erase()
            self._safe_add(stdscr, 0, 0, "window too small")
            stdscr.refresh()
            return
        stdscr.erase()
        # header
        title = self.session_title or self.active_session_id or "no session"
        header = (f"Mitsu TUI · {self.base_url} · {title} · "
                  f"{'connected' if self.connected else 'offline'}")
        self._safe_add(stdscr, 0, 0, header[:w], curses.A_REVERSE)
        # transcript
        prefixes = {"you": "You: ", "mitsu": "Mitsu: ", "err": "Error: ",
                    "act": "· ", "sys": "", "add": "", "del": ""}
        wrapped: list[tuple[str, str]] = []
        for kind, text in self.lines:
            pre = prefixes.get(kind, "")
            chunks = wrap_text(text, max(1, w - len(pre))) or [""]
            for i, chunk in enumerate(chunks):
                wrapped.append((kind, (pre if i == 0 else " " * len(pre)) + chunk))
        trans_h = h - 4
        max_scroll = max(0, len(wrapped) - trans_h)
        self.scroll = max(0, min(self.scroll, max_scroll))
        start = max(0, len(wrapped) - self.scroll - trans_h)
        for row_i, (kind, chunk) in enumerate(wrapped[start:start + trans_h]):
            self._safe_add(stdscr, 1 + row_i, 0, chunk[:w],
                           self._attrs.get(kind, 0))
        # approval / question prompt row
        prompt_y = h - 3
        if self.pending_approval:
            summ = self.pending_approval.get("summary") or "action"
            self._safe_add(stdscr, prompt_y, 0,
                           f"APPROVAL NEEDED: {summ}   [y] approve  [n] deny"[:w],
                           curses.A_REVERSE)
        elif self.pending_question:
            self._safe_add(stdscr, prompt_y, 0,
                           "Question pending — type your answer below."[:w],
                           curses.A_REVERSE)
        # input row with horizontal scrolling to keep the cursor visible
        buf = self.input
        view_w = max(1, w - 3)
        off = 0
        if self.cursor > view_w:
            off = self.cursor - view_w
        if off > 0 and off > self.cursor - view_w:
            off = self.cursor - view_w
        shown = buf[off:off + view_w]
        self._safe_add(stdscr, h - 2, 0, ("> " + shown)[:w], curses.A_BOLD)
        # status row
        state = "working…" if self.working else "idle"
        status = f"{state} · PgUp/PgDn scroll · /help · Ctrl-Q quit"
        if self.status_note:
            status += f" · {self.status_note}"
        self._safe_add(stdscr, h - 1, 0, status[:w], curses.A_DIM)
        try:
            stdscr.move(h - 2, min(w - 1, 2 + (self.cursor - off)))
        except Exception:
            pass
        stdscr.refresh()


def run_tui(base_url: str | None = None, provider: str | None = None,
            model: str | None = None, stdout=None) -> int:
    """Entry point for ``mitsu tui``. Returns a process exit code."""
    out = stdout if stdout is not None else sys.stdout
    isatty = getattr(out, "isatty", None)
    if not (callable(isatty) and isatty()):
        print("Mitsu TUI needs a real terminal (a TTY).\n"
              "Start `mitsu serve` in one terminal, then run `mitsu tui` in another.\n"
              "For one-shot replies without a TTY, use `mitsu chat \"...\"`.",
              file=out)
        return 2
    try:
        import curses
    except ImportError:
        print("This Python has no curses module. On Windows install "
              "`windows-curses`, or use the browser UI (`mitsu serve`).",
              file=out)
        return 2
    url = base_url or os.environ.get("MITSU_URL") or "http://127.0.0.1:8765"
    app = TuiApp(url, provider=provider, model=model)
    try:
        curses.wrapper(app.run)
    except KeyboardInterrupt:
        pass
    finally:
        app.api.close()
        try:
            if app.ws is not None:
                app.ws.close()
        except Exception:
            pass
    return 0
