"""Validation and public (redacted) views of MCP server configs."""
from __future__ import annotations

import re
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


class McpConfigError(ValueError):
    """Invalid MCP server configuration or tool arguments."""


def _str_list(value, field: str, limit: int = 100) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise McpConfigError(f"{field} must be a list of strings.")
    if len(value) > limit:
        raise McpConfigError(f"{field} has too many entries (max {limit}).")
    out: list[str] = []
    for item in value:
        if isinstance(item, (dict, list)) or item is None:
            raise McpConfigError(f"{field} must contain only strings.")
        text = str(item)
        if "\x00" in text or "\n" in text:
            raise McpConfigError(f"{field} entries must be single-line strings.")
        if len(text) > 2000:
            raise McpConfigError(f"{field} entry is too long (max 2000 chars).")
        out.append(text)
    return out


def _str_map(value, field: str, key_re: re.Pattern, limit: int = 100) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpConfigError(f"{field} must be an object of string values.")
    if len(value) > limit:
        raise McpConfigError(f"{field} has too many entries (max {limit}).")
    out: dict[str, str] = {}
    for raw_key, raw_val in value.items():
        key = str(raw_key)
        if not key_re.match(key):
            raise McpConfigError(f"{field} has an invalid key: {key!r}")
        if raw_val is None or isinstance(raw_val, (dict, list)):
            raise McpConfigError(f"{field}.{key} must be a string.")
        text = str(raw_val)
        if "\x00" in text or "\r" in text or "\n" in text:
            raise McpConfigError(f"{field}.{key} must be a single-line string.")
        if len(text) > 8000:
            raise McpConfigError(f"{field}.{key} is too long (max 8000 chars).")
        out[key] = text
    return out


def normalize_server(data: dict, *, name: str | None = None) -> dict:
    """Validate one server config and return the canonical internal dict.

    The returned dict contains secret env/header values; never send it
    directly to the UI or an API response. Use :func:`public_server`.
    """
    if not isinstance(data, dict):
        raise McpConfigError("Server config must be an object.")
    raw_name = name if name is not None else data.get("name")
    server_name = str(raw_name or "").strip()
    if not NAME_RE.match(server_name):
        raise McpConfigError(
            "Server name must be 1-48 chars: letters, digits, '.', '_' or '-', "
            "starting with a letter or digit.")

    transport = str(data.get("transport") or "stdio").strip().lower()
    if transport not in ("stdio", "http"):
        raise McpConfigError("transport must be 'stdio' or 'http'.")

    try:
        timeout = float(data.get("timeout", 30.0) if data.get("timeout") not in (None, "") else 30.0)
    except (TypeError, ValueError):
        raise McpConfigError("timeout must be a number of seconds.") from None
    if not (1.0 <= timeout <= 120.0):
        raise McpConfigError("timeout must be between 1 and 120 seconds.")

    description = data.get("description")
    description = "" if description is None else str(description).strip()[:400]
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool):
        raise McpConfigError("enabled must be true or false.")

    cfg: dict = {
        "name": server_name,
        "transport": transport,
        "command": "",
        "args": [],
        "env": {},
        "cwd": "",
        "url": "",
        "headers": {},
        "enabled": enabled,
        "description": description,
        "timeout": timeout,
    }

    if transport == "stdio":
        command = str(data.get("command") or "").strip()
        if not command:
            raise McpConfigError("A stdio server needs a 'command'.")
        if "\x00" in command or "\n" in command or len(command) > 1024:
            raise McpConfigError("command must be a single-line string (max 1024 chars).")
        cfg["command"] = command
        cfg["args"] = _str_list(data.get("args"), "args")
        cfg["env"] = _str_map(data.get("env"), "env", _ENV_KEY_RE)
        cwd = str(data.get("cwd") or "").strip()
        if cwd:
            try:
                resolved = Path(cwd).expanduser()
            except (OSError, RuntimeError) as exc:
                raise McpConfigError(f"Invalid cwd: {exc}") from None
            if not resolved.is_dir():
                raise McpConfigError(f"cwd is not an existing folder: {cwd}")
            cfg["cwd"] = str(resolved)
    else:
        url = str(data.get("url") or "").strip()
        if not url:
            raise McpConfigError("An HTTP MCP server needs a 'url'.")
        if len(url) > 2048 or "\n" in url or "\x00" in url:
            raise McpConfigError("url is invalid or too long.")
        try:
            import httpx
            parsed = httpx.URL(url)
        except Exception as exc:
            raise McpConfigError(f"Invalid MCP url: {exc}") from None
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise McpConfigError("MCP url must be an http:// or https:// URL.")
        cfg["url"] = url
        cfg["headers"] = _str_map(data.get("headers"), "headers", _HEADER_RE,
                                 limit=50)

    return cfg


def public_server(cfg: dict, source: str = "user", connected: bool = False) -> dict:
    """Server view without env/header *values* (keys/counts only)."""
    out = {
        "name": cfg["name"],
        "transport": cfg["transport"],
        "enabled": bool(cfg.get("enabled", True)),
        "description": cfg.get("description", ""),
        "timeout": cfg.get("timeout", 30.0),
        "source": source,
        "connected": bool(connected),
        "env_keys": sorted((cfg.get("env") or {}).keys()),
        "header_keys": sorted((cfg.get("headers") or {}).keys()),
        "env_count": len(cfg.get("env") or {}),
        "header_count": len(cfg.get("headers") or {}),
    }
    if cfg["transport"] == "stdio":
        out.update({"command": cfg.get("command", ""),
                    "args": list(cfg.get("args") or []),
                    "cwd": cfg.get("cwd", "")})
    else:
        out.update({"url": cfg.get("url", "")})
    return out
