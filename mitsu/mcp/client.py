"""Real Model Context Protocol (MCP) client for Mitsu.

No third-party MCP SDK is required. The client speaks the JSON-RPC 2.0
protocol directly over the two transports MCP defines for local tools:

* ``stdio`` — newline-delimited JSON messages to a child process;
* ``streamable http`` — JSON or SSE responses over POST.

The client covers initialization, the initialized notification, paginated
``tools/list``, ``tools/call``, resources, and prompts. Nothing is cached
here; lifecycle and approvals belong to :mod:`mitsu.mcp.manager`.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections import deque
from typing import Any

import httpx

PROTOCOL_VERSION = "2024-11-05"
MAX_MESSAGE_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARS = 12_000


class McpError(RuntimeError):
    """A readable MCP protocol, transport, or tool failure."""


def _version() -> str:
    try:
        from .. import __version__
        return __version__
    except Exception:
        return "0"


def clip_text(text: str, limit: int = MAX_TEXT_CHARS, tail: int = 2500) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    head = max(limit - tail, 0)
    return (text[:head] + f"\n… [omitted {len(text) - limit:,} chars] …\n"
            + text[-tail:])


def _rpc_error_text(err: Any) -> str:
    if isinstance(err, dict):
        code = err.get("code")
        message = err.get("message") or "unknown MCP error"
        data = err.get("data")
        out = f"MCP error {code}: {message}" if code is not None else f"MCP error: {message}"
        if data not in (None, "", {}):
            try:
                out += f" ({json.dumps(data)[:300]})"
            except Exception:
                out += f" ({str(data)[:300]})"
        return out
    return f"MCP error: {err}"


def _jsonrpc_reply(payload: dict) -> tuple[bool, Any]:
    """Return (is_error, result_or_error) for a JSON-RPC response object."""
    if not isinstance(payload, dict):
        return True, "MCP server sent a non-object JSON-RPC reply"
    if "error" in payload and payload["error"] is not None:
        return True, _rpc_error_text(payload["error"])
    return False, payload.get("result")


def _pick_sse_message(text: str, want_id: Any) -> dict | None:
    """Extract the JSON-RPC reply from an SSE stream body."""
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    candidates: list[dict] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw or raw == "[DONE]":
            return
        try:
            decoded = json.loads(raw)
        except Exception:
            return
        items = decoded if isinstance(decoded, list) else [decoded]
        for item in items:
            if isinstance(item, dict) and ("result" in item or "error" in item):
                candidates.append(item)

    for line in body.split("\n"):
        if not line.strip():
            flush()
            continue
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)
    flush()
    if want_id is not None:
        for item in candidates:
            if item.get("id") == want_id:
                return item
    return candidates[0] if candidates else None


class StdioTransport:
    """Newline-delimited JSON-RPC over a child process's stdio."""

    def __init__(self, command: str, args: list[str] | tuple[str, ...] = (),
                 env: dict[str, str] | None = None, cwd: str = "",
                 label: str = "server"):
        self.command = str(command)
        self.args = [str(a) for a in args]
        self.env = dict(env or {})
        self.cwd = str(cwd or "")
        self.label = label
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr: deque[str] = deque(maxlen=40)
        self._pending: dict[Any, asyncio.Future] = {}
        self._next_id = 1
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._started = False

    def set_protocol_version(self, version: str) -> None:
        # stdio has no version header; kept for transport parity.
        return None

    def stderr_tail(self, lines: int = 6) -> str:
        return " | ".join(list(self._stderr)[-lines:])[:700]

    async def start(self) -> None:
        if self._started and self._proc is not None and self._proc.returncode is None:
            return
        self._closed = False
        env = os.environ.copy()
        env.update(self.env)
        env.setdefault("PYTHONUNBUFFERED", "1")
        kwargs: dict[str, Any] = {}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        try:
            self._proc = await asyncio.create_subprocess_exec(
                self.command, *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd or None, env=env, limit=MAX_MESSAGE_BYTES,
                **kwargs)
        except FileNotFoundError as exc:
            raise McpError(f"MCP server command not found: {self.command}") from exc
        except OSError as exc:
            raise McpError(
                f"Could not start MCP server {self.label!r} ({self.command}): {exc}") from exc
        self._started = True
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._stderr_loop())

    async def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self._stderr.append(text[:400])
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    def _fail_pending(self, message: str) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                with contextlib.suppress(Exception):
                    fut.set_exception(McpError(message))

    async def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    # Servers sometimes print startup banners; ignore non-JSON.
                    continue
                if isinstance(msg, dict):
                    await self._handle_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(f"MCP connection to {self.label!r} failed: {exc}")
        finally:
            rc = proc.returncode
            tail = self.stderr_tail()
            detail = f"MCP server {self.label!r} closed"
            if rc is not None:
                detail += f" (exit {rc})"
            if tail:
                detail += f": {tail}"
            self._fail_pending(detail)

    async def _handle_message(self, msg: dict) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            fut = self._pending.pop(msg.get("id"), None)
            if fut is not None and not fut.done():
                ok, value = _jsonrpc_reply(msg)
                if ok:
                    with contextlib.suppress(Exception):
                        fut.set_exception(McpError(str(value)))
                else:
                    with contextlib.suppress(Exception):
                        fut.set_result(value if value is not None else {})
            return
        if "id" in msg and "method" in msg:
            # Server-initiated request: answer clearly instead of hanging it.
            with contextlib.suppress(Exception):
                await self._write({
                    "jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32601,
                              "message": f"Mitsu does not implement {msg.get('method')}."},
                })
            return
        # Notifications (logging, list_changed, progress) need no reply.

    async def _write(self, payload: dict) -> None:
        async with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.returncode is not None:
                tail = self.stderr_tail()
                raise McpError(
                    f"MCP server {self.label!r} is not running"
                    + (f": {tail}" if tail else "."))
            data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            if len(data) > MAX_MESSAGE_BYTES:
                raise McpError("MCP message is too large to send.")
            try:
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                tail = self.stderr_tail()
                raise McpError(
                    f"MCP server {self.label!r} closed its input"
                    + (f": {tail}" if tail else f" ({exc})")) from exc

    async def request(self, method: str, params: dict | None = None,
                      timeout: float = 30.0) -> Any:
        if self._closed:
            raise McpError(f"MCP server {self.label!r} is closed.")
        proc = self._proc
        if proc is None or proc.returncode is not None:
            tail = self.stderr_tail()
            raise McpError(
                f"MCP server {self.label!r} is not running"
                + (f": {tail}" if tail else "."))
        rid = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._write(payload)
            return await asyncio.wait_for(fut, timeout=float(timeout))
        except asyncio.TimeoutError:
            self._pending.pop(rid, None)
            raise McpError(
                f"MCP request {method} timed out after {float(timeout):g}s "
                f"({self.label}).") from None
        except asyncio.CancelledError:
            self._pending.pop(rid, None)
            raise
        except McpError:
            self._pending.pop(rid, None)
            raise

    async def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._write(payload)

    async def close(self) -> None:
        self._closed = True
        self._fail_pending(f"MCP server {self.label!r} disconnected.")
        tasks = [t for t in (self._reader_task, self._stderr_task) if t is not None]
        self._reader_task = None
        self._stderr_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
        except Exception:
            with contextlib.suppress(Exception):
                proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                else:
                    proc.kill()
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1.0)


