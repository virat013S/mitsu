"""Agent trace summaries + skill-usage stats (the local learning loop).

Deskwork loops append one JSONL trace per finished run; skill loads
bump counters in the data dir. `summary()` rolls both up so
`mitsu skills stats` can show what actually gets used and what keeps
failing — the raw material for improving prompts/skills/model choice.
"""
from __future__ import annotations

import json
from collections import Counter

from ..core.paths import data_dir


def _read_jsonl(path) -> list[dict]:
    out = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except OSError:
        pass
    return out


def deskwork_summary() -> dict:
    rows = _read_jsonl(data_dir() / "traces" / "deskwork.jsonl")
    by_subject = Counter(str(r.get("subject") or "?") for r in rows)
    failed = sum(1 for r in rows
                 if "couldn't" in str(r.get("summary") or "").lower()
                 or "nothing real" in str(r.get("summary") or "").lower())
    tools = Counter()
    for r in rows:
        for t in r.get("tools") or []:
            tools[str(t)] += 1
    return {"runs": len(rows), "by_subject": dict(by_subject),
            "failed_signals": failed,
            "top_tools": tools.most_common(8)}


def skill_usage() -> dict:
    try:
        data = json.loads((data_dir() / "skill_usage.json").read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def bump_skill_usage(name: str) -> None:
    try:
        usage = skill_usage()
        usage[name] = int(usage.get(name) or 0) + 1
        path = data_dir() / "skill_usage.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(usage))
    except Exception:
        pass


def summary() -> dict:
    return {"deskwork": deskwork_summary(), "skills": skill_usage()}
