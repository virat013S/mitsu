"""Operatives: persistent, scheduled, read-only background agents.

Modelled on the "operative" pattern from local-first assistant
frameworks: a named goal, a recurring tick, and persistent state
(notes the agent itself maintains between ticks). Ticks run the
deskwork tool loop in READ-ONLY mode: file reads, lists and searches,
web search, browser open/read/outline — never commands, writes or GUI
input, and never approval queues (nobody is watching at 3am). Anything
that would change something is refused in the observation; the agent
records it in its notes for the user to act on later.

State lives in data_dir()/operatives.json; the server's background
loop ticks due operatives and notifies with a one-line summary.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from ..core.paths import data_dir

READ_ONLY_TOOLS = {
    "list_files", "read_file", "search_files",
    "web_search", "open_url", "browser_text", "browser_outline",
}
MAX_TICK_STEPS = 8


def _path():
    return data_dir() / "operatives.json"


def _load() -> dict:
    try:
        data = json.loads(_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(ops: dict) -> None:
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(ops, indent=2))
    except Exception:
        pass


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:40] or "operative"


def list_operatives() -> list[dict]:
    return list(_load().values())


def get(name: str) -> dict | None:
    return _load().get(name)


def add(name: str, goal: str, every_sec: int = 3600) -> dict:
    name = slugify(name) or slugify(goal)
    ops = _load()
    op = ops.get(name) or {
        "name": name, "goal": goal, "every_sec": int(every_sec or 3600),
        "enabled": True, "created": time.time(),
        "state": {"notes": [], "last_run": 0.0, "runs": 0},
    }
    op["goal"] = goal
    op["every_sec"] = int(every_sec or op.get("every_sec") or 3600)
    op["enabled"] = True
    ops[name] = op
    _save(ops)
    return op


def remove(name: str) -> bool:
    ops = _load()
    if name not in ops:
        return False
    del ops[name]
    _save(ops)
    return True


def set_enabled(name: str, enabled: bool) -> dict | None:
    ops = _load()
    op = ops.get(name)
    if not op:
        return None
    op["enabled"] = bool(enabled)
    _save(ops)
    return op


def due(now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for op in _load().values():
        if not op.get("enabled"):
            continue
        last = float((op.get("state") or {}).get("last_run") or 0)
        if now - last >= float(op.get("every_sec") or 3600):
            out.append(op)
    return out


def _record(op: dict, notes: list[str], summary: str) -> dict:
    ops = _load()
    current = ops.get(op["name"]) or op
    state = current.setdefault("state", {})
    merged = list(state.get("notes") or [])
    for note in notes:
        clean = " ".join(str(note).split()).strip()[:300]
        if clean and clean not in merged:
            merged.append(clean)
    if len(merged) > 12:
        older = merged[:-11]
        digest = "Earlier: " + "; ".join(o[:60] for o in older[-4:])[:280]
        merged = [digest] + merged[-11:]
    else:
        merged = merged[-20:]
    state["notes"] = merged
    state["last_run"] = time.time()
    state["last_summary"] = (summary or "")[:300]
    state["runs"] = int(state.get("runs") or 0) + 1
    ops[current["name"]] = current
    _save(ops)
    return current


async def run_tick(op: dict, profile, provider_name: str = "",
                   model: str = "") -> dict:
    """One read-only tick. Returns {ok, summary, notes}."""
    from . import deskwork, loopguard

    state = deskwork.start_state(op.get("goal") or "", "operative",
                                 provider_name, model,
                                 getattr(profile, "workspace_dir", "") or "")
    prior = [str(n) for n in ((op.get("state") or {}).get("notes") or [])]
    if prior:
        deskwork._add_observation(
            state, "operative memory (your notes from previous ticks)",
            "\n".join(f"- {n}" for n in prior[-5:]))
    notes: list[str] = []
    summary = ""
    steps = 0
    while steps < MAX_TICK_STEPS:
        decision = await deskwork._ask_model(state, profile)
        if decision is None:
            break
        steps += 1
        tool = str(decision.get("tool") or "")
        args = decision.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        if tool == "finish":
            summary = str(deskwork._arg(
                args, "summary", "message", "answer", "text", default="")
                or "").strip()
            break
        verdict, reason = loopguard.check(state, tool, args)
        if verdict == "block":
            deskwork._add_observation(
                state, tool,
                f"error: loop guard stopped this step ({reason}). "
                "Use update_state or finish.")
            continue
        if tool == "update_state":
            note = str(deskwork._arg(
                args, "notes", "note", "remember", "text", default="")
                or "").strip()
            if note:
                notes.append(note)
                deskwork._add_observation(state, tool, "note saved")
            else:
                deskwork._add_observation(state, tool, "error: missing note")
            continue
        if tool in deskwork.READ_TOOLS:
            try:
                label, text = deskwork._exec_read_tool(state, tool, args, profile)
            except Exception as exc:
                label, text = tool, f"error: {exc}"
            deskwork._add_observation(state, label, text)
            continue
        if tool == "web_search":
            query = str(deskwork._arg(
                args, "query", "q", "search", default="") or "").strip()
            if not query:
                deskwork._add_observation(state, tool, "error: missing query")
                continue
            try:
                from ..research.engine import web_search as _ws
                sources = await _ws(query, limit=5)
            except Exception as exc:
                deskwork._add_observation(state, tool, f"error: {exc}")
                continue
            lines = [f"{i}. {s.title} — {s.url}"
                     for i, s in enumerate(sources, 1)]
            deskwork._add_observation(
                state, f"web_search {query!r}",
                "\n".join(lines) or "no results")
            continue
        if tool in ("open_url", "browser_text", "browser_outline"):
            try:
                from ..browser.control import run as _browser_run
                if tool == "open_url":
                    url = str(deskwork._arg(
                        args, "url", "href", default="") or "").strip()
                    if not url:
                        deskwork._add_observation(state, tool, "error: missing url")
                        continue
                    result = await _browser_run("goto", url=url)
                    deskwork._add_observation(
                        state, f"open_url {url[:80]}",
                        f"opened {result.get('url', url)}"
                        f" — {result.get('title', '')}")
                elif tool == "browser_outline":
                    result = await _browser_run("outline")
                    lines = [f"page: {result.get('title', '')} — {result.get('url', '')}"]
                    for h in (result.get("headings") or [])[:6]:
                        lines.append(f"heading: {h}")
                    for link in (result.get("links") or [])[:12]:
                        lines.append(
                            f"link: {link.get('text', '')} -> {link.get('href', '')}")
                    deskwork._add_observation(state, tool, "\n".join(lines))
                else:
                    result = await _browser_run("text")
                    deskwork._add_observation(
                        state, tool,
                        str(result.get("text") or result.get("error") or "")[:3000])
            except Exception as exc:
                deskwork._add_observation(state, tool, f"error: {exc}")
            continue
        # Everything else (commands, writes, GUI input) is refused: an
        # unattended operative is read-only by design.
        deskwork._add_observation(
            state, tool,
            f"error: operatives are read-only; {tool!r} is not allowed "
            "on a scheduled tick. Record what you found with update_state "
            "and finish.")
    if not summary:
        summary = ("Checked: " + (op.get("goal") or "")[:120]
                   + (f". New notes: {len(notes)}." if notes else "."))
    updated = _record(op, notes, summary)
    return {"ok": True, "name": op.get("name"), "summary": summary,
            "notes": notes, "runs": (updated.get("state") or {}).get("runs")}


async def run_due(profile, provider_name: str = "", model: str = "",
                  notify=None) -> list[dict]:
    """Tick every due operative; notify(name, summary) per completion."""
    results = []
    for op in due():
        try:
            res = await run_tick(op, profile, provider_name, model)
        except Exception as exc:  # keep the loop alive for other operatives
            res = {"ok": False, "name": op.get("name"),
                   "summary": f"failed: {exc}", "notes": []}
        results.append(res)
        if notify is not None:
            try:
                notify(f"Operative {res.get('name')}",
                       str(res.get("summary") or "")[:300])
            except Exception:
                pass
    return results
