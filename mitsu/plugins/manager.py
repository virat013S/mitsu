"""Plugin discovery, validated install, and skill/MCP contributions.

A plugin is a folder with ``plugin.json``::

    {
      "name": "my-plugin",
      "version": "1.0.0",
      "description": "what it adds",
      "skills": "skills",            // or ["skills", "more-skills"]
      "mcp": [{"name": "tools", "transport": "stdio", "command": "..."}]
    }

Plugin folders live in ``$MITSU_PLUGIN_DIRS`` (when set) or
``~/.config/mitsu/plugins``. Mitsu can install a local folder, ``.zip`` or
``.tar.gz`` into the first plugin folder after validating the manifest and
every archive member (no traversal, symlinks, absolute paths, or oversized
archives). Installing/uninstalling needs a live approval token; enabling or
disabling a plugin is a plain toggle like skills.

Enabled plugins contribute:

* their skill folders to :mod:`mitsu.skills.loader` (source ``plugin``);
* their MCP server configs to :mod:`mitsu.mcp.manager`` (source
  ``plugin:<name>``; user-configured servers and earlier plugins win name
  conflicts).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath

from ..core.paths import data_dir
from ..permissions import policy
from ..mcp.config import NAME_RE, McpConfigError, normalize_server

VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_MANIFEST = 200_000
_MAX_FILES = 600
_MAX_FILE = 8 * 1024 * 1024
_MAX_TOTAL = 30 * 1024 * 1024
_MAX_ARCHIVE = 64 * 1024 * 1024


class PluginError(ValueError):
    """Invalid plugin manifest, archive, or install request."""


class PluginNotFound(PluginError):
    """No plugin with that name is present."""


# ---------------------------------------------------------------------------
# storage locations
# ---------------------------------------------------------------------------

def _roots() -> list[Path]:
    raw = os.environ.get("MITSU_PLUGIN_DIRS")
    if raw is None:
        roots = [Path.home() / ".config" / "mitsu" / "plugins"]
    else:
        roots = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
    out: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def install_root() -> Path:
    roots = _roots()
    root = roots[0] if roots else (Path.home() / ".config" / "mitsu" / "plugins")
    root.mkdir(parents=True, exist_ok=True)
    return root


def flags_path() -> Path:
    return data_dir() / "plugins.json"


def installs_path() -> Path:
    return data_dir() / "plugin_installs.json"


def _flags() -> dict:
    try:
        data = json.loads(flags_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_flags(flags: dict) -> None:
    flags_path().parent.mkdir(parents=True, exist_ok=True)
    flags_path().write_text(json.dumps(flags, indent=2), encoding="utf-8")


def _managed() -> set[str]:
    try:
        data = json.loads(installs_path().read_text(encoding="utf-8"))
    except Exception:
        return set()
    names = data.get("managed") if isinstance(data, dict) else None
    return {str(n) for n in names} if isinstance(names, list) else set()


def _save_managed(names: set[str]) -> None:
    installs_path().parent.mkdir(parents=True, exist_ok=True)
    installs_path().write_text(
        json.dumps({"managed": sorted(names)}, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# manifest validation
# ---------------------------------------------------------------------------

def _skill_file(folder: Path) -> Path | None:
    for filename in ("SKILL.md", "skill.md"):
        candidate = folder / filename
        if candidate.is_file():
            return candidate
    return None


def _skill_meta(folder: Path) -> tuple[str, str]:
    path = _skill_file(folder)
    if path is None:
        return folder.name, ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:20_000]
    except OSError:
        return folder.name, ""
    match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---", text, re.S)
    name, desc = folder.name, ""
    if match:
        block = match.group(1)
        m = re.search(r"(?mi)^name:\s*(.+?)\s*$", block)
        if m:
            cand = m.group(1).strip().strip("\"'")
            if _SKILL_NAME_RE.match(cand):
                name = cand
        d = re.search(r"(?mi)^description:\s*(.+?)\s*$", block)
        if d:
            desc = d.group(1).strip().strip("\"'")
    if not desc:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith(("---", "#", "name:")):
                desc = line
                break
    return name, desc[:300]


def _safe_relative(raw, field: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise PluginError(f"{field} must be a non-empty relative folder path.")
    value = raw.strip().replace("\\", "/")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value) or "\x00" in value:
        raise PluginError(f"{field} must stay inside the plugin folder: {raw!r}")
    pure = PurePosixPath(value)
    parts = [p for p in pure.parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise PluginError(f"{field} must stay inside the plugin folder: {raw!r}")
    return "/".join(parts)


def _inside(root: Path, path: Path) -> bool:
    try:
        root_r = root.resolve()
        path_r = path.resolve()
    except OSError:
        return False
    return path_r == root_r or root_r in path_r.parents


def validate_manifest(manifest: dict, plugin_dir: Path) -> dict:
    """Validate a parsed plugin.json against its folder. Raises PluginError."""
    if not isinstance(manifest, dict):
        raise PluginError("plugin.json must be a JSON object.")
    name = str(manifest.get("name") or "").strip()
    if not NAME_RE.match(name):
        raise PluginError(
            "plugin.json needs a valid 'name' (1-48 chars: letters, digits, "
            "'.', '_', '-', starting with a letter or digit).")
    version = manifest.get("version")
    if not isinstance(version, str) or not VERSION_RE.match(version.strip()):
        raise PluginError("plugin.json needs a valid 'version' (e.g. \"1.0.0\").")
    version = version.strip()
    desc = manifest.get("description", "")
    if desc is None:
        desc = ""
    if not isinstance(desc, str):
        raise PluginError("plugin.json 'description' must be a string.")
    desc = desc.strip()[:500]

    raw_skills = manifest.get("skills")
    if raw_skills is None:
        roots_rel: list[str] = []
        if (plugin_dir / "skills").is_dir():
            roots_rel = ["skills"]
    elif isinstance(raw_skills, str):
        roots_rel = [_safe_relative(raw_skills, "skills")]
    elif isinstance(raw_skills, list):
        if not raw_skills or len(raw_skills) > 20:
            raise PluginError("plugin.json 'skills' must list 1-20 folders.")
        roots_rel = [_safe_relative(item, "skills") for item in raw_skills]
    else:
        raise PluginError("plugin.json 'skills' must be a folder path or list of paths.")
    if len(set(roots_rel)) != len(roots_rel):
        raise PluginError("plugin.json 'skills' lists the same folder twice.")

    skill_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for rel in roots_rel:
        candidate = plugin_dir / rel
        if not _inside(plugin_dir, candidate):
            raise PluginError(f"skills folder escapes the plugin folder: {rel!r}")
        if candidate.is_symlink():
            raise PluginError(f"skills folder cannot be a symlink: {rel!r}")
        if not candidate.is_dir():
            raise PluginError(f"skills folder not found in plugin: {rel!r}")
        resolved = candidate.resolve()
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        try:
            children = sorted(candidate.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            raise PluginError(f"Could not read skills folder {rel!r}: {exc}") from None
        for child in children:
            if child.name.startswith(".") or child.name == "__pycache__":
                continue
            if child.is_symlink() or not child.is_dir():
                continue
            if _skill_file(child) is None:
                raise PluginError(
                    f"Skill folder {rel}/{child.name} is missing SKILL.md.")
        skill_roots.append(resolved)

    raw_mcp = manifest.get("mcp", [])
    if raw_mcp is None:
        raw_mcp = []
    if not isinstance(raw_mcp, list):
        raise PluginError("plugin.json 'mcp' must be a list of server configs.")
    if len(raw_mcp) > 30:
        raise PluginError("plugin.json 'mcp' has too many servers (max 30).")
    servers: list[dict] = []
    seen_servers: set[str] = set()
    for item in raw_mcp:
        if not isinstance(item, dict):
            raise PluginError("Each plugin MCP server must be an object.")
        try:
            cfg = normalize_server(item)
        except McpConfigError as exc:
            raise PluginError(f"Invalid MCP server in plugin: {exc}") from None
        if cfg["name"] in seen_servers:
            raise PluginError(f"Plugin defines MCP server {cfg['name']!r} twice.")
        seen_servers.add(cfg["name"])
        servers.append(cfg)
    return {"name": name, "version": version, "description": desc,
            "skill_roots": skill_roots, "mcp": servers}


def _read_manifest(folder: Path) -> dict:
    manifest_path = folder / "plugin.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise PluginError(f"{folder.name} has no plugin.json.")
    try:
        if manifest_path.stat().st_size > _MAX_MANIFEST:
            raise PluginError("plugin.json is too large.")
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except PluginError:
        raise
    except Exception as exc:
        raise PluginError(f"Could not read plugin.json in {folder.name}: {exc}") from None
    return validate_manifest(raw, folder)


def _load_folder(folder: Path) -> dict | None:
    try:
        if folder.is_symlink() or not folder.is_dir():
            return None
        validated = _read_manifest(folder)
    except PluginError:
        return None
    skills: list[dict] = []
    seen: set[str] = set()
    for root in validated["skill_roots"]:
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith(".") or child.name == "__pycache__":
                continue
            if child.is_symlink() or not child.is_dir() or _skill_file(child) is None:
                continue
            skill_name, skill_desc = _skill_meta(child)
            if skill_name in seen:
                continue
            seen.add(skill_name)
            skills.append({"name": skill_name, "description": skill_desc,
                           "path": str(child)})
    return {
        "name": validated["name"],
        "version": validated["version"],
        "description": validated["description"],
        "skill_roots": [str(p) for p in validated["skill_roots"]],
        "mcp": validated["mcp"],
        "skills": skills,
        "folder": folder,
    }


def _public(loaded: dict, flags: dict, managed: set[str]) -> dict:
    folder: Path = loaded["folder"]
    root = install_root()
    is_managed = loaded["name"] in managed and _inside(root, folder)
    return {
        "name": loaded["name"],
        "version": loaded["version"],
        "description": loaded["description"],
        "path": str(folder),
        "source": "managed" if is_managed else "local",
        "enabled": bool(flags.get(loaded["name"], True)),
        "skills": [s["name"] for s in loaded["skills"]],
        "mcp_servers": [cfg["name"] for cfg in loaded["mcp"]],
    }


def _discover_loaded() -> dict[str, dict]:
    managed = _managed()
    found: dict[str, dict] = {}
    seen_dirs: set[Path] = set()
    for root in _roots():
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for folder in entries:
            if folder.name.startswith(".") or folder.name == "__pycache__":
                continue
            if not folder.is_dir():
                continue
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            loaded = _load_folder(folder)
            if loaded is None or loaded["name"] in found:
                continue
            loaded["managed_source"] = loaded["name"] in managed
            found[loaded["name"]] = loaded
    return found


def discover() -> list[dict]:
    loaded = _discover_loaded()
    flags = _flags()
    managed = _managed()
    return [_public(loaded[name], flags, managed) for name in sorted(loaded)]


def get_plugin(name: str) -> dict | None:
    loaded = _discover_loaded().get(str(name or ""))
    if loaded is None:
        return None
    return _public(loaded, _flags(), _managed())


# ---------------------------------------------------------------------------
# contributions (read by skills loader + MCP manager)
# ---------------------------------------------------------------------------

def skill_roots() -> list[Path]:
    """Skill folders contributed by enabled plugins, in plugin-name order."""
    loaded = _discover_loaded()
    flags = _flags()
    roots: list[Path] = []
    for name in sorted(loaded):
        if not flags.get(name, True):
            continue
        for raw in loaded[name]["skill_roots"]:
            path = Path(raw)
            if path.is_dir() and path not in roots:
                roots.append(path)
    return roots


def contributed_mcp() -> list[tuple[str, dict]]:
    """(plugin_name, raw server config) for enabled plugins, sorted by name."""
    loaded = _discover_loaded()
    flags = _flags()
    out: list[tuple[str, dict]] = []
    for name in sorted(loaded):
        if not flags.get(name, True):
            continue
        for cfg in loaded[name]["mcp"]:
            raw = dict(cfg)
            raw["name"] = cfg["name"]
            out.append((name, raw))
    return out


# ---------------------------------------------------------------------------
# install/uninstall/toggle
# ---------------------------------------------------------------------------

def _require_grant(grant: str, action: str) -> None:
    if not grant or not policy.is_granted(grant):
        policy.log("plugin", f"{action} (denied: no approval)", policy.CONFIRM,
                   granted=False)
        raise PermissionError(
            f"{action} needs your approval (CONFIRM). Approve it once in "
            "Mitsu first.")


def _safe_member(name: str) -> str:
    raw = str(name or "")
    if not raw or "\x00" in raw or "\\" in raw:
        raise PluginError(f"Archive member has an unsafe path: {name!r}")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise PluginError(f"Archive member has an absolute path: {name!r}")
    parts = [p for p in PurePosixPath(raw).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise PluginError(f"Archive member escapes the plugin folder: {name!r}")
    return "/".join(parts)


def _check_limits(count: int, total: int, size: int) -> None:
    if count > _MAX_FILES:
        raise PluginError(f"Archive has too many files (max {_MAX_FILES}).")
    if size > _MAX_FILE:
        raise PluginError("Archive contains a file larger than 8 MB.")
    if total + size > _MAX_TOTAL:
        raise PluginError("Extracted plugin is larger than 30 MB.")


def _extract_zip(archive: Path, dest: Path) -> None:
    try:
        zf = zipfile.ZipFile(archive)
    except (zipfile.BadZipFile, OSError) as exc:
        raise PluginError(f"Not a valid zip archive: {exc}") from None
    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_FILES:
            raise PluginError(f"Archive has too many entries (max {_MAX_FILES}).")
        total = 0
        planned: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            if info.is_dir():
                _safe_member(info.filename)
                continue
            if info.flag_bits & 0x1:
                raise PluginError("Encrypted zip archives are not supported.")
            rel = _safe_member(info.filename)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise PluginError(f"Archive contains a symlink: {info.filename!r}")
            _check_limits(len(planned) + 1, total, info.file_size)
            total += info.file_size
            planned.append((info, rel))
        for info, rel in planned:
            target = dest / rel
            if not _inside(dest, target):
                raise PluginError(f"Archive member escapes the plugin folder: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as out:
                remaining = _MAX_FILE + 1
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise PluginError("Archive member is larger than declared.")
                    out.write(chunk)
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode:
                os.chmod(target, unix_mode & 0o755)


def _extract_tar(archive: Path, dest: Path) -> None:
    try:
        tf = tarfile.open(archive, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise PluginError(f"Not a valid tar archive: {exc}") from None
    with tf:
        try:
            members = tf.getmembers()
        except (tarfile.TarError, OSError) as exc:
            raise PluginError(f"Could not read tar archive: {exc}") from None
        if len(members) > _MAX_FILES:
            raise PluginError(f"Archive has too many entries (max {_MAX_FILES}).")
        total = 0
        planned: list[tuple[tarfile.TarInfo, str]] = []
        for member in members:
            if member.isdir():
                _safe_member(member.name)
                continue
            if member.issym() or member.islnk():
                raise PluginError(f"Archive contains a symlink: {member.name!r}")
            if not member.isfile():
                raise PluginError(f"Archive contains a special file: {member.name!r}")
            rel = _safe_member(member.name)
            _check_limits(len(planned) + 1, total, member.size)
            total += member.size
            planned.append((member, rel))
        for member, rel in planned:
            target = dest / rel
            if not _inside(dest, target):
                raise PluginError(f"Archive member escapes the plugin folder: {member.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                raise PluginError(f"Could not read archive member {member.name!r}.")
            with src, target.open("wb") as out:
                remaining = _MAX_FILE + 1
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise PluginError("Archive member is larger than declared.")
                    out.write(chunk)
            mode = member.mode & 0o777
            if mode:
                os.chmod(target, mode & 0o755)


def _check_tree(src: Path) -> None:
    count = 0
    total = 0
    for root, dirs, files in os.walk(src, followlinks=False):
        root_path = Path(root)
        for name in list(dirs):
            p = root_path / name
            if p.is_symlink():
                raise PluginError(f"Plugin folder contains a symlink: {p.relative_to(src)}")
        for name in files:
            p = root_path / name
            if p.is_symlink():
                raise PluginError(f"Plugin folder contains a symlink: {p.relative_to(src)}")
            count += 1
            size = p.stat().st_size
            _check_limits(count, total, size)
            total += size


def _locate_root(extract_dir: Path) -> Path:
    if (extract_dir / "plugin.json").is_file():
        return extract_dir
    candidates = [p for p in extract_dir.iterdir()
                  if p.is_dir() and not p.is_symlink()
                  and not p.name.startswith(".") and p.name != "__MACOSX"
                  and (p / "plugin.json").is_file()]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise PluginError("Plugin archive has no plugin.json.")
    raise PluginError("Plugin archive has more than one top-level plugin folder.")


def _stage_from_source(src: Path, work: Path) -> Path:
    """Validate and copy a folder/archive into work; return the staged root."""
    if src.is_dir():
        if src.is_symlink():
            raise PluginError("Plugin source cannot be a symlink.")
        _check_tree(src)
        dest = work / "x"
        shutil.copytree(src, dest, symlinks=False)
        return dest
    if not src.is_file():
        raise PluginError(f"Plugin source not found: {src}")
    try:
        size = src.stat().st_size
    except OSError as exc:
        raise PluginError(f"Could not read plugin source: {exc}") from None
    if size > _MAX_ARCHIVE:
        raise PluginError("Plugin archive is too large (max 64 MB).")
    lower = src.name.lower()
    dest = work / "x"
    dest.mkdir(parents=True, exist_ok=True)
    if lower.endswith(".zip"):
        _extract_zip(src, dest)
    elif lower.endswith((".tar.gz", ".tgz", ".tar")):
        _extract_tar(src, dest)
    else:
        raise PluginError(
            "Unsupported plugin source: use a folder, .zip or .tar.gz.")
    return _locate_root(dest)


def install_plugin(source: str, grant: str) -> dict:
    """Install a plugin folder/.zip/.tar.gz into Mitsu's plugin folder."""
    _require_grant(grant, "install a plugin")
    raw = str(source or "").strip()
    if not raw:
        raise PluginError("A plugin folder or archive path is required.")
    try:
        src = Path(raw).expanduser()
    except (OSError, RuntimeError) as exc:
        raise PluginError(f"Invalid plugin source: {exc}") from None
    if not src.exists():
        raise PluginError(f"Plugin source not found: {src}")
    root = install_root()
    work = Path(tempfile.mkdtemp(prefix=".mitsu-plugin-", dir=str(root)))
    backup: Path | None = None
    try:
        staged_root = _stage_from_source(src, work)
        validated = _read_manifest(staged_root)
        name = validated["name"]
        target = root / name
        managed = _managed()
        if target.exists() or target.is_symlink():
            if name not in managed:
                raise PluginError(
                    f"A plugin folder named {name!r} already exists outside "
                    "Mitsu's managed installs. Rename or remove it first.")
            backup = root / f".backup-{name}-{int(time.time() * 1000)}"
            os.replace(target, backup)
        try:
            os.replace(staged_root, target)
        except OSError:
            if backup is not None and backup.exists():
                os.replace(backup, target)
                backup = None
            raise
        managed.add(name)
        _save_managed(managed)
        flags = _flags()
        if name in flags:
            flags.pop(name)
            _save_flags(flags)
        policy.log("plugin", f"install plugin {name} from {src}", policy.CONFIRM)
    except PluginError:
        raise
    except PermissionError:
        raise
    except Exception as exc:
        raise PluginError(f"Could not install plugin: {exc}") from None
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
    loaded = _discover_loaded().get(name)
    if loaded is None:
        raise PluginError("Plugin installed but could not be loaded.")
    return _public(loaded, _flags(), _managed())


