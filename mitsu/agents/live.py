"""Live-run registry and mid-task model switching.

A running ``CoderSession`` registers itself here by task id. Switching the
model mid-task updates the active session(s), queued desk-work loop states
(pending approvals and pending questions) and the last desk-work state, so
the very next model turn uses the chosen provider/model. It never silently
falls back to another provider — only a failed call uses the normal explicit
fallback path, which logs the substitution on the task.
"""
from __future__ import annotations

import time

_SESSIONS: dict[str, object] = {}


def register(task_id: str, session) -> None:
    if task_id:
        _SESSIONS[str(task_id)] = session


def unregister(task_id: str, session=None) -> None:
    key = str(task_id or "")
    if session is None or _SESSIONS.get(key) is session:
        _SESSIONS.pop(key, None)


def get(task_id: str):
    return _SESSIONS.get(str(task_id or ""))


def active_sessions() -> list[dict]:
    out: list[dict] = []
    for tid, session in list(_SESSIONS.items()):
        task = getattr(session, "task", None)
        out.append({
            "task": tid,
            "provider": getattr(session, "provider", ""),
            "model": getattr(session, "model", ""),
            "status": getattr(task, "status", ""),
            "kind": getattr(session, "kind", ""),
        })
    return out


def _stamp_loop(loop: dict, provider: str, model: str, note: str) -> str:
    old = f"{loop.get('provider', '')}/{loop.get('model', '')}"
    loop["provider"], loop["model"] = provider, model
    loop.pop("fallback_model", None)
    obs = loop.setdefault("observations", [])
    obs.append({"label": "model_switch", "text": note})
    if len(obs) > 12:
        del obs[:-12]
    return old


def switch_model(task_id: str | None, provider: str, model: str,
                 profile=None) -> dict:
    """Switch the model used by active agent work.

    ``task_id`` targets one coding task. Empty/None/``all``/``active``
    switches every active coding session and every desk-work loop; ``desk``
    targets only desk-work loops.
    """
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if not provider or not model:
        return {"ok": False, "error": "provider and model are required",
                "changed": []}
    scope = str(task_id or "").strip()
    desk_scope = scope in ("", "all", "active", "desk")
    coding_scope = scope != "desk"
    changed: list[dict] = []
    changed_at = time.time()

    if coding_scope:
        for tid, session in list(_SESSIONS.items()):
            if scope not in ("", "all", "active", "desk") and tid != scope:
                continue
            old = f"{getattr(session, 'provider', '')}/{getattr(session, 'model', '')}"
            session.provider, session.model = provider, model
            task = getattr(session, "task", None)
            if task is not None:
                task.model = f"{provider}/{model}"
                task.logs.append(
                    f"[model] switched mid-task {old} → {provider}/{model}")
            changed.append({"task": tid, "kind": "coding",
                            "from": old, "to": f"{provider}/{model}"})

    if desk_scope:
        from ..brain import agent as agent_layer
        from . import questions as _questions
        from . import deskwork as _deskwork
        note = (f"The user switched the active model to {provider}/{model}. "
                "Continue this task with that model.")
        for item in list(agent_layer._PENDING.values()):
            args = item.get("args")
            if not isinstance(args, dict):
                continue
            loop = args.get("loop")
            if isinstance(loop, dict):
                old = _stamp_loop(loop, provider, model, note)
                changed.append({"task": "", "kind": "desk-pending",
                                "pending": item.get("id"),
                                "from": old, "to": f"{provider}/{model}"})
        for desc in _questions.switch_models(provider, model):
            changed.append({"task": "", "kind": "desk-question",
                            "detail": desc, "to": f"{provider}/{model}"})
        if _deskwork.set_model(provider, model):
            changed.append({"task": "", "kind": "desk-last",
                            "to": f"{provider}/{model}"})

    if not changed:
        if scope and scope not in ("all", "active", "desk"):
            return {"ok": False, "changed": [],
                    "error": f"No active task {scope!r} is using a model right now."}
        return {"ok": False, "changed": [],
                "error": "Nothing is running with a model right now."}
    return {"ok": True, "provider": provider, "model": model,
            "scope": scope or "all", "at": changed_at, "changed": changed}


def summary(result: dict) -> str:
    if not isinstance(result, dict):
        return "Model switch failed."
    if not result.get("ok"):
        return f"I couldn't switch the model: {result.get('error') or 'unknown error'}"
    entries = result.get("changed") or []
    parts = []
    for item in entries:
        label = item.get("kind") or "agent"
        if item.get("task"):
            label += f" {item['task']}"
        if item.get("pending"):
            label += f" approval {item['pending']}"
        if item.get("detail"):
            label += f" {item['detail']}"
        parts.append(label)
    return (f"Switched {len(entries)} active "
            f"{'entry' if len(entries) == 1 else 'entries'} to "
            f"{result.get('provider')}/{result.get('model')}: "
            + ", ".join(parts[:6]) + ("…" if len(parts) > 6 else ""))


def clear() -> None:
    _SESSIONS.clear()
