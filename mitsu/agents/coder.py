"""Iterative coding agent: inspect → write → run → fix → finish.

The old pipeline asked a model once for a JSON map of files. That could not
read existing code, run a test, see a failure, or take a second step. This
module gives Mitsu a real tool loop instead:

* every model turn returns one JSON tool call (write_file, edit_file,
  read_file, list_files, search, run_command, finish);
* tool results are fed back as observations so the model can iterate;
* a task-scoped grant writes inside the project folder, shell commands are
  sandboxed to the workspace and blocked for system-level/destructive forms;
* before finishing we independently check syntax and that work happened;
* cancel/pause from TaskManager is honored between steps and while a command
  runs.

The text protocol works with every provider (Gemini, OpenAI-compatible,
Anthropic, Zen, Ollama) without needing provider-specific tool schemas.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path

from ..core import activity
from ..permissions import policy
from ..providers.base import ChatMessage
from ..providers.registry import get_provider
from ..tools import files as F

MAX_STEPS_DEFAULT = 40
MAX_WRITE_CHARS = 120_000
MAX_READ_CHARS = 14_000
MAX_OBS_CHARS = 12_000
MAX_FILE_BYTES = 600_000

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
             "dist", "build", ".next", ".mypy_cache", ".pytest_cache",
             ".ruff_cache", "coverage", ".cache"}

TOOL_NAMES = {
    "list_files", "read_file", "write_file", "edit_file", "run_command",
    "search", "ask_user", "finish",
    "code_diagnostics", "code_definition", "code_references", "code_hover",
    "code_symbols", "code_rename",
    "git_status", "git_diff", "git_log", "git_branch", "git_stage",
    "git_commit", "git_stash", "git_push", "git_pr",
    "mcp_servers", "mcp_tools", "mcp_call",
}
TOOL_ALIASES = {
    "ls": "list_files", "list": "list_files", "tree": "list_files",
    "listfiles": "list_files", "list_dir": "list_files", "listdir": "list_files",
    "glob": "list_files",
    "read": "read_file", "cat": "read_file", "open_file": "read_file",
    "view": "read_file", "readfile": "read_file",
    "write": "write_file", "create_file": "write_file", "create": "write_file",
    "save_file": "write_file", "writefile": "write_file",
    "edit": "edit_file", "replace": "edit_file", "patch": "edit_file",
    "replace_in_file": "edit_file", "editfile": "edit_file", "str_replace": "edit_file",
    "run": "run_command", "bash": "run_command", "shell": "run_command",
    "exec": "run_command", "execute": "run_command", "terminal": "run_command",
    "run_command": "run_command", "cmd": "run_command", "command": "run_command",
    "grep": "search", "find": "search", "search_files": "search",
    "search_code": "search", "rg": "search",
    "ask_user": "ask_user", "clarify": "ask_user", "question": "ask_user",
    "ask": "ask_user", "askquestion": "ask_user", "clarification": "ask_user",
    "diagnostics": "code_diagnostics", "lsp_diagnostics": "code_diagnostics",
    "check_code": "code_diagnostics", "lint": "code_diagnostics",
    "definition": "code_definition", "goto_definition": "code_definition",
    "go_to_definition": "code_definition", "find_definition": "code_definition",
    "references": "code_references", "find_references": "code_references",
    "usages": "code_references",
    "hover": "code_hover", "hover_info": "code_hover",
    "symbols": "code_symbols", "document_symbols": "code_symbols",
    "outline": "code_symbols", "workspace_symbols": "code_symbols",
    "rename": "code_rename", "rename_symbol": "code_rename",
    "lsp_rename": "code_rename",
    "git_status": "git_status", "git_info": "git_status",
    "git_diff": "git_diff", "git_log": "git_log",
    "git_branch": "git_branch", "git_branches": "git_branch",
    "git_stage": "git_stage", "git_add": "git_stage",
    "git_commit": "git_commit", "git_stash": "git_stash",
    "git_push": "git_push", "git_pr": "git_pr",
    "mcp_servers": "mcp_servers", "mcp_list_servers": "mcp_servers",
    "list_mcp_servers": "mcp_servers", "list_servers": "mcp_servers",
    "mcp_tools": "mcp_tools", "mcp_list_tools": "mcp_tools",
    "list_mcp_tools": "mcp_tools", "mcp_tool_list": "mcp_tools",
    "mcp_call": "mcp_call", "mcp_tool_call": "mcp_call",
    "call_mcp_tool": "mcp_call", "call_mcp": "mcp_call",
    "invoke_mcp_tool": "mcp_call", "mcp_invoke": "mcp_call",
    "done": "finish", "complete": "finish", "final": "finish",
    "finish": "finish", "stop": "finish", "answer": "finish",
}

_CMD_START = r"(?:^|[;&|\n]\s*)"
_RM_DANGER = (r"(?:/(?:\s|$|\*)|~(?:/|\s|$)|\$HOME(?:/|\s|$)"
              r"|\.\./?(?=\s|$)|\./?(?=\s|$)"
              r"|/home(?:/|\s|$)|/etc(?:/|\s|$)|/usr(?:/|\s|$)"
              r"|/var(?:/|\s|$)|/boot(?:/|\s|$))")
_BLOCKED_COMMANDS = [
    re.compile(r"\b(?:sudo|pkexec|doas|su)\b", re.I),
    re.compile(r"\brm\s+-(?:[a-zA-Z]*r[a-zA-Z]*f?|[a-zA-Z]*f[a-zA-Z]*r?)[a-zA-Z]*\s+"
               + _RM_DANGER, re.I),
    re.compile(r"\bmkfs(?:\.\w+)?\b", re.I),
    re.compile(r"\bdd\b.*\bof\s*=\s*/dev/", re.I),
    re.compile(r">\s*/dev/(?:sd|nvme|hd|vd|mmcblk)", re.I),
    re.compile(r":\s*\(\s*\)\s*\{", re.I),
    re.compile(r"\b(?:wipefs|shred)\b.*\s/dev/", re.I),
    re.compile(r"\bfind\s+/(?:\s|$)[^\n]*-delete\b", re.I),
    re.compile(_CMD_START + r"(?:(?:sudo|pkexec|doas)\s+)?"
               r"(?:shutdown|reboot|poweroff|halt|init\s+[06])\b", re.I),
    re.compile(_CMD_START + r"(?:systemctl|service)\s+"
               r"(?:stop|disable|mask|restart|reboot|poweroff|halt)\b", re.I),
    re.compile(r"\bkill\s+-9\s+-1\b", re.I),
    re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)", re.I),
    re.compile(r"\b(?:curl|wget)\b[^|;\n]*\|\s*(?:sudo\s+)?(?:ba)?sh\b", re.I),
    re.compile(_CMD_START + r"(?:passwd|useradd|userdel|visudo)\b", re.I),
]
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class AgentCancelled(Exception):
    """Raised when the user cancels the build task."""


class ToolError(Exception):
    """Expected tool failure reported to the model as an error observation."""


def _clip(text: str, limit: int = MAX_OBS_CHARS, tail: int = 3500) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    head = max(limit - tail, 0)
    return (text[:head] + f"\n… [omitted {len(text) - limit:,} chars] …\n"
            + text[-tail:])


def _slug(goal: str) -> str:
    words = re.findall(r"[a-zA-Z0-9]+", (goal or "").lower())
    stop = {"a", "an", "the", "me", "my", "our", "for", "with", "that", "and",
            "to", "of", "in", "on", "using", "please", "build", "create",
            "make", "write", "implement", "develop", "design", "i", "want",
            "need", "you", "can", "could", "would", "like"}
    picked: list[str] = []
    for word in words:
        if word in stop:
            continue
        picked.append(word)
        if len(picked) >= 3:
            break
    name = "-".join(picked)[:36].strip("-")
    return name or "app"


def _has_hint(text: str, hints: tuple[str, ...]) -> bool:
    for hint in hints:
        if re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"s?(?![a-z0-9])",
                     text):
            return True
    return False


def _project_kind(goal: str) -> str:
    low = (goal or "").lower()
    web = ("website", "web site", "webpage", "web page", "web app", "webapp",
           "html", "css", "javascript", "react", "vue", "svelte", "angular",
           "next.js", "nextjs", "landing", "portfolio", "frontend",
           "front-end", "ui", "dashboard", "game", "canvas", "browser",
           "responsive", "page", "site")
    py = ("python", "cli", "command line", "command-line", "terminal",
          "script", "api", "server", "flask", "fastapi", "django", "bot",
          "scraper", "library", "package", "pandas", "automation", "backend",
          "back-end", "parser", "compiler", "sqlite", "pytest")
    if _has_hint(low, web):
        return "web"
    if _has_hint(low, py):
        return "python"
    # Ordinary "build me a todo app / calculator / tool" defaults to a real
    # browser app; the user can ask for Python/CLI explicitly.
    return "web"


# ---------------------------------------------------------------------------
# Tool-call parsing (tolerant of fences, tiny models, multiple calls)
# ---------------------------------------------------------------------------

def _normal_tool(name) -> str:
    raw = str(name or "").strip()
    if raw.lower().startswith("mcp__"):
        # Direct MCP tool call: mcp__<server>__<tool> (case preserved).
        return "mcp__" + raw[5:]
    raw = raw.lower()
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    raw = raw.replace("-", "_").replace(" ", "_")
    return TOOL_ALIASES.get(raw, raw or "unknown")


_PLAIN_FILES = {"Makefile", "Dockerfile", "Procfile", "LICENSE", "Gemfile",
                "Rakefile", "Justfile", "README", "CHANGELOG"}


def _clean_map_rel(key) -> str:
    rel = str(key or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return ""
    return rel


def _looks_like_file_map(obj: dict) -> bool:
    if not obj:
        return False
    valid = 0
    for key, value in obj.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return False
        k = str(key).strip()
        if not k or k.startswith("/") or ".." in k.split("/"):
            continue
        if k not in _PLAIN_FILES and not (
                re.search(r"\.[A-Za-z0-9]{1,10}$", k) or "/" in k):
            return False
        valid += 1
    return valid > 0


def _coerce_args(args) -> dict:
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
        return {"command": args} if args.strip() else {}
    return {}


def _single_call(obj: dict) -> dict | None:
    if not isinstance(obj, dict):
        return None
    fn = obj.get("function")
    name = None
    args = None
    if isinstance(fn, dict):
        name = fn.get("name")
        args = fn.get("arguments", fn.get("args", fn.get("parameters")))
    elif "tool" in obj or "action" in obj or (
            "name" in obj and any(k in obj for k in
                                  ("args", "arguments", "parameters",
                                   "params", "input"))):
        name = obj.get("tool", obj.get("name", obj.get("action")))
        if isinstance(name, dict):
            args = name.get("args", name.get("arguments"))
            name = name.get("name")
        if args is None:
            args = obj.get("args", obj.get("arguments",
                           obj.get("parameters", obj.get("params",
                           obj.get("input")))))
        if args is None:
            args = {k: v for k, v in obj.items()
                    if k not in ("tool", "name", "action", "type", "id")}
    elif isinstance(fn, str) and ("args" in obj or "arguments" in obj):
        name = fn
        args = obj.get("args", obj.get("arguments"))
    if not isinstance(name, str) or not name.strip():
        return None
    tool = _normal_tool(name)
    if "tool" not in obj and "action" not in obj and "function" not in obj:
        # A bare {"name": "app", "version": 1} style object is not a call.
        if tool not in TOOL_NAMES:
            return None
    return {"tool": tool, "args": _coerce_args(args)}


def _calls_from_obj(obj) -> list[dict]:
    if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list):
        out: list[dict] = []
        for item in obj["tool_calls"]:
            if isinstance(item, dict):
                call = _single_call(item)
                if call:
                    out.append(call)
        return out
    if isinstance(obj, dict):
        call = _single_call(obj)
        if call:
            return [call]
        if _looks_like_file_map(obj):
            clean = {}
            for key, value in obj.items():
                rel = _clean_map_rel(key)
                if rel and isinstance(value, str):
                    clean[rel] = value
            if clean:
                return [{"tool": "write_files", "args": {"files": clean}}]
    return []


def parse_actions(text: str) -> list[dict]:
    """Extract tool calls from a model reply.

    Scans for JSON objects and ignores prose/fences around them. Also accepts
    a legacy {path: content} map as a batch of write_file calls.
    """
    s = (text or "").strip()
    if not s:
        return []
    decoder = json.JSONDecoder()
    out: list[dict] = []
    idx, n = 0, len(s)
    while idx < n:
        brace = s.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(s, brace)
        except Exception:
            idx = brace + 1
            continue
        idx = max(end, brace + 1)
        if isinstance(obj, dict):
            out.extend(_calls_from_obj(obj))
    return out


def describe_action(action: dict) -> str:
    tool = action.get("tool", "?")
    args = action.get("args") or {}
    if tool == "write_file":
        return f"write_file {args.get('path', '?')}"
    if tool == "write_files":
        return f"write {len(args.get('files') or {})} files"
    if tool in ("edit_file", "read_file"):
        return f"{tool} {args.get('path', '?')}"
    if tool == "list_files":
        return f"list_files {args.get('path', '') or '.'}"
    if tool == "search":
        return f"search {str(args.get('pattern', ''))[:60]!r}"
    if tool == "run_command":
        cmd = args.get("command", "")
        if isinstance(cmd, list):
            cmd = shlex.join([str(x) for x in cmd])
        return f"run_command: {str(cmd)[:100]}"
    if tool == "ask_user":
        q = str(_arg(args, "question", "text", "prompt", default="") or "").strip()
        return f"ask_user: {q[:80]}"
    if tool == "code_diagnostics":
        return f"code_diagnostics {args.get('path', '?')}"
    if tool in ("code_definition", "code_references", "code_hover", "code_rename"):
        return (f"{tool} {args.get('path', '?')} "
                f"at {args.get('line', '?')}:{args.get('character', '?')}")
    if tool == "code_symbols":
        return (f"code_symbols {args.get('path', '?')}"
                + (f" query={args.get('query')}" if args.get("query") else ""))
    if tool == "git_commit":
        return f"git_commit {str(args.get('message', ''))[:70]!r}"
    if tool == "git_branch":
        return f"git_branch {args.get('name', '')}".strip()
    if tool == "git_stage":
        return "git_stage " + ("all" if args.get("all") else ", ".join(args.get("paths") or []) or "?")
    if tool == "git_stash":
        return f"git_stash {args.get('action', 'push')}"
    if tool == "git_pr":
        return f"git_pr {str(args.get('title', ''))[:60]!r}".strip()
    if tool.startswith("git_"):
        return tool
    if tool == "mcp_servers":
        return "mcp_servers"
    if tool == "mcp_tools":
        return f"mcp_tools {args.get('server', args.get('name', '?'))}".strip()
    if tool == "mcp_call":
        return (f"mcp_call {args.get('server', '?')}/{args.get('tool', '?')}")
    if tool.startswith("mcp__"):
        parts = tool[5:].split("__", 1)
        if len(parts) == 2:
            return f"mcp_call {parts[0]}/{parts[1]}"
    if tool == "finish":
        return "finish"
    return str(tool)


# ---------------------------------------------------------------------------
# Workspace toolbox
# ---------------------------------------------------------------------------

def _arg(args: dict, *names, default=None):
    for name in names:
        if name in args and args[name] is not None:
            return args[name]
    return default


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "all")
    return bool(value)


def _resolve_rel(root: Path, raw: str) -> tuple[str, Path]:
    rel = str(raw or "").strip().strip("\"'").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if rel.startswith("/"):
        try:
            rel = str(Path(rel).resolve().relative_to(root.resolve()))
        except Exception:
            raise PermissionError(f"path is outside the workspace: {raw}")
    parts = Path(rel).parts
    if parts and parts[0] == root.name and len(parts) > 1:
        if not (root / rel).exists():
            rel = str(Path(*parts[1:]))
    resolved = (root / rel).resolve()
    base = root.resolve()
    if resolved != base and base not in resolved.parents:
        raise PermissionError(f"path escapes the workspace: {raw}")
    if resolved == base:
        return "", resolved
    return str(resolved.relative_to(base)), resolved


def _first_line(text: str, limit: int = 140) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line[:limit]


def _strip_ansi(text: str) -> str:
    return _ANSI.sub("", text or "")


def _snapshot(base: Path) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    try:
        paths = base.rglob("*")
    except OSError:
        return snap
    for p in paths:
        try:
            rel = p.relative_to(base)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if p.is_file():
                st = p.stat()
                snap[str(rel)] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
        if len(snap) > 3000:
            break
    return snap


class Control:
    """Cancellation + pause checks wired to TaskManager."""

    def __init__(self, tm, task):
        self.tm = tm
        self.task = task

    def cancelled(self) -> bool:
        try:
            if self.tm.is_cancelled(self.task.id):
                return True
        except Exception:
            pass
        return self.task.status == "cancelled"

    async def checkpoint(self) -> None:
        while True:
            if self.cancelled():
                raise AgentCancelled()
            paused = False
            try:
                paused = self.tm.is_paused(self.task.id)
            except Exception:
                paused = self.task.status == "paused"
            if not paused:
                if self.task.status == "paused":
                    self.task.status = "running"
                return
            await asyncio.sleep(0.2)


class ToolBox:
    def __init__(self, base: str, grant: str, control: Control):
        self.base = Path(base).resolve()
        self.grant = grant
        self.control = control
        self.changed: set[str] = set()
        self.commands_run = 0

    def _rel(self, raw) -> tuple[str, Path]:
        rel, path = _resolve_rel(self.base, str(raw or ""))
        if any(part == ".git" for part in Path(rel).parts):
            raise PermissionError("do not modify .git inside the workspace")
        return rel, path

    async def execute(self, action: dict) -> dict:
        raw_tool = str(action.get("tool") or "").strip()
        args = action.get("args") or {}
        direct: dict | None = None
        if raw_tool.lower().startswith("mcp__"):
            parts = raw_tool[5:].split("__", 1)
            if len(parts) == 2 and parts[0] and parts[1] and isinstance(args, dict):
                direct = {"server": parts[0], "tool": parts[1], "arguments": args}
        tool = "mcp_call" if direct is not None else TOOL_ALIASES.get(raw_tool, raw_tool)
        handlers = {
            "list_files": self._list_files,
            "read_file": self._read_file,
            "write_file": self._write_file,
            "write_files": self._write_files,
            "edit_file": self._edit_file,
            "run_command": self._run_command,
            "search": self._search,
            "code_diagnostics": self._code_diagnostics,
            "code_definition": self._code_definition,
            "code_references": self._code_references,
            "code_hover": self._code_hover,
            "code_symbols": self._code_symbols,
            "code_rename": self._code_rename,
            "git_status": self._git_status,
            "git_diff": self._git_diff,
            "git_log": self._git_log,
            "git_branch": self._git_branch,
            "git_stage": self._git_stage,
            "git_commit": self._git_commit,
            "git_stash": self._git_stash,
            "git_push": self._git_push,
            "git_pr": self._git_pr,
            "mcp_servers": self._mcp_servers,
            "mcp_tools": self._mcp_tools,
            "mcp_call": self._mcp_call,
        }
        fn = handlers.get(tool)
        if fn is None:
            return {"ok": False, "tool": tool,
                    "summary": f"unknown tool {tool!r}",
                    "text": (f"Unknown tool {tool!r}. Available tools: "
                             f"{', '.join(sorted(TOOL_NAMES))}.")}
        try:
            text = await fn(direct if direct is not None else args)
            return {"ok": True, "tool": tool, "text": text,
                    "summary": _first_line(text)}
        except AgentCancelled:
            raise
        except ToolError as exc:
            msg = str(exc)
            return {"ok": False, "tool": tool, "text": msg,
                    "summary": _first_line(msg)}
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "tool": tool, "text": msg,
                    "summary": msg[:140]}

    async def _list_files(self, args: dict) -> str:
        sub = str(args.get("path") or "").strip()
        rel_dir = ""
        root = self.base
        if sub and sub not in (".", "./", "/"):
            rel_dir, root = _resolve_rel(self.base, sub)
            if not root.is_dir():
                raise ToolError(f"Not a directory: {rel_dir}")
        try:
            depth = int(args.get("depth") or 3)
        except (TypeError, ValueError):
            depth = 3
        depth = max(1, min(depth, 6))
        entries = F.tree(str(root), depth=depth)
        if not entries:
            return f"Empty directory: {rel_dir or '.'}"
        lines = []
        for entry in entries[:260]:
            lines.append((rel_dir + "/" if rel_dir else "") + entry)
        if len(entries) > 260:
            lines.append(f"… ({len(entries) - 260} more entries omitted)")
        return "\n".join(lines)

    async def _read_file(self, args: dict) -> str:
        raw = _arg(args, "path", "file", "filename", default="")
        rel, path = self._rel(raw)
        if not rel:
            raise ToolError("read_file needs a file path.")
        if not path.exists():
            raise ToolError(f"File not found: {rel}. Use list_files to see what exists.")
        if path.is_dir():
            raise ToolError(f"{rel} is a directory. Use list_files.")
        data = path.read_bytes()[:MAX_FILE_BYTES]
        if b"\x00" in data[:4096]:
            raise ToolError(f"{rel} appears to be a binary file ({len(data)} bytes).")
        text = data.decode("utf-8", "replace")
        lines = text.splitlines()
        total = len(lines)
        try:
            start = int(_arg(args, "start", "start_line", "line", "offset", default=1) or 1)
        except (TypeError, ValueError):
            start = 1
        try:
            end = int(_arg(args, "end", "end_line", default=0) or 0)
        except (TypeError, ValueError):
            end = 0
        start = max(1, start)
        if end <= 0:
            end = min(total, start + 319)
        else:
            end = min(max(end, start), total)
        chunk = lines[start - 1:end]
        numbered = "\n".join(f"{i}: {line}" for i, line in enumerate(chunk, start))
        head = f"{rel} (lines {start}-{min(end, total)} of {total})"
        if len(numbered) > MAX_READ_CHARS:
            numbered = numbered[:MAX_READ_CHARS] + "\n… [truncated; read a smaller range]"
        tail = "\n… [more lines below; call read_file with start/end]" if end < total else ""
        return f"{head}\n{numbered}{tail}"

    def _write_one(self, raw_path, content) -> str:
        rel, path = self._rel(raw_path)
        if not rel:
            raise ValueError("write_file needs a non-empty relative path")
        if not isinstance(content, str):
            raise ValueError("write_file content must be a string")
        if len(content) > MAX_WRITE_CHARS:
            raise ValueError(f"content too large ({len(content)} chars; max {MAX_WRITE_CHARS})")
        existed = path.exists()
        msg = F.write(str(self.base), rel, content, self.grant)
        self.changed.add(rel)
        return (f"{'Overwrote' if existed else 'Wrote'} {rel} "
                f"({len(content):,} chars, {len(content.splitlines())} lines)")

    async def _write_file(self, args: dict) -> str:
        raw = _arg(args, "path", "file", "filename", default="")
        content = _arg(args, "content", "text", "code", "body", default=None)
        if content is None:
            raise ToolError("write_file needs a 'content' string.")
        return self._write_one(raw, content)

    async def _write_files(self, args: dict) -> str:
        mapping = _arg(args, "files", "contents", default={}) or {}
        if not isinstance(mapping, dict):
            raise ToolError("write_files needs an object mapping paths to contents.")
        if not mapping:
            raise ToolError("No files in map.")
        done = []
        for raw, content in mapping.items():
            done.append(self._write_one(raw, content))
        return "\n".join(done) or "No files in map."

    async def _edit_file(self, args: dict) -> str:
        raw = _arg(args, "path", "file", "filename", default="")
        rel, path = self._rel(raw)
        if not rel:
            raise ToolError("edit_file needs a file path.")
        if not path.exists():
            raise ToolError(f"File not found: {rel}. Use write_file to create it.")
        if path.is_dir():
            raise ToolError(f"{rel} is a directory, not a file.")
        text = path.read_text(encoding="utf-8", errors="replace")
        edits = _arg(args, "edits", default=None)
        pairs: list[tuple[str, str]] = []
        if isinstance(edits, list) and edits:
            for item in edits:
                if not isinstance(item, dict):
                    continue
                old = _arg(item, "old", "old_string", "find", "search", "from", default=None)
                new = _arg(item, "new", "new_string", "replace", "replacement", "to", default=None)
                if old is not None and new is not None:
                    pairs.append((str(old), str(new)))
        else:
            old = _arg(args, "old", "old_string", "old_text", "find", "search", "from", default=None)
            new = _arg(args, "new", "new_string", "new_text", "replace", "replacement", "to", default=None)
            if old is not None and new is not None:
                pairs.append((str(old), str(new)))
        if not pairs:
            raise ToolError("edit_file needs old and new strings (or an edits list).")
        replace_all = bool(_arg(args, "all", "replace_all", default=False))
        applied = 0
        for old, new in pairs:
            if old == "":
                raise ToolError("edit_file failed: old string is empty.")
            if old == new:
                raise ToolError("edit_file failed: old and new strings are identical.")
            count = text.count(old)
            if count == 0:
                raise ToolError(
                    f"edit_file failed: the old text was not found in {rel}. "
                    "Read the file first and copy the exact text.")
            if count > 1 and not replace_all:
                raise ToolError(
                    f"edit_file failed: the old text appears {count} times in {rel}. "
                    "Include more surrounding context, or set all=true.")
            text = text.replace(old, new) if replace_all else text.replace(old, new, 1)
            applied += count if replace_all else 1
        F.write(str(self.base), rel, text, self.grant)
        self.changed.add(rel)
        return f"Edited {rel} ({applied} replacement{'s' if applied != 1 else ''})."

    async def _search(self, args: dict) -> str:
        pattern = str(_arg(args, "pattern", "query", "text", "regex", default="") or "")
        if not pattern:
            raise ToolError("search needs a pattern.")
        sub = str(args.get("path", "") or "").strip()
        rel_dir = ""
        root = self.base
        if sub and sub not in (".", "./"):
            rel_dir, root = _resolve_rel(self.base, sub)
        flags = 0 if _arg(args, "case_sensitive", default=False) else re.I
        try:
            rx = re.compile(pattern, flags)
        except re.error:
            rx = re.compile(re.escape(pattern), flags)
        try:
            limit = min(max(int(_arg(args, "max_results", "limit", default=60) or 60), 1), 200)
        except (TypeError, ValueError):
            limit = 60
        out: list[str] = []
        for path in sorted(root.rglob("*")):
            if len(out) >= limit:
                break
            try:
                rel_parts = path.relative_to(root).parts
                if any(part in SKIP_DIRS for part in rel_parts):
                    continue
                if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                    continue
                data = path.read_bytes()
                if b"\x00" in data[:2048]:
                    continue
                text = data.decode("utf-8", "replace")
            except OSError:
                continue
            display = ((rel_dir + "/") if rel_dir else "") + str(path.relative_to(root))
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    out.append(f"{display}:{lineno}: {line.strip()[:200]}")
                    if len(out) >= limit:
                        break
        return "\n".join(out) if out else f"No matches for {pattern!r}."

    # ---- language-server code intelligence (LSP over stdio) ----

    def _ci_file(self, args: dict) -> tuple[str, Path]:
        raw = _arg(args, "path", "file", "filename", default="")
        if not str(raw or "").strip():
            raise ToolError("This code intelligence tool needs a file path.")
        rel, path = self._rel(raw)
        if not rel or path.is_dir():
            raise ToolError(f"{rel or raw} is not a source file.")
        if not path.exists():
            raise ToolError(f"File not found: {rel}. Use list_files first.")
        return rel, path

    def _ci_pos(self, args: dict) -> tuple[int, int]:
        line = _arg(args, "line", "line_number", default=None)
        char = _arg(args, "character", "column", "col", "char", default=None)
        if line is None or char is None:
            raise ToolError("This code intelligence tool needs 1-based line and character/column.")
        try:
            ln, ch = int(line), int(char)
        except (TypeError, ValueError):
            raise ToolError("line and character/column must be integers (1-based).")
        if ln < 1 or ch < 1:
            raise ToolError("line and character/column are 1-based and must be >= 1.")
        return ln, ch

    @staticmethod
    def _ci_hint(exc: Exception) -> str:
        return str(exc)

    async def _code_diagnostics(self, args: dict) -> str:
        from .. import codeintel
        rel, path = self._ci_file(args)
        try:
            res = await codeintel.diagnostics(path, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        lines = [f"{res.get('server')} diagnostics for {rel}: "
                 f"{res.get('errors', 0)} error(s), {res.get('warnings', 0)} warning(s), "
                 f"{res.get('count', 0)} total"]
        if not res.get("received"):
            lines.append("(The server did not publish diagnostics before the wait ended.)")
        for d in (res.get("diagnostics") or [])[:80]:
            rng = d.get("range") or {}
            start = rng.get("start") or {}
            loc = f"{start.get('line', '?')}:{start.get('character', '?')}"
            code = f" [{d.get('source') or ''}{' ' + d.get('code') if d.get('code') else ''}]"
            lines.append(f"{rel}:{loc}: {d.get('severity_name')}: {d.get('message')}{code}")
        if not res.get("diagnostics"):
            lines.append("No diagnostics reported.")
        return "\n".join(lines)

    async def _code_symbols(self, args: dict) -> str:
        from .. import codeintel
        rel, path = self._ci_file(args)
        query = str(_arg(args, "query", "name", "symbol", default="") or "").strip()
        workspace = str(_arg(args, "workspace", "scope", default="") or "").lower() in (
            "1", "true", "yes", "workspace", "project")
        try:
            if query or workspace:
                res = await codeintel.workspace_symbols(query, path, self.base)
            else:
                res = await codeintel.document_symbols(path, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        syms = res.get("symbols") or []
        scope = f"matching {query!r}" if query else ("in workspace" if workspace else f"in {rel}")
        if not syms:
            return f"No symbols returned {scope}."
        lines = [f"{res.get('server')} symbols {scope} ({len(syms)}):"]
        for sym in syms[:150]:
            rng = sym.get("range") or {}
            start = rng.get("start") or {}
            where = sym.get("relative") or rel
            pos = f"{where}:{start.get('line', '?')}" if start else where
            bits = [f"{sym.get('kind_name') or sym.get('kind')}", sym.get("name") or ""]
            if sym.get("container"):
                bits.append(f"in {sym['container']}")
            if sym.get("detail"):
                bits.append(f"— {str(sym['detail'])[:120]}")
            lines.append(f"  {pos}: " + " ".join(b for b in bits if b))
        return "\n".join(lines)

    @staticmethod
    def _fmt_locations(res: dict) -> str:
        locs = res.get("locations") or []
        if not locs:
            return f"No {res.get('server')} locations found."
        lines = [f"{res.get('server')} locations ({len(locs)}):"]
        for loc in locs[:60]:
            rng = loc.get("range") or {}
            start = rng.get("start") or {}
            where = loc.get("relative") or loc.get("path") or loc.get("uri") or "?"
            pos = f":{start.get('line', '?')}:{start.get('character', '?')}" if start else ""
            lines.append(f"  {where}{pos}")
        return "\n".join(lines)

    async def _code_definition(self, args: dict) -> str:
        from .. import codeintel
        rel, path = self._ci_file(args)
        ln, ch = self._ci_pos(args)
        try:
            res = await codeintel.definition(path, ln, ch, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        return f"Definition from {rel}:{ln}:{ch}\n" + self._fmt_locations(res)

    async def _code_references(self, args: dict) -> str:
        from .. import codeintel
        rel, path = self._ci_file(args)
        ln, ch = self._ci_pos(args)
        try:
            res = await codeintel.references(path, ln, ch, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        return f"References at {rel}:{ln}:{ch}\n" + self._fmt_locations(res)

    async def _code_hover(self, args: dict) -> str:
        from .. import codeintel
        rel, path = self._ci_file(args)
        ln, ch = self._ci_pos(args)
        try:
            res = await codeintel.hover(path, ln, ch, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        body = (res.get("text") or "").strip()
        return f"{res.get('server')} hover at {rel}:{ln}:{ch}\n" + (
            body[:6000] if body else "(no hover information)")

    async def _code_rename(self, args: dict) -> str:
        from .. import codeintel
        new_name = str(_arg(args, "new_name", "new", "name", default="") or "").strip()
        if not new_name:
            raise ToolError("code_rename needs a new_name.")
        if not policy.is_granted(self.grant):
            raise PermissionError("code_rename needs a live workspace write grant.")
        rel, path = self._ci_file(args)
        ln, ch = self._ci_pos(args)
        try:
            plan = await codeintel.rename(path, ln, ch, new_name, self.base)
        except (codeintel.ServerUnavailable, codeintel.CodeIntelError) as exc:
            raise ToolError(self._ci_hint(exc))
        for change in plan.get("changes") or []:
            ch_rel, _ = self._rel(change.get("path") or "")
            if not ch_rel:
                raise ToolError("The language server returned an edit outside the workspace.")
        try:
            applied = codeintel.apply_workspace_edit(plan, self.base)
        except (PermissionError, codeintel.CodeIntelError) as exc:
            raise ToolError(str(exc))
        for change in plan.get("changes") or []:
            r = change.get("relative")
            if r:
                self.changed.add(r)
        files = applied.get("files", 0)
        edits = applied.get("edits", 0)
        return (f"Renamed symbol to {new_name!r}: {edits} edit(s) in {files} file(s) "
                f"using {plan.get('server')}.")

    # ---- deep git workflows inside the workspace repo ----

    @staticmethod
    def _fmt_git_status(st: dict) -> str:
        branch = st.get("branch") or "(detached HEAD)"
        head = f"repo {st.get('root')} · branch {branch}"
        if st.get("upstream"):
            head += (f" → {st['upstream']} (+{st.get('ahead', 0)} "
                     f"ahead / -{st.get('behind', 0)} behind)")
        lines = [head]
        h = st.get("head") or {}
        if h:
            lines.append(f"last commit: {h.get('short')} {h.get('subject')} "
                         f"— {h.get('author')}, {h.get('date')}")
        if st.get("clean"):
            lines.append("working tree clean")
        for label, key in (("staged", "staged"), ("unstaged", "unstaged"),
                           ("conflicted", "conflicted")):
            items = st.get(key) or []
            if not items:
                continue
            lines.append(f"{label} ({len(items)}):")
            for e in items[:40]:
                extra = f" (from {e['orig_path']})" if e.get("orig_path") else ""
                lines.append(f"  {e.get('status', '?')} {e.get('path')}{extra}")
            if len(items) > 40:
                lines.append(f"  … {len(items) - 40} more")
        untracked = st.get("untracked") or []
        if untracked:
            lines.append(f"untracked ({len(untracked)}):")
            for path in untracked[:40]:
                lines.append(f"  ? {path}")
            if len(untracked) > 40:
                lines.append(f"  … {len(untracked) - 40} more")
        stashes = st.get("stashes") or []
        if stashes:
            lines.append(f"stashes ({len(stashes)}):")
            for item in stashes[:10]:
                lines.append(f"  {item.get('ref')}: {item.get('subject')}")
        return "\n".join(lines)

    async def _git_status(self, args: dict) -> str:
        from ..tools import git as git_tools
        try:
            res = await git_tools.status(self.base, allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        return self._fmt_git_status(res)

    async def _git_diff(self, args: dict) -> str:
        from ..tools import git as git_tools
        staged = _truthy(_arg(args, "staged", "cached", default=False))
        ref = str(_arg(args, "ref", "revision", default="") or "")
        path = str(_arg(args, "path", "file", default="") or "")
        try:
            res = await git_tools.diff(self.base, staged=staged, ref=ref, path=path,
                                       allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        if res.get("empty"):
            which = "staged" if staged else "working tree"
            return f"No {which} diff" + (f" for {path}" if path else "") + "."
        if res.get("truncated"):
            return res["text"] + "\n(diff truncated; narrow the path for the rest)"
        return res.get("text") or "(no diff)"

    async def _git_log(self, args: dict) -> str:
        from ..tools import git as git_tools
        limit = _arg(args, "limit", "count", default=20)
        path = str(_arg(args, "path", "file", default="") or "")
        ref = str(_arg(args, "ref", "revision", default="HEAD") or "HEAD")
        try:
            res = await git_tools.log(self.base, limit=limit, path=path, ref=ref,
                                      allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        commits = res.get("commits") or []
        if not commits:
            return f"No commits found on {ref}."
        lines = [f"git log ({len(commits)} on {ref}):"]
        for c in commits:
            refs = f" ({c['refs']})" if c.get("refs") else ""
            lines.append(f"  {c.get('short')} {c.get('date', '')[:10]} "
                         f"{c.get('author')}: {c.get('subject')}{refs}")
        return "\n".join(lines)

    async def _git_branch(self, args: dict) -> str:
        from ..tools import git as git_tools
        name = str(_arg(args, "name", "branch", default="") or "").strip()
        if name:
            checkout = _truthy(_arg(args, "checkout", "switch", default=True)) if _arg(
                args, "checkout", "switch", default=None) is not None else True
            start = str(_arg(args, "start_point", "start", "from", default="") or "")
            try:
                res = await git_tools.branch_create(
                    self.base, name, checkout=checkout, start_point=start,
                    token=self.grant, allowed_roots=[self.base])
            except (git_tools.GitError, PermissionError) as exc:
                raise ToolError(str(exc))
            return res.get("message", "Branch created.")
        try:
            res = await git_tools.branches(self.base, allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        lines = [f"current branch: {res.get('current') or '(detached HEAD)'}"]
        for b in res.get("locals") or []:
            mark = "*" if b.get("current") else " "
            up = f" → {b['upstream']}" if b.get("upstream") else ""
            lines.append(f"  {mark} {b['name']}{up}  {b.get('oid', '')} {b.get('subject', '')[:70]}")
        remotes = res.get("remotes") or []
        if remotes:
            lines.append("remote branches:")
            for b in remotes[:25]:
                lines.append(f"    {b['name']}  {b.get('oid', '')} {b.get('subject', '')[:60]}")
        return "\n".join(lines)

    async def _git_stage(self, args: dict) -> str:
        from ..tools import git as git_tools
        all_flag = _truthy(_arg(args, "all", "stage_all", default=False))
        paths = _arg(args, "paths", "files", "path", default=None)
        if isinstance(paths, str):
            paths = [paths] if paths.strip() else []
        try:
            res = await git_tools.stage(
                self.base, paths=paths, all=all_flag, token=self.grant,
                allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        st = res.get("status") or {}
        staged = st.get("staged") or []
        if not staged:
            return res.get("message", "Staged.") + "\nNothing staged."
        return res.get("message", "Staged.") + "\nStaged files:\n" + "\n".join(
            f"  {e.get('status', '?')} {e.get('path')}" for e in staged[:40])

    async def _git_commit(self, args: dict) -> str:
        from ..tools import git as git_tools
        message = str(_arg(args, "message", "msg", "summary", default="") or "")
        stage_all = _truthy(_arg(args, "stage_all", "all", default=False))
        amend = _truthy(_arg(args, "amend", default=False))
        try:
            res = await git_tools.commit(
                self.base, message, token=self.grant, stage_all=stage_all,
                amend=amend, allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        st = res.get("status") or {}
        tail = "Working tree clean." if st.get("clean") else (
            f"Still changed: {len(st.get('staged') or [])} staged, "
            f"{len(st.get('unstaged') or [])} unstaged, {len(st.get('untracked') or [])} untracked.")
        return f"{res.get('message', 'Committed.')}\n{tail}"

    async def _git_stash(self, args: dict) -> str:
        from ..tools import git as git_tools
        action = str(_arg(args, "action", "stash_action", default="push") or "push").lower()
        if action in ("list", "ls"):
            try:
                res = await git_tools.stashes(self.base, allowed_roots=[self.base])
            except (git_tools.GitError, PermissionError) as exc:
                raise ToolError(str(exc))
            items = res.get("stashes") or []
            if not items:
                return "No stashes."
            return "Stashes:\n" + "\n".join(
                f"  {s['ref']}: {s['subject']} ({s['date'][:10]})" for s in items)
        message = str(_arg(args, "message", "msg", default="") or "")
        index = _arg(args, "index", "n", default=0)
        include = _truthy(_arg(args, "include_untracked", "untracked", "u", default=False))
        try:
            res = await git_tools.stash(
                self.base, action=action, message=message, index=index,
                include_untracked=include, token=self.grant,
                allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        return res.get("message", "Stash done.")

    async def _git_push(self, args: dict) -> str:
        from ..tools import git as git_tools
        remote = str(_arg(args, "remote", default="origin") or "origin")
        branch = str(_arg(args, "branch", default="") or "")
        set_up = _truthy(_arg(args, "set_upstream", "upstream", "u", default=False))
        try:
            res = await git_tools.push(
                self.base, remote=remote, branch=branch, set_upstream=set_up,
                token=self.grant, allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        out = (res.get("output") or "")[-1200:]
        return res.get("message", "Pushed.") + (f"\n{out}" if out else "")

    async def _git_pr(self, args: dict) -> str:
        from ..tools import git as git_tools
        title = str(_arg(args, "title", default="") or "").strip()
        if _truthy(_arg(args, "list", default=False)) or not title:
            state = str(_arg(args, "state", default="open") or "open")
            limit = _arg(args, "limit", default=10)
            try:
                res = await git_tools.pr_list(self.base, limit=limit, state=state,
                                              allowed_roots=[self.base])
            except (git_tools.GitError, PermissionError) as exc:
                raise ToolError(str(exc))
            prs = res.get("prs") or []
            if not prs:
                return f"No {state} pull requests."
            return f"Pull requests ({len(prs)}):\n" + "\n".join(
                f"  #{p['number']} [{p['state']}] {p['title']} ({p['head']} → {p['base']}) {p['url']}"
                for p in prs)
        body = str(_arg(args, "body", "description", default="") or "")
        base = str(_arg(args, "base", "base_branch", default="") or "")
        head = str(_arg(args, "head", default="") or "")
        draft = _truthy(_arg(args, "draft", default=False))
        try:
            res = await git_tools.pr_create(
                self.base, title=title, body=body, base_branch=base, head=head,
                draft=draft, token=self.grant, allowed_roots=[self.base])
        except (git_tools.GitError, PermissionError) as exc:
            raise ToolError(str(exc))
        return res.get("message", "Pull request created.")

    @staticmethod
    def _blocked(cmd: str) -> str:
        for pattern in _BLOCKED_COMMANDS:
            if pattern.search(cmd):
                return pattern.pattern
        return ""

    async def _run_command(self, args: dict) -> str:
        from ..permissions import isolation as _iso
        if _iso.is_readonly():
            # Same bar as files.write: no exec at all in readonly mode.
            raise ToolError(
                "Commands are blocked by the readonly isolation profile. "
                "Change it in Settings → General → Isolation to re-enable builds.")
        raw = _arg(args, "command", "cmd", "script", "shell", default="")
        if isinstance(raw, list):
            cmd = shlex.join([str(x) for x in raw])
        else:
            cmd = str(raw or "").strip()
        if not cmd:
            raise ToolError("run_command needs a command string.")
        blocked = self._blocked(cmd)
        if blocked:
            policy.log("terminal", f"{cmd} (blocked inside build)", policy.SENSITIVE, granted=False)
            raise ToolError(
                "Command blocked for safety inside the build workspace "
                f"(matched {blocked!r}). Use normal project commands only.")
        try:
            timeout = int(_arg(args, "timeout", default=60) or 60)
        except (TypeError, ValueError):
            timeout = 60
        timeout = max(5, min(timeout, 180))
        policy.log("terminal", f"{cmd} → build workspace", policy.CONFIRM)
        started = time.monotonic()
        activity.record("exec", f"$ {cmd}", detail="running (coding workspace)…",
                        ok=None)
        self.commands_run += 1
        env = _iso.scrubbed_env() if _iso.is_strict() else dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["NO_COLOR"] = "1"
        env["CI"] = env.get("CI") or "1"
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, cwd=str(self.base), env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True)
        except Exception as exc:
            raise ToolError(f"Could not start command: {exc}")
        comm = asyncio.create_task(proc.communicate())
        deadline = time.monotonic() + timeout
        try:
            while not comm.done():
                if self.control.cancelled():
                    await self._kill(proc)
                    comm.cancel()
                    raise AgentCancelled()
                if time.monotonic() > deadline:
                    await self._kill(proc)
                    try:
                        out, err = await asyncio.wait_for(comm, timeout=2)
                    except Exception:
                        comm.cancel()
                        out, err = b"", b""
                    tail = _clip(_strip_ansi(
                        (out or b"").decode("utf-8", "replace") + "\n" +
                        (err or b"").decode("utf-8", "replace")), 4000)
                    activity.record("exec", f"$ {cmd}",
                                    detail=f"timed out after {timeout}s",
                                    ok=False, output=tail[:1200])
                    raise ToolError(
                        f"Command timed out after {timeout}s: {cmd}\n"
                        f"Output so far:\n{tail or '(none)'}")
                await asyncio.sleep(0.08)
            out, err = await comm
        except AgentCancelled:
            if proc.returncode is None:
                await self._kill(proc)
            comm.cancel()
            raise
        rc = proc.returncode if proc.returncode is not None else -1
        stdout = _strip_ansi((out or b"").decode("utf-8", "replace"))
        stderr = _strip_ansi((err or b"").decode("utf-8", "replace"))
        elapsed = time.monotonic() - started
        preview = (stdout.strip() + ("\n" + stderr.strip() if stderr.strip() else "")).strip()
        activity.record("exec", f"$ {cmd}",
                        detail=f"exit {rc} · {elapsed:.1f}s · coding workspace",
                        ok=rc == 0, output=preview[:1200])
        parts = [f"exit code: {rc}"]
        if stdout.strip():
            parts.append("stdout:\n" + stdout.strip())
        if stderr.strip():
            parts.append("stderr:\n" + stderr.strip())
        if not stdout.strip() and not stderr.strip():
            parts.append("(no output)")
        return _clip("\n".join(parts), 9000, tail=3500)

    @staticmethod
    async def _kill(proc) -> None:
        try:
            if proc.returncode is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _mcp_timeout(args: dict) -> float | None:
        if not isinstance(args, dict) or "timeout" not in args:
            return None
        try:
            value = float(args.get("timeout"))
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        return max(0.1, min(value, 120.0))

    async def _mcp_servers(self, args: dict) -> str:
        from ..mcp import manager as mcp_manager
        servers = mcp_manager.list_servers()
        if not servers:
            return ("No MCP servers are configured. Add one in Mitsu's "
                    "MCP servers card or install a plugin that provides servers.")
        lines = []
        for s in servers:
            state = "enabled" if s.get("enabled") else "disabled"
            target = s.get("command") or s.get("url") or ""
            if s.get("args"):
                target = (target + " " + " ".join(str(a) for a in s["args"])).strip()
            extra = f" · {target[:160]}" if target else ""
            lines.append(
                f"- {s['name']} [{s['transport']}, {state}, {s.get('source', 'user')}"
                f"{', connected' if s.get('connected') else ''}]{extra}")
        return "MCP servers:\n" + "\n".join(lines)

    async def _mcp_tools(self, args: dict) -> str:
        from ..mcp import manager as mcp_manager
        from ..mcp.client import McpError
        from ..mcp.config import McpConfigError
        server = str(_arg(args, "server", "server_name", "name", default="") or "").strip()
        if not server:
            raise ToolError(
                "mcp_tools needs a 'server' name. Call mcp_servers first to list them.")
        try:
            tools = await mcp_manager.list_tools(server, timeout=self._mcp_timeout(args))
        except (McpError, McpConfigError, PermissionError) as exc:
            raise ToolError(str(exc))
        if not tools:
            return f"MCP server {server} exposes no tools."
        lines = [f"MCP server {server}: {len(tools)} tool(s)"]
        for t in tools:
            schema = t.get("inputSchema") or {}
            props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            required = schema.get("required") if isinstance(schema.get("required"), list) else []
            sig_parts = []
            for pname in list(props):
                sig_parts.append(str(pname) + ("*" if pname in required else ""))
            hints = []
            if t.get("readOnlyHint"):
                hints.append("read-only")
            if t.get("destructiveHint"):
                hints.append("destructive")
            hint_text = f" [{' | '.join(hints)}]" if hints else ""
            desc = " ".join(str(t.get("description") or "").split())[:240]
            lines.append(f"- {t['name']}({', '.join(sig_parts)}){hint_text}"
                         + (f": {desc}" if desc else ""))
            if props:
                try:
                    lines.append("  schema: " + json.dumps(props, ensure_ascii=False)[:400])
                except Exception:
                    pass
        return _clip("\n".join(lines), 7000, tail=2000)

    async def _mcp_call(self, args: dict) -> str:
        from ..mcp import manager as mcp_manager
        from ..mcp.client import McpError
        from ..mcp.config import McpConfigError
        if not self.grant or not policy.is_granted(self.grant):
            raise ToolError(
                "Calling an MCP tool needs the task's live approval grant.")
        server = str(_arg(args, "server", "server_name", "name", default="") or "").strip()
        tool = str(_arg(args, "tool", "tool_name", default="") or "").strip()
        if not server or not tool:
            raise ToolError("mcp_call needs both 'server' and 'tool'.")
        raw_args = _arg(args, "arguments", "args", "input", "params", default={})
        if raw_args is None:
            raw_args = {}
        if isinstance(raw_args, str):
            text = raw_args.strip()
            if not text:
                raw_args = {}
            else:
                try:
                    raw_args = json.loads(text)
                except Exception as exc:
                    raise ToolError(f"mcp_call arguments are not valid JSON: {exc}")
        if not isinstance(raw_args, dict):
            raise ToolError("mcp_call 'arguments' must be a JSON object.")
        try:
            result = await mcp_manager.call_tool(
                server, tool, raw_args, self.grant,
                timeout=self._mcp_timeout(args))
        except PermissionError as exc:
            raise ToolError(str(exc))
        except (McpError, McpConfigError) as exc:
            raise ToolError(str(exc))
        except Exception as exc:
            raise ToolError(f"MCP call failed: {exc}")
        if not result.get("ok"):
            raise ToolError(
                f"MCP tool {server}/{tool} reported an error: {result.get('text')}")
        return f"[mcp {server}/{tool}]\n{result.get('text') or '(no output)'}"


# ---------------------------------------------------------------------------
# Independent verification before accepting "finish"
# ---------------------------------------------------------------------------

async def verify_workspace(base: str, toolbox: ToolBox, kind: str,
                           initial_snapshot: dict, starter_index: str = "") -> tuple[list[str], list[str]]:
    root = Path(base).resolve()
    problems: list[str] = []
    checks: list[str] = []

    current = _snapshot(root)
    if not toolbox.changed and current == initial_snapshot:
        problems.append("No project files were created or modified, so nothing was built.")

    py_files: list[Path] = []
    js_files: list[Path] = []
    html_files: list[Path] = []
    for path in sorted(root.rglob("*")):
        try:
            rel = path.relative_to(root)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        suffix = path.suffix.lower()
        if suffix == ".py":
            py_files.append(path)
        elif suffix in (".js", ".mjs", ".cjs"):
            js_files.append(path)
        elif suffix in (".html", ".htm"):
            html_files.append(path)

    for path in py_files[:250]:
        rel = str(path.relative_to(root))
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            compile(text, rel, "exec")
        except SyntaxError as exc:
            problems.append(f"Python syntax error in {rel}:{exc.lineno}: {exc.msg}")
        except Exception as exc:
            problems.append(f"Could not compile {rel}: {exc}")
    if py_files:
        checks.append(f"python syntax × {min(len(py_files), 250)}")
        if kind == "python" and not any(
                p.read_text(encoding="utf-8", errors="replace").strip()
                for p in py_files[:50] if p.name != "__init__.py"):
            problems.append("Python project has no non-empty Python module yet.")

    if js_files:
        node = shutil.which("node")
        if node:
            for path in js_files[:75]:
                rel = str(path.relative_to(root))
                try:
                    content = path.read_bytes()
                    proc = await asyncio.create_subprocess_exec(
                        node, "--input-type=module", "--check",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE)
                    out, err = await asyncio.wait_for(proc.communicate(content), timeout=12)
                    if proc.returncode not in (0, None):
                        err_text = _strip_ansi((err or b"").decode("utf-8", "replace"))
                        first = "\n".join(err_text.strip().splitlines()[:4])
                        problems.append(f"JavaScript syntax error in {rel}: {first[:400]}")
                except asyncio.TimeoutError:
                    problems.append(f"JavaScript check timed out for {rel}")
                except Exception as exc:
                    problems.append(f"Could not check {rel}: {exc}")
            checks.append(f"node --check × {min(len(js_files), 75)}")
        else:
            checks.append("node unavailable; skipped JS syntax check")

    if kind == "web":
        index = root / "index.html"
        if not html_files:
            problems.append("Web project has no HTML file (expected index.html).")
        elif index.exists() and starter_index and \
                index.read_text(encoding="utf-8", errors="replace") == starter_index:
            problems.append("index.html is still the empty starter placeholder.")
        elif index.exists():
            checks.append("web index.html present")

    return problems, checks


# ---------------------------------------------------------------------------
# Agent session
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are Mitsu's autonomous coding agent. You build complete, working software in a real folder on the user's machine, one tool call at a time, until the goal is fully done and verified.

Workspace (all relative paths are inside this folder): {base}
Goal: {goal}
Project type: {kind}

Reply with EXACTLY ONE JSON object per turn and nothing else (no prose, no markdown). It must be one tool call:
{{"tool": "list_files", "args": {{"path": "", "depth": 3}}}}
{{"tool": "read_file", "args": {{"path": "app.py", "start": 1, "end": 200}}}}
{{"tool": "write_file", "args": {{"path": "app.py", "content": "full file content here"}}}}
{{"tool": "edit_file", "args": {{"path": "app.py", "old": "exact existing text", "new": "replacement text"}}}}
{{"tool": "search", "args": {{"pattern": "regex or text", "path": ""}}}}
{{"tool": "ask_user", "args": {{"question": "one clear question", "options": ["option A", "option B"], "why": "what depends on it"}}}}
{{"tool": "code_diagnostics", "args": {{"path": "app.py"}}}}
{{"tool": "code_symbols", "args": {{"path": "app.py", "query": ""}}}}
{{"tool": "code_definition", "args": {{"path": "app.py", "line": 12, "character": 5}}}}
{{"tool": "code_references", "args": {{"path": "app.py", "line": 12, "character": 5}}}}
{{"tool": "code_hover", "args": {{"path": "app.py", "line": 12, "character": 5}}}}
{{"tool": "code_rename", "args": {{"path": "app.py", "line": 12, "character": 5, "new_name": "better_name"}}}}
{{"tool": "git_status", "args": {{}}}}
{{"tool": "git_diff", "args": {{"staged": false, "path": ""}}}}
{{"tool": "git_log", "args": {{"limit": 10}}}}
{{"tool": "git_branch", "args": {{"name": "feature/login"}}}}
{{"tool": "git_stage", "args": {{"paths": ["app.py"]}}}}
{{"tool": "git_commit", "args": {{"message": "Add the feature", "stage_all": false}}}}
{{"tool": "git_stash", "args": {{"action": "list"}}}}
{{"tool": "git_push", "args": {{"remote": "origin", "branch": "", "set_upstream": false}}}}
{{"tool": "git_pr", "args": {{"title": "Add feature", "body": "", "base": "", "draft": false}}}}
{{"tool": "mcp_servers", "args": {{}}}}
{{"tool": "mcp_tools", "args": {{"server": "filesystem"}}}}
{{"tool": "mcp_call", "args": {{"server": "filesystem", "tool": "read_file", "arguments": {{"path": "README.md"}}}}}}
{{"tool": "run_command", "args": {{"command": "python3 -m pytest -q", "timeout": 60}}}}
{{"tool": "finish", "args": {{"summary": "what was built and how it was verified"}}}}

Rules:
1. Start by inspecting the workspace with list_files (and read_file for any existing code you will change). Do not assume files exist.
1b. If the goal is genuinely ambiguous in a way that changes what you build (a required choice, an existing file with multiple possible targets, missing credentials/detail), call ask_user once with a short, specific question and optional choices. The user's answer comes back as an observation and you continue. Do not use ask_user for choices you can reasonably decide yourself, and never ask more than two questions in a row.
2. Build the FULL goal with real, complete, runnable code — implement every feature, real logic, clean styling/UX, error handling, and a README. Never leave placeholders, stubs, TODOs, or "..." in code.
3. Use write_file for new files or full rewrites; its content must be the COMPLETE file. Use edit_file for small targeted changes to existing files (old text must match exactly).
4. You can run any safe project command inside the workspace (tests, linters, `python3`, `node`, `npm test`, etc.). You cannot use sudo or destructive system commands.
5. After writing code, VERIFY it with run_command (syntax checks, tests, run/import checks, or a build). Read errors and fix them before finishing. For web projects, check that the JS has no syntax errors with `node --check` and the HTML/CSS/JS fit together.
5b. When the workspace has a language server, use code_diagnostics, code_symbols, code_definition, code_references, code_hover, and code_rename for real editor-grade intelligence before and after edits (positions are 1-based line:character). If no language server is installed for the file type, the tool reports the install hint; fall back to compiler/interpreter checks and text search rather than retrying it.
5c. If the workspace is a git repository, use git_status, git_diff, and git_log to inspect changes before committing. Stage and commit only work you intend to save, use a clear commit message, never commit secrets or generated junk, and only push or open a pull request when the goal asks for it. Git runs inside this workspace repo and all mutating git tools use this task's existing approval.
5d. When the goal needs a capability from a configured MCP server, call mcp_servers to see the servers, mcp_tools for that server's real tool names and schemas, then mcp_call with a JSON "arguments" object (or call a tool directly as mcp__<server>__<tool> with its arguments). MCP calls run with this task's approval grant and are audited. Never invent an MCP server or tool that mcp_servers/mcp_tools did not show.
6. Keep each file focused and reasonably sized; split big projects into multiple modules rather than one giant file.
7. Work efficiently: write complete files rather than re-writing the same file repeatedly. You have at most {max_steps} model turns.
8. Call finish ONLY when the goal is complete and checks pass. The finish summary must be honest: mention what works and how it was tested (and anything still broken, if unavoidable).
"""

