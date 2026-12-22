"""Minimal, real Language Server Protocol client over stdio.

Speaks JSON-RPC 2.0 with Content-Length framing, initializes a server, keeps
one full-text document version in sync, collects publishDiagnostics
notifications, and exposes async request methods used by service.py. No
third-party LSP client library is required.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import installer as _installer


class CodeIntelError(RuntimeError):
    """Language server failed to start or returned an error."""


class ServerUnavailable(CodeIntelError):
    """No language server is installed for this file type."""


@dataclass(frozen=True)
class ServerSpec:
    key: str
    label: str
    languages: dict[str, str]
    candidates: tuple[tuple[str, ...], ...]
    install: str


# Extension -> LSP languageId. Keep the list explicit so unknown binaries
# and data files are never sent to a language server.
LANGUAGE_IDS: dict[str, str] = {
    ".py": "python", ".pyi": "python", ".pyw": "python",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascriptreact",
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hh": "cpp",
    ".hpp": "cpp", ".hxx": "cpp",
    ".rs": "rust", ".go": "go", ".java": "java", ".kt": "kotlin",
    ".rb": "ruby", ".php": "php", ".lua": "lua",
    ".sh": "shellscript", ".bash": "shellscript", ".zsh": "shellscript",
    ".json": "json", ".jsonc": "jsonc",
    ".yaml": "yaml", ".yml": "yaml",
    ".html": "html", ".htm": "html",
    ".css": "css", ".scss": "scss", ".less": "less",
    ".md": "markdown", ".markdown": "markdown",
    ".sql": "sql", ".swift": "swift", ".cs": "csharp",
}

SERVER_SPECS: tuple[ServerSpec, ...] = (
    ServerSpec(
        "python", "Python",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "python"},
        (("pyright-langserver", "--stdio"),
         ("basedpyright-langserver", "--stdio"),
         ("pylsp",),
         ("jedi-language-server",),
         ("ruff", "server")),
        "pip install pyright  (or pip install python-lsp-server)",
    ),
    ServerSpec(
        "typescript", "JavaScript / TypeScript",
        {e: lid for e, lid in LANGUAGE_IDS.items()
         if lid in ("typescript", "typescriptreact", "javascript", "javascriptreact")},
        (("typescript-language-server", "--stdio"),
         ("vtsls", "--stdio")),
        "npm install -g typescript-language-server typescript",
    ),
    ServerSpec(
        "c-cpp", "C / C++",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid in ("c", "cpp")},
        (("clangd",),),
        "install clangd (e.g. sudo pacman -S clang)",
    ),
    ServerSpec(
        "rust", "Rust",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "rust"},
        (("rust-analyzer",),),
        "rustup component add rust-analyzer",
    ),
    ServerSpec(
        "go", "Go",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "go"},
        (("gopls",),),
        "go install golang.org/x/tools/gopls@latest",
    ),
    ServerSpec(
        "json", "JSON",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid in ("json", "jsonc")},
        (("vscode-json-language-server", "--stdio"),),
        "npm install -g vscode-langservers-extracted",
    ),
    ServerSpec(
        "yaml", "YAML",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "yaml"},
        (("yaml-language-server", "--stdio"),),
        "npm install -g yaml-language-server",
    ),
    ServerSpec(
        "shell", "Shell",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "shellscript"},
        (("bash-language-server", "start"),),
        "npm install -g bash-language-server",
    ),
    ServerSpec(
        "html", "HTML",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "html"},
        (("vscode-html-language-server", "--stdio"),),
        "npm install -g vscode-langservers-extracted",
    ),
    ServerSpec(
        "css", "CSS",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid in ("css", "scss", "less")},
        (("vscode-css-language-server", "--stdio"),),
        "npm install -g vscode-langservers-extracted",
    ),
    ServerSpec(
        "lua", "Lua",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "lua"},
        (("lua-language-server",),),
        "install lua-language-server",
    ),
    ServerSpec(
        "ruby", "Ruby",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "ruby"},
        (("solargraph", "stdio"),),
        "gem install solargraph",
    ),
    ServerSpec(
        "php", "PHP",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "php"},
        (("intelephense", "--stdio"),),
        "npm install -g intelephense",
    ),
    ServerSpec(
        "java", "Java",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid in ("java", "kotlin")},
        (("jdtls",),),
        "install jdtls (Eclipse JDT language server)",
    ),
    ServerSpec(
        "markdown", "Markdown",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "markdown"},
        (("marksman", "server"),),
        "install marksman",
    ),
    ServerSpec(
        "sql", "SQL",
        {e: lid for e, lid in LANGUAGE_IDS.items() if lid == "sql"},
        (("sqls",),),
        "go install github.com/sqls-server/sqls@latest",
    ),
)

_SPEC_BY_KEY = {s.key: s for s in SERVER_SPECS}
_SPEC_BY_EXT: dict[str, ServerSpec] = {}
for _spec in SERVER_SPECS:
    for _ext in _spec.languages:
        _SPEC_BY_EXT.setdefault(_ext, _spec)

SYMBOL_KINDS = {
    1: "File", 2: "Module", 3: "Namespace", 4: "Package", 5: "Class",
    6: "Method", 7: "Property", 8: "Field", 9: "Constructor", 10: "Enum",
    11: "Interface", 12: "Function", 13: "Variable", 14: "Constant",
    15: "String", 16: "Number", 17: "Boolean", 18: "Array", 19: "Object",
    20: "Key", 21: "Null", 22: "EnumMember", 23: "Struct", 24: "Event",
    25: "Operator", 26: "TypeParameter",
}
SEVERITY_NAMES = {1: "error", 2: "warning", 3: "information", 4: "hint"}


def language_for_path(path: str | Path) -> str:
    """Return the LSP languageId for a file path, or '' if unsupported."""
    return LANGUAGE_IDS.get(Path(path).suffix.lower(), "")


def _which(name: str) -> str | None:
    if os.sep in name or (os.altsep and os.altsep in name):
        return name if Path(name).exists() else None
    return shutil.which(name)


def _override_command(spec: ServerSpec) -> tuple[str, ...] | None:
    env = "MITSU_LSP_" + spec.key.upper().replace("-", "_")
    raw = (os.environ.get(env) or "").strip()
    if not raw:
        return None
    try:
        parts = tuple(shlex.split(raw))
    except ValueError as exc:
        raise CodeIntelError(f"{env} is not a valid command: {exc}") from exc
    return parts or None


def detect_servers() -> list[dict]:
    """Report every known language server: chosen command, availability, hint."""
    out: list[dict] = []
    for spec in SERVER_SPECS:
        chosen: str = ""
        resolved: str | None = None
        source = ""
        try:
            override = _override_command(spec)
        except CodeIntelError as exc:
            override = None
            chosen = f"invalid override: {exc}"
        if override:
            first = _which(override[0])
            if first:
                resolved = first
                chosen = " ".join([first, *override[1:]])
                source = "env"
        managed_path = ""
        if not resolved:
            for cand in _installer.managed_candidates(spec):
                found = _which(cand[0])
                if found:
                    resolved = found
                    chosen = " ".join([found, *cand[1:]])
                    source = "managed"
                    managed_path = found
                    break
        if not resolved:
            for cand in spec.candidates:
                found = _which(cand[0])
                if found:
                    resolved = found
                    chosen = " ".join([found, *cand[1:]])
                    source = "path"
                    break
        out.append({
            "key": spec.key,
            "label": spec.label,
            "available": bool(resolved),
            "command": chosen,
            "source": source,
            "managed": bool(managed_path),
            "managed_path": managed_path,
            "auto_installable": _installer.installable(spec.key),
            "install_via": _installer.install_hint(spec.key),
            "extensions": sorted(spec.languages),
            "install": spec.install,
        })
    return out


@dataclass
class ResolvedServer:
    spec: ServerSpec
    command: list[str]
    language_id: str

    @property
    def key(self) -> str:
        return self.spec.key


def resolve_server(path: str | Path) -> ResolvedServer:
    suffix = Path(path).suffix.lower()
    language_id = LANGUAGE_IDS.get(suffix, "")
    if not language_id:
        raise ServerUnavailable(
            f"No language server mapping for {suffix or 'this file type'}. "
            "Supported: " + ", ".join(sorted(set(LANGUAGE_IDS.values()))))
    spec = _SPEC_BY_EXT.get(suffix)
    if spec is None:
        raise ServerUnavailable(f"No language server spec for {suffix}")
    override = _override_command(spec)
    if override:
        found = _which(override[0])
        if found:
            return ResolvedServer(spec, [found, *override[1:]], language_id)
        env = "MITSU_LSP_" + spec.key.upper().replace("-", "_")
        raise ServerUnavailable(
            f"{env} points to {override[0]!r}, which was not found.")
    # Mitsu-managed (auto-installed) servers win over PATH: deterministic,
    # and exactly the copy the user approved installing.
    for cand in _installer.managed_candidates(spec):
        found = _which(cand[0])
        if found:
            return ResolvedServer(spec, [found, *cand[1:]], language_id)
    for cand in spec.candidates:
        found = _which(cand[0])
        if found:
            return ResolvedServer(spec, [found, *cand[1:]], language_id)
    hint = f"No {spec.label} language server found. Install one: {spec.install}"
    if _installer.installable(spec.key):
        hint += (" Mitsu can also install it user-locally (no sudo) from "
                 "the Code intelligence panel → Install.")
    raise ServerUnavailable(hint)


def uri_for(path: str | Path) -> str:
    return Path(path).resolve().as_uri()


def path_for(uri: str) -> str:
    from urllib.parse import unquote, urlparse
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        return str(Path(unquote(parsed.path)))
    return uri


def pos0(line: int, character: int) -> dict:
    """Public positions are 1-based; LSP positions are 0-based."""
    return {"line": max(0, int(line) - 1), "character": max(0, int(character) - 1)}


def range_public(rng: dict | None) -> dict:
    rng = rng or {}
    start = rng.get("start") or {}
    end = rng.get("end") or {}
    return {
        "start": {"line": int(start.get("line", 0)) + 1,
                  "character": int(start.get("character", 0)) + 1},
        "end": {"line": int(end.get("line", 0)) + 1,
                "character": int(end.get("character", 0)) + 1},
    }


class _TransportError(Exception):
    pass


class LspClient:
    """One live language server process bound to a workspace root."""

    def __init__(self, command: list[str], root: str, spec: ServerSpec,
                 language_id: str = "", startup_timeout: float = 25.0):
        self.command = list(command)
        self.root = str(Path(root).resolve())
        self.spec = spec
        self.default_language = language_id
        self.startup_timeout = startup_timeout
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._docs: dict[str, tuple[int, str]] = {}
        self._diag: dict[str, list[dict]] = {}
        self._diag_waiters: dict[str, list[asyncio.Future]] = {}
        self._messages: list[dict] = []
        self._stderr_tail = ""
        self.capabilities: dict = {}
        self.alive = False

    async def start(self) -> None:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.command, cwd=self.root,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024)
        except Exception as exc:
            raise CodeIntelError(
                f"Could not start {self.spec.label} language server "
                f"({self.command[0]}): {exc}") from exc
        self.alive = True
        self._reader_task = asyncio.create_task(self._reader())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            result = await self.request("initialize", {
                "processId": os.getpid(),
                "clientInfo": {"name": "Mitsu", "version": "1"},
                "rootPath": self.root,
                "rootUri": uri_for(self.root),
                "workspaceFolders": [{"uri": uri_for(self.root), "name": Path(self.root).name}],
                "capabilities": {
                    "workspace": {
                        "workspaceFolders": True,
                        "configuration": False,
                        "applyEdit": False,
                        "symbol": {"symbolKind": {"valueSet": list(range(1, 27))}},
                    },
                    "textDocument": {
                        "synchronization": {"didSave": True, "dynamicRegistration": False},
                        "publishDiagnostics": {"relatedInformation": True},
                        "definition": {"linkSupport": True},
                        "references": {},
                        "hover": {"contentFormat": ["markdown", "plaintext"]},
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                        "rename": {"prepareSupport": False},
                        "completion": {"completionItem": {"snippetSupport": False}},
                    },
                },
                "initializationOptions": {},
            }, timeout=self.startup_timeout)
            self.capabilities = (result or {}).get("capabilities") or {}
            await self.notify("initialized", {})
        except Exception as exc:
            await self.close()
            raise CodeIntelError(
                f"{self.spec.label} language server failed to initialize: {exc}"
                + (f" — {self._stderr_tail[-300:]}" if self._stderr_tail else "")
            ) from exc

    async def _drain_stderr(self) -> None:
        if not self.proc or not self.proc.stderr:
            return
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                chunk = await self.proc.stderr.read(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                while total > 8192 and chunks:
                    total -= len(chunks.pop(0))
        except Exception:
            pass
        self._stderr_tail = b"".join(chunks).decode("utf-8", "replace")

    async def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        stream = self.proc.stdout
        try:
            while True:
                headers: dict[str, str] = {}
                while True:
                    line = await stream.readline()
                    if not line:
                        raise EOFError("language server closed stdout")
                    if line in (b"\r\n", b"\n"):
                        break
                    try:
                        text = line.decode("utf-8", "replace").strip()
                    except Exception:
                        continue
                    if ":" in text:
                        k, v = text.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                try:
                    length = int(headers.get("content-length", "0"))
                except ValueError:
                    length = 0
                if length <= 0:
                    continue
                raw = await stream.readexactly(length)
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue
                await self._dispatch(msg)
        except (EOFError, asyncio.CancelledError, ConnectionError):
            pass
        except Exception:
            pass
        finally:
            self.alive = False
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(CodeIntelError(
                        "language server stopped unexpectedly"
                        + (f": {self._stderr_tail[-200:]}" if self._stderr_tail else "")))
            self._pending.clear()
            for waiters in self._diag_waiters.values():
                for fut in waiters:
                    if not fut.done():
                        fut.set_result(False)
            self._diag_waiters.clear()

    async def _dispatch(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        method = msg.get("method")
        if "id" in msg and method is None:
            fut = self._pending.pop(int(msg["id"]), None)
            if fut is None or fut.done():
                return
            if "error" in msg:
                err = msg.get("error") or {}
                fut.set_exception(CodeIntelError(
                    f"{err.get('message') or 'LSP error'} (code {err.get('code')})"))
            else:
                fut.set_result(msg.get("result"))
            return
        if method == "textDocument/publishDiagnostics":
            params = msg.get("params") or {}
            uri = str(params.get("uri") or "")
            items = params.get("diagnostics") or []
            self._diag[uri] = items if isinstance(items, list) else []
            for fut in self._diag_waiters.pop(uri, []):
                if not fut.done():
                    fut.set_result(True)
            return
        if "id" in msg and method:
            # Server-to-client request. Answer benign capability probes.
            result: Any = None
            if method == "workspace/configuration":
                items = (msg.get("params") or {}).get("items") or []
                result = [None for _ in items]
            elif method == "workspace/applyEdit":
                result = {"applied": False, "failureReason": "Mitsu applies edits itself"}
            elif method == "window/workDoneProgress/create":
                result = None
            # Everything else (registerCapability, workDoneProgress, etc.)
            # is acknowledged with null.
            await self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
            return
        if method:
            self._messages.append(msg)
            if len(self._messages) > 200:
                self._messages = self._messages[-100:]

    async def _send(self, payload: dict) -> None:
        if not self.proc or not self.proc.stdin or not self.alive:
            raise CodeIntelError(
                "language server is not running"
                + (f": {self._stderr_tail[-200:]}" if self._stderr_tail else ""))
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        async with self._write_lock:
            try:
                self.proc.stdin.write(frame)
                await self.proc.stdin.drain()
            except Exception as exc:
                raise CodeIntelError(f"could not write to language server: {exc}") from exc

    async def request(self, method: str, params: Any, timeout: float = 20.0) -> Any:
        if not self.alive and method != "initialize":
            raise CodeIntelError("language server is not running")
        self._next_id += 1
        rid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                              "params": params})
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(rid, None)
            raise CodeIntelError(
                f"{self.spec.label} server timed out on {method} after {timeout:g}s") from exc
        except CodeIntelError:
            self._pending.pop(rid, None)
            raise
        except Exception as exc:
            self._pending.pop(rid, None)
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise CodeIntelError(f"{method} failed: {exc}") from exc

    async def notify(self, method: str, params: Any) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def prepare(self, path: str | Path) -> tuple[Path, str]:
        """Open/sync a file and return (resolved path, uri)."""
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            raise CodeIntelError(f"File not found: {p}")
        try:
            size = p.stat().st_size
        except OSError as exc:
            raise CodeIntelError(f"Cannot read {p}: {exc}") from exc
        if size > 800_000:
            raise CodeIntelError(f"{p} is too large for code intelligence ({size:,} bytes)")
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise CodeIntelError(f"{p} isn't UTF-8 text") from exc
        except OSError as exc:
            raise CodeIntelError(f"Cannot read {p}: {exc}") from exc
        if "\x00" in text[:2048]:
            raise CodeIntelError(f"{p} looks like a binary file")
        uri = uri_for(p)
        suffix = p.suffix.lower()
        lang = self.spec.languages.get(suffix) or self.default_language or "plaintext"
        prev = self._docs.get(uri)
        if prev is None:
            version = 1
            await self.notify("textDocument/didOpen", {
                "textDocument": {"uri": uri, "languageId": lang,
                                 "version": version, "text": text}})
            self._docs[uri] = (version, text)
        elif prev[1] != text:
            version = prev[0] + 1
            await self.notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}]})
            self._docs[uri] = (version, text)
            # Diagnostics cached for the previous revision are stale until
            # the server publishes a fresh set for this change.
            self._diag.pop(uri, None)
        return p, uri

    async def diagnostics(self, path: str | Path, wait: float = 2.0) -> list[dict]:
        p = Path(path).expanduser().resolve()
        uri = uri_for(p)
        prev = self._docs.get(uri)
        unchanged = False
        if prev is not None and p.is_file():
            try:
                unchanged = p.read_text(encoding="utf-8") == prev[1]
            except Exception:
                unchanged = False
        if unchanged and uri in self._diag:
            return list(self._diag.get(uri) or [])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._diag_waiters.setdefault(uri, []).append(fut)
        try:
            await self.prepare(p)
            if unchanged and uri not in self._diag:
                # Server opened this doc before our waiter existed or chose
                # not to publish; a no-op change nudges it to publish.
                version, text = self._docs[uri]
                await self.notify("textDocument/didChange", {
                    "textDocument": {"uri": uri, "version": version + 1},
                    "contentChanges": [{"text": text}]})
                self._docs[uri] = (version + 1, text)
            await asyncio.wait_for(fut, timeout=wait)
        except asyncio.TimeoutError:
            pass
        finally:
            waiters = self._diag_waiters.get(uri) or []
            if fut in waiters:
                waiters.remove(fut)
            if not waiters:
                self._diag_waiters.pop(uri, None)
        return list(self._diag.get(uri) or [])

    async def diagnostics_received(self, uri: str) -> bool:
        return uri in self._diag

    async def request_on_doc(self, method: str, path: str | Path, params_extra: dict | None = None,
                             timeout: float = 20.0) -> Any:
        p, uri = await self.prepare(path)
        params = {"textDocument": {"uri": uri}}
        if params_extra:
            params.update(params_extra)
        return await self.request(method, params, timeout=timeout)

    async def close(self) -> None:
        was_alive = self.alive
        self.alive = False
        proc = self.proc
        if was_alive and proc and proc.returncode is None:
            try:
                # Send shutdown/exit on the pipe directly; `_send` checks alive.
                rid = self._next_id + 1
                payload = {"jsonrpc": "2.0", "id": rid, "method": "shutdown", "params": None}
                body = json.dumps(payload).encode("utf-8")
                frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
                assert proc.stdin
                proc.stdin.write(frame)
                await proc.stdin.drain()
                await asyncio.sleep(0.05)
                exit_body = json.dumps({"jsonrpc": "2.0", "method": "exit",
                                        "params": None}).encode("utf-8")
                exit_frame = f"Content-Length: {len(exit_body)}\r\n\r\n".encode("ascii") + exit_body
                proc.stdin.write(exit_frame)
                await proc.stdin.drain()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except Exception:
                    pass
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None
        self.proc = None

    def stderr_tail(self) -> str:
        return self._stderr_tail[-2000:]
