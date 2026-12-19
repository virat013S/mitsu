"""Persistent MCP server catalog, approvals, and warm client connections.

Config lives in ``<data_dir>/mcp.json``::

    {"servers": {"name": {"transport": "stdio", "command": "...", "args": [...]}}}

Secret env/header values are stored locally but never returned by the API or
``list_servers`` — only their keys/counts. Every mutation that adds/removes a
server and every tool call requires a live one-shot approval token from
:mod:`mitsu.permissions.policy` (the caller revokes it in ``finally``).
Listing configured servers/tools and reading resources needs no approval.
"""
from __future__ import annotations

import atexit
import asyncio
import contextlib
import json
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.paths import data_dir
from ..permissions import policy
from .client import (McpClient, McpError, StdioTransport, clip_text,
                     flatten_result)
from .config import (NAME_RE, McpConfigError, normalize_server,
                     public_server)


class McpNotFound(McpError):
    """No configured MCP server (or resource) matches that name."""


@dataclass
class _Warm:
    client: McpClient
    source: str
    fp: str


_clients: dict[tuple[str, int], _Warm] = {}
_tools_cache: dict[tuple[str, int], list[dict]] = {}


def mcp_path() -> Path:
    return data_dir() / "mcp.json"


# ---------------------------------------------------------------------------
# config persistence
# ---------------------------------------------------------------------------

def _read_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _user_configs() -> dict[str, dict]:
    raw = _read_json_file(mcp_path())
    servers = raw.get("servers")
    out: dict[str, dict] = {}
    if isinstance(servers, dict):
        for name, item in servers.items():
            try:
                cfg = normalize_server(item, name=name)
            except McpConfigError:
                continue
            out[cfg["name"]] = cfg
    return out


def _save_user_configs(configs: dict[str, dict]) -> None:
    payload = {"servers": {
        name: {k: v for k, v in cfg.items() if k != "name"}
        for name, cfg in sorted(configs.items())
    }}
    _write_json_file(mcp_path(), payload)


def _effective() -> dict[str, tuple[dict, str]]:
    """User servers first, then enabled-plugin servers (conflicts skipped)."""
    out: dict[str, tuple[dict, str]] = {
        name: (cfg, "user") for name, cfg in _user_configs().items()
    }
    try:
        from ..plugins import manager as plugins_manager
        contributions = plugins_manager.contributed_mcp()
    except Exception:
        contributions = []
    for plugin_name, raw in contributions:
        try:
            cfg = normalize_server(raw)
        except McpConfigError:
            continue
        if cfg["name"] in out:
            continue
        out[cfg["name"]] = (cfg, f"plugin:{plugin_name}")
    return out


def list_servers() -> list[dict]:
    """Public server catalog (env/header values redacted)."""
    loop_id = _current_loop_id()
    out: list[dict] = []
    for name, (cfg, source) in sorted(_effective().items()):
        warm = _clients.get((name, loop_id)) if loop_id is not None else None
        connected = bool(warm and warm.client.alive())
        out.append(public_server(cfg, source=source, connected=connected))
    return out


def get_server(name: str) -> tuple[dict, str] | None:
    return _effective().get(str(name or ""))


# ---------------------------------------------------------------------------
# warm client lifecycle
# ---------------------------------------------------------------------------

def _current_loop_id() -> int | None:
    try:
        return id(asyncio.get_running_loop())
    except RuntimeError:
        return None


def _make_client(cfg: dict) -> McpClient:
    name = cfg["name"]
    if cfg["transport"] == "stdio":
        return McpClient.stdio(cfg["command"], cfg.get("args") or [],
                               env=cfg.get("env") or {},
                               cwd=cfg.get("cwd") or "", label=name)
    return McpClient.http(cfg["url"], headers=cfg.get("headers") or {},
                          label=name, timeout=cfg.get("timeout", 30.0))


def _ttimeout(cfg: dict, timeout: float | None) -> float:
    if timeout is None:
        return float(cfg.get("timeout", 30.0))
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        return float(cfg.get("timeout", 30.0))
    return max(0.1, min(120.0, value))


async def _close_warm(warm: _Warm) -> None:
    with contextlib.suppress(Exception):
        await warm.client.close()


