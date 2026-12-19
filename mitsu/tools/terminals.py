"""Personal terminal sessions for Mitsu.

Each session is a real shell attached to a pseudo-terminal (PTY) on Unix,
with a pipe fallback on Windows. Output runs through a tiny ANSI-aware line
buffer so the UI can display scrollback safely without executing escape
sequences. Sessions live in memory only; closing the app ends the children
and nothing is written to disk.

Agent-issued commands are not written here without approval: the agent layer
queues a ``terminal_run`` action and only calls ``write`` after the user
approves it in the UI.
"""
from __future__ import annotations

import atexit
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from ..core.localeenv import utf8_env
from ..permissions import policy

if os.name == "posix":
    import fcntl
    import pty
    import select
    import termios

MAX_SESSIONS = 8
MAX_BUFFER_CHARS = 180_000
MAX_LINES = 5000
MAX_LINE_CHARS = 20_000
MAX_INPUT_CHARS = 8192
DEFAULT_ROWS = 30
DEFAULT_COLS = 100
MIN_ROWS, MAX_ROWS = 4, 200
MIN_COLS, MAX_COLS = 20, 500


class AnsiBuffer:
    """Bounded plain-text screen buffer that strips ANSI control sequences.

    Handles carriage returns, backspaces, tabs, erase-line, cursor movement,
    and screen clears well enough for shell prompts, progress bars, and
    readline redraws. Escape sequences are consumed, never stored, so the
    result is safe to assign to ``textContent`` in the browser.
    """

    def __init__(self, max_chars: int = MAX_BUFFER_CHARS,
                 max_lines: int = MAX_LINES):
        self.max_chars = max(1024, int(max_chars))
        self.max_lines = max(32, int(max_lines))
        self.lines: list[str] = []
        self.line: list[str] = []
        self.cursor = 0
        self._chars = 0
        self._state = "text"
        self._seq = ""
        self._last_was_cr = False

    # -- public ---------------------------------------------------------
    def feed(self, data: str) -> None:
        for ch in data or "":
            self._feed_char(ch)

    def clear(self) -> None:
        self.lines.clear()
        self.line.clear()
        self.cursor = 0
        self._chars = 0
        self._state = "text"
        self._seq = ""

    def text(self) -> str:
        if self.lines:
            return "\n".join(self.lines + ["".join(self.line)])
        return "".join(self.line)

    # -- internals ------------------------------------------------------
    def _feed_char(self, ch: str) -> None:
        state = self._state
        if state == "text":
            if ch == "\x1b":
                self._state = "esc"
            elif ch == "\r":
                self.cursor = 0
                self._last_was_cr = True
            elif ch == "\n":
                self._push_line()
                self.cursor = 0
            elif ch == "\b":
                self.cursor = max(0, self.cursor - 1)
            elif ch == "\t":
                spaces = 8 - (self.cursor % 8)
                for _ in range(spaces):
                    self._put(" ")
            elif ch == "\x07" or ord(ch) < 32 or ch == "\x7f":
                return
            else:
                self._put(ch)
            return
        if state == "esc":
            if ch == "[":
                self._state = "csi"
                self._seq = ""
            elif ch == "]":
                self._state = "osc"
            elif ch in "()*+-.":
                self._state = "charset"
            elif ch in "P^_":
                self._state = "st"
            else:
                self._state = "text"
            return
        if state == "csi":
            if "@" <= ch <= "~":
                self._handle_csi(self._seq, ch)
                self._state = "text"
                self._seq = ""
            else:
                self._seq += ch
                if len(self._seq) > 80:
                    self._state = "text"
                    self._seq = ""
            return
        if state == "osc":
            if ch == "\x07":
                self._state = "text"
            elif ch == "\x1b":
                self._state = "osc_esc"
            return
        if state == "osc_esc":
            if ch == "\\":
                self._state = "text"
            elif ch != "\x1b":
                self._state = "osc"
            return
        if state == "st":
            if ch == "\x1b":
                self._state = "osc_esc"
            return
        if state == "charset":
            self._state = "text"

    @staticmethod
    def _csi_num(parts: list[str], index: int, default: int) -> int:
        try:
            raw = parts[index] if index < len(parts) else ""
            return int(raw) if raw else default
        except (ValueError, IndexError):
            return default

    def _handle_csi(self, params: str, final: str) -> None:
        # Private modes (e.g. ?2004h bracketed paste, ?25l cursor hide) carry
        # no text; ignore them all with the rest of the unsupported commands.
        if params[:1] in ("?", ">", "<", "=", "!"):
            return
        parts = params.split(";")
        if final == "K":
            mode = self._csi_num(parts, 0, 0)
            if mode == 0:
                del self.line[self.cursor:]
            elif mode == 1:
                for i in range(min(self.cursor + 1, len(self.line))):
                    self.line[i] = " "
            elif mode == 2:
                self.line = []
                self.cursor = 0
        elif final == "J":
            mode = self._csi_num(parts, 0, 0)
            if mode in (2, 3):
                self.lines.clear()
                self.line.clear()
                self.cursor = 0
                self._chars = 0
        elif final == "C":
            self.cursor += max(1, self._csi_num(parts, 0, 1))
        elif final == "D":
            self.cursor = max(0, self.cursor - max(1, self._csi_num(parts, 0, 1)))
        elif final == "G":
            self.cursor = max(0, self._csi_num(parts, 0, 1) - 1)
        elif final == "P":
            count = max(1, self._csi_num(parts, 0, 1))
            del self.line[self.cursor:self.cursor + count]
        elif final == "@":
            count = max(1, self._csi_num(parts, 0, 1))
            self.line[self.cursor:self.cursor] = [" "] * count
        elif final == "X":
            count = max(1, self._csi_num(parts, 0, 1))
            end = min(len(self.line), self.cursor + count)
            for i in range(self.cursor, end):
                self.line[i] = " "

    def _put(self, ch: str) -> None:
        if len(self.line) >= MAX_LINE_CHARS:
            self._push_line()
        while len(self.line) < self.cursor:
            self.line.append(" ")
        if self.cursor < len(self.line):
            self.line[self.cursor] = ch
        else:
            self.line.append(ch)
        self.cursor += 1
        self._last_was_cr = False

    def _push_line(self) -> None:
        line = "".join(self.line).rstrip()
        self.lines.append(line)
        self._chars += len(line) + 1
        self.line.clear()
        self.cursor = 0
        self._trim()

    def _trim(self) -> None:
        while self.lines and (
                len(self.lines) > self.max_lines
                or self._chars + len(self.line) > self.max_chars):
            removed = self.lines.pop(0)
            self._chars -= len(removed) + 1
        if len(self.line) > MAX_LINE_CHARS:
            del self.line[MAX_LINE_CHARS:]