class StreamableHttpTransport:
    """MCP Streamable HTTP transport (JSON or SSE responses over POST)."""

    def __init__(self, url: str, headers: dict[str, str] | None = None,
                 label: str = "server", timeout: float = 30.0):
        self.url = str(url)
        self.headers = dict(headers or {})
        self.label = label
        self.default_timeout = float(timeout)
        self._client: httpx.AsyncClient | None = None
        self._session_id = ""
        self._protocol = ""
        self._next_id = 1
        self._closed = False

    def set_protocol_version(self, version: str) -> None:
        self._protocol = str(version or "")

    async def start(self) -> None:
        if self._client is not None:
            return
        self._closed = False
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.default_timeout, connect=min(self.default_timeout, 10.0)),
            follow_redirects=False)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        return headers

    async def _post(self, payload: dict, timeout: float | None = None) -> dict | None:
        if self._closed or self._client is None:
            raise McpError(f"MCP server {self.label!r} is closed.")
        wait = float(timeout or self.default_timeout)
        try:
            resp = await self._client.post(
                self.url, json=payload, headers=self._headers(), timeout=wait)
        except httpx.HTTPError as exc:
            raise McpError(f"MCP HTTP request to {self.url} failed: {exc}") from exc
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if resp.status_code == 202:
            return None
        if resp.status_code >= 400:
            snippet = " ".join((resp.text or "").split())[:400]
            raise McpError(
                f"MCP HTTP {resp.status_code} from {self.url}"
                + (f": {snippet}" if snippet else ""))
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            msg = _pick_sse_message(resp.text, payload.get("id"))
            if msg is None:
                raise McpError(
                    f"MCP server {self.label!r} sent an SSE stream without a "
                    "matching JSON-RPC reply.")
            return msg
        if resp.status_code == 204 or not (resp.text or "").strip():
            return None
        try:
            data = resp.json()
        except Exception as exc:
            raise McpError(
                f"MCP server {self.label!r} returned invalid JSON: "
                f"{(resp.text or '')[:200]}") from exc
        if isinstance(data, list):
            want = payload.get("id")
            for item in data:
                if isinstance(item, dict) and item.get("id") == want:
                    return item
            return next((i for i in data if isinstance(i, dict)
                         and ("result" in i or "error" in i)), None)
        return data if isinstance(data, dict) else None

    async def request(self, method: str, params: dict | None = None,
                      timeout: float = 30.0) -> Any:
        rid = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        msg = await self._post(payload, timeout=timeout)
        if not isinstance(msg, dict):
            raise McpError(
                f"MCP server {self.label!r} returned no JSON-RPC reply for {method}.")
        if msg.get("id") not in (None, rid):
            raise McpError(
                f"MCP server {self.label!r} replied with the wrong request id.")
        ok, value = _jsonrpc_reply(msg)
        if ok:
            raise McpError(str(value))
        return value if value is not None else {}

    async def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._post(payload)

    async def close(self) -> None:
        self._closed = True
        client = self._client
        self._client = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


