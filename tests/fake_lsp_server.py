"""A tiny real LSP server over stdio used by codeintel tests."""
import json
import os
import sys


def read_message():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        k, _, v = line.decode("utf-8").partition(":")
        headers[k.strip().lower()] = v.strip()
    n = int(headers.get("content-length", "0"))
    raw = sys.stdin.buffer.read(n)
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))


def send(payload):
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(
        f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()


def notify(method, params):
    send({"jsonrpc": "2.0", "method": method, "params": params})


def publish(uri, text):
    line = 1
    for idx, row in enumerate(text.splitlines(), 1):
        if "bad_name" in row:
            line = idx
            break
    diags = []
    if "bad_name" in text:
        diags.append({
            "range": {"start": {"line": line - 1, "character": 0},
                      "end": {"line": line - 1, "character": 8}},
            "severity": 1, "source": "fake-lsp", "code": "F821",
            "message": "undefined name 'bad_name'",
        })
    notify("textDocument/publishDiagnostics", {"uri": uri, "diagnostics": diags})


def main():
    open_docs = {}
    rename_calls = 0
    while True:
        msg = read_message()
        if msg is None:
            break
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "capabilities": {
                    "textDocumentSync": 1,
                    "definitionProvider": True,
                    "referencesProvider": True,
                    "hoverProvider": True,
                    "documentSymbolProvider": True,
                    "workspaceSymbolProvider": True,
                    "renameProvider": True,
                    "completionProvider": {},
                }
            }})
        elif method == "initialized":
            pass
        elif method == "textDocument/didOpen":
            td = params.get("textDocument") or {}
            open_docs[td.get("uri")] = td.get("text") or ""
            publish(td.get("uri"), td.get("text") or "")
        elif method == "textDocument/didChange":
            uri = (params.get("textDocument") or {}).get("uri")
            changes = params.get("contentChanges") or []
            text = changes[-1].get("text", "") if changes else ""
            open_docs[uri] = text
            publish(uri, text)
        elif method in ("textDocument/definition", "textDocument/references"):
            uri = (params.get("textDocument") or {}).get("uri")
            pos = params.get("position") or {}
            loc = {"uri": uri, "range": {
                "start": {"line": pos.get("line", 0), "character": pos.get("character", 0)},
                "end": {"line": pos.get("line", 0), "character": pos.get("character", 0) + 5}}}
            if method.endswith("definition"):
                loc["range"]["start"]["character"] = 0
                send({"jsonrpc": "2.0", "id": rid, "result": loc})
            else:
                loc2 = {"uri": uri, "range": {
                    "start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 9}}}
                send({"jsonrpc": "2.0", "id": rid, "result": [loc, loc2]})
        elif method == "textDocument/hover":
            send({"jsonrpc": "2.0", "id": rid, "result": {
                "contents": {"kind": "markdown", "value": "```python\ndef greet() -> str\n```"},
                "range": {"start": {"line": 0, "character": 4},
                          "end": {"line": 0, "character": 9}}}})
        elif method == "textDocument/documentSymbol":
            uri = (params.get("textDocument") or {}).get("uri")
            send({"jsonrpc": "2.0", "id": rid, "result": [
                {"name": "greet", "kind": 12, "detail": "def greet()",
                 "range": {"start": {"line": 0, "character": 0},
                           "end": {"line": 1, "character": 10}},
                 "selectionRange": {"start": {"line": 0, "character": 4},
                                    "end": {"line": 0, "character": 9}},
                 "children": [{"name": "return", "kind": 15,
                               "range": {"start": {"line": 1, "character": 4},
                                         "end": {"line": 1, "character": 10}},
                               "selectionRange": {"start": {"line": 1, "character": 4},
                                                  "end": {"line": 1, "character": 10}}}]},
                {"name": "CALLS", "kind": 14, "range": {"start": {"line": 0, "character": 0},
                                                         "end": {"line": 0, "character": 1}},
                 "selectionRange": {"start": {"line": 0, "character": 0},
                                    "end": {"line": 0, "character": 1}}},
            ]})
        elif method == "workspace/symbol":
            uri = next(iter(open_docs), "file:///tmp/sample.py")
            send({"jsonrpc": "2.0", "id": rid, "result": [
                {"name": "greet", "kind": 12, "location": {
                    "uri": uri, "range": {"start": {"line": 0, "character": 4},
                                           "end": {"line": 0, "character": 9}}}},
            ]})
        elif method == "textDocument/completion":
            send({"jsonrpc": "2.0", "id": rid, "result": {"isIncomplete": False, "items": [
                {"label": "greet", "kind": 3, "detail": "def greet() -> str"},
                {"label": "goodbye", "kind": 3, "detail": "def goodbye() -> str"},
            ]}})
        elif method == "textDocument/rename":
            rename_calls += 1
            if os.environ.get("FAKE_LSP_NULL_RENAME_ONCE") and rename_calls == 1:
                send({"jsonrpc": "2.0", "id": rid, "result": None})
                continue
            uri = (params.get("textDocument") or {}).get("uri")
            new_name = params.get("newName", "")
            send({"jsonrpc": "2.0", "id": rid, "result": {"changes": {uri: [
                {"range": {"start": {"line": 1, "character": 4},
                           "end": {"line": 1, "character": 9}}, "newText": new_name},
                {"range": {"start": {"line": 2, "character": 11},
                           "end": {"line": 2, "character": 16}}, "newText": new_name},
            ]}}})
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": rid, "result": None})
        elif method == "exit":
            break
        elif rid is not None and method:
            send({"jsonrpc": "2.0", "id": rid, "result": None})


if __name__ == "__main__":
    main()