def clean_output(text: str) -> str:
    """Strip ANSI control sequences from a chunk (used for tests/helpers)."""
    buf = AnsiBuffer()
    buf.feed(text)
    return buf.text()


_KEY_MAP = {
    "ctrl+c": "\x03", "ctrl-c": "\x03", "^c": "\x03", "ctrlc": "\x03",
    "interrupt": "\x03",
    "ctrl+d": "\x04", "ctrl-d": "\x04", "^d": "\x04",
    "ctrl+z": "\x1a", "ctrl-z": "\x1a", "^z": "\x1a",
    "ctrl+l": "\x0c", "ctrl-l": "\x0c", "^l": "\x0c",
    "ctrl+u": "\x15", "ctrl-u": "\x15", "^u": "\x15",
    "ctrl+a": "\x01", "ctrl-a": "\x01", "^a": "\x01",
    "ctrl+e": "\x05", "ctrl-e": "\x05", "^e": "\x05",
    "ctrl+k": "\x0b", "ctrl-k": "\x0b", "^k": "\x0b",
    "ctrl+w": "\x17", "ctrl-w": "\x17", "^w": "\x17",
    "ctrl+r": "\x12", "ctrl-r": "\x12", "^r": "\x12",
    "ctrl+p": "\x10", "ctrl-p": "\x10", "^p": "\x10",
    "ctrl+n": "\x0e", "ctrl-n": "\x0e", "^n": "\x0e",
    "ctrl+s": "\x13", "ctrl-s": "\x13", "^s": "\x13",
    "ctrl+q": "\x11", "ctrl-q": "\x11", "^q": "\x11",
    "enter": "\n", "return": "\n", "newline": "\n",
    "tab": "\t", "backspace": "\x7f", "delete": "\x7f",
    "esc": "\x1b", "escape": "\x1b",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "home": "\x1b[H", "end": "\x1b[F",
    "pageup": "\x1b[5~", "pagedown": "\x1b[6~",
}


