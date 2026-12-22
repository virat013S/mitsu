"""Per-project config: ``<project-root>/.mitsu/config.json``.

Discovery walks up from the workspace folder (or the active session's
bound workspace) and stops at the first repository root, so a config
above a repo never leaks into it. Precedence for chat: an explicit
picker choice beats the project file, which beats the global profile.

Security posture — a project file is *data from a folder*, possibly a
cloned repo, so it gets a strict allowlist. It may choose only among
things the user already has:

* ``default_provider`` / ``default_model`` / ``provider_mode`` — which
  already-configured brain answers here (never credentials);
* ``personality`` — a *named preset* only. ``custom`` is refused: a
  project file must not inject free-text system instructions;
* ``accent`` / ``theme`` / ``ui_density`` / ``reduce_motion`` /
  ``talkativeness`` — look & feel.

Anything else (secrets, workspace/roots, unknown keys) is ignored and
reported. Values are type- and enum-checked; invalid entries are
dropped with errors rather than partially applied. Saves go through
the approval-gated, checkpointed file writer like every other write.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Sequence

CONFIG_REL = ".mitsu/config.json"

_ACCENTS = ("blue", "sky", "indigo", "violet", "emerald", "rose")
_THEMES = ("dark", "paper")
_DENSITIES = ("compact", "default", "comfortable")
_PROVIDER_MODES = ("auto", "manual")
_TALKATIVENESS = ("quiet", "normal", "chatty")
_MAX_STR = 120

#: Keys a project file may overlay onto the profile (order = display order).
EFFECTIVE_KEYS = ("default_provider", "default_model", "provider_mode",
                  "personality", "accent", "theme", "ui_density",
                  "reduce_motion", "talkativeness", "isolation")
_OVERLAY_KEYS = set(EFFECTIVE_KEYS)


def _empty(start_error: str = "") -> dict:
    return {"found": False, "root": "", "path": "", "values": {},
            "ignored": [], "errors": [start_error] if start_error else []}


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def _resolve_roots(allowed_roots: Sequence[str | Path] | None) -> list[Path]:
    out: list[Path] = []
    for raw in allowed_roots or ():
        if raw is None or not str(raw).strip():
            continue
        try:
            p = Path(str(raw)).expanduser().resolve()
        except OSError:
            continue
        if p not in out:
            out.append(p)
    return out


def _personality_presets() -> tuple[str, ...]:
    from ..brain.personality import PERSONALITIES
    return tuple(p for p in PERSONALITIES if p != "custom")


def validate(raw) -> tuple[dict, list[str], list[str]]:
    """Validate raw parsed JSON against the allowlist.

    Returns ``(values, ignored_keys, errors)``. Unknown keys land in
    ``ignored``; known keys with bad types/values land in ``errors``
    and are excluded from ``values``.
    """
    values: dict = {}
    ignored: list[str] = []
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, [], ["Project config must be a JSON object."]

    def _str(key: str, v, *, enum: tuple[str, ...] | None = None,
             no_spaces: bool = False) -> str | None:
        if not isinstance(v, str):
            errors.append(f"{key} must be a string.")
            return None
        s = v.strip()
        if not s:
            errors.append(f"{key} must not be empty.")
            return None
        if len(s) > _MAX_STR or any(ord(c) < 32 for c in s):
            errors.append(f"{key} is too long or contains control characters.")
            return None
        if no_spaces and any(c.isspace() for c in s):
            errors.append(f"{key} must not contain spaces.")
            return None
        if enum is not None:
            low = s.lower()
            if low not in enum:
                errors.append(
                    f"{key} must be one of: {', '.join(enum)} (got {s!r}).")
                return None
            return low
        return s

    for key, v in raw.items():
        if key not in _OVERLAY_KEYS:
            ignored.append(str(key))
            continue
        if key in ("default_provider", "default_model"):
            s = _str(key, v, no_spaces=True)
            if s is not None:
                values[key] = s
        elif key == "provider_mode":
            s = _str(key, v, enum=_PROVIDER_MODES)
            if s is not None:
                values[key] = s
        elif key == "personality":
            s = _str(key, v, enum=_personality_presets())
            if s is not None:
                values[key] = s
            elif isinstance(v, str) and v.strip().lower() == "custom":
                errors[-1] = ("personality 'custom' is not allowed in a "
                              "project config (named presets only).")
        elif key == "accent":
            s = _str(key, v, enum=_ACCENTS)
            if s is not None:
                values[key] = s
        elif key == "theme":
            s = _str(key, v, enum=_THEMES)
            if s is not None:
                values[key] = s
        elif key == "ui_density":
            s = _str(key, v, enum=_DENSITIES)
            if s is not None:
                values[key] = s
        elif key == "talkativeness":
            s = _str(key, v, enum=_TALKATIVENESS)
            if s is not None:
                values[key] = s
        elif key == "reduce_motion":
            if type(v) is bool:
                values[key] = v
            else:
                errors.append("reduce_motion must be true or false.")
        elif key == "isolation":
            s = _str(key, v, enum=("standard", "strict", "readonly"))
            if s is not None:
                values[key] = s
    return values, ignored, errors


def find(start: str | Path | None,
         allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Discover the project config for ``start`` (walking up to a repo root).

    Returns ``{found, root, path, values, ignored, errors}``. When
    ``allowed_roots`` is given, a start folder outside them yields
    ``found=False`` with an explanatory error (no exploring outside
    the workspace on a project's say-so).
    """
    if start is None or not str(start).strip():
        return _empty()
    try:
        cur = Path(str(start)).expanduser().resolve()
    except OSError as exc:
        return _empty(f"Invalid folder: {start} ({exc})")
    if cur.is_file():
        cur = cur.parent
    roots = _resolve_roots(allowed_roots)
    if roots and not _inside(cur, roots):
        return _empty(f"Folder is outside the allowed workspace: {cur}")
    while True:
        cfg = cur / ".mitsu" / "config.json"
        if cfg.is_file():
            out = {"found": True, "root": str(cur), "path": str(cfg),
                   "values": {}, "ignored": [], "errors": []}
            try:
                raw = json.loads(cfg.read_text())
            except Exception as exc:
                out["errors"] = [f"Project config is not valid JSON: {exc}"]
                return out
            values, ignored, errors = validate(raw)
            out.update(values=values, ignored=ignored, errors=errors)
            return out
        if (cur / ".git").exists():
            break  # repo root is the boundary — never leak upward past it
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return _empty()


