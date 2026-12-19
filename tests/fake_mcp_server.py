"""Fake MCP stdio server + a Streamable HTTP fixture for tests.

Run directly as a child process (``python3 fake_mcp_server.py``). It speaks
newline-delimited JSON-RPC 2.0 on stdin/stdout and prints a startup banner on
stderr. Environment switches:

* ``FAKE_MCP_LOG`` — append JSONL ``start`` / ``call`` records to this file.
* ``FAKE_MCP_CRASH_ON`` — ``call:<tool>`` hard-exits (os._exit) on that tool.
"""
from __future__ import annotations

import json
import os
import sys
import time


TOOLS = [
    {"name": "echo", "description": "Echo text back (read-only).",
     "inputSchema": {"type": "object",
                     "properties": {"text": {"type": "string"}},
                     "required": ["text"]},
     "annotations": {"readOnlyHint": True, "destructiveHint": False}},
    {"name": "add", "description": "Add two numbers (read-only).",
     "inputSchema": {"type": "object",
                     "properties": {"a": {"type": "number"},
                                    "b": {"type": "number"}},
                     "required": ["a", "b"]},
     "annotations": {"readOnlyHint": True, "destructiveHint": False}},
    {"name": "wipe", "description": "Delete a target (destructive).",
     "inputSchema": {"type": "object",
                     "properties": {"target": {"type": "string"}},
                     "required": ["target"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "fail", "description": "Always reports an error.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
    {"name": "slow", "description": "Sleeps before replying.",
     "inputSchema": {"type": "object",
                     "properties": {"seconds": {"type": "number"}}},
     "annotations": {"readOnlyHint": True}},
]

RESOURCES = [
    {"uri": "fake://readme", "name": "readme",
     "description": "Fake readme resource", "mimeType": "text/plain"},
    {"uri": "fake://binary", "name": "binary",
     "description": "Fake binary resource", "mimeType": "application/octet-stream"},
]

PROMPTS = [
    {"name": "greet", "description": "Greeting prompt",
     "arguments": [{"name": "name", "description": "Who to greet",
                    "required": True}]},
]


def _log(record: dict) -> None:
    path = os.environ.get("FAKE_MCP_LOG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception:
        pass


def _send(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _tool_result(text: str, *, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def handle(msg: dict) -> dict | None:
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if mid is None:
        # Notification (notifications/initialized, cancelled, ...).
        return None

    def ok(result) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok({
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {"listChanged": False},
                             "resources": {}, "prompts": {}},
            "serverInfo": {"name": "fake-mcp", "version": "1.0.0"},
            "instructions": "Fake MCP server for Mitsu tests.",
        })
    if method == "tools/list":
        cursor = params.get("cursor")
        start = 0
        if cursor:
            try:
                start = int(str(cursor).split(":")[-1])
            except ValueError:
                return err(-32602, f"bad cursor: {cursor!r}")
        page = 2
        batch = TOOLS[start:start + page]
        result: dict = {"tools": batch}
        if start + page < len(TOOLS):
            result["nextCursor"] = f"page:{start + page}"
        return ok(result)
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        _log({"event": "call", "tool": name, "arguments": args})
        crash = os.environ.get("FAKE_MCP_CRASH_ON", "")
        if crash == f"call:{name}":
            os._exit(3)
        if name == "echo":
            return ok(_tool_result(f"echo: {args.get('text', '')}"))
        if name == "add":
            try:
                total = float(args["a"]) + float(args["b"])
            except Exception:
                return ok(_tool_result("add needs numeric a and b", is_error=True))
            if total.is_integer():
                total = int(total)
            return ok(_tool_result(f"sum: {total}"))
        if name == "wipe":
            return ok(_tool_result(f"wiped {args.get('target', '?')}"))
        if name == "fail":
            return ok(_tool_result("intentional failure", is_error=True))
        if name == "slow":
            seconds = float(args.get("seconds", 5))
            time.sleep(min(max(seconds, 0.0), 30.0))
            return ok(_tool_result("slow done"))
        return err(-32602, f"Unknown tool: {name}")
    if method == "resources/list":
        return ok({"resources": RESOURCES})
    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if uri == "fake://binary":
            return ok({"contents": [{"uri": uri, "mimeType": "application/octet-stream",
                                     "blob": "AAECAwQ="}]})
        if uri != "fake://readme":
            return err(-32002, f"Resource not found: {uri}")
        return ok({"contents": [{"uri": uri, "mimeType": "text/plain",
                                 "text": f"readme contents for {uri}"}]})
    if method == "prompts/list":
        return ok({"prompts": PROMPTS})
    if method == "prompts/get":
        name = str(params.get("name") or "")
        if name != "greet":
            return err(-32602, f"Unknown prompt: {name}")
        args = params.get("arguments") or {}
        return ok({
            "description": "Greeting prompt",
            "messages": [{
                "role": "user",
                "content": {"type": "text",
                            "text": f"Hello {args.get('name', 'there')}!"},
            }],
        })
    return err(-32601, f"Method not found: {method}")


def main() -> int:
    sys.stderr.write("fake-mcp banner: ready\n")
    sys.stderr.flush()
    _log({"event": "start", "pid": os.getpid()})
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except Exception:
            _send({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(msg, dict):
            continue
        reply = handle(msg)
        if reply is not None:
            _send(reply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
