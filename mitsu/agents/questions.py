"""Clarifying questions that pause an agent loop without spending approvals.

A coding loop or the local troubleshooting loop can call the ``ask_user``
tool when a requirement is genuinely ambiguous. The tool creates a pending
question here, the UI answers it through WebSocket/REST, and the same loop
continues with the user's answer as an observation.

Coding sessions wait on an asyncio Future; the desk-work loop stores its
state snapshot and is resumed by ``agent.answer_question``. Questions expire
after 30 minutes and are never treated as approvals.
"""
from __future__ import annotations

import asyncio
import time
import uuid

MAX_QUESTION_AGE = 1800.0


def _prune() -> None:
    now = time.time()
    for qid in [q for q, rec in _PENDING.items()
                if now - float(rec.get("created", 0.0)) > MAX_QUESTION_AGE]:
        rec = _PENDING.pop(qid, None)
        if not rec:
            continue
        fut = rec.get("future")
        if fut is not None and not fut.done():
            try:
                fut.set_result(None)
            except Exception:
                pass


_PENDING: dict[str, dict] = {}


def _clean_options(options) -> list[str]:
    if options is None:
        return []
    if isinstance(options, str):
        options = [options]
    if not isinstance(options, (list, tuple)):
        return []
    out: list[str] = []
    for item in options:
        text = str(item if not isinstance(item, dict)
                   else item.get("label", item.get("text", ""))).strip()
        if text and text not in out:
            out.append(text[:140])
        if len(out) >= 8:
            break
    return out


def public(rec: dict) -> dict:
    return {
        "id": rec["id"],
        "question": rec["question"],
        "options": list(rec.get("options") or []),
        "context": rec.get("context") or "",
        "task": rec.get("task") or "",
        "agent": rec.get("agent") or "coding",
        "kind": rec.get("kind") or "coder",
        "created": rec.get("created") or 0.0,
    }


def _new_record(question: str, options, context: str, *, task: str,
                agent: str, kind: str, state=None, future=None) -> dict:
    _prune()
    qid = "q" + uuid.uuid4().hex[:8]
    rec = {
        "id": qid,
        "question": str(question or "").strip()[:900],
        "options": _clean_options(options),
        "context": str(context or "").strip()[:500],
        "task": str(task or ""),
        "agent": str(agent or "coding"),
        "kind": kind,
        "created": time.time(),
        "state": state,
        "future": future,
    }
    _PENDING[qid] = rec
    return rec


def create_coder(question: str, options=None, context: str = "",
                 *, task_id: str = "", agent: str = "coding") -> tuple[dict, asyncio.Future]:
    """Create a pending question for a live coding loop and its answer future."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    rec = _new_record(question, options, context, task=task_id, agent=agent,
                      kind="coder", future=fut)
    return public(rec), fut


def create_desk(question: str, options=None, context: str = "",
                *, state: dict | None = None, agent: str = "deskwork") -> dict:
    """Create a pending question that resumes a desk-work loop state."""
    rec = _new_record(question, options, context, task="", agent=agent,
                      kind="desk", state=state)
    return public(rec)


def take(qid: str) -> dict | None:
    _prune()
    return _PENDING.pop(str(qid or ""), None)


def resolve(rec: dict, answer: str | None) -> bool:
    fut = rec.get("future")
    if fut is None or fut.done():
        return False
    try:
        fut.set_result(answer)
        return True
    except Exception:
        return False


def answer_coder(qid: str, answer: str | None) -> bool:
    rec = take(qid)
    if not rec or rec.get("kind") != "coder":
        return False
    return resolve(rec, answer)


def cancel_coder(qid: str) -> None:
    rec = _PENDING.pop(str(qid or ""), None)
    if rec:
        fut = rec.get("future")
        if fut is not None and not fut.done():
            try:
                fut.set_result(None)
            except Exception:
                pass


def cancel_for_task(task_id: str) -> None:
    for qid in [q for q, rec in _PENDING.items()
                if rec.get("task") == str(task_id or "")]:
        cancel_coder(qid)


def list_pending() -> list[dict]:
    _prune()
    return [public(rec) for rec in _PENDING.values()]


def switch_models(provider: str, model: str) -> list[str]:
    """Update provider/model on every stored desk-loop state pending an answer."""
    switched: list[str] = []
    for qid, rec in list(_PENDING.items()):
        state = rec.get("state")
        if isinstance(state, dict) and rec.get("kind") == "desk":
            old = f"{state.get('provider', '')}/{state.get('model', '')}"
            state["provider"], state["model"] = provider, model
            state.pop("fallback_model", None)
            obs = state.setdefault("observations", [])
            obs.append({
                "label": "model_switch",
                "text": (f"The user switched the active model to {provider}/{model}. "
                         "Continue this task with that model."),
            })
            if len(obs) > 12:
                del obs[:-12]
            switched.append(f"{qid}: {old} → {provider}/{model}")
    return switched


def clear() -> None:
    for rec in list(_PENDING.values()):
        fut = rec.get("future")
        if fut is not None and not fut.done():
            try:
                fut.set_result(None)
            except Exception:
                pass
    _PENDING.clear()
