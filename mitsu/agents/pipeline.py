"""Multi-agent pipeline: planner → coder → reviewer → fixer.

Each stage records which agent+model did it so the UI can show attribution.
Heavy work runs inside TaskManager so progress/logs/cancel all work.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..agents.registry import get_agent
from ..brain.memory.store import MemoryStore
from ..core.profile import UserProfile
from ..providers.base import ChatMessage
from ..providers.registry import get_provider
from ..tasks.manager import TaskManager


async def _ask(agent_id: str, user_text: str, profile: UserProfile,
               provider: str, model: str) -> str:
    agent = get_agent(agent_id)
    sys = (f"You are Mitsu's {agent.name}. {agent.system_addendum}".strip())
    msgs = [ChatMessage(role="system", content=sys),
            ChatMessage(role="user", content=user_text)]
    res = await get_provider(provider).chat(msgs, model)
    return res.text


def _files_from_answer(text: str) -> dict[str, str]:
    """Pull a {path: content} map out of a model answer, or return {}."""
    body = (text or "").strip()
    body = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", body)
    body = re.sub(r"\n?```\s*$", "", body)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(body[start:end + 1])
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    clean: dict[str, str] = {}
    for key, value in data.items():
        rel = str(key).strip().lstrip("/")
        if not rel or ".." in rel.split("/") or not isinstance(value, str):
            continue
        clean[rel] = value
    return clean


async def build_project(goal: str, dest: str, profile: UserProfile, mem: MemoryStore,
                        tm: TaskManager, provider: str, model: str,
                        on_event=None, stage_models: dict | None = None):
    """Create a task that plans, scaffolds, writes files, and reviews.

    stage_models: {"plan": (provider, model), "implement": ..., "review": ...}
    lets different models handle different stages.
    Each stage log records which agent+model did it (attribution).
    """
    from ..tools import files as F
    from ..permissions import policy
    import uuid
    grant = uuid.uuid4().hex
    policy.grant(grant)
    task = tm.create(f"Build: {goal[:60]}", agent="coding", model=f"{provider}/{model}")
    sm = stage_models or {}

    async def ask_stage(stage: str, agent_id: str, prompt: str) -> str:
        prov, mod = sm.get(stage, (provider, model))
        text = await _ask(agent_id, prompt, profile, prov, mod)
        task.logs.append(f"[{stage} · {agent_id} · {mod}] done")
        return text

    async def emit(kind: str, text: str):
        if on_event:
            await on_event({"type": "activity", "task": task.id, "kind": kind, "text": text})

    async def plan():
        await emit("step", "Planning…")
        plan_text = await ask_stage("plan", "planning", f"Goal: {goal}\nTarget dir: {dest}\n"
                               "Respond with an ordered file list + build steps.")
        task.logs.append("PLAN:\n" + plan_text[:2000])
        mem.remember_long(f"Project plan for {goal[:80]}")
        return "plan ready"

    kind = "web" if any(w in goal.lower() for w in (
        "website", "web site", "portfolio", "react", "site", "page", "html",
        "landing", "dashboard", "ui")) else "python"
    base = ""

    async def scaffold():
        nonlocal base
        await emit("step", "Creating project…")
        from ..workspace.projects import scaffold
        name, n = "app", 2
        while (Path(dest) / name).exists() and any((Path(dest) / name).iterdir()):
            name, n = f"app-{n}", n + 1
        base = scaffold(dest, kind, name, grant)
        return f"scaffolded {kind}/{name}"

    async def implement():
        await emit("step", "Writing code (coding agent)…")
        if kind == "web":
            prompt = (
                f"Goal: {goal}\n"
                "Return ONLY a JSON object whose keys are relative filenames "
                "(for example index.html, styles.css, app.js) and whose values "
                "are the complete file contents. No markdown fences, no prose. "
                "Make a real, working page that satisfies the goal.")
        else:
            prompt = (
                f"Goal: {goal}\n"
                "Return ONLY a JSON object whose keys are relative filenames "
                "(for example app.py, requirements.txt, README.md) and whose "
                "values are the complete file contents. No markdown fences, "
                "no prose. Make real, runnable code.")
        code = await ask_stage("implement", "coding", prompt)
        files = _files_from_answer(code)
        if files:
            for rel, content in files.items():
                F.write(base, rel, content[:40_000], grant)
            return f"wrote {len(files)} files"
        # Some models ignore the JSON request. Keep the work instead of
        # throwing it away: strip a fence and write the obvious entry file.
        body = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", code.strip())
        body = re.sub(r"\n?```\s*$", "", body).strip() + "\n"
        if kind == "web":
            F.write(base, "index.html", body[:40_000], grant)
            return "wrote index.html"
        F.write(base, "main.py", body[:40_000], grant)
        return "wrote main.py"

    async def review():
        await emit("step", "Reviewing (reviewer)…")
        verdict = await ask_stage("review", "debugging", f"Goal: {goal}\nReview for bugs; reply FIXED: or ISSUE: …")
        task.logs.append("REVIEW:\n" + verdict[:2000])
        return "review done"

    async def run_all():
        await tm.run(task, [("plan", plan), ("scaffold", scaffold),
                            ("implement", implement), ("review", review)])
        await emit("done", f"Task {task.status}")
        policy.revoke(grant)

    return task, run_all
