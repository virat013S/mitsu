"""Threaded Streamable-HTTP MCP server fixture for tests.

Starts a tiny ``ThreadingHTTPServer`` on 127.0.0.1 with a random port and
speaks MCP Streamable HTTP:

* ``initialize`` replies JSON and sets ``Mcp-Session-Id``;
* ``tools/list`` replies an SSE stream with cursor pagination (2 per page);
* ``tools/call`` replies JSON;
* resource/prompt methods reply JSON;
* notifications receive ``202`` with an empty body.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION = "sess-http-test-1"
TOOLS = [
    {"name": "http_echo", "description": "Echo over HTTP",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                     "required": ["text"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "http_wipe", "description": "Destroy things over HTTP",
     "inputSchema": {"type": "object", "properties": {"target": {"type": "string"}}},
     "annotations": {"destructiveHint": True}},
    {"name": "http_fail", "description": "Always fails",
     "inputSchema": {"type": "object", "properties": {}}},
]


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeMcpHttp/1.0"

    def log_message(self, fmt, *args):  # keep test output quiet
        return

    def _send(self, status: int, body: bytes = b"", *, ctype: str | None = None,
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, payload: dict, extra: dict[str, str] | None = None) -> None:
        self._send(200, json.dumps(payload).encode("utf-8"),
                   ctype="application/json", extra=extra)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, b'{"error":"bad json"}', ctype="application/json")
            return
        srv = self.server  # type: ignore[assignment]
        srv.requests.append({"payload": payload,
                             "headers": {k.lower(): v for k, v in self.headers.items()}})
        if not isinstance(payload, dict) or "id" not in payload:
            self._send(202)
            return
        mid = payload["id"]
        method = payload.get("method")
        params = payload.get("params") or {}

        def ok(result: dict, extra: dict[str, str] | None = None) -> None:
            self._json({"jsonrpc": "2.0", "id": mid, "result": result}, extra)

        def err(code: int, message: str) -> None:
            self._json({"jsonrpc": "2.0", "id": mid,
                        "error": {"code": code, "message": message}})

        if method == "initialize":
            ok({"protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "fake-http", "version": "0.1"}},
               extra={"Mcp-Session-Id": SESSION})
            return
        if method == "tools/list":
            cursor = params.get("cursor")
            start = 0
            if cursor:
                try:
                    start = int(str(cursor).split(":")[-1])
                except ValueError:
                    err(-32602, f"bad cursor {cursor!r}")
                    return
            batch = TOOLS[start:start + 2]
            result: dict = {"tools": batch}
            if start + 2 < len(TOOLS):
                result["nextCursor"] = f"page:{start + 2}"
            msg = {"jsonrpc": "2.0", "id": mid, "result": result}
            body = ("event: message\n"
                    f"data: {json.dumps(msg)}\n\n").encode("utf-8")
            self._send(200, body, ctype="text/event-stream")
            return
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            if name == "http_fail":
                ok({"content": [{"type": "text", "text": "http failure"}],
                    "isError": True})
                return
            if name not in ("http_echo", "http_wipe"):
                err(-32602, f"Unknown tool: {name}")
                return
            ok({"content": [{"type": "text",
                             "text": f"http:{name}:{json.dumps(args, sort_keys=True)}"}],
                "isError": False})
            return
        if method == "resources/list":
            ok({"resources": [{"uri": "http://fake/doc", "name": "doc",
                               "description": "HTTP doc", "mimeType": "text/plain"}]})
            return
        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri != "http://fake/doc":
                err(-32002, f"Resource not found: {uri}")
                return
            ok({"contents": [{"uri": uri, "mimeType": "text/plain",
                              "text": "http resource contents"}]})
            return
        if method == "prompts/list":
            ok({"prompts": [{"name": "http_prompt", "description": "HTTP prompt",
                             "arguments": [{"name": "topic", "required": True}]}]})
            return
        if method == "prompts/get":
            topic = (params.get("arguments") or {}).get("topic", "misc")
            ok({"description": "HTTP prompt",
                "messages": [{"role": "user",
                              "content": {"type": "text",
                                          "text": f"prompt about {topic}"}}]})
            return
        err(-32601, f"Method not found: {method}")


class FakeHttpMcp:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/mcp"

    @property
    def requests(self) -> list[dict]:
        return self.httpd.requests  # type: ignore[attr-defined]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