async def disconnect(name: str) -> None:
    """Close the warm connection for one server (current event loop)."""
    loop_id = _current_loop_id()
    if loop_id is None:
        return
    key = (str(name), loop_id)
    _tools_cache.pop(key, None)
    warm = _clients.pop(key, None)
    if warm is not None:
        await _close_warm(warm)


async def disconnect_plugin(plugin_name: str) -> None:
    """Close warm connections contributed by one plugin."""
    loop_id = _current_loop_id()
    if loop_id is None:
        return
    source = f"plugin:{plugin_name}"
    for key, warm in list(_clients.items()):
        if key[1] == loop_id and warm.source == source:
            _clients.pop(key, None)
            _tools_cache.pop(key, None)
            await _close_warm(warm)


async def disconnect_all() -> None:
    """Close every warm MCP client on the current event loop."""
    loop_id = _current_loop_id()
    for key, warm in list(_clients.items()):
        if loop_id is None or key[1] == loop_id:
            _clients.pop(key, None)
            _tools_cache.pop(key, None)
            await _close_warm(warm)
    if loop_id is not None:
        for key in [k for k in _tools_cache if k[1] == loop_id]:
            _tools_cache.pop(key, None)


def shutdown_sync() -> None:
    """Best-effort process cleanup for interpreter exit (no event loop)."""
    for warm in list(_clients.values()):
        tr = warm.client.transport
        if isinstance(tr, StdioTransport):
            proc = tr._proc
            if proc is not None and proc.returncode is None:
                try:
                    if os.name != "nt":
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    else:
                        proc.terminate()
                except Exception:
                    pass
        with contextlib.suppress(Exception):
            tr._closed = True
    _clients.clear()
    _tools_cache.clear()


atexit.register(shutdown_sync)


async def _get_client(name: str, *, timeout: float | None = None
                      ) -> tuple[McpClient, dict, str]:
    name = str(name or "")
    found = get_server(name)
    if found is None:
        if not name or not NAME_RE.match(name):
            raise McpConfigError(f"Invalid MCP server name: {name!r}")
        raise McpNotFound(
            f"No MCP server named {name!r} is configured. Add one in the "
            "MCP servers card or with an MCP plugin.")
    cfg, source = found
    if not cfg.get("enabled", True):
        raise McpError(f"MCP server {name!r} is disabled. Enable it first.")
    loop_id = id(asyncio.get_running_loop())
    key = (name, loop_id)
    fp = json.dumps(cfg, sort_keys=True)
    warm = _clients.get(key)
    if warm is not None and warm.fp == fp and warm.client.alive():
        return warm.client, cfg, source
    if warm is not None:
        _clients.pop(key, None)
        _tools_cache.pop(key, None)
        await _close_warm(warm)
    client = _make_client(cfg)
    try:
        await client.initialize(timeout=_ttimeout(cfg, timeout))
    except Exception:
        with contextlib.suppress(Exception):
            await client.close()
        raise
    _clients[key] = _Warm(client=client, source=source, fp=fp)
    return client, cfg, source


# ---------------------------------------------------------------------------
# approval helpers
# ---------------------------------------------------------------------------

def _require_grant(grant: str, action: str, level: str) -> None:
    if not grant or not policy.is_granted(grant):
        policy.log("mcp", f"{action} (denied: no approval)", level, granted=False)
        raise PermissionError(
            f"{action} needs your approval ({level.upper()}). Approve it once "
            "in Mitsu first.")


# ---------------------------------------------------------------------------
# approvals-gated mutations
# ---------------------------------------------------------------------------

async def add_server(raw: dict, grant: str) -> dict:
    """Add or replace a user MCP server. Needs a live approval token."""
    _require_grant(grant, "add an MCP server", policy.CONFIRM)
    cfg = normalize_server(raw)
    name = cfg["name"]
    configs = _user_configs()
    existed = name in configs
    configs[name] = cfg
    _save_user_configs(configs)
    await disconnect(name)
    policy.log("mcp", f"{'update' if existed else 'add'} server {name}",
               policy.CONFIRM)
    return public_server(cfg, source="user")


