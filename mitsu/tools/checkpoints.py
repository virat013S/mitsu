"""Undo checkpoints for approved file writes and deletes.

Every approved mutation through :mod:`mitsu.tools.files` first snapshots
the prior state here: the previous bytes (as a blob under the data dir),
or the fact that the file did not exist. Undo — itself approval-gated —
restores the most recent restorable change: prior content back, or the
file removed when the change created it.

Scope, honestly: this covers Mitsu's own file writes/deletes (agent
toolbox + Files panel editor). Terminal/shell commands are *not*
checkpointed — their effects can't be snapshotted reliably. Changes too
large to snapshot, and directory deletes, are recorded as unrestorable
and skipped (and reported) by undo rather than blocking the stack.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Sequence

from ..core.paths import checkpoint_blob_dir, checkpoints_path
from ..permissions import isolation, policy

MAX_ENTRIES = 200
MAX_BLOB_BYTES = 5_000_000


class CheckpointError(RuntimeError):
    """Undo cannot proceed (empty stack / unrestorable / vanished target)."""


def blob_dir() -> Path:
    return checkpoint_blob_dir()


# ---------------------------------------------------------------------------
# Persistence (checkpoints.json, 0600, oldest -> newest)
# ---------------------------------------------------------------------------

def _load() -> list[dict]:
    p = checkpoints_path()
    if p.exists():
        try:
            d = json.loads(p.read_text())
            return [e for e in d.get("entries", [])
                    if isinstance(e, dict) and e.get("id")]
        except Exception:
            return []
    return []


def _save(entries: list[dict]) -> None:
    p = checkpoints_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"entries": entries}, indent=2))
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(p)


def _meta(entry: dict) -> dict:
    return {
        "id": entry.get("id", ""),
        "ts": entry.get("ts", 0),
        "action": entry.get("action", ""),
        "root": entry.get("root", ""),
        "path": entry.get("path", ""),
        "existed": bool(entry.get("existed")),
        "restorable": bool(entry.get("restorable")),
        "reason": entry.get("reason", ""),
        "size": entry.get("size", 0),
        "undone": bool(entry.get("undone")),
    }


def list_entries(limit: int = 30) -> list[dict]:
    """Newest-first checkpoint metadata (never file contents)."""
    try:
        n = max(1, min(int(limit), MAX_ENTRIES))
    except (TypeError, ValueError):
        n = 30
    return [_meta(e) for e in reversed(_load()[-n:])]


# ---------------------------------------------------------------------------
# Recording (called by files.write / files.remove before mutating)
# ---------------------------------------------------------------------------

def record(action: str, root: Path, rel: str, target: Path) -> dict:
    """Snapshot ``target``'s prior state. Raises OSError on failure —
    callers must not mutate if the checkpoint could not be taken."""
    root = Path(root).resolve()
    target = Path(target).resolve()
    entry_id = uuid.uuid4().hex[:16]
    existed = target.exists()
    restorable, reason, blob, size = True, "", "", 0
    if existed and target.is_dir():
        restorable, reason = False, "directory"
    elif existed:
        size = target.stat().st_size
        if size > MAX_BLOB_BYTES:
            restorable, reason = False, "too-large"
        else:
            blob = f"{entry_id}.bin"
            (blob_dir() / blob).write_bytes(target.read_bytes())
    entry = {
        "id": entry_id, "ts": time.time(), "action": action,
        "root": str(root), "path": rel, "existed": existed,
        "restorable": restorable, "reason": reason, "blob": blob,
        "size": size, "undone": False, "undone_ts": 0,
    }
    entries = _load()
    entries.append(entry)
    while len(entries) > MAX_ENTRIES:
        dropped = entries.pop(0)
        if dropped.get("blob"):
            try:
                (blob_dir() / dropped["blob"]).unlink(missing_ok=True)
            except OSError:
                pass
    _save(entries)
    return entry


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------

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


def undo_latest(token: str = "",
                allowed_roots: Sequence[str | Path] | None = None) -> dict:
    """Restore the most recent restorable, not-yet-undone change.

    Skips (and reports) unrestorable entries newer than the one restored.
    The restore itself is not checkpointed, so undo walks the stack
    backwards one entry per call.
    """
    isolation.require_writable("undoing a file change")
    if not token or not policy.is_granted(token):
        policy.log("checkpoints", "undo (denied: no grant)",
                   policy.CONFIRM, granted=False)
        raise PermissionError(
            "Undo needs user approval (CONFIRM). Approve in Mitsu first.")
    entries = _load()
    roots = _resolve_roots(allowed_roots)
    skipped = 0
    chosen: dict | None = None
    for entry in reversed(entries):
        if entry.get("undone"):
            continue
        if not entry.get("restorable"):
            skipped += 1
            continue
        if entry.get("existed") and entry.get("blob"):
            if not (blob_dir() / entry["blob"]).exists():
                entry["restorable"] = False
                entry["reason"] = "missing-blob"
                skipped += 1
                continue
        chosen = entry
        break
    if chosen is None:
        _save(entries)  # persist any missing-blob markings
        pending = [e for e in entries if not e.get("undone")]
        if pending:
            raise CheckpointError(
                "The latest change(s) can't be restored "
                f"({len(pending)} unrestorable: too large, a directory, "
                "or a missing snapshot). Nothing was undone.")
        raise CheckpointError("Nothing to undo.")

    root = Path(chosen["root"]).expanduser().resolve()
    if roots and not _inside(root, roots):
        raise PermissionError(
            f"Checkpoint folder is outside the allowed workspace: {root}")
    rel = str(chosen.get("path") or "")
    target = (root / rel).resolve()
    if target != root and root not in target.parents:
        raise CheckpointError(f"Checkpoint path escapes its folder: {rel}")

    if chosen.get("existed"):
        if target.is_dir():
            raise CheckpointError(
                f"Cannot restore {rel}: a folder now sits there.")
        data = (blob_dir() / chosen["blob"]).read_bytes()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            raise CheckpointError(f"Could not restore {rel}: {exc}") from exc
    else:
        if target.is_dir():
            raise CheckpointError(
                f"Cannot undo creation of {rel}: a folder now sits there.")
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            raise CheckpointError(f"Could not remove {rel}: {exc}") from exc

    chosen["undone"] = True
    chosen["undone_ts"] = time.time()
    _save(entries)
    policy.log("checkpoints",
               f"undo {chosen.get('action', '')} of {rel} under {root}",
               policy.CONFIRM)
    return {"ok": True, "action": "undo", "path": rel, "root": str(root),
            "existed": bool(chosen.get("existed")), "skipped": skipped,
            "checkpoint": chosen["id"], "entry": _meta(chosen),
            "message": (f"Restored {rel}." if chosen.get("existed")
                        else f"Removed {rel} (undoing its creation).")}
