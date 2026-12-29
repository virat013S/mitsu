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


def recommendations() -> list[str]:
    """Trace-driven tuning hints (the lite learning loop): read the
    recorded runs + skill usage and suggest concrete adjustments."""
    out: list[str] = []
    dw = deskwork_summary()
    if dw["runs"] == 0:
        out.append("No deskwork traces yet — run a task or two and check back.")
    if dw["failed_signals"] and dw["runs"]:
        pct = round(100 * dw["failed_signals"] / dw["runs"])
        out.append(f"{dw['failed_signals']}/{dw['runs']} runs ({pct}%) ended "
                   "with failure signals — consider a larger model for "
                   "loop work (Settings -> Model).")
    usage = skill_usage()
    if usage:
        top = max(usage.items(), key=lambda kv: int(kv[1]))
        out.append(f"Most-used skill: {top[0]} ({top[1]} loads).")
    if dw.get("runs", 0) >= 5:
        out.append("Token budget: enable /compact sooner (keep=2) if runs "
                   "keep hitting low failure-signal quality.")
    else:
        out.append("No skill loads recorded yet.")
    try:
        from ..skills.loader import discover
        unused = [i["name"] for i in discover()
                  if i.get("enabled") and i["name"] not in usage][:5]
        if unused:
            out.append("Enabled but never loaded: " + ", ".join(unused)
                       + " — consider disabling in Skills if they stay unused.")
    except Exception:
        pass
    return out


def apply_optimizations(dry_run: bool = False) -> dict:
    """Learning-loop lite: act on trace/usage evidence.

    Safe automatic actions only: disable enabled non-built-in skills
    that have never been loaded after at least 20 recorded runs
    (reversible in the Skills panel). Everything else is recorded as
    recommendations in data_dir()/optimizations.json.
    """
    recs = recommendations()
    actions: list[str] = []
    dw = deskwork_summary()
    if dw["runs"] >= 20:
        try:
            from ..skills.loader import discover, set_enabled
            usage = skill_usage()
            for item in discover():
                name = item.get("name") or ""
                if (item.get("enabled") and not item.get("builtin")
                        and name not in usage):
                    actions.append(f"would disable unused skill {name}"
                                   if dry_run else f"disabled unused skill {name}")
                    if not dry_run:
                        set_enabled(name, False)
        except Exception:
            pass
    record = {"ts": __import__("time").time(), "dry_run": dry_run,
              "actions": actions, "recommendations": recs}
    try:
        path = data_dir() / "optimizations.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2))
    except Exception:
        pass
    return record
