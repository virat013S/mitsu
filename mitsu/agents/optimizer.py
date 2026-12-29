"""Supervised tuning loop (lite): learn routing weights from traces.

Reads deskwork traces + skill usage, fits per-subject success priors
and per-skill load counts, and writes data_dir()/tuning.json. The
chat/deskwork layers consult `subject_hint()` / `skill_rank()` so
routing gradually prefers what has actually worked. No gradient
training — this is the honest, inspectable version of the idea.
"""
from __future__ import annotations

import json
import time
from collections import Counter

from ..core.paths import data_dir
from .traces import deskwork_summary, skill_usage


def _path():
    return data_dir() / "tuning.json"


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def fit() -> dict:
    dw = deskwork_summary()
    usage = skill_usage()
    total = max(1, int(dw.get("runs") or 0))
    failed = int(dw.get("failed_signals") or 0)
    by_subject = dict(dw.get("by_subject") or {})
    tuned = {
        "ts": time.time(),
        "runs": int(dw.get("runs") or 0),
        "failure_rate": round(failed / total, 3) if total else 0.0,
        "by_subject": by_subject,
        "skill_loads": {k: int(v) for k, v in usage.items()},
        "recommendation": (
            "prefer a larger model for loop work"
            if dw.get("runs") and failed / total > 0.34 else
            "current routing looks healthy"),
    }
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(tuned, indent=2))
    except Exception:
        pass
    return tuned


def subject_hint(subject: str) -> str:
    tuned = _load()
    if not tuned:
        return ""
    counts = tuned.get("by_subject") or {}
    runs = int(counts.get(subject) or 0)
    if runs >= 3:
        return (f"(history: {subject} ran {runs} times; "
                f"overall failure rate {tuned.get('failure_rate', 0)})")
    return ""


def skill_rank() -> list[str]:
    usage = _load().get("skill_loads") or {}
    return [name for name, _ in Counter(usage).most_common()]
