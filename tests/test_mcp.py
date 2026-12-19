"""MCP client + manager: config/redaction, approvals, stdio, HTTP, resources."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from mitsu.mcp import manager
from mitsu.mcp.client import McpError
from mitsu.mcp.config import McpConfigError, normalize_server, public_server
from mitsu.permissions import policy

from fake_mcp_http import FakeHttpMcp

FAKE = Path(__file__).with_name("fake_mcp_server.py")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MITSU_PLUGIN_DIRS", str(tmp_path / "plugins"))
    policy.reset_kill()
    yield
    manager.shutdown_sync()
    manager._clients.clear()
    manager._tools_cache.clear()


def _stdio_cfg(tmp_path, name="fake", *, env=None, timeout=10.0):
    cfg = {
        "name": name, "transport": "stdio",
        "command": sys.executable, "args": [str(FAKE)],
        "timeout": timeout,
    }
    if env:
        cfg["env"] = env
    return cfg


def _log_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# config + approvals
# ---------------------------------------------------------------------------

def test_config_validation_and_redaction(tmp_path):
    # Add requires a live approval token; denied attempts are audited.
    with pytest.raises(PermissionError):
        asyncio.run(manager.add_server(_stdio_cfg(tmp_path), ""))
    with pytest.raises(PermissionError):
        asyncio.run(manager.add_server(_stdio_cfg(tmp_path), "not-granted"))
    assert any(h["tool"] == "mcp" and h["granted"] is False
               for h in policy.history())

    cfg = _stdio_cfg(tmp_path, env={"FAKE_TOKEN": "supersecret-value"})
    token = "mcp-add-1"
    policy.grant(token)
    try:
        pub = asyncio.run(manager.add_server(cfg, token))
    finally:
        policy.revoke(token)
    assert pub["name"] == "fake" and pub["source"] == "user" and pub["enabled"]
    assert pub["env_keys"] == ["FAKE_TOKEN"] and pub["env_count"] == 1
    assert "supersecret-value" not in json.dumps(pub)

    # Stored locally (with secret) but list_servers never leaks the value.
    saved = json.loads((Path(manager.mcp_path())).read_text())
    assert saved["servers"]["fake"]["env"] == {"FAKE_TOKEN": "supersecret-value"}
    listed = manager.list_servers()
    assert [s["name"] for s in listed] == ["fake"]
    assert "supersecret-value" not in json.dumps(listed)

    # Update replaces in place.
    token = "mcp-update-1"
    policy.grant(token)
    try:
        pub2 = asyncio.run(manager.add_server(
            {**cfg, "description": "updated"}, token))
    finally:
        policy.revoke(token)
    assert pub2["description"] == "updated"
    assert len(manager.list_servers()) == 1

    # Invalid configs are rejected with readable config errors.
    bad = [
        {**cfg, "name": "_bad"},
        {**cfg, "name": "has space"},
        {**cfg, "name": "a" * 49},
        {**cfg, "transport": "websocket"},
        {"name": "x", "transport": "stdio", "command": ""},
        {**cfg, "timeout": 0},
        {**cfg, "timeout": 121},
        {**cfg, "args": "not-a-list"},
        {**cfg, "env": {"1BAD": "x"}},
        {**cfg, "env": {"OK": ["x"]}},
        {**cfg, "cwd": str(tmp_path / "missing")},
        {"name": "x", "transport": "http", "url": "ftp://example.test/mcp"},
        {"name": "x", "transport": "http", "url": ""},
        {"name": "x", "transport": "http", "url": "http://example.test",
         "headers": {"Bad Header": "x"}},
    ]
    for item in bad:
        with pytest.raises(McpConfigError):
            normalize_server(item)

    # HTTP header values are redacted too.
    http_cfg = normalize_server({
        "name": "remote", "transport": "http",
        "url": "http://127.0.0.1:1/mcp",
        "headers": {"Authorization": "Bearer hidden-token"}})
    pub_http = public_server(http_cfg, source="user")
    assert pub_http["header_keys"] == ["Authorization"]
    assert pub_http["header_count"] == 1
    assert "hidden-token" not in json.dumps(pub_http)
    assert "command" not in pub_http

    # Remove needs approval; wrong token denied and leaves config intact.
    with pytest.raises(PermissionError):
        asyncio.run(manager.remove_server("fake", "nope"))
    assert manager.get_server("fake") is not None
    token = "mcp-rm-1"
    policy.grant(token)
    try:
        res = asyncio.run(manager.remove_server("fake", token))
    finally:
        policy.revoke(token)
    assert res == {"ok": True, "name": "fake"}
    assert manager.list_servers() == []
    # Even a missing name requires approval first.
    with pytest.raises(PermissionError):
        asyncio.run(manager.remove_server("fake", "whatever"))
    policy.grant("mcp-rm-again")
    try:
        with pytest.raises(manager.McpNotFound):
            asyncio.run(manager.remove_server("fake", "mcp-rm-again"))
    finally:
        policy.revoke("mcp-rm-again")
    with pytest.raises(McpConfigError):
        asyncio.run(manager.list_tools("../escape"))
    with pytest.raises(manager.McpNotFound):
        asyncio.run(manager.list_tools("ghost"))


def test_stdio_tools_approval_cache_and_failures(tmp_path):
    log = tmp_path / "mcp.log"
    cfg = _stdio_cfg(tmp_path, env={"FAKE_MCP_LOG": str(log)})
    token = "add-fake"
    policy.grant(token)
    asyncio.run(manager.add_server(cfg, token))
    policy.revoke(token)

    async def go():
        try:
            assert manager.list_servers()[0]["connected"] is False
            # Listing tools connects lazily and needs no approval.
            tools = await manager.list_tools("fake")
            assert [t["name"] for t in tools] == ["echo", "add", "wipe", "fail", "slow"]
            by_name = {t["name"]: t for t in tools}
            assert by_name["echo"]["readOnlyHint"] is True
            assert by_name["wipe"]["destructiveHint"] is True
            assert by_name["add"]["inputSchema"]["required"] == ["a", "b"]
            assert manager.list_servers()[0]["connected"] is True
            # Pagination across 3 pages did not start multiple processes.
            assert len([e for e in _log_events(log) if e["event"] == "start"]) == 1

            # Tool calls require a live approval token.
            with pytest.raises(PermissionError):
                await manager.call_tool("fake", "echo", {"text": "x"}, "bogus")
            denied = [h for h in policy.history()
                      if h["tool"] == "mcp" and h["granted"] is False]
            assert any("fake/echo" in h["action"] for h in denied)

            tok = "call-echo"
            policy.grant(tok)
            res = await manager.call_tool("fake", "echo", {"text": "hi"}, tok)
            policy.revoke(tok)
            assert res["ok"] is True and res["text"] == "echo: hi"
            assert res["destructive"] is False and res["is_error"] is False

            tok = "call-add"
            policy.grant(tok)
            res = await manager.call_tool("fake", "add", {"a": 2, "b": 3}, tok)
            policy.revoke(tok)
            assert res["text"] == "sum: 5"
            # Warm connection reused: still one process start.
            starts = [e for e in _log_events(log) if e["event"] == "start"]
            assert len(starts) == 1
            calls = [e for e in _log_events(log) if e["event"] == "call"]
            assert [c["tool"] for c in calls] == ["echo", "add"]
            assert calls[1]["arguments"] == {"a": 2, "b": 3}

            # Destructive tools audit at SENSITIVE.
            tok = "call-wipe"
            policy.grant(tok)
            res = await manager.call_tool("fake", "wipe", {"target": "tmp"}, tok)
            policy.revoke(tok)
            assert res["ok"] and res["text"] == "wiped tmp" and res["destructive"]
            last_audit = [h for h in policy.history() if h["tool"] == "mcp"][-1]
            assert last_audit["action"] == "call fake/wipe"
            assert last_audit["level"] == policy.SENSITIVE
            assert last_audit["granted"] is True

            # A tool that reports isError is returned as ok=False, not raised.
            tok = "call-fail"
            policy.grant(tok)
            res = await manager.call_tool("fake", "fail", {}, tok)
            policy.revoke(tok)
            assert res["ok"] is False and res["is_error"] is True
            assert "intentional failure" in res["text"]

            # Unknown tools are rejected before reaching the server.
            tok = "call-unknown"
            policy.grant(tok)
            with pytest.raises(McpError, match="no tool named"):
                await manager.call_tool("fake", "nope", {}, tok)
            policy.revoke(tok)
            with pytest.raises(McpConfigError):
                await manager.call_tool("fake", "echo", ["not", "dict"], "x")

            # Slow tool times out and drops the stuck process.
            tok = "call-slow"
            policy.grant(tok)
            with pytest.raises(McpError, match="timed out"):
                await manager.call_tool("fake", "slow", {"seconds": 5}, tok,
                                        timeout=0.4)
            policy.revoke(tok)
            # Next call transparently reconnects.
            tok = "call-after-timeout"
            policy.grant(tok)
            res = await manager.call_tool("fake", "echo", {"text": "again"}, tok,
                                          timeout=10)
            policy.revoke(tok)
            assert res["text"] == "echo: again"
            assert len([e for e in _log_events(log) if e["event"] == "start"]) == 2

            # Explicit disconnect forces a fresh process.
            await manager.disconnect("fake")
            assert manager.list_servers()[0]["connected"] is False
            await manager.list_tools("fake")
            assert len([e for e in _log_events(log) if e["event"] == "start"]) == 3

            # Disabling errors and disconnects; re-enabling allows lazy connect.
            off = await manager.set_enabled("fake", False)
            assert off["enabled"] is False
            with pytest.raises(McpError, match="disabled"):
                await manager.list_tools("fake")
            on = await manager.set_enabled("fake", True)
            assert on["enabled"] is True
            await manager.list_tools("fake")
            assert len([e for e in _log_events(log) if e["event"] == "start"]) == 4

            # Removing a connected server disconnects it.
            tok = "rm-fake"
            policy.grant(tok)
            await manager.remove_server("fake", tok)
            policy.revoke(tok)
            assert manager.list_servers() == []
        finally:
            await manager.disconnect_all()

    asyncio.run(go())


def test_stdio_crash_reports_stderr_and_reconnects(tmp_path):
    log = tmp_path / "crash.log"
    cfg = _stdio_cfg(tmp_path, name="crasher", env={
        "FAKE_MCP_LOG": str(log), "FAKE_MCP_CRASH_ON": "call:fail"})
    token = "add-crasher"
    policy.grant(token)
    asyncio.run(manager.add_server(cfg, token))
    policy.revoke(token)

    async def go():
        try:
            tools = await manager.list_tools("crasher")
            assert len(tools) == 5
            tok = "crash"
            policy.grant(tok)
            with pytest.raises(McpError) as info:
                await manager.call_tool("crasher", "fail", {}, tok)
            policy.revoke(tok)
            text = str(info.value)
            assert "crasher" in text
            assert ("closed" in text or "not running" in text)
            assert "fake-mcp banner" in text  # stderr tail is surfaced

            tok = "after-crash"
            policy.grant(tok)
            res = await manager.call_tool("crasher", "echo", {"text": "ok"}, tok)
            policy.revoke(tok)
            assert res["text"] == "echo: ok"
            assert len([e for e in _log_events(log) if e["event"] == "start"]) == 2
        finally:
            await manager.disconnect_all()

    asyncio.run(go())


def test_stdio_resources_and_prompts(tmp_path):
    cfg = _stdio_cfg(tmp_path, name="res")
    token = "add-res"
    policy.grant(token)
    asyncio.run(manager.add_server(cfg, token))
    policy.revoke(token)

    async def go():
        try:
            resources = await manager.list_resources("res")
            assert [r["uri"] for r in resources] == ["fake://readme", "fake://binary"]
            assert resources[0]["mimeType"] == "text/plain"

            read = await manager.read_resource("res", "fake://readme")
            assert read["ok"] and read["uri"] == "fake://readme"
            assert "readme contents" in read["text"]
            binary = await manager.read_resource("res", "fake://binary")
            assert "binary resource" in binary["text"]
            with pytest.raises(McpError, match="Resource not found"):
                await manager.read_resource("res", "fake://missing")
            with pytest.raises(McpConfigError):
                await manager.read_resource("res", "  ")

            prompts = await manager.list_prompts("res")
            assert [p["name"] for p in prompts] == ["greet"]
            assert prompts[0]["arguments"][0]["required"] is True
            got = await manager.get_prompt("res", "greet", {"name": "Ada"})
            assert got["ok"] and "Hello Ada!" in got["text"]
            assert got["text"].startswith("user: ")
            with pytest.raises(McpConfigError):
                await manager.get_prompt("res", "", {})
            with pytest.raises(McpConfigError):
                await manager.get_prompt("res", "greet", ["bad"])
        finally:
            await manager.disconnect_all()

    asyncio.run(go())


def test_http_streamable_transport(tmp_path):
    srv = FakeHttpMcp()
    try:
        cfg = {
            "name": "web", "transport": "http", "url": srv.url,
            "headers": {"Authorization": "Bearer hidden", "X-Custom": "yes"},
            "timeout": 10,
        }
        token = "add-web"
        policy.grant(token)
        pub = asyncio.run(manager.add_server(cfg, token))
        policy.revoke(token)
        assert pub["transport"] == "http" and pub["url"] == srv.url
        assert pub["header_keys"] == ["Authorization", "X-Custom"]
        assert "hidden" not in json.dumps(pub)

        async def go():
            try:
                tools = await manager.list_tools("web")
                # 3 tools across 2 SSE pages (2 per page).
                assert [t["name"] for t in tools] == [
                    "http_echo", "http_wipe", "http_fail"]
                by_name = {t["name"]: t for t in tools}
                assert by_name["http_echo"]["readOnlyHint"] is True
                assert by_name["http_wipe"]["destructiveHint"] is True

                reqs = srv.requests
                methods = [r["payload"].get("method") for r in reqs]
                assert methods[0] == "initialize"
                assert "notifications/initialized" in methods
                assert methods.count("tools/list") == 2
                # Initial request has no session; later ones carry the session id.
                assert "mcp-session-id" not in reqs[0]["headers"]
                for r in reqs[1:]:
                    assert r["headers"].get("mcp-session-id") == "sess-http-test-1"
                    assert r["headers"].get("mcp-protocol-version") == "2024-11-05"
                    assert r["headers"].get("authorization") == "Bearer hidden"
                    assert r["headers"].get("x-custom") == "yes"
                second_list = [r for r in reqs
                               if r["payload"].get("method") == "tools/list"][1]
                assert second_list["payload"]["params"].get("cursor") == "page:2"

                tok = "http-echo"
                policy.grant(tok)
                res = await manager.call_tool("web", "http_echo", {"text": "yo"}, tok)
                policy.revoke(tok)
                assert res["ok"] and res["text"] == 'http:http_echo:{"text": "yo"}'

                tok = "http-fail"
                policy.grant(tok)
                res = await manager.call_tool("web", "http_fail", {}, tok)
                policy.revoke(tok)
                assert res["ok"] is False and res["text"] == "http failure"

                resources = await manager.list_resources("web")
                assert [r["uri"] for r in resources] == ["http://fake/doc"]
                read = await manager.read_resource("web", "http://fake/doc")
                assert read["text"] == "http resource contents"

                prompts = await manager.list_prompts("web")
                assert [p["name"] for p in prompts] == ["http_prompt"]
                got = await manager.get_prompt("web", "http_prompt", {"topic": "mcp"})
                assert "prompt about mcp" in got["text"]
            finally:
                await manager.disconnect_all()

        asyncio.run(go())
    finally:
        srv.close()
