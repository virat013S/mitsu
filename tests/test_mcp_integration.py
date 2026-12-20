"""MCP + plugins wiring: coder tools, brain routing/approvals, REST routes."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mitsu.agents import coder
from mitsu.brain import agent
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.mcp import manager as mcp_manager
from mitsu.permissions import policy
from mitsu.server import api
from mitsu.tasks.manager import TaskManager

FAKE = Path(__file__).with_name("fake_mcp_server.py")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MITSU_PLUGIN_DIRS", str(tmp_path / "plugins"))
    monkeypatch.setenv("MITSU_SKILLS_DIRS", "")
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    policy.reset_kill()
    yield
    mcp_manager.shutdown_sync()
    mcp_manager._clients.clear()
    mcp_manager._tools_cache.clear()
    policy.reset_kill()


def _profile(tmp_path) -> UserProfile:
    return UserProfile(display_name="Test", default_provider="ollama",
                       default_model="test-model",
                       workspace_dir=str(tmp_path / "ws"))


def _fake_cfg(name: str = "fake", log: Path | None = None) -> dict:
    cfg = {"name": name, "transport": "stdio", "command": sys.executable,
           "args": [str(FAKE)], "timeout": 10}
    if log is not None:
        cfg["env"] = {"FAKE_MCP_LOG": str(log), "FAKE_SECRET": "hidden"}
    return cfg


def _add_server(cfg: dict) -> dict:
    token = f"add-{cfg['name']}"
    policy.grant(token)
    try:
        return asyncio.run(mcp_manager.add_server(cfg, token))
    finally:
        policy.revoke(token)


def _make_plugin(folder: Path, name: str = "brain-plug") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.json").write_text(json.dumps({
        "name": name, "version": "1.2.3", "description": "Brain test plugin",
        "mcp": [_fake_cfg("plug_srv")],
    }), encoding="utf-8")
    skill = folder / "skills" / f"{name}-skill"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {name}-skill\ndescription: Plugin skill\n---\n\nDo it.\n",
        encoding="utf-8")
    return folder


# ---------------------------------------------------------------------------
# coder ToolBox
# ---------------------------------------------------------------------------

def test_coder_mcp_tools_and_prompt(tmp_path):
    _add_server(_fake_cfg("fake", tmp_path / "mcp.log"))
    ws = tmp_path / "ws"
    ws.mkdir()
    token = "task-mcp-grant"
    policy.grant(token)
    tm = TaskManager()
    box = coder.ToolBox(str(ws), token, coder.Control(tm, tm.create("mcp tool")))

    assert {"mcp_servers", "mcp_tools", "mcp_call"} <= set(coder.TOOL_NAMES)
    assert coder._normal_tool("mcp__fake__echo") == "mcp__fake__echo"
    assert coder._normal_tool("mcp_list_servers") == "mcp_servers"
    assert "mcp_call" in coder.SYSTEM_PROMPT
    assert "mcp__<server>__<tool>" in coder.SYSTEM_PROMPT
    assert "5d." in coder.SYSTEM_PROMPT
    assert "mcp_call" in coder.describe_action(
        {"tool": "mcp_call", "args": {"server": "fake", "tool": "echo"}})
    assert "fake/echo" in coder.describe_action(
        {"tool": "mcp__fake__echo", "args": {}})

    async def go():
        try:
            res = await box.execute({"tool": "mcp_servers", "args": {}})
            assert res["ok"] and "fake" in res["text"] and "stdio" in res["text"]
            res = await box.execute({"tool": "mcp_list_servers", "args": {}})
            assert res["ok"] and "fake" in res["text"]

            res = await box.execute({"tool": "mcp_tools", "args": {"server": "fake"}})
            assert res["ok"]
            assert "echo(text*)" in res["text"]
            assert "[read-only]" in res["text"]
            assert "wipe(target*)" in res["text"] and "[destructive]" in res["text"]

            res = await box.execute({"tool": "mcp_call", "args": {
                "server": "fake", "tool": "echo",
                "arguments": '{"text":"hey"}'}})
            assert res["ok"] and "echo: hey" in res["text"]

            # Direct mcp__<server>__<tool> call with raw args.
            res = await box.execute({"tool": "mcp__fake__add",
                                     "args": {"a": 4, "b": 5}})
            assert res["ok"] and "sum: 9" in res["text"]
            res = await box.execute({"tool": "mcp__fake__wipe",
                                     "args": {"target": "x"}})
            assert res["ok"] and "wiped x" in res["text"]

            # A tool that reports isError becomes a failed tool result.
            res = await box.execute({"tool": "mcp_call", "args": {
                "server": "fake", "tool": "fail"}})
            assert not res["ok"] and "intentional failure" in res["text"]

            # Argument / server errors are readable tool failures.
            res = await box.execute({"tool": "mcp_tools", "args": {}})
            assert not res["ok"] and "needs a 'server'" in res["text"]
            res = await box.execute({"tool": "mcp_tools", "args": {"server": "ghost"}})
            assert not res["ok"]
            res = await box.execute({"tool": "mcp_call", "args": {
                "server": "fake", "tool": "echo", "arguments": "[not-json"}})
            assert not res["ok"] and "valid JSON" in res["text"]
            res = await box.execute({"tool": "mcp_call", "args": {
                "server": "fake", "tool": "echo", "arguments": [1, 2]}})
            assert not res["ok"] and "JSON object" in res["text"]

            # Without the task's live grant, calls refuse.
            policy.revoke(token)
            res = await box.execute({"tool": "mcp_call", "args": {
                "server": "fake", "tool": "echo", "arguments": {"text": "no"}}})
            assert not res["ok"] and "approval" in res["text"].lower()
        finally:
            await mcp_manager.disconnect_all()

    try:
        asyncio.run(go())
    finally:
        policy.revoke(token)


# ---------------------------------------------------------------------------
# brain routing + pending actions
# ---------------------------------------------------------------------------

def test_brain_mcp_and_plugin_routes(tmp_path):
    _add_server(_fake_cfg("fake", tmp_path / "mcp.log"))
    profile = _profile(tmp_path)
    mem = MemoryStore()

    reply = asyncio.run(agent.handle("mcp servers", profile, mem))
    assert reply and reply.route == "agent: mcp servers"
    assert "fake" in reply.text and "stdio" in reply.text
    assert "hidden" not in reply.text

    reply = asyncio.run(agent.handle("mcp tools fake", profile, mem))
    assert reply and reply.route == "agent: mcp tools"
    assert "echo" in reply.text and "wipe" in reply.text
    assert "destructive" in reply.text and "read-only" in reply.text

    # With one enabled server, bare "mcp tools" picks it.
    reply = asyncio.run(agent.handle("mcp tools", profile, mem))
    assert reply and reply.route == "agent: mcp tools" and "fake" in reply.text

    reply = asyncio.run(agent.handle("mcp tools ghost", profile, mem))
    assert reply and "couldn't" in reply.text.lower()

    _make_plugin(tmp_path / "plugins" / "brain-plug")
    reply = asyncio.run(agent.handle("list plugins", profile, mem))
    assert reply and reply.route == "agent: plugins"
    assert "brain-plug" in reply.text and "1.2.3" in reply.text
    assert "brain-plug-skill" in reply.text and "plug_srv" in reply.text

    reply = asyncio.run(agent.handle("what can you do?", profile, mem))
    assert reply and "MCP" in reply.text and "plugins" in reply.text

    # "call mcp" queues an approval; approving runs the real tool.
    reply = asyncio.run(agent.handle(
        'call mcp fake echo {"text": "brain"}', profile, mem))
    assert reply and reply.approval
    assert reply.approval["level"] == policy.CONFIRM
    assert "fake/echo" in reply.text
    pid = reply.approval["id"]

    denied = asyncio.run(agent.execute_pending(pid, "", profile))
    assert "won't" in denied["text"].lower()
    assert denied["ok"] is False
    assert any(h["tool"] == "agent" and "denied mcp" in h["action"]
               for h in policy.history())

    reply = asyncio.run(agent.handle(
        'call mcp fake echo {"text": "brain"}', profile, mem))
    pid = reply.approval["id"]
    bad = asyncio.run(agent.execute_pending(pid, "not-a-token", profile))
    assert "fresh approval" in bad["text"].lower()
    token = "brain-mcp-1"
    policy.grant(token)
    ok = asyncio.run(agent.execute_pending(pid, token, profile))
    assert ok["ok"] is True and ok["route"] == "agent: mcp call"
    assert "echo: brain" in ok["text"]
    assert not policy.is_granted(token), "execute_pending consumes the token"
    assert any(h["tool"] == "mcp" and h["action"] == "call fake/echo"
               and h["granted"] is True for h in policy.history())

    # Destructive tool approval is classified SENSITIVE and audited as such.
    reply = asyncio.run(agent.handle(
        'call mcp fake wipe {"target": "all"}', profile, mem))
    assert reply and reply.approval["level"] == policy.SENSITIVE
    token = "brain-mcp-wipe"
    policy.grant(token)
    res = asyncio.run(agent.execute_pending(reply.approval["id"], token, profile))
    assert res["ok"] is True and "wiped all" in res["text"]
    wipe_audit = [h for h in policy.history()
                  if h["tool"] == "mcp" and h["action"] == "call fake/wipe"]
    assert wipe_audit and wipe_audit[-1]["level"] == policy.SENSITIVE

    # Unknown tool / bad JSON are handled before queueing anything.
    reply = asyncio.run(agent.handle('call mcp fake nope {}', profile, mem))
    assert reply and reply.approval is None and "no tool named" in reply.text
    reply = asyncio.run(agent.handle('call mcp fake echo {not json}', profile, mem))
    assert reply and reply.approval is None and "valid JSON" in reply.text
    reply = asyncio.run(agent.handle('call mcp fake echo [1,2]', profile, mem))
    assert reply is None or reply.approval is None

    # Server-side tool error surfaces as ok=False through pending execution.
    reply = asyncio.run(agent.handle('call mcp fake fail {}', profile, mem))
    token = "brain-mcp-fail"
    policy.grant(token)
    res = asyncio.run(agent.execute_pending(reply.approval["id"], token, profile))
    assert res["ok"] is False and "intentional failure" in res["text"]
    assert res["route"] == "agent: mcp tool error"
    asyncio.run(mcp_manager.disconnect_all())


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

def test_rest_mcp_routes_and_approval(tmp_path):
    log = tmp_path / "rest.log"
    client = TestClient(api.app)
    cfg = _fake_cfg("fake", log)

    assert client.get("/api/mcp/servers").json() == {"servers": []}

    # Add requires approval, audited when denied.
    r = client.post("/api/mcp/servers", json=cfg)
    assert r.status_code == 403 and "approval" in r.json()["detail"].lower()
    assert any(h["tool"] == "mcp" and h["granted"] is False
               for h in policy.history())
    assert client.get("/api/mcp/servers").json() == {"servers": []}

    policy.grant("rest-add")
    r = client.post("/api/mcp/servers", json={**cfg, "token": "rest-add"})
    assert r.status_code == 200, r.text
    assert not policy.is_granted("rest-add")
    body = r.json()
    assert body["name"] == "fake" and body["source"] == "user"
    assert body["env_keys"] == ["FAKE_MCP_LOG", "FAKE_SECRET"]
    assert "hidden" not in r.text

    listed = client.get("/api/mcp/servers")
    assert listed.status_code == 200
    assert "hidden" not in listed.text
    assert listed.json()["servers"][0]["name"] == "fake"

    # Toggle (no approval). Disabled server fails tool listing with 422.
    r = client.post("/api/mcp/servers/fake/toggle", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = client.post("/api/mcp/servers/fake/tools")
    assert r.status_code == 422 and "disabled" in r.json()["detail"].lower()
    r = client.post("/api/mcp/servers/fake/toggle", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    r = client.post("/api/mcp/servers/ghost/toggle", json={"enabled": True})
    assert r.status_code == 404

    # Tool listing (no approval) connects and paginates.
    r = client.post("/api/mcp/servers/fake/tools")
    assert r.status_code == 200, r.text
    tools = r.json()["tools"]
    assert [t["name"] for t in tools] == ["echo", "add", "wipe", "fail", "slow"]
    assert next(t for t in tools if t["name"] == "wipe")["destructiveHint"] is True

    # Tool call needs approval; denied calls are audited.
    r = client.post("/api/mcp/call", json={
        "server": "fake", "tool": "echo", "arguments": {"text": "rest"}})
    assert r.status_code == 403
    assert any(h["tool"] == "mcp" and h["granted"] is False
               and "fake/echo" in h["action"] for h in policy.history())

    policy.grant("rest-call-1")
    r = client.post("/api/mcp/call", json={
        "server": "fake", "tool": "echo", "arguments": {"text": "rest"},
        "token": "rest-call-1"})
    assert r.status_code == 200, r.text
    assert not policy.is_granted("rest-call-1")
    assert r.json()["ok"] is True and r.json()["text"] == "echo: rest"

    policy.grant("rest-call-wipe")
    r = client.post("/api/mcp/call", json={
        "server": "fake", "tool": "wipe", "arguments": {"target": "db"},
        "token": "rest-call-wipe"})
    assert r.status_code == 200
    assert r.json()["destructive"] is True and r.json()["text"] == "wiped db"
    last = [h for h in policy.history() if h["tool"] == "mcp"][-1]
    assert last["action"] == "call fake/wipe" and last["level"] == policy.SENSITIVE

    # Error mapping: unknown server -> 404, bad body -> 400, server tool error -> 422.
    policy.grant("rest-call-ghost")
    r = client.post("/api/mcp/call", json={
        "server": "ghost", "tool": "echo", "token": "rest-call-ghost"})
    assert r.status_code == 404
    assert not policy.is_granted("rest-call-ghost"), "token revoked on failure"
    policy.grant("rest-call-unknown")
    r = client.post("/api/mcp/call", json={
        "server": "fake", "tool": "nope", "token": "rest-call-unknown"})
    assert r.status_code == 422 and "no tool named" in r.json()["detail"]
    assert not policy.is_granted("rest-call-unknown")
    r = client.post("/api/mcp/servers", json={"name": "bad name", "command": "x",
                                              "token": "nothing"})
    assert r.status_code == 403  # no approval checked before validation
    policy.grant("rest-call-fail")
    r = client.post("/api/mcp/call", json={
        "server": "fake", "tool": "fail", "token": "rest-call-fail"})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert not policy.is_granted("rest-call-fail")

    # Resources and prompts (read-only).
    r = client.get("/api/mcp/servers/fake/resources")
    assert r.status_code == 200
    assert [x["uri"] for x in r.json()["resources"]] == ["fake://readme",
                                                         "fake://binary"]
    r = client.post("/api/mcp/resources/read", json={
        "server": "fake", "uri": "fake://readme"})
    assert r.status_code == 200 and "readme contents" in r.json()["text"]
    r = client.get("/api/mcp/servers/fake/prompts")
    assert r.status_code == 200 and r.json()["prompts"][0]["name"] == "greet"
    r = client.post("/api/mcp/prompts/get", json={
        "server": "fake", "name": "greet", "arguments": {"name": "Rest"}})
    assert r.status_code == 200 and "Hello Rest!" in r.json()["text"]
    r = client.get("/api/mcp/servers/ghost/tools")
    assert r.status_code == 404

    # Remove requires approval (body token), and revokes it.
    r = client.request("DELETE", "/api/mcp/servers/fake", json={})
    assert r.status_code == 403
    policy.grant("rest-del")
    r = client.request("DELETE", "/api/mcp/servers/fake", json={"token": "rest-del"})
    assert r.status_code == 200 and r.json() == {"ok": True, "name": "fake"}
    assert not policy.is_granted("rest-del")
    assert client.get("/api/mcp/servers").json() == {"servers": []}
    policy.grant("rest-del-2")
    r = client.request("DELETE", "/api/mcp/servers/fake", json={"token": "rest-del-2"})
    assert r.status_code == 404
    assert not policy.is_granted("rest-del-2")


def test_rest_plugin_routes_and_contributions(tmp_path):
    client = TestClient(api.app)
    src = _make_plugin(tmp_path / "src" / "rest-plug", name="rest-plug")
    assert client.get("/api/plugins").json() == {"plugins": []}

    # Install requires approval.
    r = client.post("/api/plugins/install", json={"source": str(src)})
    assert r.status_code == 403 and "approval" in r.json()["detail"].lower()
    assert any(h["tool"] == "plugin" and h["granted"] is False
               for h in policy.history())
    assert client.get("/api/plugins").json() == {"plugins": []}

    # Bad source with a live token -> 400 and the token is revoked.
    policy.grant("rest-bad-install")
    r = client.post("/api/plugins/install", json={
        "source": str(tmp_path / "missing"), "token": "rest-bad-install"})
    assert r.status_code == 400 and not policy.is_granted("rest-bad-install")

    policy.grant("rest-plug-install")
    r = client.post("/api/plugins/install", json={
        "source": str(src), "token": "rest-plug-install"})
    assert r.status_code == 200, r.text
    assert not policy.is_granted("rest-plug-install")
    body = r.json()
    assert body["name"] == "rest-plug" and body["source"] == "managed"
    assert body["skills"] == ["rest-plug-skill"]
    assert body["mcp_servers"] == ["plug_srv"]

    listed = client.get("/api/plugins").json()["plugins"]
    assert [p["name"] for p in listed] == ["rest-plug"]
    assert listed[0]["source"] == "managed" and listed[0]["version"] == "1.2.3"

    # Contributions are visible through skills + MCP REST routes.
    skills = client.get("/api/skills").json()
    assert any(s["name"] == "rest-plug-skill" and s["source"] == "plugin"
               for s in skills)
    servers = client.get("/api/mcp/servers").json()["servers"]
    plug = next(s for s in servers if s["name"] == "plug_srv")
    assert plug["source"] == "plugin:rest-plug" and plug["enabled"] is True

    # Disable plugin -> contributions disappear and server errors as unknown.
    r = client.post("/api/plugins/rest-plug/toggle", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert not any(s["name"] == "rest-plug-skill"
                   for s in client.get("/api/skills").json())
    assert not any(s["name"] == "plug_srv"
                   for s in client.get("/api/mcp/servers").json()["servers"])
    r = client.post("/api/plugins/ghost/toggle", json={"enabled": True})
    assert r.status_code == 404
    r = client.post("/api/plugins/rest-plug/toggle", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert any(s["name"] == "plug_srv"
               for s in client.get("/api/mcp/servers").json()["servers"])

    # Plugin servers cannot be removed via the MCP route.
    policy.grant("rest-rm-plug-srv")
    r = client.request("DELETE", "/api/mcp/servers/plug_srv",
                       json={"token": "rest-rm-plug-srv"})
    assert r.status_code == 422 and "plugin" in r.json()["detail"].lower()
    assert not policy.is_granted("rest-rm-plug-srv")

    # Uninstall requires approval (query token also accepted), revokes it.
    r = client.request("DELETE", "/api/plugins/rest-plug")
    assert r.status_code == 403
    policy.grant("rest-plug-uninstall")
    r = client.request("DELETE", "/api/plugins/rest-plug",
                       params={"token": "rest-plug-uninstall"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert not policy.is_granted("rest-plug-uninstall")
    assert client.get("/api/plugins").json() == {"plugins": []}
    assert not any(s["name"] == "plug_srv"
                   for s in client.get("/api/mcp/servers").json()["servers"])
    assert not any(s["name"] == "rest-plug-skill"
                   for s in client.get("/api/skills").json())
    policy.grant("rest-uninstall-ghost")
    r = client.request("DELETE", "/api/plugins/ghost",
                       json={"token": "rest-uninstall-ghost"})
    assert r.status_code == 400
    assert not policy.is_granted("rest-uninstall-ghost")
    mcp_manager.shutdown_sync()


def test_ui_mcp_and_plugin_handlers_keep_button_across_await():
    """Regression: approval awaits invalidate e.currentTarget, so capture it first."""
    root = Path(__file__).resolve().parents[1]
    js = (root / "ui" / "app.js").read_text(encoding="utf-8")
    assert "e.currentTarget.disabled" not in js
    assert "cb.disabled = s.source !== 'user'" not in js
    for ident in ("mcp-add", "mcp-call", "plg-install"):
        marker = f"$('{ident}').onclick = async e => {{"
        assert marker in js, ident
        handler = js.split(marker, 1)[1].split("\n};", 1)[0]
        assert "const btn = e.currentTarget;" in handler, ident
        assert "btn.disabled = true;" in handler, ident
        assert "btn.disabled = false;" in handler, ident