def _resolve_shell(raw: str) -> str | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if os.path.isabs(raw):
        return raw if os.path.isfile(raw) and os.access(raw, os.X_OK) else None
    return shutil.which(raw)


def shell_argv() -> list[str]:
    """Pick a clean, interactive Unix shell that works without a full terminal emulator.

    User shells like fish probe the terminal (DA1 / colour OSC queries) before
    drawing a prompt; our bounded text view cannot answer those, so fish would
    sit silently. Bash with --norc --noprofile and zsh -f give a dependable
    prompt and still inherit the user's PATH, cwd, and environment. Users can
    override with MITSU_TERMINAL_SHELL.
    """
    override = (os.environ.get("MITSU_TERMINAL_SHELL") or "").strip()
    if override:
        try:
            parts = shlex.split(override)
        except ValueError:
            parts = [override]
        exe = _resolve_shell(parts[0]) if parts else None
        if exe:
            return [exe, *parts[1:]]
    if os.name == "nt":
        comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
        return [comspec]
    bash = _resolve_shell("bash")
    if bash:
        return [bash, "--norc", "--noprofile"]
    zsh = _resolve_shell("zsh")
    if zsh:
        return [zsh, "-f"]
    user = _resolve_shell(os.environ.get("SHELL") or "")
    if user and Path(user).name.lower() not in ("fish", "csh", "tcsh"):
        return [user]
    sh = _resolve_shell("sh") or "/bin/sh"
    return [sh]


def shell_path() -> str:
    """Path of the shell Mitsu will run (for display)."""
    return shell_argv()[0]


def _clean_name(name: str, fallback: str) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", str(name or "")).strip()
    value = re.sub(r"\s+", " ", value)[:48]
    return value or fallback


