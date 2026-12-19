"""Plugins: discovery, manifest validation, skill/MCP contributions, install."""
from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from mitsu.mcp import manager as mcp_manager
from mitsu.permissions import policy
from mitsu.plugins import manager as plugins_manager
from mitsu.skills import loader as skills_loader

FAKE = Path(__file__).with_name("fake_mcp_server.py")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MITSU_PLUGIN_DIRS",
                       f"{tmp_path / 'roots' / 'one'}{os.pathsep}{tmp_path / 'roots' / 'two'}")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", "")
    policy.reset_kill()
    yield
    mcp_manager.shutdown_sync()
    mcp_manager._clients.clear()
    mcp_manager._tools_cache.clear()


def _skill_md(name: str, desc: str = "Skill from a test plugin") -> str:
    return f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\nDo the thing.\n"


def _make_plugin(folder: Path, name: str = "demo", version: str = "1.0.0",
                 skill: str | None = "demo-skill", mcp: list | None = None,
                 extra: dict | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {"name": name, "version": version,
                "description": f"{name} test plugin"}
    if mcp is not None:
        manifest["mcp"] = mcp
    if extra:
        manifest.update(extra)
    (folder / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    if skill:
        sdir = folder / "skills" / skill
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(_skill_md(skill), encoding="utf-8")
    return folder


def _fake_mcp(name: str = "fake") -> dict:
    return {"name": name, "transport": "stdio", "command": sys.executable,
            "args": [str(FAKE)], "env": {"FAKE_MCP_LOG": ""}}


# ---------------------------------------------------------------------------
# discovery + contributions
# ---------------------------------------------------------------------------

def test_discovery_skill_and_mcp_contributions(tmp_path):
    one = tmp_path / "roots" / "one"
    two = tmp_path / "roots" / "two"
    alpha_srv = _fake_mcp("shared")
    alpha_srv["args"] = [str(FAKE), "--alpha"]
    zeta_srv = _fake_mcp("shared")
    zeta_srv["args"] = [str(FAKE), "--zeta"]
    _make_plugin(one / "alpha", name="alpha", skill="alpha-skill",
                 mcp=[alpha_srv, _fake_mcp("alpha_only")], extra={"version": "1.2.3"})
    _make_plugin(two / "zeta", name="zeta", skill="zeta-skill",
                 mcp=[zeta_srv, _fake_mcp("zeta_only")])

    plugins = plugins_manager.discover()
    assert [p["name"] for p in plugins] == ["alpha", "zeta"]
    alpha = plugins[0]
    assert alpha["source"] == "local" and alpha["enabled"] is True
    assert alpha["version"] == "1.2.3"
    assert alpha["skills"] == ["alpha-skill"]
    assert alpha["mcp_servers"] == ["shared", "alpha_only"]
    assert "plugin.json" not in json.dumps(alpha)

    # Skills discovered from enabled plugin roots, marked source="plugin".
    skills = {s["name"]: s for s in skills_loader.discover()}
    assert skills["alpha-skill"]["source"] == "plugin"
    assert skills["zeta-skill"]["source"] == "plugin"

    # MCP: first plugin wins a name conflict; both unique servers appear.
    servers = {s["name"]: s for s in mcp_manager.list_servers()}
    assert servers["shared"]["source"] == "plugin:alpha"
    assert servers["shared"]["args"] == [str(FAKE), "--alpha"]
    assert servers["alpha_only"]["source"] == "plugin:alpha"
    assert servers["zeta_only"]["source"] == "plugin:zeta"

    # Disabling alpha removes its skill and lets zeta's "shared" win.
    plugins_manager.set_enabled("alpha", False)
    assert "alpha-skill" not in {s["name"] for s in skills_loader.discover()}
    servers = {s["name"]: s for s in mcp_manager.list_servers()}
    assert "alpha_only" not in servers
    assert servers["shared"]["source"] == "plugin:zeta"
    assert servers["shared"]["args"] == [str(FAKE), "--zeta"]

    # Plugin-contributed servers can't be toggled/removed as user servers.
    with pytest.raises(mcp_manager.McpError, match="plugin"):
        asyncio.run(mcp_manager.set_enabled("shared", False))
    policy.grant("rm-plugin-srv")
    try:
        with pytest.raises(mcp_manager.McpError, match="plugin"):
            asyncio.run(mcp_manager.remove_server("shared", "rm-plugin-srv"))
    finally:
        policy.revoke("rm-plugin-srv")

    # A user server with the same name overrides every plugin.
    token = "add-shared"
    policy.grant(token)
    user_shared = _fake_mcp("shared")
    user_shared["args"] = [str(FAKE), "--user"]
    asyncio.run(mcp_manager.add_server(user_shared, token))
    policy.revoke(token)
    try:
        servers = {s["name"]: s for s in mcp_manager.list_servers()}
        assert servers["shared"]["source"] == "user"
        assert servers["shared"]["args"] == [str(FAKE), "--user"]
        plugins_manager.set_enabled("alpha", True)
        policy.grant("rm-plugin-only")
        try:
            with pytest.raises(mcp_manager.McpError, match="plugin"):
                asyncio.run(mcp_manager.remove_server("alpha_only", "rm-plugin-only"))
        finally:
            policy.revoke("rm-plugin-only")
    finally:
        token = "rm-shared"
        policy.grant(token)
        asyncio.run(mcp_manager.remove_server("shared", token))
        policy.revoke(token)

    # Enabled plugin MCP server actually connects and lists tools.
    async def list_once():
        try:
            return await mcp_manager.list_tools("zeta_only")
        finally:
            await mcp_manager.disconnect_all()

    tools = asyncio.run(list_once())
    assert [t["name"] for t in tools][:2] == ["echo", "add"]

    # Disabling zeta disconnects its warm clients too.
    async def go():
        await mcp_manager.list_tools("zeta_only")
        assert mcp_manager._clients
        await mcp_manager.disconnect_plugin("zeta")
        assert not mcp_manager._clients
        await mcp_manager.disconnect_all()

    asyncio.run(go())


def test_manifest_validation_errors(tmp_path):
    folder = _make_plugin(tmp_path / "valid", name="valid")
    valid_manifest = json.loads((folder / "plugin.json").read_text())
    ok = plugins_manager.validate_manifest(valid_manifest, folder)
    assert ok["name"] == "valid" and ok["skill_roots"] == [(folder / "skills").resolve()]

    def rejects(manifest: dict, match: str, where: Path = folder):
        with pytest.raises(plugins_manager.PluginError, match=match):
            plugins_manager.validate_manifest(manifest, where)

    rejects({**valid_manifest, "name": "_bad"}, "valid 'name'")
    rejects({**valid_manifest, "name": ""}, "valid 'name'")
    rejects({**valid_manifest, "version": ""}, "valid 'version'")
    rejects({**valid_manifest, "version": "has spaces"}, "valid 'version'")
    rejects({**valid_manifest, "description": 42}, "description")
    rejects({**valid_manifest, "skills": "../escape"}, "stay inside")
    rejects({**valid_manifest, "skills": "/etc"}, "stay inside")
    rejects({**valid_manifest, "skills": "missing"}, "not found")
    rejects({**valid_manifest, "skills": []}, "1-20")
    rejects({**valid_manifest, "skills": "   "}, "non-empty")
    rejects({**valid_manifest, "skills": 42}, "folder path or list")
    rejects({**valid_manifest, "skills": ["skills", "skills"]}, "twice")
    rejects({**valid_manifest, "mcp": {"name": "x"}}, "list of server")
    rejects({**valid_manifest, "mcp": [{"name": "x"}]}, "Invalid MCP server")
    rejects({**valid_manifest, "mcp": [
        {"name": "dup", "command": "echo"},
        {"name": "dup", "command": "echo"},
    ]}, "twice")

    # Skill folder missing SKILL.md inside the declared skills root.
    bad_folder = _make_plugin(tmp_path / "badexisting", name="badexisting")
    (bad_folder / "skills" / "broken").mkdir()
    with pytest.raises(plugins_manager.PluginError, match="missing SKILL.md"):
        plugins_manager.validate_manifest(
            json.loads((bad_folder / "plugin.json").read_text()), bad_folder)

    # Symlinked skills folder (pointing outside) is rejected.
    outside = tmp_path / "outside-skills"
    (outside / "x").mkdir(parents=True)
    (outside / "x" / "SKILL.md").write_text(_skill_md("x"))
    link_folder = tmp_path / "linkplug"
    link_folder.mkdir()
    (link_folder / "plugin.json").write_text(json.dumps(
        {"name": "linkplug", "version": "1.0.0", "skills": "linked"}))
    os.symlink(outside, link_folder / "linked")
    with pytest.raises(plugins_manager.PluginError, match="symlink|escapes"):
        plugins_manager.validate_manifest(
            json.loads((link_folder / "plugin.json").read_text()), link_folder)

    # Invalid folders are skipped silently by discover().
    (folder / "plugin.json").write_text("{not json")
    assert plugins_manager.discover() == []
    assert plugins_manager.get_plugin("valid") is None


# ---------------------------------------------------------------------------
# install / uninstall / toggle
# ---------------------------------------------------------------------------

def _grant(token: str) -> str:
    policy.grant(token)
    return token


def _install(src: Path, token: str) -> dict:
    policy.grant(token)
    try:
        return plugins_manager.install_plugin(str(src), token)
    finally:
        policy.revoke(token)


def test_install_uninstall_toggle(tmp_path):
    src = _make_plugin(tmp_path / "src" / "installed-demo", name="installed-demo",
                       skill="installed-skill", mcp=[_fake_mcp("plug_srv")])
    root = plugins_manager.install_root()

    # No approval: denied + audited, nothing installed.
    with pytest.raises(PermissionError):
        plugins_manager.install_plugin(str(src), "")
    assert any(h["tool"] == "plugin" and h["granted"] is False
               for h in policy.history())
    assert not (root / "installed-demo").exists()

    pub = _install(src, "plug-install")
    assert pub["name"] == "installed-demo" and pub["source"] == "managed"
    assert pub["version"] == "1.0.0"
    assert pub["skills"] == ["installed-skill"]
    assert pub["mcp_servers"] == ["plug_srv"]
    assert (root / "installed-demo" / "plugin.json").is_file()

    # Contributed skill + MCP appear only because the plugin is installed.
    assert "installed-skill" in {s["name"] for s in skills_loader.discover()}
    assert any(s["name"] == "plug_srv" and s["source"] == "plugin:installed-demo"
               for s in mcp_manager.list_servers())

    # Toggle is a plain switch (no approval) and removes contributions.
    off = plugins_manager.set_enabled("installed-demo", False)
    assert off["enabled"] is False
    assert "installed-skill" not in {s["name"] for s in skills_loader.discover()}
    assert not any(s["name"] == "plug_srv" for s in mcp_manager.list_servers())
    on = plugins_manager.set_enabled("installed-demo", True)
    assert on["enabled"] is True
    with pytest.raises(plugins_manager.PluginNotFound):
        plugins_manager.set_enabled("ghost", True)

    # Reinstall over a managed plugin replaces it (version bump).
    src2 = _make_plugin(tmp_path / "src" / "v2" / "installed-demo",
                        name="installed-demo", version="2.0.0",
                        skill="installed-skill")
    pub2 = _install(src2, "plug-reinstall")
    assert pub2["version"] == "2.0.0" and pub2["source"] == "managed"
    assert (root / "installed-demo" / "plugin.json").is_file()

    # A non-managed folder in the install root cannot be overwritten.
    local = _make_plugin(root / "manual-plug", name="manual-plug")
    clash_src = _make_plugin(tmp_path / "src" / "manual-plug", name="manual-plug")
    with pytest.raises(plugins_manager.PluginError, match="outside Mitsu's managed"):
        _install(clash_src, "plug-clash")
    assert local.is_dir() and (local / "plugin.json").is_file()

    # Non-managed plugins cannot be uninstalled through Mitsu.
    with pytest.raises(plugins_manager.PluginError, match="not installed by Mitsu"):
        plugins_manager.uninstall_plugin("manual-plug", _grant("un-1"))
    policy.revoke("un-1")

    # Managed uninstall needs approval and removes the folder.
    with pytest.raises(PermissionError):
        plugins_manager.uninstall_plugin("installed-demo", "")
    token = _grant("plug-uninstall")
    try:
        res = plugins_manager.uninstall_plugin("installed-demo", token)
    finally:
        policy.revoke(token)
    assert res == {"ok": True, "name": "installed-demo"}
    assert not (root / "installed-demo").exists()
    assert all(p["name"] != "installed-demo"
               for p in plugins_manager.discover())
    assert "installed-skill" not in {s["name"] for s in skills_loader.discover()}
    assert not any(s["name"] == "plug_srv" for s in mcp_manager.list_servers())


# ---------------------------------------------------------------------------
# zip / tar installs + archive security
# ---------------------------------------------------------------------------

def _zip_bytes(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tar_bytes(entries: list[tuple], mode: str = "w:gz") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for item in entries:
            if item[0] == "file":
                _, name, data = item
                raw = data.encode() if isinstance(data, str) else data
                ti = tarfile.TarInfo(name)
                ti.size = len(raw)
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(raw))
            elif item[0] == "symlink":
                _, name, link = item
                ti = tarfile.TarInfo(name)
                ti.type = tarfile.SYMTYPE
                ti.linkname = link
                tf.addfile(ti)
    return buf.getvalue()


def _plugin_manifest(name: str, version: str = "1.0.0") -> str:
    return json.dumps({"name": name, "version": version,
                       "description": "archive plugin"})


def test_zip_and_tar_install_and_archive_security(tmp_path):
    archives = tmp_path / "archives"
    archives.mkdir()
    root = plugins_manager.install_root()

    # Valid zip with a single top-level folder.
    good_zip = archives / "zip-plug.zip"
    good_zip.write_bytes(_zip_bytes({
        "zip-plug/plugin.json": _plugin_manifest("zip-plug"),
        "zip-plug/skills/zskill/SKILL.md": _skill_md("zskill"),
    }))
    pub = _install(good_zip, "zip-1")
    assert pub["name"] == "zip-plug" and pub["source"] == "managed"
    assert pub["skills"] == ["zskill"]
    assert (root / "zip-plug" / "skills" / "zskill" / "SKILL.md").is_file()

    # Valid zip with plugin.json at archive root (no wrapper folder).
    flat_zip = archives / "flat.zip"
    flat_zip.write_bytes(_zip_bytes({
        "plugin.json": _plugin_manifest("flat-plug"),
        "skills/fskill/SKILL.md": _skill_md("fskill"),
    }))
    pub = _install(flat_zip, "zip-2")
    assert pub["name"] == "flat-plug" and pub["source"] == "managed"

    # Zip traversal member is rejected before anything is written.
    bad_zip = archives / "evil.zip"
    bad_zip.write_bytes(_zip_bytes({
        "plug/plugin.json": _plugin_manifest("evil-plug"),
        "../evil.txt": "escaped",
    }))
    with pytest.raises(plugins_manager.PluginError, match="escapes"):
        _install(bad_zip, "zip-evil")
    assert not (root / "evil-plug").exists()
    assert not (root.parent / "evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()

    # Zip with absolute path is rejected.
    abs_zip = archives / "abs.zip"
    abs_zip.write_bytes(_zip_bytes({
        "plug/plugin.json": _plugin_manifest("abs-plug"),
        "/etc/evil": "x",
    }))
    with pytest.raises(plugins_manager.PluginError, match="absolute"):
        _install(abs_zip, "zip-abs")

    # Zip symlink member is rejected.
    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        zf.writestr("symplug/plugin.json", _plugin_manifest("sym-plug"))
        zi = zipfile.ZipInfo("symplug/link")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    sym_zip = archives / "sym.zip"
    sym_zip.write_bytes(sym_buf.getvalue())
    with pytest.raises(plugins_manager.PluginError, match="symlink"):
        _install(sym_zip, "zip-sym")
    assert not (root / "sym-plug").exists()

    # Zip with no plugin.json is rejected.
    empty_zip = archives / "empty.zip"
    empty_zip.write_bytes(_zip_bytes({"notes/readme.txt": "hi"}))
    with pytest.raises(plugins_manager.PluginError, match="no plugin.json"):
        _install(empty_zip, "zip-empty")

    # Zip with two top-level plugin folders is ambiguous and rejected.
    two_zip = archives / "two.zip"
    two_zip.write_bytes(_zip_bytes({
        "a/plugin.json": _plugin_manifest("plug-a"),
        "b/plugin.json": _plugin_manifest("plug-b"),
    }))
    with pytest.raises(plugins_manager.PluginError, match="more than one"):
        _install(two_zip, "zip-two")

    # Valid tar.gz install.
    good_tar = archives / "tar-plug.tar.gz"
    good_tar.write_bytes(_tar_bytes([
        ("file", "tar-plug/plugin.json", _plugin_manifest("tar-plug")),
        ("file", "tar-plug/skills/tskill/SKILL.md", _skill_md("tskill")),
    ]))
    pub = _install(good_tar, "tar-1")
    assert pub["name"] == "tar-plug" and pub["source"] == "managed"
    assert pub["skills"] == ["tskill"]

    # Tar with a symlink member is rejected.
    bad_tar = archives / "sym.tar.gz"
    bad_tar.write_bytes(_tar_bytes([
        ("file", "symtar/plugin.json", _plugin_manifest("symtar")),
        ("symlink", "symtar/link", "/etc/passwd"),
    ]))
    with pytest.raises(plugins_manager.PluginError, match="symlink"):
        _install(bad_tar, "tar-sym")
    assert not (root / "symtar").exists()

    # Tar traversal member is rejected.
    evil_tar = archives / "evil.tar.gz"
    evil_tar.write_bytes(_tar_bytes([
        ("file", "plug/plugin.json", _plugin_manifest("evil-tar")),
        ("file", "../evil-tar.txt", "escaped"),
    ]))
    with pytest.raises(plugins_manager.PluginError, match="escapes"):
        _install(evil_tar, "tar-evil")
    assert not (tmp_path / "evil-tar.txt").exists()

    # Unsupported/unknown source or missing path.
    with pytest.raises(plugins_manager.PluginError, match="Unsupported"):
        bad_ext = archives / "plug.rar"
        bad_ext.write_bytes(b"not an archive")
        _install(bad_ext, "rar-1")
    with pytest.raises(plugins_manager.PluginError, match="not found"):
        _install(archives / "missing.zip", "miss-1")

    # Folder source containing a symlink is rejected.
    link_src = _make_plugin(tmp_path / "src" / "link-src", name="link-src")
    os.symlink("/etc/passwd", link_src / "leak")
    with pytest.raises(plugins_manager.PluginError, match="symlink"):
        _install(link_src, "link-src")

    # All archive plugins are managed and listed.
    names = {p["name"]: p for p in plugins_manager.discover()}
    for name in ("zip-plug", "flat-plug", "tar-plug"):
        assert names[name]["source"] == "managed", name
    assert "evil-plug" not in names and "symtar" not in names
