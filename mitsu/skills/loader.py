"""Skills discovered from Mitsu, OpenCode, and user skill folders.

Each skill is a directory with ``SKILL.md`` (OpenCode convention) or
``skill.md`` (Mitsu convention)::

    ---
    name: pdf
    description: what this skill is for
    ---
    instructions for the model

Roots are read in order, first name wins:

1. ``$MITSU_SKILLS_DIRS`` (os.pathsep-separated) when set
2. ``~/.config/mitsu/skills``
3. ``~/.config/opencode/skills``
4. built-in ``mitsu/skills``

All 255 OpenCode skills are therefore available in Mitsu without copying
them into this repo. Only the skill relevant to the current message is
injected into the prompt, so a small local model is not drowned in text.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..core.paths import data_dir

BUILTIN = Path(__file__).parent.resolve()
_OPENCODE = Path.home() / ".config" / "opencode" / "skills"
_USER = Path.home() / ".config" / "mitsu" / "skills"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "your", "you", "use",
    "using", "when", "what", "how", "why", "are", "can", "will", "should",
    "have", "has", "into", "onto", "over", "under", "about", "also", "just",
    "skill", "skills", "task", "tasks", "help", "need", "want", "make",
    "create", "build", "work", "file", "files", "code", "project", "user",
    "them", "they", "their", "its", "it's", "not", "but", "or", "any",
}
_GENERIC_NAME_WORDS = {
    "code", "api", "app", "web", "data", "file", "files", "test", "tests",
    "browser", "design", "video", "image", "audio", "docs", "doc", "security",
    "report", "research", "review", "python", "react", "game",
}
# Everyday words → the skill that actually does the job.
_ALIASES = {
    "powerpoint": "pptx", "slide": "pptx", "deck": "pptx",
    "spreadsheet": "xlsx", "excel": "xlsx", "workbook": "xlsx",
    "pdf": "pdf", "pdfs": "pdf",
}

# Auto-loading a security or reverse-engineering skill because the message
# happened to contain "open" or "bug" makes normal answers worse. These
# general-purpose skills may be auto-matched; every other skill is still
# available by name ("use the <name> skill") and in the Skills panel.
_AUTO_SAFE = {
    "pdf", "pptx", "xlsx", "docx", "canvas-design", "algorithmic-art",
    "diagram-generator", "frontend-design", "design-taste-frontend",
    "web-artifacts-builder", "theme-factory", "docs-generator",
    "doc-coauthoring", "writing-guidelines", "research", "brainstorming",
    "code-review", "debugging-strategies", "diagnosing-bugs", "tdd",
    "test-driven-development", "python-testing-patterns", "webapp-testing",
    "e2e-testing-patterns", "typescript-advanced-types",
    "react-best-practices", "skill-creator", "skill-writer", "mcp-builder",
    "openapi-spec-generation",
}


def _plugin_roots() -> list[Path]:
    """Skill folders contributed by enabled plugins (source ``plugin``)."""
    try:
        from ..plugins.manager import skill_roots
        return skill_roots()
    except Exception:
        return []


def _roots() -> list[Path]:
    raw = os.environ.get("MITSU_SKILLS_DIRS")
    plugin = _plugin_roots()
    if raw is None:
        roots = [_USER, *plugin, _OPENCODE]
    else:
        roots = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()]
        roots += plugin
    roots.append(BUILTIN)
    out: list[Path] = []
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def _flags() -> dict:
    p = data_dir() / "skills.json"
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def _save_flags(f: dict) -> None:
    (data_dir() / "skills.json").write_text(json.dumps(f))


def _field(block: str, key: str) -> str:
    match = re.search(rf"(?mi)^{re.escape(key)}:\s*(.*)$", block)
    if not match:
        return ""
    value = match.group(1).strip()
    if value in ("|", ">", "|-", ">-", "|+", ">+"):
        lines = []
        for line in block[match.end():].splitlines():
            if line.startswith((" ", "\t")):
                lines.append(line.strip())
            elif line.strip():
                break
        value = " ".join(lines)
    return value.strip().strip("\"'")


def _parse(text: str, fallback_name: str) -> tuple[str, str, str]:
    match = _FRONT.match(text)
    if not match:
        desc = ""
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                desc = line
                break
        return fallback_name, desc[:400], text
    block = match.group(1)
    name = _field(block, "name") or fallback_name
    if not _NAME_RE.match(name):
        name = fallback_name
    desc = _field(block, "description")
    if not desc:
        desc = _field(block, "summary")
    return name, desc[:1200], text[match.end():]


def _skill_file(folder: Path) -> Path | None:
    for filename in ("SKILL.md", "skill.md"):
        candidate = folder / filename
        if candidate.is_file():
            return candidate
    return None


def _source(root: Path, plugin_roots: set[Path] | None = None) -> str:
    if root == BUILTIN:
        return "mitsu"
    if root == _OPENCODE:
        return "opencode"
    if plugin_roots is None:
        plugin_roots = set(_plugin_roots())
    if root in plugin_roots:
        return "plugin"
    return "user"


def discover() -> list[dict]:
    """Every enabled-or-not skill visible to Mitsu, deduped by name."""
    flags = _flags()
    out: list[dict] = []
    seen: set[str] = set()
    plugin_roots = {p.resolve() for p in _plugin_roots()}
    for root in _roots():
        if not root.is_dir():
            continue
        try:
            folders = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for folder in folders:
            if not folder.is_dir() or folder.name == "__pycache__":
                continue
            path = _skill_file(folder)
            if path is None:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            name, desc, _ = _parse(text, folder.name)
            if name in seen:
                continue
            seen.add(name)
            summary = " ".join(desc.replace("#", " ").split())
            if len(summary) > 180:
                summary = summary[:177].rstrip() + "…"
            out.append({
                "name": name,
                "description": desc,
                "summary": summary,
                "enabled": flags.get(name, True),
                "source": _source(root, plugin_roots),
                "builtin": root == BUILTIN,
                "path": str(path),
            })
    return out


def _item(name: str) -> dict | None:
    if not name or not _NAME_RE.match(name):
        return None
    for item in discover():
        if item["name"] == name:
            return item
    return None


def _find(name: str) -> Path | None:
    item = _item(name)
    return Path(item["path"]) if item else None


def enabled(name: str) -> bool:
    item = _item(name)
    return bool(item and item["enabled"])


def load(name: str, limit: int = 12000) -> str:
    """Full instruction body for one skill, without front matter."""
    path = _find(name)
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    _, _, body = _parse(text, path.parent.name)
    return body.strip()[:limit]


def has(name: str) -> bool:
    return _find(name) is not None


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _tokens(text: str) -> set[str]:
    words = {_stem(w) for w in
             re.findall(r"[a-z0-9][a-z0-9.+#-]{2,}", (text or "").lower())
             if w not in _STOP}
    words.update(_ALIASES[w] for w in list(words) if w in _ALIASES)
    return words


def explicit(text: str) -> str:
    """The skill the user named explicitly, if any."""
    patterns = (
        r"\b(?:use|load|apply|run)\s+(?:the\s+)?([a-z0-9][\w.-]*)\s+skills?\b",
        r"\b(?:use|load|apply)\s+skills?\s+([a-z0-9][\w.-]*)\b",
        r"^/skill\s+([a-z0-9][\w.-]*)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text or "", re.I)
        if match:
            name = match.group(1)
            if enabled(name):
                return name
    return ""


def matching(text: str, limit: int = 1) -> list[dict]:
    """Best skill(s) for a message. Conservative: irrelevant is better than wrong."""
    words = _tokens(text)
    if not words:
        return []
    scored = []
    text_low = (text or "").lower()
    for item in discover():
        if not item["enabled"]:
            continue
        name_words = {_stem(w) for w in re.split(r"[^a-z0-9]+", item["name"].lower())
                      if len(w) > 2}
        name_words.update(_ALIASES[w] for w in list(name_words) if w in _ALIASES)
        desc_words = _tokens(item["description"])
        name_hits = name_words & words
        overlap = len(desc_words & words)
        # Auto-load only on a real name/alias hit. Description-only matches
        # pulled security skills into ordinary sentences ("open ...", "bug").
        # Non-built-in skills may still auto-load when the request names
        # them exactly (full name present, or every name word matched), so
        # Mitsu can pick skills by itself without the user naming the rule.
        exact_name = (item["name"].lower() in text_low
                      or (name_words and name_words <= words))
        if (not item["builtin"] and item["name"] not in _AUTO_SAFE
                and not exact_name):
            continue
        if not name_hits:
            continue
        if name_hits <= _GENERIC_NAME_WORDS and overlap < 2:
            continue
        score = 10 * len(name_hits) + overlap
        scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], len(pair[1]["name"]), pair[1]["name"]))
    return [item for _, item in scored[:limit]]


def prompt_block(text: str, max_chars: int = 5000) -> str:
    """Instructions for the skill(s) that apply to this turn."""
    forced = explicit(text)
    if forced:
        picks = [(forced, load(forced))]
    else:
        picks = [(item["name"], load(item["name"]))
                 for item in matching(text, limit=1)]
    chunks = []
    for name, body in picks:
        if body:
            chunks.append(f"[skill: {name}]\n{body[:2200]}")
            try:
                from ..agents.traces import bump_skill_usage
                bump_skill_usage(name)
            except Exception:
                pass
    if not chunks:
        return ""
    header = ("The following skill instructions apply to this request. "
              "Follow them. Choose matching skills by yourself from the "
              "catalog whenever a task fits one; do not ask the user to "
              "pick. If they require a tool Mitsu does not have, say so "
              "plainly instead of pretending the step happened.")
    return header + "\n\n" + "\n\n".join(chunks)[:max_chars]


def index() -> list[dict]:
    return [{"name": s["name"], "summary": s["summary"],
             "enabled": s["enabled"], "source": s["source"]}
            for s in discover()]


def search(query: str, limit: int = 40) -> list[dict]:
    q = (query or "").strip().lower()
    items = discover()
    if not q:
        return items[:limit]
    words = _tokens(q)
    out = []
    for item in items:
        hay = (item["name"] + " " + item["description"]).lower()
        if q in hay or (words and words <= _tokens(hay)):
            out.append(item)
    return out[:limit]


def install_from(source: str) -> dict:
    """Install a skill from a local folder or a git URL into the user
    skills root (~/.config/mitsu/skills/<name>). Refuses overwrites."""
    import shutil as _shutil
    import subprocess as _subprocess
    import tempfile as _tempfile
    from pathlib import Path as _Path

    raw = (source or "").strip()
    if not raw:
        return {"ok": False, "error": "no skill source given"}
    tmpdir = None
    src = _Path(raw).expanduser()
    try:
        if raw.startswith(("http://", "https://")) or raw.endswith(".git"):
            tmpdir = _tempfile.mkdtemp(prefix="mitsu-skill-")
            proc = _subprocess.run(
                ["git", "clone", "--depth", "1", "-q", raw, tmpdir + "/repo"],
                capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                return {"ok": False,
                        "error": f"git clone failed: {(proc.stderr or '')[-300:]}"}
            src = _Path(tmpdir) / "repo"
        if not src.is_dir():
            return {"ok": False, "error": f"not a folder: {raw}"}
        candidate = _skill_file(src)
        if candidate is None:
            for found in sorted(src.rglob("SKILL.md"))[:5] + sorted(src.rglob("skill.md"))[:5]:
                if len(found.parts) - len(src.parts) <= 3:
                    candidate = found
                    break
        if candidate is None:
            return {"ok": False,
                    "error": "no SKILL.md/skill.md found in that source"}
        folder = candidate.parent
        name, _desc, _body = _parse(
            candidate.read_text(encoding="utf-8", errors="replace"), folder.name)
        if not _NAME_RE.match(name):
            return {"ok": False, "error": f"invalid skill name: {name!r}"}
        dest = _USER / name
        if dest.exists():
            return {"ok": False, "error": f"skill {name!r} is already installed"}
        _USER.mkdir(parents=True, exist_ok=True)
        _shutil.copytree(folder, dest, ignore=_shutil.ignore_patterns("__pycache__"))
        return {"ok": True, "name": name, "path": str(dest)}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if tmpdir:
            import shutil as _sh
            _sh.rmtree(tmpdir, ignore_errors=True)


def set_enabled(name: str, enabled: bool) -> None:
    if not _find(name):
        return
    flags = _flags()
    flags[name] = enabled
    _save_flags(flags)


def active_instructions() -> str:
    """Built-in instructions for the chat prompt.

    External/OpenCode skills are loaded on demand by ``prompt_block`` —
    injecting 255 full skill bodies every turn would exceed small-model
    context windows and make every answer worse.
    """
    parts = []
    for item in discover():
        if not item["enabled"] or not item["builtin"]:
            continue
        body = load(item["name"], limit=1500)
        if body:
            parts.append(f"[{item['name']}]\n{body}")
    return "\n\n".join(parts)[:4000]
