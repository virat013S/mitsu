"""Coding pipeline: iterative tool-loop agent with independent verification.

The agent inspects → writes → runs → fixes until the goal is done and
verified. Heavy work runs inside TaskManager so progress/logs/cancel/pause
all work.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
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


def _primary_is_local(provider: str) -> bool:
    if provider == "ollama":
        return True
    try:
        from ..providers.registry import configured_providers
        cfg = configured_providers().get(provider) or {}
        return cfg.get("kind", provider) == "ollama"
    except Exception:
        return False


def _fallback_pairs(provider: str, model: str) -> list[tuple[str, str]]:
    primary_local = _primary_is_local(provider)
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
            local = bool(row.get("local") or row.get("kind") == "ollama")
            # Never cross the local/cloud boundary silently: a cloud choice
            # must not become local Ollama, and a local choice must not leak
            # the prompt to a cloud provider when the local model fails.
            if local != primary_local:
                continue
            if not (row.get("has_key") or local):
                continue
            candidate = row.get("default_model") or ""
            if name == "ollama":
                candidate = _pick_installed_model(_ollama_models()) or ""
            if candidate:
                pairs.append((name, candidate))
    except Exception:
        pass
    return pairs


async def _ask_once(provider: str, model: str, msgs: list[ChatMessage],
                    max_tokens: int = 1024) -> str:
    res = await asyncio.wait_for(
        get_provider(provider).chat(msgs, model, max_tokens=max_tokens),
        timeout=180)
    return res.text


async def _ask(agent_id: str, user_text: str, profile: UserProfile,
               provider: str, model: str,
               max_tokens: int = 1024) -> tuple[str, str, str]:
    agent = get_agent(agent_id)
    sys = (f"You are Mitsu's {agent.name}. {agent.system_addendum}".strip())
    msgs = [ChatMessage(role="system", content=sys),
            ChatMessage(role="user", content=user_text)]
    attempts = [(provider, model), *_fallback_pairs(provider, model)]
    last: Exception | None = None
    for index, (prov, mod) in enumerate(attempts):
        try:
            text = await _ask_once(prov, mod, msgs, max_tokens)
            return text, prov, mod
        except Exception as exc:
            last = exc
            if index == 0 and _transient(exc):
                await asyncio.sleep(1.5)
                try:
                    text = await _ask_once(prov, mod, msgs, max_tokens)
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
        data = None
    if isinstance(data, dict):
        clean: dict[str, str] = {}
        for key, value in data.items():
            rel = str(key).strip().lstrip("/")
            if not rel or ".." in rel.split("/") or not isinstance(value, str):
                continue
            clean[rel] = value
        if clean:
            return clean
    else:
        clean = {}
    # Truncated JSON can still contain complete file pairs. Decode each value
    # independently so a cut-off last file does not throw away earlier ones.
    decoder = json.JSONDecoder()
    for match in re.finditer(r'"([^"\n]{1,200})"\s*:\s*"', body):
        key = match.group(1).strip().lstrip("/")
        if not key or ".." in key.split("/"):
            continue
        try:
            value, _ = decoder.raw_decode(body[match.end() - 1:])
        except Exception:
            continue
        if isinstance(value, str):
            clean[key] = value
    return clean


async def build_project(goal: str, dest: str, profile: UserProfile, mem: MemoryStore,
                        tm: TaskManager, provider: str, model: str,
                        on_event=None, stage_models: dict | None = None,
                        max_steps: int | None = None):
    """Create a task that builds the goal with an iterative coding agent.

    The agent runs a real tool loop inside a new project folder: it lists and
    reads files, writes or edits them, runs safe workspace commands, sees the
    results, verifies syntax independently, fixes failures, and only then
    finishes. Every step is broadcast through ``on_event`` and recorded on
    the task; cancel/pause from TaskManager are honored between steps.

    stage_models["implement"] can override the provider/model pair; the old
    plan/review stages are superseded by the loop itself.
    """
    from . import coder
    from ..permissions import policy
    from ..workspace.projects import scaffold
    import shutil
    import uuid

    sm = stage_models or {}
    implement = sm.get("implement")
    if isinstance(implement, (tuple, list)) and len(implement) == 2:
        provider, model = str(implement[0]), str(implement[1])

    grant = uuid.uuid4().hex
    policy.grant(grant)
    task = tm.create(f"Build: {goal[:60]}", agent="coding",
                     model=f"{provider}/{model}")
    kind = coder._project_kind(goal)
    dest_path = Path(dest).expanduser()
    try:
        dest_path.mkdir(parents=True, exist_ok=True)
        base_name = coder._slug(goal)
        name, n = base_name, 2
        while True:
            candidate = dest_path / name
            if not candidate.exists():
                break
            if candidate.is_dir() and not any(candidate.iterdir()):
                break
            name, n = f"{base_name}-{n}", n + 1
        base = scaffold(str(dest_path), kind, name, grant)
    except Exception as exc:
        policy.revoke(grant)
        task.status = "failed"
        task.ended = time.time()
        task.output = f"Could not create the project folder: {exc}"
        task.logs.append(f"[failed] {exc}")
        raise

    session = coder.CoderSession(
        goal, base, profile, mem, tm, provider, model,
        on_event=on_event, kind=kind, base=base, grant=grant,
        max_steps=max_steps)
    session.task = task
    task.logs.append(f"→ workspace {base} ({kind} template)")

    async def run_all():
        final = "failed"
        try:
            final = await session.run()
        except Exception as exc:  # never leave a silently dead task
            task.status = "failed"
            task.ended = time.time()
            task.output = f"Build failed: {type(exc).__name__}: {exc}"
            task.logs.append(f"[failed] {type(exc).__name__}: {exc}")
            if on_event:
                try:
                    await on_event({"type": "activity", "task": task.id,
                                    "kind": "done",
                                    "text": f"Build failed: {exc}"})
                except Exception:
                    pass
        finally:
            policy.revoke(grant)
            if task.status in ("failed", "cancelled"):
                box = getattr(session, "box", None)
                if box is not None and not box.changed:
                    shutil.rmtree(base, ignore_errors=True)
                    task.logs.append("Removed the empty scaffold; nothing was written.")
        if task.status == "completed":
            task.output = ((task.output or "Built.").rstrip()
                           + f"\n\nProject folder: {base}")
        elif task.status == "failed" and task.output:
            task.output = task.output.rstrip() + f"\n\nFolder: {base}"
        return final

    return task, run_all
