"""Loop guard for model-driven tool loops (deskwork / pilot).

A model that keeps
issuing the identical tool call, or ping-ponging between two tools,
burns steps and approval prompts without making progress. State lives
in the loop's own state dict (plain JSON-safe values, so it survives
approval round-trips):

- identical (tool, args) calls: warn at 2, block at 3
- ping-pong A-B-A-B over the last 4 tool calls: warn once, then block

`check()` returns ("ok"|"warn"|"block", reason).
"""
from __future__ import annotations

import hashlib
import json


def _key(tool: str, args: dict) -> str:
    raw = json.dumps([tool, args or {}], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def check(state: dict, tool: str, args: dict) -> tuple[str, str]:
    counts = state.setdefault("guard_counts", {})
    recent = state.setdefault("guard_recent", [])
    warned = set(state.get("guard_warned") or [])

    key = _key(tool, args)
    counts[key] = int(counts.get(key, 0)) + 1
    recent.append(tool)
    del recent[:-8]

    # Ping-pong: ABAB pattern in the last four calls.
    if (len(recent) >= 4 and recent[-4] == recent[-2]
            and recent[-3] == recent[-1] and recent[-4] != recent[-3]):
        if "pingpong" in warned:
            return "block", f"tools are ping-ponging ({recent[-4]} / {recent[-3]})"
        warned.add("pingpong")
        state["guard_warned"] = sorted(warned)
        return "warn", (f"tools are ping-ponging ({recent[-4]} / {recent[-3]}); "
                       "change approach")

    count = counts[key]
    if count >= 3:
        return "block", f"the same {tool} call was made {count} times"
    if count == 2 and f"same:{key}" not in warned:
        warned.add(f"same:{key}")
        state["guard_warned"] = sorted(warned)
        return "warn", f"same {tool} call repeated; results will not change"
    return "ok", ""