class McpClient:
    """Initialized MCP session bound to one transport."""

    def __init__(self, transport: StdioTransport | StreamableHttpTransport,
                 label: str = "server"):
        self.transport = transport
        self.label = label
        self.server_info: dict = {}
        self.protocol_version = ""
        self.capabilities: dict = {}
        self.instructions = ""
        self.initialized = False

    @classmethod
    def stdio(cls, command: str, args: list[str] | tuple[str, ...] = (),
              env: dict[str, str] | None = None, cwd: str = "",
              label: str = "server") -> "McpClient":
        return cls(StdioTransport(command, args, env=env, cwd=cwd, label=label),
                   label=label)

    @classmethod
    def http(cls, url: str, headers: dict[str, str] | None = None,
             label: str = "server", timeout: float = 30.0) -> "McpClient":
        return cls(StreamableHttpTransport(url, headers=headers, label=label,
                                          timeout=timeout),
                   label=label)

    def alive(self) -> bool:
        if not self.initialized:
            return False
        tr = self.transport
        if isinstance(tr, StdioTransport):
            return bool(tr._proc is not None and tr._proc.returncode is None)
        return not tr._closed and tr._client is not None

    async def initialize(self, timeout: float = 30.0) -> "McpClient":
        await self.transport.start()
        result = await self.transport.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "mitsu", "version": _version()},
        }, timeout=timeout)
        if not isinstance(result, dict):
            raise McpError(
                f"MCP server {self.label!r} returned an invalid initialize result.")
        self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = result.get("serverInfo") if isinstance(
            result.get("serverInfo"), dict) else {}
        self.capabilities = result.get("capabilities") if isinstance(
            result.get("capabilities"), dict) else {}
        self.instructions = str(result.get("instructions") or "")[:4000]
        self.transport.set_protocol_version(self.protocol_version)
        await self.transport.notify("notifications/initialized")
        self.initialized = True
        return self

    async def _list(self, method: str, key: str, timeout: float = 30.0) -> list[dict]:
        items: list[dict] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(100):
            params = {} if cursor is None else {"cursor": cursor}
            res = await self.transport.request(method, params, timeout=timeout)
            if not isinstance(res, dict):
                raise McpError(
                    f"MCP server {self.label!r} returned an invalid {method} result.")
            batch = res.get(key) or []
            if isinstance(batch, list):
                items.extend(item for item in batch if isinstance(item, dict))
            nxt = res.get("nextCursor")
            if not nxt or not isinstance(nxt, str) or nxt in seen:
                break
            seen.add(nxt)
            cursor = nxt
        return items

    async def list_tools(self, timeout: float = 30.0) -> list[dict]:
        return await self._list("tools/list", "tools", timeout=timeout)

    async def call_tool(self, name: str, arguments: dict | None = None,
                        timeout: float = 30.0) -> dict:
        res = await self.transport.request("tools/call", {
            "name": str(name), "arguments": dict(arguments or {}),
        }, timeout=timeout)
        if not isinstance(res, dict):
            raise McpError(
                f"MCP server {self.label!r} returned an invalid tools/call result.")
        return res

    async def list_resources(self, timeout: float = 30.0) -> list[dict]:
        if self.capabilities and "resources" not in self.capabilities:
            return []
        return await self._list("resources/list", "resources", timeout=timeout)

    async def read_resource(self, uri: str, timeout: float = 30.0) -> dict:
        res = await self.transport.request("resources/read", {"uri": str(uri)},
                                           timeout=timeout)
        if not isinstance(res, dict):
            raise McpError(
                f"MCP server {self.label!r} returned an invalid resources/read result.")
        return res

    async def list_prompts(self, timeout: float = 30.0) -> list[dict]:
        if self.capabilities and "prompts" not in self.capabilities:
            return []
        return await self._list("prompts/list", "prompts", timeout=timeout)

    async def get_prompt(self, name: str, arguments: dict | None = None,
                         timeout: float = 30.0) -> dict:
        res = await self.transport.request("prompts/get", {
            "name": str(name), "arguments": dict(arguments or {}),
        }, timeout=timeout)
        if not isinstance(res, dict):
            raise McpError(
                f"MCP server {self.label!r} returned an invalid prompts/get result.")
        return res

    async def close(self) -> None:
        self.initialized = False
        with contextlib.suppress(Exception):
            await self.transport.close()