class TerminalSession:
    """One live shell process plus its scrollback and subscribers."""

    def __init__(self, sid: str, name: str, cwd: str, rows: int, cols: int,
                 home: Path, shell: str | None = None):
        self.id = sid
        self.name = name
        self.cwd = cwd
        self.rows = max(MIN_ROWS, min(MAX_ROWS, int(rows)))
        self.cols = max(MIN_COLS, min(MAX_COLS, int(cols)))
        self.home = home
        self.argv = [shell] if shell else shell_argv()
        self.shell = self.argv[0]
        self.created = time.time()
        self.last_active = self.created
        self.status = "running"
        self.exit_code: int | None = None
        self.pid = 0
        self._buffer = AnsiBuffer()
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._subscribers: set = set()
        self._closing = False
        self._finalized = False
        self._master_fd: int | None = None
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._spawn()

    # -- process setup --------------------------------------------------
    def _env(self) -> dict:
        env = dict(os.environ)
        env["HOME"] = str(self.home)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env["PWD"] = self.cwd
        env["SHELL"] = self.shell
        env["PS1"] = r"mitsu:\w\$ "
        # A non-UTF-8 session locale (for example LANG=en_IN) makes modern
        # TUI tools such as btop refuse to start and breaks box drawing in
        # CLI apps. Keep a locale that is known to be UTF-8.
        return utf8_env(env)

    def _spawn(self) -> None:
        env = self._env()
        if os.name == "posix":
            # pty.fork() makes the child a session leader with the PTY as its
            # controlling terminal (fish otherwise exits with "No TTY").
            pid, master = pty.fork()
            if pid == 0:
                try:
                    os.chdir(self.cwd)
                    os.execvpe(self.argv[0], self.argv, env)
                except BaseException:
                    os._exit(127)
            try:
                fcntl.ioctl(master, termios.TIOCSWINSZ,
                            struct.pack("HHHH", self.rows, self.cols, 0, 0))
            except OSError:
                pass
            self._master_fd = master
            self.pid = int(pid)
            self._proc = None
        else:
            creationflags = 0
            for flag in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
                creationflags |= int(getattr(subprocess, flag, 0) or 0)
            self._proc = subprocess.Popen(
                self.argv, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=self.cwd, env=env, bufsize=0,
                creationflags=creationflags)
            self.pid = int(self._proc.pid or 0)
        self._reader = threading.Thread(
            target=self._read_loop, daemon=True,
            name=f"mitsu-terminal-{self.id}")
        self._reader.start()

    # -- reader ---------------------------------------------------------
    def _reap(self, code: int | None) -> int | None:
        if self._proc is not None:
            try:
                return self._proc.wait(timeout=1.0)
            except Exception:
                return self._proc.poll()
        if os.name == "posix" and self.pid:
            while True:
                try:
                    wpid, status = os.waitpid(self.pid, 0)
                except InterruptedError:
                    continue
                except ChildProcessError:
                    return self.exit_code
                if wpid == self.pid:
                    try:
                        return os.waitstatus_to_exitcode(status)
                    except ValueError:
                        return None
        return code

    def _read_loop(self) -> None:
        code: int | None = None
        try:
            if os.name == "posix":
                self._read_posix()
            else:
                self._read_windows()
        finally:
            with self._lock:
                fd = self._master_fd
                self._master_fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            code = self._reap(code)
            self._finalize(code, notify=not self._closing)

    def _read_posix(self) -> None:
        fd = self._master_fd
        if fd is None:
            return
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._feed_bytes(chunk)
        # Drain whatever is already buffered before closing.
        while not self._closing:
            try:
                ready, _, _ = select.select([fd], [], [], 0)
                if not ready:
                    break
                chunk = os.read(fd, 65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            self._feed_bytes(chunk)

    def _read_windows(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while not self._stop.is_set():
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                self._feed_bytes(chunk)
        except OSError:
            pass

    def _feed_bytes(self, chunk: bytes) -> None:
        text = chunk.decode("utf-8", "replace")
        with self._lock:
            self._buffer.feed(text)
            self.last_active = time.time()
        self._notify({"type": "output"})

    def _finalize(self, code: int | None, notify: bool) -> None:
        with self._lock:
            if self._finalized:
                return
            self._finalized = True
            self.status = "exited"
            self.exit_code = code
            self.last_active = time.time()
        if notify:
            self._notify({"type": "exit", "code": code})

    # -- subscriptions --------------------------------------------------
    def subscribe(self, callback) -> None:
        with self._lock:
            self._subscribers.add(callback)

    def unsubscribe(self, callback) -> None:
        with self._lock:
            self._subscribers.discard(callback)

    def _notify(self, event: dict) -> None:
        with self._lock:
            callbacks = list(self._subscribers)
        for callback in callbacks:
            try:
                callback(dict(event))
            except Exception:
                pass

    # -- interaction ----------------------------------------------------
    def write(self, data: str) -> None:
        if not isinstance(data, str):
            raise ValueError("terminal input must be text")
        if len(data) > MAX_INPUT_CHARS:
            raise ValueError(f"terminal input is too long (max {MAX_INPUT_CHARS} characters)")
        with self._lock:
            if self.status != "running":
                raise RuntimeError("that terminal session has exited")
            proc = self._proc
            fd = self._master_fd
        if os.name == "posix":
            if fd is None:
                raise RuntimeError("that terminal session has exited")
        elif proc is None:
            raise RuntimeError("terminal process is not available")
        raw = data.encode("utf-8", "replace")
        with self._write_lock:
            try:
                if os.name == "posix":
                    if fd is None:
                        raise RuntimeError("that terminal session has exited")
                    os.write(fd, raw)
                else:
                    if proc is None or proc.stdin is None:
                        raise RuntimeError("terminal stdin is closed")
                    proc.stdin.write(raw)
                    try:
                        proc.stdin.flush()
                    except Exception:
                        pass
            except OSError as exc:
                raise RuntimeError(f"the terminal is no longer accepting input: {exc}")
        self.last_active = time.time()

    def send_key(self, key: str) -> str:
        name = re.sub(r"\s+", "", str(key or "")).lower()
        if not name:
            raise ValueError("no key given")
        if os.name == "nt" and name in ("ctrl+c", "ctrl-c", "^c", "ctrlc",
                                        "interrupt"):
            proc = self._proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT",
                                             signal.SIGTERM))
                except Exception:
                    pass
            self.write("\x03")
            return name
        seq = _KEY_MAP.get(name)
        if seq is None:
            if len(name) == 1:
                seq = name
            else:
                raise ValueError(f"unknown key {key!r}")
        self.write(seq)
        return name

    def resize(self, rows: int, cols: int) -> None:
        rows = int(rows)
        cols = int(cols)
        if not (MIN_ROWS <= rows <= MAX_ROWS):
            raise ValueError(f"rows must be between {MIN_ROWS} and {MAX_ROWS}")
        if not (MIN_COLS <= cols <= MAX_COLS):
            raise ValueError(f"cols must be between {MIN_COLS} and {MAX_COLS}")
        with self._lock:
            if self.status != "running":
                raise RuntimeError("that terminal session has exited")
            self.rows, self.cols = rows, cols
            fd = self._master_fd
        if os.name == "posix" and fd is not None:
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ,
                            struct.pack("HHHH", rows, cols, 0, 0))
            except OSError:
                pass

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()
        self._notify({"type": "cleared"})

    def output(self) -> str:
        with self._lock:
            return self._buffer.text()

    def snapshot(self, include_output: bool = True) -> dict:
        with self._lock:
            data = {
                "id": self.id, "name": self.name, "cwd": self.cwd,
                "shell": Path(self.shell).name, "status": self.status,
                "exit_code": self.exit_code, "created": self.created,
                "last_active": self.last_active, "rows": self.rows,
                "cols": self.cols, "pid": self.pid,
            }
            if include_output:
                data["output"] = self._buffer.text()
        return data

    # -- teardown -------------------------------------------------------
    def close(self) -> None:
        with self._lock:
            if self._closing:
                return
            self._closing = True
            proc = self._proc
            pid = self.pid
        self._stop.set()
        reader = self._reader
        if os.name == "posix":
            if pid:
                try:
                    os.killpg(pid, signal.SIGHUP)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        os.kill(pid, signal.SIGHUP)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                # Let the reader thread reap the shell after SIGHUP.
                if reader is not None and reader is not threading.current_thread():
                    reader.join(timeout=0.6)
                if reader is not None and reader.is_alive():
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
        elif proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=0.4)
                except Exception:
                    proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.2)
        with self._lock:
            if not self._finalized:
                self._finalized = True
                self.status = "exited"
                if os.name != "posix":
                    self.exit_code = proc.poll() if proc is not None else None
            self.last_active = time.time()
        self._notify({"type": "closed"})


