"""High-level code intelligence service: path safety, normalization, lifecycle."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .lsp import (
    LANGUAGE_IDS,
    SEVERITY_NAMES,
    SYMBOL_KINDS,
    CodeIntelError,
    LspClient,
    ServerUnavailable,
    detect_servers,
    language_for_path,
    path_for,
    pos0,
    range_public,
    resolve_server,
    uri_for,
)

_clients: dict[tuple[tuple[str, ...], str], LspClient] = {}
_client_locks: dict[tuple[tuple[str, ...], str], asyncio.Lock] = {}
_start_lock: asyncio.Lock | None = None


def _lock() -> asyncio.Lock:
    global _start_lock
    if _start_lock is None:
        _start_lock = asyncio.Lock()
    return _start_lock


def detect_root(path: str | Path) -> Path:
    """Find the project root for a file or directory (git/project markers)."""
    p = Path(path).expanduser().resolve()
    if p.is_file():
        start = p.parent
    elif p.exists() and p.is_dir():
        start = p
    else:
        start = p.parent
    markers = (".git", "pyproject.toml", "package.json", "Cargo.toml",
               "go.mod", "tsconfig.json", "setup.py", "CMakeLists.txt",
               ".mitsu")
    for folder in (start, *start.parents):
        try:
            if any((folder / m).exists() for m in markers):
                return folder
        except OSError:
            continue
    return start


def _require_file(path: str | Path) -> Path:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise CodeIntelError(f"File not found: {p}")
    if p.is_dir():
        raise CodeIntelError(f"{p} is a directory; code intelligence needs a file")
    return p


def _root_for(path: Path, root: str | Path | None) -> Path:
    if root:
        r = Path(root).expanduser().resolve()
        if not r.is_dir():
            raise CodeIntelError(f"Workspace root is not a directory: {r}")
        return r
    return detect_root(path)


async def _client_for(path: str | Path, root: str | Path | None = None) -> tuple[LspClient, Path, Path]:
    p = _require_file(path)
    root_dir = _root_for(p, root)
    resolved = resolve_server(p)
    key = (tuple(resolved.command), str(root_dir))
    client = _clients.get(key)
    if client and client.alive:
        return client, p, root_dir
    async with _lock():
        lock = _client_locks.setdefault(key, asyncio.Lock())
        async with lock:
            client = _clients.get(key)
            if client is None or not client.alive:
                client = LspClient(resolved.command, str(root_dir), resolved.spec,
                                   resolved.language_id)
                await client.start()
                _clients[key] = client
    return client, p, root_dir


def _rel(path: str, root: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except Exception:
        return path


def _norm_location(item: Any, root: Path) -> dict | None:
    if not isinstance(item, dict):
        return None
    rng: dict = {}
    uri = ""
    if "targetUri" in item:
        uri = str(item.get("targetUri") or "")
        rng = item.get("targetSelectionRange") or item.get("targetRange") or {}
    elif "uri" in item:
        uri = str(item.get("uri") or "")
        rng = item.get("range") or {}
    elif isinstance(item.get("location"), dict):
        loc = item["location"]
        uri = str(loc.get("uri") or "")
        rng = loc.get("range") or {}
    if not uri:
        return None
    path = path_for(uri)
    return {
        "uri": uri,
        "path": path,
        "relative": _rel(path, root) if path.startswith("file:") or path.startswith("/") else path,
        "range": range_public(rng) if rng else None,
    }


def _locations(raw: Any, root: Path) -> list[dict]:
    items = raw if isinstance(raw, list) else ([raw] if raw else [])
    out: list[dict] = []
    for item in items:
        loc = _norm_location(item, root)
        if loc and loc not in out:
            out.append(loc)
    return out


def _norm_diagnostic(d: dict) -> dict:
    sev = d.get("severity")
    try:
        sev_n = int(sev) if sev is not None else 0
    except (TypeError, ValueError):
        sev_n = 0
    rng = d.get("range") or {}
    code = d.get("code")
    if isinstance(code, (dict, list)):
        code = str(code)[:120]
    return {
        "severity": sev_n,
        "severity_name": SEVERITY_NAMES.get(sev_n, "unknown"),
        "message": str(d.get("message") or ""),
        "range": range_public(rng) if rng else None,
        "source": str(d.get("source") or ""),
        "code": "" if code is None else str(code),
    }


async def diagnostics(path: str | Path, root: str | Path | None = None,
                      wait: float = 2.0) -> dict:
    client, p, root_dir = await _client_for(path, root)
    raw = await client.diagnostics(p, wait=wait)
    items = [_norm_diagnostic(d) for d in raw if isinstance(d, dict)]
    uri = uri_for(p)
    return {
        "ok": True,
        "path": str(p),
        "relative": _rel(str(p), root_dir),
        "root": str(root_dir),
        "server": client.spec.key,
        "received": await client.diagnostics_received(uri),
        "diagnostics": items,
        "count": len(items),
        "errors": sum(1 for d in items if d["severity"] == 1),
        "warnings": sum(1 for d in items if d["severity"] == 2),
    }


def _pos_params(path: Path, line: int, character: int) -> tuple[str, dict]:
    try:
        ln, ch = int(line), int(character)
    except (TypeError, ValueError) as exc:
        raise CodeIntelError("line and character must be 1-based integers") from exc
    if ln < 1 or ch < 1:
        raise CodeIntelError("line and character are 1-based (must be >= 1)")
    return uri_for(path), {"textDocument": {"uri": uri_for(path)},
                           "position": pos0(ln, ch)}


async def definition(path: str | Path, line: int, character: int,
                     root: str | Path | None = None, timeout: float = 20.0) -> dict:
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    uri, extra = _pos_params(p, line, character)
    raw = await client.request("textDocument/definition", {
        "textDocument": {"uri": uri}, "position": extra["position"]},
        timeout=timeout)
    return {"ok": True, "server": client.spec.key, "path": str(p),
            "relative": _rel(str(p), root_dir),
            "locations": _locations(raw, root_dir)}


async def references(path: str | Path, line: int, character: int,
                     root: str | Path | None = None,
                     include_declaration: bool = True,
                     timeout: float = 20.0) -> dict:
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    uri, extra = _pos_params(p, line, character)
    raw = await client.request("textDocument/references", {
        "textDocument": {"uri": uri}, "position": extra["position"],
        "context": {"includeDeclaration": bool(include_declaration)}},
        timeout=timeout)
    return {"ok": True, "server": client.spec.key, "path": str(p),
            "relative": _rel(str(p), root_dir),
            "locations": _locations(raw, root_dir)}


def _markup_text(contents: Any) -> str:
    if contents is None:
        return ""
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        if "value" in contents:
            return str(contents.get("value") or "")
        if "language" in contents and "value" in contents:
            return str(contents.get("value") or "")
        return ""
    if isinstance(contents, list):
        parts = [_markup_text(x) for x in contents]
        return "\n\n".join(p for p in parts if p)
    return str(contents)


async def hover(path: str | Path, line: int, character: int,
                root: str | Path | None = None, timeout: float = 20.0) -> dict:
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    uri, extra = _pos_params(p, line, character)
    raw = await client.request("textDocument/hover", {
        "textDocument": {"uri": uri}, "position": extra["position"]},
        timeout=timeout)
    raw = raw if isinstance(raw, dict) else {}
    text = _markup_text(raw.get("contents"))
    return {"ok": True, "server": client.spec.key, "path": str(p),
            "relative": _rel(str(p), root_dir),
            "text": text[:8000], "range": range_public(raw["range"]) if raw.get("range") else None}


async def _symbols_request(client: LspClient, method: str, params: dict,
                           root_dir: Path, limit: int = 500) -> dict:
    try:
        raw = await client.request(method, params, timeout=25.0)
    except CodeIntelError as exc:
        # Some servers don't advertise workspace symbols; report honestly.
        if "not supported" in str(exc).lower() or "method not found" in str(exc).lower():
            return {"ok": False, "server": client.spec.key, "symbols": [],
                    "error": str(exc)}
        raise
    out: list[dict] = []

    def add_raw(items: list, parent: str = "") -> None:
        for item in items:
            if len(out) >= limit or not isinstance(item, dict):
                if len(out) >= limit:
                    return
                continue
            name = str(item.get("name") or "")
            kind = int(item.get("kind") or 0)
            if "location" in item:
                loc = _norm_location(item, root_dir)
                rng = (loc or {}).get("range")
                path = (loc or {}).get("path", "")
                rel = (loc or {}).get("relative", "")
            else:
                rng_raw = item.get("selectionRange") or item.get("range")
                rng = range_public(rng_raw) if rng_raw else None
                path = ""
                rel = ""
            out.append({
                "name": name,
                "kind": kind,
                "kind_name": SYMBOL_KINDS.get(kind, str(kind)),
                "detail": str(item.get("detail") or item.get("containerName") or ""),
                "container": parent or str(item.get("containerName") or ""),
                "path": path,
                "relative": rel,
                "range": rng,
            })
            children = item.get("children")
            if isinstance(children, list) and children:
                add_raw(children, parent=name)

    if isinstance(raw, list):
        add_raw(raw)
    return {"ok": True, "server": client.spec.key, "root": str(root_dir), "symbols": out}


async def document_symbols(path: str | Path, root: str | Path | None = None) -> dict:
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    res = await _symbols_request(client, "textDocument/documentSymbol", {
        "textDocument": {"uri": uri_for(p)}}, root_dir)
    res.update({"path": str(p), "relative": _rel(str(p), root_dir)})
    return res


async def workspace_symbols(query: str, path: str | Path,
                            root: str | Path | None = None) -> dict:
    client, p, root_dir = await _client_for(path, root)
    res = await _symbols_request(client, "workspace/symbol",
                                 {"query": str(query or "")}, root_dir)
    res.update({"query": str(query or ""), "relative": _rel(str(p), root_dir)})
    return res


async def completion(path: str | Path, line: int, character: int,
                     root: str | Path | None = None, limit: int = 25) -> dict:
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    uri, extra = _pos_params(p, line, character)
    raw = await client.request("textDocument/completion", {
        "textDocument": {"uri": uri}, "position": extra["position"],
        "context": {"triggerKind": 1}}, timeout=15.0)
    items = raw
    if isinstance(raw, dict):
        items = raw.get("items") or []
    if not isinstance(items, list):
        items = []
    out = []
    for it in items[:max(1, min(int(limit or 25), 100))]:
        if not isinstance(it, dict):
            continue
        out.append({
            "label": str(it.get("label") or ""),
            "kind": int(it.get("kind") or 0),
            "detail": str(it.get("detail") or ""),
            "insert_text": str(it.get("insertText") or it.get("label") or ""),
        })
    return {"ok": True, "server": client.spec.key, "path": str(p),
            "relative": _rel(str(p), root_dir), "items": out}


def _norm_edits(edits: Any) -> list[dict]:
    out: list[dict] = []
    for e in edits if isinstance(edits, list) else []:
        if not isinstance(e, dict):
            continue
        rng = e.get("range") or {}
        new_text = e.get("newText")
        if new_text is None:
            continue
        pub = range_public(rng)
        out.append({
            "line": pub["start"]["line"],
            "character": pub["start"]["character"],
            "end_line": pub["end"]["line"],
            "end_character": pub["end"]["character"],
            "newText": str(new_text),
        })
    return out


async def rename(path: str | Path, line: int, character: int, new_name: str,
                 root: str | Path | None = None, timeout: float = 25.0) -> dict:
    new_name = str(new_name or "").strip()
    if not new_name:
        raise CodeIntelError("new_name must not be empty")
    if len(new_name) > 200 or any(ch in new_name for ch in "\r\n\x00"):
        raise CodeIntelError("new_name must be a single line under 200 characters")
    client, p, root_dir = await _client_for(path, root)
    await client.prepare(p)
    uri, extra = _pos_params(p, line, character)
    raw = None
    attempts = 0
    # A warm server that has just re-indexed after didChange can answer null
    # once; retry briefly before telling the user the symbol isn't renameable.
    for attempt in range(2):
        attempts = attempt + 1
        raw = await client.request("textDocument/rename", {
            "textDocument": {"uri": uri}, "position": extra["position"],
            "newName": new_name}, timeout=timeout)
        if isinstance(raw, dict):
            break
        if attempt == 0:
            await asyncio.sleep(0.35)
            await client.prepare(p)
    if raw is None:
        raise CodeIntelError(
            f"{client.spec.label} could not rename the symbol at "
            f"{line}:{character} — the position may not be a renameable "
            "symbol, or the server is still indexing. Try again.")
    changes: list[dict] = []
    if isinstance(raw, dict):
        raw_changes = raw.get("changes")
        if isinstance(raw_changes, dict):
            for file_uri, edits in raw_changes.items():
                fp = path_for(file_uri)
                changes.append({"uri": str(file_uri), "path": fp,
                                "relative": _rel(fp, root_dir),
                                "edits": _norm_edits(edits)})
        doc_changes = raw.get("documentChanges")
        if isinstance(doc_changes, list):
            for dc in doc_changes:
                if not isinstance(dc, dict):
                    continue
                if "textDocument" in dc and isinstance(dc.get("edits"), list):
                    fp = path_for(str(dc["textDocument"].get("uri") or ""))
                    changes.append({
                        "uri": str(dc["textDocument"].get("uri") or ""),
                        "path": fp, "relative": _rel(fp, root_dir),
                        "edits": _norm_edits(dc.get("edits"))})
                elif any(k in dc for k in ("kind", "renameFile", "createFile", "deleteFile")):
                    raise CodeIntelError(
                        "language server returned file creation/rename/delete "
                        "operations; Mitsu will not apply those automatically")
    changes = [c for c in changes if c["edits"]]
    total = sum(len(c["edits"]) for c in changes)
    if not changes and raw:
        raise CodeIntelError("language server returned an unsupported rename edit")
    return {"ok": True, "server": client.spec.key, "path": str(p),
            "relative": _rel(str(p), root_dir), "new_name": new_name,
            "changes": changes, "files": len(changes), "edits": total,
            "attempts": attempts}


def _offset_of(text: str, line: int, character: int) -> int:
    """Convert a 1-based LSP position into a string offset."""
    line = max(1, int(line))
    character = max(1, int(character))
    lines = text.splitlines(keepends=True)
    if line - 1 >= len(lines):
        return len(text)
    base = sum(len(x) for x in lines[:line - 1])
    row = lines[line - 1]
    bare = row.rstrip("\r\n")
    return base + max(0, min(len(bare), character - 1))


def apply_workspace_edit(plan: dict, root: str | Path) -> dict:
    """Apply a rename plan inside `root`; refuses paths that escape it."""
    root_dir = Path(root).expanduser().resolve()
    if not root_dir.is_dir():
        raise CodeIntelError(f"Workspace root is not a directory: {root_dir}")
    changes = plan.get("changes") if isinstance(plan, dict) else None
    if not isinstance(changes, list) or not changes:
        raise CodeIntelError("Nothing to apply: the rename produced no edits.")
    prepared: list[tuple[Path, Path, str, list[dict]]] = []
    seen: set[Path] = set()
    for change in changes:
        if not isinstance(change, dict):
            continue
        raw_path = str(change.get("path") or "")
        if not raw_path:
            continue
        fp = Path(raw_path).expanduser().resolve()
        if fp != root_dir and root_dir not in fp.parents:
            raise PermissionError(f"rename touches a file outside the workspace: {fp}")
        try:
            rel_parts = fp.relative_to(root_dir).parts
        except ValueError:
            rel_parts = ()
        if ".git" in rel_parts:
            raise PermissionError(f"rename refuses to modify .git metadata: {fp}")
        if fp in seen:
            # Merge duplicate entries for the same file.
            for i, (p0, r0, t0, e0) in enumerate(prepared):
                if p0 == fp:
                    e0.extend(change.get("edits") or [])
                    break
            continue
        if not fp.is_file():
            raise CodeIntelError(f"rename target is not a file: {fp}")
        text = fp.read_text(encoding="utf-8")
        edits = change.get("edits") or []
        if not edits:
            continue
        seen.add(fp)
        prepared.append((fp, fp.relative_to(root_dir), text, list(edits)))
    if not prepared:
        raise CodeIntelError("Nothing to apply: no eligible edits inside the workspace.")
    summary: list[dict] = []
    total_edits = 0
    outputs: list[tuple[Path, str]] = []
    for fp, rel, text, edits in prepared:
        spans: list[tuple[int, int, str]] = []
        for e in edits:
            start = _offset_of(text, int(e.get("line", 1)), int(e.get("character", 1)))
            end = _offset_of(text, int(e.get("end_line", 1)), int(e.get("end_character", 1)))
            if end < start:
                start, end = end, start
            spans.append((start, end, str(e.get("newText", ""))))
        spans.sort(key=lambda x: (x[0], x[1]))
        for a, b in zip(spans, spans[1:]):
            if b[0] < a[1]:
                raise CodeIntelError(f"overlapping rename edits in {fp}")
        updated = text
        for start, end, new_text in sorted(spans, key=lambda x: (x[0], x[1]), reverse=True):
            updated = updated[:start] + new_text + updated[end:]
        outputs.append((fp, updated))
        total_edits += len(spans)
        summary.append({"path": str(fp), "relative": str(rel), "edits": len(spans)})
    for fp, updated in outputs:
        with fp.open("w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
    return {"ok": True, "files": len(outputs), "edits": total_edits,
            "applied": summary}


async def shutdown_all() -> None:
    """Stop every language server and clear the cache (tests / app shutdown)."""
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        try:
            await client.close()
        except Exception:
            pass
    _client_locks.clear()
