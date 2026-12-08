"""Multi-agent pipeline: planner → coder → reviewer → fixer.

Each stage records which agent+model did it so the UI can show attribution.
Heavy work runs inside TaskManager so progress/logs/cancel all work.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from ..agents.registry import get_agent
from ..brain.memory.store import MemoryStore
from ..core.profile import UserProfile
from ..providers.base import ChatMessage
from ..providers.registry import get_provider
from ..tasks.manager import TaskManager

# Upstream model endpoints fail transiently (503, 429, timeouts). A build
# should retry once and, if that still fails, ask a different configured AI
# instead of abandoning a half-written project.
_TRANSIENT = ("429", "502", "503", "504", "timeout", "timed out",
              "temporarily", "overloaded", "rate limit", "unavailable")


def _transient(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(sign in text for sign in _TRANSIENT)


def _fallback_pairs(provider: str, model: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    try:
        from ..providers.registry import alternate_models
        for alt in alternate_models(provider, model)[:2]:
            if alt and alt != model:
                pairs.append((provider, alt))
    except Exception:
        pass
    try:
        from ..providers.registry import (list_configured, _ollama_models,
                                          _pick_installed_model)
        for row in list_configured():
            name = row.get("name", "")
            if not name or name == provider:
                continue
            if not (row.get("has_key") or row.get("local")):
                continue
            candidate = row.get("default_model") or ""
            if name == "ollama":
                candidate = _pick_installed_model(_ollama_models()) or ""
            if candidate:
                pairs.append((name, candidate))
    except Exception:
        pass
    return pairs


async def _ask_once(provider: str, model: str, msgs: list[ChatMessage]) -> str:
    res = await asyncio.wait_for(
        get_provider(provider).chat(msgs, model), timeout=180)
    return res.text


async def _ask(agent_id: str, user_text: str, profile: UserProfile,
               provider: str, model: str) -> tuple[str, str, str]:
    agent = get_agent(agent_id)
    sys = (f"You are Mitsu's {agent.name}. {agent.system_addendum}".strip())
    msgs = [ChatMessage(role="system", content=sys),
            ChatMessage(role="user", content=user_text)]
    attempts = [(provider, model), *_fallback_pairs(provider, model)]
    last: Exception | None = None
    for index, (prov, mod) in enumerate(attempts):
        try:
            text = await _ask_once(prov, mod, msgs)
            return text, prov, mod
        except Exception as exc:
            last = exc
            if index == 0 and _transient(exc):
                await asyncio.sleep(1.5)
                try:
                    text = await _ask_once(prov, mod, msgs)
                    return text, prov, mod
                except Exception as exc2:
                    last = exc2
    assert last is not None
    raise last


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
        text, used_prov, used_mod = await _ask(
            agent_id, prompt, profile, prov, mod)
        task.logs.append(
            f"[{stage} · {agent_id} · {used_prov}/{used_mod}] done")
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
    written = False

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
        nonlocal written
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
            written = True
            return f"wrote {len(files)} files"
        # Some models ignore the JSON request. Keep the work instead of
        # throwing it away: strip a fence and write the obvious entry file.
        body = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", code.strip())
        body = re.sub(r"\n?```\s*$", "", body).strip() + "\n"
        if kind == "web":
            F.write(base, "index.html", body[:40_000], grant)
            written = True
            return "wrote index.html"
        F.write(base, "main.py", body[:40_000], grant)
        written = True
        return "wrote main.py"

    async def review():
        await emit("step", "Reviewing (reviewer)…")
        verdict = await ask_stage("review", "debugging", f"Goal: {goal}\nReview for bugs; reply FIXED: or ISSUE: …")
        task.logs.append("REVIEW:\n" + verdict[:2000])
        return "review done"

    async def run_all():
        await tm.run(task, [("plan", plan), ("scaffold", scaffold),
                            ("implement", implement), ("review", review)])
        if task.status in ("failed", "cancelled") and base and not written:
            import shutil as _shutil
            _shutil.rmtree(base, ignore_errors=True)
            task.logs.append("Removed the empty scaffold; nothing was written.")
        await emit("done", f"Task {task.status}")
        policy.revoke(grant)

    return task, run_all