def effective(profile, values: dict):
    """Overlay validated project ``values`` onto a copy of ``profile``.

    Returns ``(effective_profile, applied_keys)``. The global profile
    is never mutated. A project personality preset does not replace a
    deliberately configured global *custom* personality.
    """
    subset = {k: values[k] for k in EFFECTIVE_KEYS
              if k in values and hasattr(profile, k)}
    if getattr(profile, "personality", "") == "custom":
        subset.pop("personality", None)
    if "isolation" in subset:
        # A project file may only tighten isolation, never loosen it.
        from ..permissions import isolation as _iso
        if _iso.rank(subset["isolation"]) <= _iso.rank(
                getattr(profile, "isolation", "standard")):
            subset.pop("isolation", None)
    return replace(profile, **subset), list(subset.keys())


def save(root: str | Path, values: dict, token: str = "",
         allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Write ``<root>/.mitsu/config.json`` (approval-gated, checkpointed).

    Raises ``ValueError`` (joined validation errors), ``PermissionError``
    (no grant or root outside allowed workspace). Returns fresh
    :func:`find` metadata for the saved file.
    """
    valid, ignored, errors = validate(values)
    if errors:
        raise ValueError("; ".join(errors))
    base = Path(str(root)).expanduser().resolve()
    roots = _resolve_roots(allowed_roots)
    if roots and not _inside(base, roots):
        raise PermissionError(
            f"Project folder is outside the allowed workspace: {base}")
    from ..tools import files as file_tools
    file_tools.write(str(base), CONFIG_REL,
                     json.dumps(valid, indent=2) + "\n", token)
    return find(base)