def _content_text(block: dict) -> str:
    kind = str(block.get("type") or "")
    if kind == "text":
        return str(block.get("text") or "")
    if kind == "image":
        mime = block.get("mimeType") or "image"
        data = str(block.get("data") or "")
        return f"[image: {mime}, {len(data)} base64 chars]"
    if kind == "audio":
        mime = block.get("mimeType") or "audio"
        data = str(block.get("data") or "")
        return f"[audio: {mime}, {len(data)} base64 chars]"
    if kind == "resource":
        res = block.get("resource") if isinstance(block.get("resource"), dict) else {}
        uri = res.get("uri") or block.get("uri") or ""
        if res.get("text"):
            return f"[resource {uri}]\n{res.get('text')}"
        if res.get("blob"):
            return f"[resource {uri}, {len(str(res.get('blob')))} base64 chars]"
        return f"[resource {uri}]"
    if kind == "resource_link":
        return f"[resource link: {block.get('uri') or ''} {block.get('name') or ''}]".strip()
    try:
        return json.dumps(block, ensure_ascii=False)[:2000]
    except Exception:
        return f"[{kind or 'content'} item]"


def flatten_result(result: dict) -> str:
    """Turn an MCP tools/call result into readable, bounded text."""
    if not isinstance(result, dict):
        return str(result)[:2000]
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                text = _content_text(block)
                if text:
                    parts.append(text)
    text = "\n".join(parts).strip()
    if not text and isinstance(result.get("structuredContent"), (dict, list)):
        try:
            text = json.dumps(result["structuredContent"], indent=2, ensure_ascii=False)
        except Exception:
            text = str(result["structuredContent"])
    if not text and result.get("isError"):
        text = "The MCP tool reported an error without a message."
    return clip_text(text)