def uninstall_plugin(name: str, grant: str) -> dict:
    name = str(name or "")
    _require_grant(grant, f"uninstall plugin {name}")
    managed = _managed()
    if name not in managed:
        raise PluginError(
            f"Plugin {name!r} was not installed by Mitsu, so it can't be "
            "uninstalled here.")
    root = install_root()
    target = root / name
    if target.exists():
        if not _inside(root, target) or target.resolve().parent != root.resolve():
            raise PluginError(f"Refusing to remove {target} (outside the plugin folder).")
        if target.is_symlink() or not target.is_dir():
            raise PluginError(f"Refusing to remove {target} (not a plugin folder).")
        shutil.rmtree(target)
    managed.discard(name)
    _save_managed(managed)
    flags = _flags()
    if name in flags:
        flags.pop(name)
        _save_flags(flags)
    policy.log("plugin", f"uninstall plugin {name}", policy.CONFIRM)
    return {"ok": True, "name": name}


def set_enabled(name: str, enabled: bool) -> dict:
    loaded = _discover_loaded().get(str(name or ""))
    if loaded is None:
        raise PluginNotFound(f"No plugin named {name!r} is installed.")
    flags = _flags()
    flags[loaded["name"]] = bool(enabled)
    _save_flags(flags)
    return _public(loaded, flags, _managed())