async def remove_server(name: str, grant: str) -> dict:
    _require_grant(grant, f"remove MCP server {name}", policy.CONFIRM)
    name = str(name or "")
    configs = _user_configs()
    if name not in configs:
        found = _effective().get(name)
        if found is not None:
            source = found[1]
            owner = source.split(":", 1)[1] if source.startswith("plugin:") else "a plugin"
            raise McpError(
                f"MCP server {name!r} comes from plugin {owner!r}; disable or "
                "uninstall that plugin instead.")
        raise McpNotFound(f"No MCP server named {name!r} is configured.")
    configs.pop(name)
    _save_user_configs(configs)
    await disconnect(name)
    policy.log("mcp", f"remove server {name}", policy.CONFIRM)
    return {"ok": True, "name": name}


async def set_enabled(name: str, enabled: bool) -> dict:
    """Enable/disable a user server (like skills toggles: no approval)."""
    name = str(name or "")
    configs = _user_configs()
    if name not in configs:
        found = _effective().get(name)
        if found is not None:
            raise McpError(
                f"MCP server {name!r} comes from {found[1]}; toggle or remove "
                "the plugin that provides it instead.")
        raise McpNotFound(f"No MCP server named {name!r} is configured.")
    cfg = dict(configs[name])
    cfg["enabled"] = bool(enabled)
    configs[name] = normalize_server(cfg, name=name)
    _save_user_configs(configs)
    if not enabled:
        await disconnect(name)
    return public_server(cfg, source="user")


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------

def public_tool(tool: dict) -> dict:
    ann = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    title = tool.get("title") or ann.get("title") or ""
    return {
        "name": str(tool.get("name") or ""),
        "title": str(title or ""),
        "description": clip_text(str(tool.get("description") or ""), 1200),
        "inputSchema": tool.get("inputSchema") if isinstance(
            tool.get("inputSchema"), dict) else {},
        "readOnlyHint": bool(tool.get("readOnlyHint", ann.get("readOnlyHint", False))),
        "destructiveHint": bool(tool.get(
            "destructiveHint", ann.get("destructiveHint", False))),
        "idempotentHint": bool(tool.get(
            "idempotentHint", ann.get("idempotentHint", False))),
        "openWorldHint": bool(tool.get(
            "openWorldHint", ann.get("openWorldHint", False))),
    }


async def _client_tools(name: str, client: McpClient, cfg: dict,
                        timeout: float | None) -> list[dict]:
    loop_id = id(asyncio.get_running_loop())
    key = (name, loop_id)
    cached = _tools_cache.get(key)
    if cached is not None:
        return cached
    tools = await client.list_tools(timeout=_ttimeout(cfg, timeout))
    _tools_cache[key] = tools
    return tools


async def _list_call(name: str, method: str, parser, timeout: float | None):
    """List/read RPC with one reconnect on a dropped warm connection."""
    last: Exception | None = None
    for attempt in range(2):
        client, cfg, _source = await _get_client(name, timeout=timeout)
        try:
            return parser(await method(client, _ttimeout(cfg, timeout)))
        except McpError as exc:
            last = exc
            await disconnect(name)
            if attempt:
                break
    raise last if last is not None else McpError("MCP request failed.")


async def list_tools(name: str, timeout: float | None = None) -> list[dict]:
    """List a server's tools (connects lazily; no approval needed)."""
    async def rpc(client, wait):
        loop_id = id(asyncio.get_running_loop())
        tools = await client.list_tools(timeout=wait)
        _tools_cache[(str(name), loop_id)] = tools
        return tools

    raw = await _list_call(name, rpc, lambda tools: tools, timeout)
    return [public_tool(t) for t in raw if isinstance(t, dict)]