FORMAT_REMINDER = (
    "Your last reply was not a valid tool call. Reply with ONLY ONE JSON object, "
    "for example: {\"tool\": \"list_files\", \"args\": {\"path\": \"\", \"depth\": 3}}. "
    "No prose, no markdown fences.")


class CoderSession:
    def __init__(self, goal: str, dest: str, profile, mem, tm, provider: str,
                 model: str, on_event=None, *, kind: str = "web",
                 base: str = "", grant: str = "", in_place: bool = False,
                 max_steps: int | None = None):
        self.goal = goal
        self.dest = dest
        self.profile = profile
        self.mem = mem
        self.tm = tm
        self.provider = provider
        self.model = model
        self.on_event = on_event
        self.kind = kind
        self.base = base
        self.grant = grant
        self.in_place = in_place
        self.box: ToolBox | None = None
        self.max_steps = max(8, min(int(max_steps or os.environ.get("MITSU_AGENT_MAX_STEPS") or MAX_STEPS_DEFAULT), 120))

    async def emit(self, kind: str, text: str) -> None:
        if self.on_event:
            try:
                await self.on_event({"type": "activity", "task": self.task.id,
                                     "kind": kind, "text": text})
            except Exception:
                pass

    def _trim(self, history: list[ChatMessage], budget: int) -> None:
        total = sum(len(m.content or "") for m in history)
        while total > budget and len(history) > 4:
            # Keep system prompt (0) and original goal (1); drop oldest
            # assistant+observation pair.
            removed = history.pop(2)
            total -= len(removed.content or "")
            if len(history) > 3 and history[2].role == "user":
                removed = history.pop(2)
                total -= len(removed.content or "")

    @staticmethod
    def _is_ollama(name: str) -> bool:
        try:
            from ..providers.registry import configured_providers
            cfg = configured_providers().get(name) or {}
            return cfg.get("kind", name) == "ollama"
        except Exception:
            return name == "ollama"

    async def _chat(self, history: list[ChatMessage]) -> tuple[str, str, str]:
        from .pipeline import _fallback_pairs, _transient
        active = (self.provider, self.model)
        attempts: list[tuple[str, str]] = [active]
        seen = {active}
        for pair in _fallback_pairs(*active):
            if pair not in seen and all(pair):
                seen.add(pair)
                attempts.append(pair)
        last_exc: Exception | None = None
        for idx, (prov, mod) in enumerate(attempts):
            local = self._is_ollama(prov)
            kw = {"max_tokens": 4096 if local else 8192, "temperature": 0.15}
            if local:
                kw["num_ctx"] = int(os.environ.get("MITSU_AGENT_NUM_CTX") or 16384)
            for retry in range(2):
                try:
                    result = await asyncio.wait_for(
                        get_provider(prov).chat(history, mod, **kw),
                        timeout=300 if local else 120)
                    text = (result.text or "").strip()
                    if not text:
                        raise RuntimeError("provider returned an empty reply")
                    if (prov, mod) != (self.provider, self.model):
                        self.task.logs.append(
                            f"[fallback] {self.provider}/{self.model} failed; now using {prov}/{mod}")
                        await self.emit("fallback", f"Using fallback model {prov}/{mod}")
                        self.provider, self.model = prov, mod
                        self.task.model = f"{prov}/{mod}"
                    return text, prov, mod
                except asyncio.CancelledError:
                    raise AgentCancelled()
                except Exception as exc:
                    last_exc = exc
                    # Retry the same pair once for transient errors, then
                    # move through alternate models/providers.
                    if retry == 0 and idx == 0 and _transient(exc):
                        await asyncio.sleep(1.0)
                        continue
                    break
        raise RuntimeError(f"all models failed: {last_exc}")

    async def _chat_cancellable(self, history: list[ChatMessage],
                                control: "Control") -> tuple[str, str, str]:
        """Ask the model while watching for cancellation every 150 ms."""
        job = asyncio.create_task(self._chat(history))
        try:
            while not job.done():
                if control.cancelled():
                    job.cancel()
                    try:
                        await job
                    except BaseException:
                        pass
                    raise AgentCancelled()
                await asyncio.sleep(0.15)
            return await job
        except asyncio.CancelledError:
            if not job.done():
                job.cancel()
            raise AgentCancelled()

    async def _ask_user(self, args: dict, control: "Control") -> tuple[str, str]:
        """Pause the loop on a clarifying question and wait for the answer."""
        from . import questions as _q
        question = str(_arg(args, "question", "text", "prompt", "message",
                            default="") or "").strip()
        if not question:
            raise ToolError("ask_user needs a non-empty 'question'.")
        options = _arg(args, "options", "choices", default=None)
        why = str(_arg(args, "why", "context", "reason", default="") or "").strip()
        qpub, fut = _q.create_coder(question, options, why, task_id=self.task.id)
        self.task.logs.append(f"[question] {question[:220]}")
        await self.emit("question", f"Waiting for your answer: {question[:150]}")
        if self.on_event:
            try:
                await self.on_event({"type": "question", "task": self.task.id, **qpub})
            except Exception:
                pass
        while True:
            if control.cancelled():
                _q.cancel_coder(qpub["id"])
                raise AgentCancelled()
            if fut.done():
                answer = fut.result()
                break
            await asyncio.sleep(0.15)
        if answer is None:
            return qpub["id"], ("The user did not answer (question cancelled). "
                                "Continue with a sensible default or explain "
                                "what you need.")
        return qpub["id"], f"User answered: {str(answer).strip()}"

    async def run(self) -> str:
        base = Path(self.base).resolve()
        control = Control(self.tm, self.task)
        box = ToolBox(str(base), self.grant, control)
        self.box = box
        from . import live as _live
        _live.register(self.task.id, self)
        initial = _snapshot(base)
        starter_index = ""
        index_path = base / "index.html"
        if index_path.exists():
            try:
                starter_index = index_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                starter_index = ""

        system = SYSTEM_PROMPT.format(base=str(base), goal=self.goal,
                                      kind=self.kind, max_steps=self.max_steps)
        history = [
            ChatMessage("system", system),
            ChatMessage("user",
                        f"Goal: {self.goal}\n"
                        f"Workspace: {base}\n"
                        f"Project type: {self.kind}\n"
                        f"Existing files:\n{_clip(chr(10).join(F.tree(str(base), 4)), 3000)}\n\n"
                        "Start now. Reply with your first tool call as one JSON object."),
        ]
        budget = 28000 if self._is_ollama(self.provider) else 120000
        step = 0
        verify_rounds = 0
        format_misses = 0
        final_summary = ""
        completed = False
        failed = False
        self.task.status = "running"

        try:
            while step < self.max_steps:
                await control.checkpoint()
                self.task.status = "running"
                step += 1
                self.task.progress = min(0.88, 0.04 + 0.84 * (step / self.max_steps))
                await self.emit("thinking", f"Step {step}/{self.max_steps} · thinking with {self.provider}/{self.model}")
                text, prov, mod = await self._chat_cancellable(history, control)
                await control.checkpoint()
                await self.emit("thinking", f"Step {step}/{self.max_steps} · {self.provider}/{self.model} answered")
                actions = parse_actions(text)
                if not actions:
                    prose = (text or "").strip()
                    if (prose and box.changed
                            and not prose.startswith(("{", "```", "["))):
                        # Once real files exist, plain prose is an attempted
                        # finish; the verification gate below decides if it
                        # stands.
                        actions = [{"tool": "finish", "args": {"summary": prose[:4000]}}]
                    else:
                        format_misses += 1
                        history.append(ChatMessage("assistant", _clip(prose, 2000) or "(empty)"))
                        history.append(ChatMessage("user", FORMAT_REMINDER))
                        self._trim(history, budget)
                        self.task.logs.append(f"[step {step}] invalid tool call; asked for JSON")
                        await self.emit("tool", f"Step {step} · waiting for a valid tool call")
                        if format_misses >= 3:
                            final_summary = ("The model did not return a valid tool call "
                                             "after three prompts.")
                            failed = True
                            break
                        continue
                format_misses = 0
                history.append(ChatMessage("assistant", text))
                # If the model emitted several calls at once, run them in order.
                for action in actions[:10]:
                    await control.checkpoint()
                    tool = action.get("tool")
                    args = action.get("args") or {}
                    if tool == "finish":
                        summary = str(_arg(args, "summary", "message", "text",
                                           "result", "response", default="") or "").strip()
                        summary = summary[:4000] or "Agent finished."
                        await self.emit("verify", "Verifying the project before finishing…")
                        problems, checks = await verify_workspace(
                            str(base), box, self.kind, initial, starter_index)
                        if not problems:
                            self.task.logs.append(
                                f"[verify] OK ({', '.join(checks) or 'no extra checks'})")
                            self.task.logs.append(f"[done] {summary}")
                            final_summary = summary
                            completed = True
                            break
                        self.task.logs.append("[verify] " + "; ".join(problems)[:1200])
                        await self.emit("verify", f"Verification found {len(problems)} issue(s) — fixing")
                        if verify_rounds >= 2 or step >= self.max_steps:
                            final_summary = ("Finished with verification errors:\n- "
                                             + "\n- ".join(problems)
                                             + "\n\nAgent summary: " + summary)
                            failed = True
                            break
                        verify_rounds += 1
                        history.append(ChatMessage(
                            "user",
                            "VERIFICATION FAILED before finishing:\n- "
                            + "\n- ".join(problems)
                            + "\n\nFix these problems using tools, verify, then call "
                              "finish again. Reply with one JSON tool call."))
                        self._trim(history, budget)
                        break

                    if tool == "ask_user":
                        try:
                            _qid, observation = await self._ask_user(args, control)
                        except ToolError as exc:
                            observation = f"error: {exc}"
                        await self.emit("thinking", f"Step {step} · continuing with your answer")
                        history.append(ChatMessage(
                            "user", f"OBSERVATION from ask_user:\n{observation}"))
                        self._trim(history, budget)
                        await control.checkpoint()
                        continue

                    await self.emit("tool", f"Step {step} · {describe_action(action)}")
                    result = await box.execute(action)
                    if tool == "write_files":
                        tool = "write_file"
                    obs = _clip(result.get("text") or "", MAX_OBS_CHARS)
                    status_word = "ok" if result.get("ok") else "error"
                    self.task.logs.append(
                        f"[step {step} · {tool}] {result.get('summary') or _first_line(obs)}")
                    await self.emit(
                        "tool",
                        f"Step {step} · {tool} {'✓' if result.get('ok') else '✗'} "
                        f"{_first_line(result.get('summary') or obs, 110)}")
                    history.append(ChatMessage(
                        "user",
                        f"OBSERVATION from {tool} ({status_word}):\n{obs}"))
                    self._trim(history, budget)
                    await control.checkpoint()
                if completed or failed:
                    break
            if not completed and not failed:
                self.task.logs.append(
                    f"[limit] reached {self.max_steps} steps without finish")
                await self.emit("verify", "Step limit reached — checking what exists…")
                problems, checks = await verify_workspace(
                    str(base), box, self.kind, initial, starter_index)
                if not problems and box.changed:
                    self.task.logs.append(
                        f"[verify] OK at step limit ({', '.join(checks) or 'no extra checks'})")
                    final_summary = (f"Reached the {self.max_steps}-step limit before the "
                                     "agent called finish, but the project exists and "
                                     "passed syntax checks.")
                    completed = True
                else:
                    final_summary = (f"Stopped at the {self.max_steps}-step limit before "
                                     "the goal was finished."
                                     + ("\nVerification: " + "; ".join(problems) if problems else ""))
                    failed = True

        except AgentCancelled:
            _live.unregister(self.task.id, self)
            self.task.status = "cancelled"
            self.task.ended = time.time()
            self.task.output = "Cancelled by the user."
            self.task.logs.append("[cancelled] stopped by user")
            from . import questions as _q
            _q.cancel_for_task(self.task.id)
            await self.emit("done", "Build cancelled.")
            return "cancelled"
        except Exception as exc:
            _live.unregister(self.task.id, self)
            self.task.status = "failed"
            self.task.ended = time.time()
            self.task.output = f"Build failed: {type(exc).__name__}: {exc}"
            self.task.logs.append(f"[failed] {type(exc).__name__}: {exc}")
            await self.emit("done", f"Build failed: {exc}")
            return "failed"

        _live.unregister(self.task.id, self)

        self.task.ended = time.time()
        if completed:
            self.task.status = "completed"
            self.task.progress = 1.0
            self.task.output = final_summary
            try:
                if self.mem is not None:
                    self.mem.remember_long(
                        f"Built {self.goal[:90]} in {base} ({len(box.changed)} files changed)")
            except Exception:
                pass
            await self.emit("done", f"Build complete — {final_summary[:180]}")
            return "completed"
        self.task.status = "failed"
        self.task.output = final_summary or "Build failed."
        await self.emit("done", f"Build did not finish — {_first_line(self.task.output, 160)}")
        return "failed"

    task = None  # set by build_project before run()


async def run_session(session: CoderSession, task) -> str:
    session.task = task
    return await session.run()