class TerminalManager:
    """Registry of live personal terminal sessions."""

    def __init__(self, home: Path | str | None = None):
        self._explicit_home = Path(home).expanduser().resolve() if home else None
        self._sessions: dict[str, TerminalSession] = {}
        self._lock = threading.RLock()
        self._counter = 0
        self._listeners: list = []

    def add_listener(self, callback) -> None:
        """Register a callback for session creation/closure (UI discovery)."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def _changed(self, action: str, meta: dict) -> None:
        with self._lock:
            listeners = list(self._listeners)
        event = {"action": action, "session": meta}
        for callback in listeners:
            try:
                callback(action, dict(meta))
            except Exception:
                pass

    @property
    def home(self) -> Path:
        if self._explicit_home is not None:
            return self._explicit_home
        try:
            return Path.home().resolve()
        except OSError:
            return Path.home()

    def _roots(self, workspace: str = "") -> list[Path]:
        roots: list[Path] = [self.home]
        if workspace:
            try:
                ws = Path(os.path.expanduser(str(workspace))).resolve()
            except OSError:
                ws = None
            if ws is not None and ws not in roots:
                roots.append(ws)
        return roots

    def resolve_cwd(self, requested: str = "", workspace: str = "") -> Path:
        roots = self._roots(workspace)
        base = roots[0]
        if workspace:
            for root in roots[1:]:
                if root.is_dir():
                    base = root
                    break
        raw = str(requested or "").strip().strip("\"'")
        if not raw:
            return base
        if "\x00" in raw or "\n" in raw or "\r" in raw:
            raise ValueError("that folder path is not valid")
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = base / path
        try:
            path = path.resolve()
        except OSError:
            path = path.absolute()
        if not any(path == root or root in path.parents for root in roots):
            raise ValueError(f"{path} is outside your home and workspace")
        if not path.exists():
            raise ValueError(f"{path} does not exist")
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder")
        return path

    def create(self, name: str = "", cwd: str = "", workspace: str = "",
               rows: int = DEFAULT_ROWS, cols: int = DEFAULT_COLS) -> dict:
        with self._lock:
            if len(self._sessions) >= MAX_SESSIONS:
                raise RuntimeError(
                    f"Too many terminal sessions open (max {MAX_SESSIONS}). "
                    "Close one first.")
            cwd_path = self.resolve_cwd(cwd, workspace)
            rows = max(MIN_ROWS, min(MAX_ROWS, int(rows or DEFAULT_ROWS)))
            cols = max(MIN_COLS, min(MAX_COLS, int(cols or DEFAULT_COLS)))
            self._counter += 1
            display = _clean_name(name, f"Terminal {self._counter}")
            sid = "t_" + uuid.uuid4().hex[:10]
            try:
                session = TerminalSession(
                    sid, display, str(cwd_path), rows, cols, self.home)
            except Exception as exc:
                raise RuntimeError(f"could not start the shell: {exc}") from exc
            self._sessions[sid] = session
        meta = session.snapshot(include_output=False)
        policy.log("terminals", f"open {display} ({cwd_path})", policy.SAFE)
        self._changed("created", meta)
        return session.snapshot(include_output=True)

    def _get(self, sid: str) -> TerminalSession:
        with self._lock:
            session = self._sessions.get(str(sid or ""))
        if session is None:
            raise KeyError(sid)
        return session

    def list(self) -> list[dict]:
        with self._lock:
            sessions = list(self._sessions.values())
        return [session.snapshot(include_output=False) for session in sessions]

    def get(self, sid: str) -> dict:
        snap = self._get(sid).snapshot(include_output=True)
        return snap

    def write(self, sid: str, data: str) -> dict:
        self._get(sid).write(data)
        return self._get(sid).snapshot(include_output=False)

    def send_key(self, sid: str, key: str) -> dict:
        self._get(sid).send_key(key)
        return self._get(sid).snapshot(include_output=False)

    def resize(self, sid: str, rows: int, cols: int) -> dict:
        self._get(sid).resize(rows, cols)
        return self._get(sid).snapshot(include_output=False)

    def clear(self, sid: str) -> dict:
        session = self._get(sid)
        session.clear()
        return session.snapshot(include_output=False)

    def subscribe(self, sid: str, callback):
        session = self._get(sid)
        session.subscribe(callback)

        def unsubscribe() -> None:
            session.unsubscribe(callback)
        return unsubscribe

    def close(self, sid: str) -> dict:
        with self._lock:
            session = self._sessions.pop(str(sid or ""), None)
        if session is None:
            raise KeyError(sid)
        meta = session.snapshot(include_output=False)
        session.close()
        policy.log("terminals", f"close {meta['name']}", policy.SAFE)
        self._changed("closed", meta)
        return meta

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def get_or_none(self, sid: str) -> TerminalSession | None:
        with self._lock:
            return self._sessions.get(str(sid or ""))


manager = TerminalManager()
atexit.register(manager.close_all)