async def call_tool(name: str, tool: str, arguments: dict | None,
                    grant: str, timeout: float | None = None) -> dict:
    """Call one MCP tool. Always needs a live approval token.

    Destructive tools are audited at SENSITIVE, others at CONFIRM. The caller
    owns the token and revokes it after this returns.
    """
    name = str(name or "")
    tool = str(tool or "").strip()
    if not tool:
        raise McpConfigError("A tool name is required.")
    args = {} if arguments is None else arguments
    if not isinstance(args, dict):
        raise McpConfigError("Tool arguments must be a JSON object.")

    _require_grant(grant, f"call MCP tool {name}/{tool}", policy.CONFIRM)

    client, cfg, _source = await _get_client(name, timeout=timeout)
    wait = _ttimeout(cfg, timeout)
    try:
        raw_tools = await _client_tools(name, client, cfg, timeout)
    except McpError:
        await disconnect(name)
        raise
    descriptor = next((t for t in raw_tools
                       if isinstance(t, dict) and t.get("name") == tool), None)
    if descriptor is None:
        available = ", ".join(sorted(str(t.get("name")) for t in raw_tools
                                     if isinstance(t, dict) and t.get("name")))
        raise McpError(
            f"MCP server {name!r} has no tool named {tool!r}."
            + (f" Available tools: {available}." if available else ""))
    info = public_tool(descriptor)
    level = policy.SENSITIVE if info["destructiveHint"] else policy.CONFIRM
    policy.log("mcp", f"call {name}/{tool}", level)
    try:
        result = await client.call_tool(tool, args, timeout=wait)
    except McpError:
        await disconnect(name)
        raise
    is_error = bool(result.get("isError"))
    text = flatten_result(result) or "(no output)"
    return {"ok": not is_error, "server": name, "tool": tool,
            "is_error": is_error, "destructive": info["destructiveHint"],
            "text": text}


# ---------------------------------------------------------------------------
# resources + prompts (read-only, no approval)
# ---------------------------------------------------------------------------

def _public_resource(item: dict) -> dict:
    return {
        "uri": str(item.get("uri") or ""),
        "name": str(item.get("name") or ""),
        "description": clip_text(str(item.get("description") or ""), 600),
        "mimeType": str(item.get("mimeType") or ""),
    }


async def list_resources(name: str, timeout: float | None = None) -> list[dict]:
    async def rpc(client, wait):
        return await client.list_resources(timeout=wait)
    items = await _list_call(name, rpc, lambda xs: xs, timeout)
    return [_public_resource(x) for x in items if isinstance(x, dict)]


async def read_resource(name: str, uri: str, timeout: float | None = None) -> dict:
    uri = str(uri or "").strip()
    if not uri:
        raise McpConfigError("A resource uri is required.")

    async def rpc(client, wait):
        return await client.read_resource(uri, timeout=wait)
    result = await _list_call(name, rpc, lambda res: res, timeout)
    parts: list[str] = []
    for item in (result.get("contents") or []):
        if not isinstance(item, dict):
            continue
        if item.get("text") is not None:
            parts.append(str(item.get("text")))
        elif item.get("blob") is not None:
            parts.append(f"[binary resource {item.get('uri') or uri}, "
                         f"{len(str(item.get('blob')))} base64 chars]")
    text = clip_text("\n".join(parts).strip()) or "(empty resource)"
    return {"ok": True, "server": str(name), "uri": uri, "text": text}


async def list_prompts(name: str, timeout: float | None = None) -> list[dict]:
    async def rpc(client, wait):
        return await client.list_prompts(timeout=wait)
    items = await _list_call(name, rpc, lambda xs: xs, timeout)
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        args = []
        for a in (item.get("arguments") or []):
            if isinstance(a, dict):
                args.append({"name": str(a.get("name") or ""),
                             "description": str(a.get("description") or ""),
                             "required": bool(a.get("required"))})
        out.append({"name": str(item.get("name") or ""),
                    "description": clip_text(str(item.get("description") or ""), 600),
                    "arguments": args})
    return out


async def get_prompt(name: str, prompt: str, arguments: dict | None = None,
                     timeout: float | None = None) -> dict:
    prompt = str(prompt or "").strip()
    args = {} if arguments is None else arguments
    if not prompt:
        raise McpConfigError("A prompt name is required.")
    if not isinstance(args, dict):
        raise McpConfigError("Prompt arguments must be a JSON object.")

    async def rpc(client, wait):
        return await client.get_prompt(prompt, args, timeout=wait)
    result = await _list_call(name, rpc, lambda res: res, timeout)
    parts: list[str] = []
    for msg in (result.get("messages") or []):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        text = flatten_result({"content": [content]}) if isinstance(content, dict) else str(content or "")
        if text:
            parts.append(f"{msg.get('role') or 'user'}: {text}")
    return {"ok": True, "server": str(name), "name": prompt,
            "description": str(result.get("description") or ""),
            "text": clip_text("\n".join(parts).strip()) or "(empty prompt)"}
