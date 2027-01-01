"""FastAPI server: REST + WebSocket, serves ui/. No secrets ever returned."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..brain import agent as agent_layer
from ..agents import fleet
from ..agents import live as live_runs
from ..agents import questions as question_registry
from ..brain.chat import reply, reply_stream
from ..core import activity
from ..core import project_config
from ..core.paths import APP_HOST, APP_PORT
from ..brain.memory.store import MemoryStore
from ..brain.memory.extract import contains_secret
from ..permissions import isolation
from ..permissions import policy
from ..permissions.sudo import ensure_elevated, plan_privilege
from ..core.profile import UserProfile
from ..providers.registry import configured_providers, get_provider, list_configured, save_provider
from ..providers.secrets import delete_key, has_key, save_key
from ..tasks.manager import TaskManager
from ..voice.tts import BrowserTTS, VoiceSpec

def _ui_dir() -> Path:
    import sys as _sys
    cands = []
    if getattr(_sys, "frozen", False):
        base = Path(getattr(_sys, "_MEIPASS", "")) if hasattr(_sys, "_MEIPASS") else None
        if base:
            cands += [base / "ui", base.parent / "ui",
                      base.parent / "Resources" / "ui"]
        cands.append(Path(_sys.executable).resolve().parent / "ui")
        cands.append(Path(_sys.executable).resolve().parent.parent / "Resources" / "ui")
    cands.append(Path(__file__).resolve().parent.parent.parent / "ui")
    for c in cands:
        if c and (c / "index.html").exists():
            return c
    return cands[-1]


UI_DIR = _ui_dir()


def _make_app() -> FastAPI:
    """Mitsu does not emit OpenTelemetry; keep newer FastAPI builds from
    wiring it in. Some FastAPI releases call the OpenTelemetry logging API
    with arguments its own installed version rejects, which would turn every
    request into a 500. Older FastAPI builds simply lack the toggle."""
    try:
        return FastAPI(title="Mitsu", telemetry={
            "tracing": False, "metrics": False, "logs": False})
    except TypeError:
        return FastAPI(title="Mitsu")


app = _make_app()


_PHONE_OPEN_PREFIXES = ("/v1/chat/completions", "/v1/models")
_PHONE_OPEN_EXACT = {"/api/health"}


@app.middleware("http")
async def _phone_link_gate(request, call_next):
    """Non-loopback API access needs the pairing key (X-Mitsu-Phone).
    Loopback (desktop app, USB adb reverse) is unaffected."""
    from .phonelink import check as _phone_check, LOCAL_HOSTS as _LOCAL
    host = request.headers.get("host", "")
    host_only = host.rsplit(":", 1)[0] if host else ""
    # Pairing endpoints are local-only by design (pair from the PC UI).
    path = request.url.path
    if path in ("/api/phone/pair", "/api/phone/unpair", "/api/phone/status"):
        return await call_next(request)
    client_host = (request.client.host if request.client else "") or ""
    loopback = (host_only in _LOCAL or client_host in _LOCAL
                or host_only == "testserver" or not host_only)
    needs_key = (path.startswith("/api/") or path.startswith("/v1/")) and not loopback
    if needs_key and path not in _PHONE_OPEN_EXACT:
        presented = request.headers.get("x-mitsu-phone", "")
        if not _phone_check(host_only, presented):
            from fastapi.responses import JSONResponse as _JR
            return _JR({"detail": "phone not paired — pair in Mitsu "
                       "(Settings -> Phone link) and send X-Mitsu-Phone"},
                       status_code=403)
    return await call_next(request)


@app.middleware("http")
async def _no_cache_ui(request, call_next):
    """Never let a browser run a stale UI after an upgrade."""
    resp = await call_next(request)
    p = request.url.path
    if p in ("/", "/index.html") or p.startswith("/ui/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp
tasks = TaskManager()
_profile = UserProfile.load()
isolation.set_mode(getattr(_profile, "isolation", "standard"))
_mem = MemoryStore.load()
_sudo_password_provider = None  # set when UI connects (masked field flow)


# ---- conversation sessions -------------------------------------------------
# Each session owns its transcript; _mem.short always mirrors the ACTIVE
# session (kept in sync by the save hook), while long_term/project stay
# shared in memory.json. Switching sessions swaps _mem.short wholesale.
from ..brain.memory import sessions as _sessions_mod  # noqa: E402

_sessions = _sessions_mod.SessionStore.load()


def _sync_active_session() -> dict | None:
    """Persist _mem.short into the active session record."""
    return _sessions.sync_active(list(_mem.short or []))


def _load_active_into_mem() -> dict | None:
    sess = _sessions.active()
    if sess is not None:
        _mem.short = [dict(t) for t in (sess.get("turns") or [])
                      if isinstance(t, dict)]
    return sess


def _activate_session(sid: str) -> dict | None:
    """Sync current turns away, then make ``sid`` the active session."""
    if _sessions.get(sid) is None:
        return None
    _sync_active_session()
    _sessions.activate(sid)
    sess = _load_active_into_mem()
    _mem.save()
    return sess


def _ensure_active_session() -> None:
    """Startup: guarantee an active session; migrate legacy memory.json."""
    if not _sessions.sessions:
        _sessions.create()
        # Pre-session builds kept the only conversation in memory.json's
        # short window — adopt it as the default session's transcript.
        _sync_active_session()
    _load_active_into_mem()
    _mem._save_hook = lambda _m: _sync_active_session()
    try:
        _mem.save()
    except Exception:
        pass


_ensure_active_session()


class ChatIn(BaseModel):
    text: str
    provider: str | None = None
    model: str | None = None
    auto_route: bool = True
    speak: bool = True
    emotion: str | None = None
    session_id: str | None = None  # chat into this session (activates it)


class ProfileIn(BaseModel):
    display_name: str = ""
    voice: str = "default"
    server_voice: str = "lessac"
    speak_up: bool = True
    language: str = "en"
    speech_rate: int = 175
    personality: str = "friendly"
    custom_instructions: str = ""
    talkativeness: str = "normal"
    theme: str = "dark"
    default_provider: str = "auto"
    default_model: str = "auto"
    provider_mode: str = "auto"
    notifications: bool = True
    always_listen: bool = True
    favorite_apps: list[str] = []
    workspace_dir: str = ""
    isolation: str = "standard"
    accent: str = "blue"
    ui_density: str = "default"
    reduce_motion: bool = False
    show_timestamps: bool = False
    enter_to_send: bool = True
    voice_replies: bool = True
    use_server_voice: bool = False


class ProviderIn(BaseModel):
    name: str
    kind: str
    base_url: str = ""
    api_key: str = ""
    default_model: str = ""


@app.get("/api/health")
async def health():
    """Fast readiness probe. The external checks are best-effort and bounded:
    a slow network must never make the local UI look dead."""
    async def _online() -> bool:
        import httpx as _hx
        async with _hx.AsyncClient(timeout=1.5) as _c:
            _r = await _c.get("https://1.1.1.1")
            return _r.status_code < 500

    online, ollama_ok = False, False
    try:
        online = await asyncio.wait_for(_online(), timeout=1.0)
    except Exception:
        online = False
    try:
        ollama_ok = await asyncio.wait_for(
            get_provider("ollama").health(), timeout=1.0
        )
    except Exception:
        ollama_ok = False
    return {"ok": True, "mode": "ONLINE" if online else "OFFLINE — LOCAL MODE",
            "online": online, "ollama": ollama_ok,
            "onboarding": not _profile.completed_onboarding}


@app.get("/api/personalities")
async def personalities():
    """The picker reads one list, so the UI and the prompt cannot drift."""
    from ..brain.personality import PRESET_INFO
    return list(PRESET_INFO)


@app.get("/api/profile")
async def get_profile():
    return _profile.__dict__


@app.post("/api/profile")
async def set_profile(p: ProfileIn):
    global _profile
    if isolation.normalize(p.isolation) != str(p.isolation or "").strip().lower() \
            or str(p.isolation or "").strip().lower() not in isolation.MODES:
        raise HTTPException(status_code=400,
                            detail=f"isolation must be one of: {', '.join(isolation.MODES)}")
    for k, v in p.model_dump().items():
        setattr(_profile, k, v)
    _profile.completed_onboarding = True
    _profile.save()
    isolation.set_mode(_profile.isolation)
    return _profile.__dict__


@app.get("/api/providers")
async def providers(probe: int = 0):
    """probe=1 → verify each provider with one tiny real request;
    usable=False (locked/no key/dead) is filtered out in the picker."""
    from ..providers.registry import list_configured, usable_providers
    if probe:
        return await usable_providers()
    return list_configured()


@app.get("/api/defaults")
async def smart_defaults():
    """Resolved public default (auto → ollama-if-present else keyless cloud)."""
    from ..providers.registry import smart_default
    return smart_default()


@app.post("/api/providers")
async def upsert_provider(p: ProviderIn):
    # Never store a model that belongs to a different provider. The picker
    # reads this value back, so "lfm3-omni:latest" under gemini would be
    # selected and then rejected by Gemini with a 404.
    from ..providers.registry import clear_probe, resolve_model
    model = p.default_model
    if p.name in configured_providers():
        model = resolve_model(p.name, model)
    save_provider(p.name, {"kind": p.kind, "base_url": p.base_url,
                           "default_model": model})
    if p.api_key:
        save_key(p.name, p.api_key)
    clear_probe(p.name)  # re-probe on next picker load
    return {"ok": True, "default_model": model}


@app.delete("/api/providers/{name}/key")
async def del_key(name: str):
    delete_key(name)
    return {"ok": True}


@app.get("/api/models")
async def models(provider: str):
    try:
        ms = await get_provider(provider).list_models()
        return [{"id": m.id, "name": m.name, "installed": m.installed,
                 "free": m.free} for m in ms]
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/memory")
async def get_memory():
    return {"short": _mem.short[-20:], "project": _mem.project, "long_term": _mem.long_term}


class RememberIn(BaseModel):
    fact: str = ""


@app.post("/api/memory/remember")
async def memory_remember(r: RememberIn):
    fact = (r.fact or "").strip()
    if not fact:
        return {"ok": False, "error": "Nothing to remember."}
    if contains_secret(fact):
        return {"ok": False, "error": "That looks like a credential — not saved."}
    fact = fact[:600]
    added = _mem.remember_fact(fact)
    return {"ok": added, "fact": fact,
            "duplicate": (not added),
            "error": "" if added else "Already in memory."}


def _project_start_dir() -> str:
    """Folder project config is discovered from: the active session's
    bound workspace if any, else the profile workspace."""
    sess = None
    try:
        sess = _sessions.get(_sessions.active_id) if _sessions.active_id else None
    except Exception:
        sess = None
    if sess and str(sess.get("workspace_dir") or "").strip():
        return str(sess["workspace_dir"])
    return _profile.workspace_dir or ""


def _chat_profile():
    """Profile for chat/context: project config overlaid on the global
    profile (explicit per-message picker choices still win inside
    ``reply``). Returns the global profile itself when no project
    config applies. Also syncs the process isolation mode (project
    config may tighten it) so tool enforcement matches this chat."""
    found = project_config.find(_project_start_dir() or None,
                                allowed_roots=_allowed_roots())
    if not found["found"] or not found["values"]:
        isolation.set_mode(getattr(_profile, "isolation", "standard"))
        return _profile
    eff, _applied = project_config.effective(_profile, found["values"])
    isolation.set_mode(getattr(eff, "isolation", "standard"))
    return eff


def _project_config_payload(start: str) -> dict:
    found = project_config.find(start or None,
                                allowed_roots=_allowed_roots())
    if found["values"]:
        eff, applied = project_config.effective(_profile, found["values"])
    else:
        eff, applied = _profile, []
    keys = project_config.EFFECTIVE_KEYS
    return {"ok": True, **found,
            "effective": {k: getattr(eff, k, "") for k in keys},
            "applied": applied,
            "profile": {k: getattr(_profile, k, "") for k in keys}}


@app.get("/api/context")
async def context_usage(provider: str = "", model: str = ""):
    """Estimated token usage for the current chat plus the model's window."""
    from ..brain import context as context_mod
    eff = _chat_profile()
    prov = provider or eff.default_provider or "auto"
    mod = model or eff.default_model or "auto"
    data = context_mod.usage(eff, _mem, prov, mod)
    data["data_dir"] = context_mod.profile_data_dir()
    return data


class CompactIn(BaseModel):
    provider: str = ""
    model: str = ""
    keep: int = 4


@app.post("/api/context/compact")
async def context_compact(body: CompactIn | None = None):
    """/compact: fold older conversation turns into one summary turn.

    Keeps the last ``keep`` turns verbatim; long-term facts are untouched.
    Returns before/after usage so the UI meter can show the saving.
    """
    from ..brain import context as context_mod
    body = body or CompactIn()
    eff = _chat_profile()
    prov = body.provider or eff.default_provider or "auto"
    mod = body.model or eff.default_model or "auto"
    before = context_mod.usage(eff, _mem, prov, mod)
    result = context_mod.compact_memory(_mem, keep=body.keep)
    _sync_active_session()
    after = context_mod.usage(eff, _mem, prov, mod)
    activity.record(
        "context",
        f"compacted {result['compacted']} older turn(s); "
        f"kept last {result['kept']} verbatim",
        detail=f"ctx {before['used']} → {after['used']} tokens (est.)")
    await broadcast({"type": "context.compacted",
                     "compacted": result["compacted"], "kept": result["kept"],
                     "before": before, "after": after})
    return {"ok": True, **result, "before": before, "after": after,
            "provider": after["provider"], "model": after["model"]}


@app.get("/api/activity")
async def get_activity(limit: int = 250):
    entries = activity.tail(limit)
    return {"entries": entries, "total": len(activity.tail(activity.MAX_ENTRIES))}


@app.post("/api/activity/clear")
async def clear_activity():
    activity.clear()
    await broadcast({"type": "activity.cleared"})
    return {"ok": True}


@app.post("/api/memory/clear")
async def clear_memory():
    _mem.forget_all()
    return {"ok": True}


class SessionIn(BaseModel):
    title: str = ""
    workspace_dir: str = ""


@app.get("/api/sessions")
async def list_sessions():
    _sync_active_session()
    ordered = sorted(_sessions.sessions,
                     key=lambda s: s.get("updated", 0), reverse=True)
    return {"active": _sessions.active_id,
            "sessions": [_sessions_mod.meta(s) for s in ordered]}


@app.post("/api/sessions")
async def create_session(body: SessionIn | None = None):
    """Start a fresh conversation (becomes active; old turns sync away)."""
    body = body or SessionIn()
    _sync_active_session()
    sess = _sessions.create(body.title, workspace_dir=body.workspace_dir)
    _mem.short = []
    _mem.save()
    m = _sessions_mod.meta(sess)
    activity.record("session", f"new session: {m['title']}")
    await broadcast({"type": "session.changed", "active": sess["id"],
                     "reason": "created", "session": m})
    return {"ok": True, "session": m, "turns": []}


@app.get("/api/sessions/{sid}")
async def get_session(sid: str):
    sess = _sessions.get(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail="session not found")
    if sid == _sessions.active_id:
        _sync_active_session()
        sess = _sessions.get(sid)
    return {"ok": True, "session": _sessions_mod.meta(sess),
            "turns": sess.get("turns") or []}


@app.post("/api/sessions/{sid}/resume")
async def resume_session(sid: str):
    sess = _activate_session(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail="session not found")
    m = _sessions_mod.meta(sess)
    activity.record("session", f"resumed session: {m['title']}",
                    detail=f"{m['turns']} turn(s)")
    await broadcast({"type": "session.changed", "active": sid,
                     "reason": "resumed", "session": m})
    return {"ok": True, "session": m, "turns": sess.get("turns") or []}


@app.post("/api/sessions/{sid}/rename")
async def rename_session(sid: str, body: SessionIn):
    if not (body.title or "").strip():
        raise HTTPException(status_code=400, detail="title is empty")
    if not _sessions.rename(sid, body.title):
        raise HTTPException(status_code=404, detail="session not found")
    m = _sessions_mod.meta(_sessions.get(sid))
    await broadcast({"type": "session.changed", "active": _sessions.active_id,
                     "reason": "renamed", "session": m})
    return {"ok": True, "session": m}


class SessionWorkspaceIn(BaseModel):
    workspace_dir: str = ""


@app.post("/api/sessions/{sid}/workspace")
async def set_session_workspace(sid: str, body: SessionWorkspaceIn):
    """Bind a session to a workspace folder ('' unbinds)."""
    if not _sessions.set_workspace(sid, body.workspace_dir):
        raise HTTPException(status_code=404, detail="session not found")
    m = _sessions_mod.meta(_sessions.get(sid))
    await broadcast({"type": "session.changed", "active": _sessions.active_id,
                     "reason": "workspace", "session": m})
    return {"ok": True, "session": m}


@app.delete("/api/sessions/{sid}")
async def delete_session(sid: str):
    if _sessions.get(sid) is None:
        raise HTTPException(status_code=404, detail="session not found")
    _sync_active_session()
    _sessions.delete(sid)
    sess = _load_active_into_mem()
    _mem.save()
    m = _sessions_mod.meta(sess)
    activity.record("session", f"deleted session {sid[:8]}…; "
                               f"now on: {m['title']}")
    await broadcast({"type": "session.changed", "active": sess["id"],
                     "reason": "deleted", "session": m})
    return {"ok": True, "session": m, "turns": sess.get("turns") or []}


class MemItemIn(BaseModel):
    kind: str = "long_term"  # long_term | project-key delete
    index: int = -1
    fact: str = ""  # new text for edit; empty + index = delete
    key: str = ""  # project dict key to delete


@app.put("/api/memory/item")
async def memory_edit(m: MemItemIn):
    if m.kind == "long_term" and 0 <= m.index < len(_mem.long_term):
        if m.fact:
            _mem.long_term[m.index]["fact"] = m.fact
        else:
            _mem.long_term.pop(m.index)
        _mem.save()
        return {"ok": True}
    return {"ok": False, "error": "unknown memory item"}


@app.delete("/api/memory/item")
async def memory_delete(kind: str = "long_term", index: int = -1, key: str = ""):
    if kind == "long_term" and 0 <= index < len(_mem.long_term):
        _mem.long_term.pop(index)
        _mem.save()
        return {"ok": True}
    if kind == "project" and key and key in _mem.project:
        _mem.project.pop(key)
        _mem.save()
        return {"ok": True}
    return {"ok": False, "error": "unknown memory item"}


@app.get("/api/tasks")
async def list_tasks():
    return tasks.list()


@app.post("/api/tasks/{tid}/cancel")
async def cancel_task(tid: str):
    tasks.cancel(tid)
    return {"ok": True}


@app.post("/api/tasks/{tid}/pause")
async def pause_task(tid: str):
    tasks.pause(tid)
    return {"ok": True}


@app.post("/api/tasks/{tid}/resume")
async def resume_task(tid: str):
    tasks.resume(tid)
    return {"ok": True}


class ModelSwitchIn(BaseModel):
    provider: str
    model: str
    task: str = ""


def _switch_models(task: str | None, provider: str, model: str) -> dict:
    """Switch live models across coding/desk loops and active fleet runs."""
    res = live_runs.switch_model(task, provider, model, _profile)
    fleet_changed = fleet.switch_model(provider, model, task or "all")
    if fleet_changed:
        if not res.get("ok"):
            res = {"ok": True, "provider": provider, "model": model,
                   "scope": task or "all", "at": time.time(), "changed": []}
        res["changed"] = list(res.get("changed") or []) + fleet_changed
    return res


@app.post("/api/tasks/{tid}/model")
async def switch_task_model(tid: str, body: ModelSwitchIn):
    """Switch the live model for one active coding task (or desk scope)."""
    res = _switch_models(tid or body.task, body.provider, body.model)
    await broadcast({"type": "model.switched", **res})
    return res


@app.post("/api/model/switch")
async def switch_model(body: ModelSwitchIn):
    res = _switch_models(body.task or None, body.provider, body.model)
    await broadcast({"type": "model.switched", **res})
    return res


@app.get("/api/agents/live")
async def live_agents():
    return {"sessions": live_runs.active_sessions(),
            "questions": question_registry.list_pending()}


@app.get("/api/questions")
async def list_questions():
    return question_registry.list_pending()


class QuestionAnswerIn(BaseModel):
    text: str = ""
    speak: bool = True


@app.post("/api/questions/{qid}/answer")
async def answer_question_route(qid: str, body: QuestionAnswerIn):
    result = await agent_layer.answer_question(qid, body.text, _profile)
    await broadcast({"type": "question.answered", "id": qid,
                     "text": body.text, "kind": result.get("kind", "")})
    if result.get("kind") == "desk" and result.get("text"):
        frame = {"type": "message", "text": result.get("text", ""),
                 "provider": "mitsu", "model": "agent",
                 "route": result.get("route", "agent: desk work")}
        if result.get("approval"):
            frame["approval"] = result["approval"]
        if result.get("question"):
            frame["question"] = result["question"]
        await broadcast(frame)
    return result


@app.post("/api/stt/cancel")
async def stt_cancel():
    """Stop an in-flight capture (TTS started — don't record our own voice)."""
    import time as _t
    from ..voice import server_stt as SST
    SST._CANCEL.set()
    SST._PAUSE_UNTIL = _t.time() + 10.0
    return {"ok": True}


@app.post("/api/stt/resume")
async def stt_resume():
    """TTS finished — the mic may open again."""
    from ..voice import server_stt as SST
    SST._PAUSE_UNTIL = 0.0
    return {"ok": True}


@app.post("/api/stop")
async def stop_all():
    from ..voice import server_stt as SST
    SST._CANCEL.set()
    tasks.stop_all()
    policy.stop_everything()
    await asyncio.sleep(0.1)
    policy.reset_kill()
    return {"ok": True}


@app.get("/api/permissions/history")
async def perm_history():
    return policy.history()


@app.post("/api/sudo/plan")
async def sudo_plan(body: dict):
    plan = plan_privilege(body.get("command", []), body.get("target"))
    return {"mode": plan.mode, "reason": plan.reason, "command": plan.command}


# ---- superuser access - passphrase gated, logged, never silent sudo ----
@app.get("/api/su/status")
async def su_status():
    from ..security import su
    return su.status()


@app.post("/api/su/setup")
async def su_setup(body: dict):
    from ..security import su
    return su.setup(body.get("passphrase", ""), allow_shell=body.get("allow_shell", True))


@app.post("/api/su/unlock")
async def su_unlock(body: dict):
    from ..security import su
    return su.unlock(body.get("passphrase", ""), int(body.get("minutes", 5)))


@app.post("/api/su/disable")
async def su_disable():
    from ..security import su
    return su.disable()


@app.post("/api/su/exec")
async def su_exec(body: dict):
    from ..security import su
    return su.run(body.get("command", ""), int(body.get("timeout", 30)))


_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}
_VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


@app.post("/api/upload")
async def upload(request: Request, name: str = "file"):
    """Save any file the person drops into chat and return its local path."""
    from ..core.paths import data_dir
    raw = Path(name).name.strip() or "file"
    suffix = Path(raw).suffix.lower()
    folder = data_dir() / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{uuid.uuid4().hex[:10]}-{raw}"
    total = 0
    with dest.open("wb") as fh:
        async for chunk in request.stream():
            total += len(chunk)
            if total > 500 * 1024 * 1024:
                fh.close()
                dest.unlink(missing_ok=True)
                return {"ok": False, "error": "That file is larger than 500 MB."}
            fh.write(chunk)
    if not total:
        dest.unlink(missing_ok=True)
        return {"ok": False, "error": "The file was empty."}
    kind = ("image" if suffix in _IMAGE_SUFFIXES else
            "video" if suffix in _VIDEO_SUFFIXES else "file")
    preview = ""
    if kind == "image":
        try:
            import base64
            import io
            from PIL import Image
            im = Image.open(dest)
            im.thumbnail((360, 360))
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            preview = ("data:image/png;base64,"
                       + base64.b64encode(buf.getvalue()).decode())
        except Exception:
            preview = ""
    return {"ok": True, "path": str(dest), "name": raw, "kind": kind,
            "size": total, "preview": preview}


class FrameIn(BaseModel):
    image: str
    question: str = ""
    provider: str | None = None
    model: str | None = None


@app.post("/api/vision/frame")
async def vision_frame(f: FrameIn):
    """Look at one webcam frame and describe the person's expression."""
    from ..desktop import see
    image = f.image.split(",", 1)[-1].strip()
    if not image:
        return {"ok": False, "error": "No frame arrived."}
    question = (f.question or
                "How do I look? Describe my expression, mood, and what you see.")
    try:
        result = await see.describe_images(
            [image], question, f.provider or "auto", f.model or "auto",
            see.FACE_SYSTEM, max_tokens=140, timeout=90.0)
        return {"ok": True, **result}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.post("/api/chat")
async def chat(c: ChatIn):
    if c.session_id and c.session_id != _sessions.active_id:
        if _activate_session(c.session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")
    r = await reply(c.text, _chat_profile(), _mem, c.provider, c.model, c.auto_route, emotion=c.emotion)
    _sync_active_session()
    out = {"text": r.text, "provider": r.provider, "model": r.model, "route": r.route_reason}
    if r.approval:
        out["approval"] = r.approval
    if r.image:
        out["image"] = r.image
    if r.question:
        out["question"] = r.question
    if c.speak:
        out["speak"] = BrowserTTS().directive(
            r.text, VoiceSpec(_profile.voice, _profile.language, _profile.speech_rate)).get("text")
    return out


_last_reply: dict | None = None  # answered, but the socket closed before it landed


async def _send(ws: WebSocket, payload: dict) -> bool:
    """Send one frame; a closed browser is a false, not an exception."""
    try:
        await ws.send_text(json.dumps(payload))
        return True
    except Exception:
        return False


@app.websocket("/ws/chat")
async def ws_chat(ws: WebSocket):
    await ws.accept()
    connected.add(ws)
    global _sudo_password_provider, _last_reply
    loop = asyncio.get_running_loop()
    pending: dict[str, asyncio.Future] = {}
    approval_speak: dict[str, bool] = {}

    async def ui_password(prompt: str) -> str:
        fut = loop.create_future()
        token = str(id(fut))
        pending[token] = fut
        await ws.send_text(json.dumps({"type": "sudo.prompt", "token": token, "prompt": prompt}))
        try:
            return await asyncio.wait_for(fut, 120)
        finally:
            pending.pop(token, None)

    _sudo_password_provider = ui_password
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("type") == "sudo.password":
                fut = pending.get(msg.get("token", ""))
                if fut and not fut.done():
                    fut.set_result(msg.get("password", ""))
                continue
            if msg.get("type") == "tool.approve":
                pid = str(msg.get("id", ""))
                token = ""
                if msg.get("approve"):
                    token = uuid.uuid4().hex
                    policy.grant(token)
                    policy.log("ui", f"approved agent action {pid}", policy.CONFIRM)
                await ws.send_text(json.dumps({"type": "activity",
                                               "text": "Working on it…"}))
                try:
                    result = await agent_layer.execute_pending(
                        pid, token, _profile, password_provider=ui_password)
                except Exception as e:
                    result = {"ok": False, "text": f"That didn't work: {e}",
                              "route": "agent: approval failed"}
                out = {"type": "message", "text": result.get("text", ""),
                       "provider": "mitsu", "model": "agent",
                       "route": result.get("route", "agent")}
                if result.get("image"):
                    out["image"] = result["image"]
                speak_pref = approval_speak.pop(pid, True)
                next_approval = result.get("approval")
                if isinstance(next_approval, dict) and next_approval.get("id"):
                    out["approval"] = next_approval
                    approval_speak[str(next_approval["id"])] = speak_pref
                next_question = result.get("question")
                if isinstance(next_question, dict) and next_question.get("id"):
                    out["question"] = next_question
                await ws.send_text(json.dumps(out))
                if speak_pref and out["text"]:
                    await ws.send_text(json.dumps({"type": "speak",
                                                   "text": out["text"],
                                                   "voice": _profile.voice,
                                                   "rate": _profile.speech_rate,
                                                   "lang": _profile.language}))
                await ws.send_text(json.dumps({"type": "idle"}))
                continue
            if msg.get("type") == "question.answer":
                qid = str(msg.get("id", ""))
                answer = str(msg.get("text", ""))
                try:
                    result = await agent_layer.answer_question(qid, answer, _profile)
                except Exception as e:
                    result = {"ok": False, "kind": "error",
                              "text": f"The answer didn't reach the agent: {e}",
                              "route": "agent: question failed"}
                await broadcast({"type": "question.answered", "id": qid,
                                 "text": answer,
                                 "kind": result.get("kind", "")})
                kind = result.get("kind", "")
                if kind == "desk":
                    out = {"type": "message", "text": result.get("text", ""),
                           "provider": "mitsu", "model": "agent",
                           "route": result.get("route", "agent: desk work")}
                    if result.get("image"):
                        out["image"] = result["image"]
                    next_approval = result.get("approval")
                    if isinstance(next_approval, dict) and next_approval.get("id"):
                        out["approval"] = next_approval
                        approval_speak[str(next_approval["id"])] = msg.get("speak", True)
                    next_question = result.get("question")
                    if isinstance(next_question, dict) and next_question.get("id"):
                        out["question"] = next_question
                    await ws.send_text(json.dumps(out))
                    if msg.get("speak", True) and out["text"]:
                        await ws.send_text(json.dumps({
                            "type": "speak", "text": out["text"],
                            "voice": _profile.voice,
                            "rate": _profile.speech_rate,
                            "lang": _profile.language}))
                elif kind == "coder":
                    await ws.send_text(json.dumps({
                        "type": "activity",
                        "text": "Answer delivered — the agent is continuing…"}))
                else:
                    await ws.send_text(json.dumps({
                        "type": "message",
                        "text": result.get("text", "That question is no longer active."),
                        "provider": "mitsu", "model": "agent",
                        "route": result.get("route", "agent")}))
                await ws.send_text(json.dumps({"type": "idle"}))
                continue
            if msg.get("type") == "model.switch":
                res = _switch_models(
                    msg.get("task"), msg.get("provider", ""),
                    msg.get("model", ""))
                await broadcast({"type": "model.switched", **res})
                await ws.send_text(json.dumps({
                    "type": "message", "text": live_runs.summary(res),
                    "provider": "mitsu", "model": "agent",
                    "route": "agent: model switch"}))
                await ws.send_text(json.dumps({"type": "idle"}))
                continue
            if msg.get("type") == "chat.resume":
                held, _last_reply = _last_reply, None
                if held and time.time() - held["ts"] < 120:
                    await _send(ws, {**held["message"], "_replay": True})
                await _send(ws, {"type": "idle"})
                continue
            if msg.get("type") == "chat":
                chat_text = str(msg.get("text", ""))
                sid = str(msg.get("session_id") or "")
                if sid and sid != _sessions.active_id:
                    if _activate_session(sid) is None:
                        await _send(ws, {
                            "type": "message",
                            "text": "That session no longer exists "
                                    "(deleted?). Pick another from Sessions.",
                            "provider": "mitsu", "model": "agent",
                            "route": "session missing"})
                        await _send(ws, {"type": "idle"})
                        continue
                activity.record(
                    "chat", f"you: {chat_text}",
                    detail=f"{msg.get('provider') or _profile.default_provider or 'auto'}"
                           f"/{msg.get('model') or _profile.default_model or 'auto'}")
                if not await _send(ws, {"type": "activity", "text": "Thinking…"}):
                    break
                final = None
                dropped = False
                try:
                    async for ev in reply_stream(chat_text, _chat_profile(), _mem,
                                                 msg.get("provider"), msg.get("model"),
                                                 msg.get("auto_route", True),
                                                 msg.get("emotion")):
                        if ev.get("type") == "message":
                            final = ev
                            approval = ev.get("approval")
                            if approval and approval.get("id"):
                                approval_speak[str(approval["id"])] = msg.get("speak", True)
                        if dropped:
                            continue
                        if not await _send(ws, ev):
                            dropped = True
                except Exception as e:
                    final = {"text": f"The local model stopped mid-reply ({e}). Try again.",
                             "provider": msg.get("provider") or "ollama",
                             "model": msg.get("model") or ""}
                    if not await _send(ws, {"type": "message", **final}):
                        dropped = True
                if final:
                    activity.record(
                        "reply", f"mitsu: {final.get('text', '')}",
                        detail=f"{final.get('provider', '')}/{final.get('model', '')}"
                               + (f" · {final.get('route')}" if final.get("route") else ""),
                        ok=True)
                else:
                    activity.record("reply", "mitsu: (no reply)", detail="chat",
                                    ok=False)
                speak = None
                if msg.get("speak", True) and final and final.get("text"):
                    speak = {"type": "speak", "text": final["text"],
                             "voice": _profile.voice,
                             "rate": _profile.speech_rate,
                             "lang": _profile.language}
                _sync_active_session()
                if final:
                    _last_reply = {"ts": time.time(),
                                   "message": {"type": "message", **final},
                                   "speak": speak}
                if dropped:
                    break
                if speak and not await _send(ws, speak):
                    break
                if not await _send(ws, {"type": "idle"}):
                    break
    except WebSocketDisconnect:
        connected.discard(ws)
    finally:
        _sudo_password_provider = None
        connected.discard(ws)


from ..agents.registry import list_agents
from ..tools import checkpoints as checkpoint_tools
from ..tools import files as file_tools
from ..tools import git as git_tools
from ..tools import shell as shell_tool
from ..tools import terminals as terminal_tools
from ..workspace.projects import scaffold as scaffold_project

connected: set[WebSocket] = set()


async def broadcast(msg: dict) -> None:
    dead = []
    for ws in connected:
        try:
            await ws.send_text(json.dumps(msg))
        except Exception:
            dead.append(ws)
    for ws in dead:
        connected.discard(ws)


def _terminal_changed(action: str, meta: dict) -> None:
    """Tell connected UIs immediately when a session opens or closes."""
    loop = asyncio.get_running_loop()
    loop.create_task(broadcast({
        "type": "terminals.changed", "action": action,
        "id": str(meta.get("id") or "")}))


terminal_tools.manager.add_listener(_terminal_changed)


def _activity_changed(entry: dict) -> None:
    """Mirror Mitsu's live activity into every connected UI."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(broadcast({"type": "activity.log", "entry": entry}))


activity.subscribe(_activity_changed)
activity.hook_policy()


@app.get("/api/agents")
async def agents():
    return list_agents()


class ApproveIn(BaseModel):
    action: str = ""


@app.post("/api/approve")
async def approve(a: ApproveIn):
    token = uuid.uuid4().hex
    policy.grant(token)
    policy.log("ui", f"approved: {a.action}", policy.classify(a.action))
    return {"token": token}


class ToolApproveIn(BaseModel):
    id: str
    token: str = ""


@app.post("/api/tool/approve")
async def tool_approve(a: ToolApproveIn):
    """HTTP approval path for clients that do not hold the chat socket.

    The client first gets a one-shot token from /api/approve, then posts it
    here with the pending action id. A blank token denies the action.
    """
    result = await agent_layer.execute_pending(a.id, a.token, _profile)
    return result


@app.get("/api/workspace/tree")
async def ws_tree(root: str):
    return {"files": file_tools.tree(root)}


@app.get("/api/workspace/file")
async def ws_file(root: str, path: str):
    return {"path": path, "content": file_tools.read(root, path)}


class WriteIn(BaseModel):
    root: str
    path: str
    content: str
    token: str


@app.post("/api/workspace/write")
async def ws_write(w: WriteIn):
    msg = file_tools.write(w.root, w.path, w.content, w.token)
    await broadcast({"type": "checkpoints.changed"})
    return {"ok": True, "msg": msg}


@app.post("/api/workspace/delete")
async def ws_delete(w: WriteIn):
    msg = file_tools.remove(w.root, w.path, w.token)
    await broadcast({"type": "checkpoints.changed"})
    return {"ok": True, "msg": msg}


@app.get("/api/checkpoints")
async def list_checkpoints(limit: int = 30):
    return {"ok": True, "checkpoints": checkpoint_tools.list_entries(limit)}


class UndoIn(BaseModel):
    token: str = ""


@app.post("/api/checkpoints/undo")
async def undo_checkpoint(a: UndoIn):
    """Restore the most recent checkpointed file change (approval-gated)."""
    try:
        out = checkpoint_tools.undo_latest(
            a.token, allowed_roots=_allowed_roots())
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except checkpoint_tools.CheckpointError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if a.token:
            policy.revoke(a.token)
    activity.record("undo", f"undid change to {out.get('path', '')}",
                    detail=out.get("root", ""))
    await broadcast({"type": "checkpoints.changed", "path": out.get("path", "")})
    return out


@app.get("/api/project-config")
async def get_project_config(dir: str = ""):
    """Effective project config for a folder (default: active session's
    workspace, else the profile workspace)."""
    return _project_config_payload((dir or "").strip() or _project_start_dir())


class ProjectConfigIn(BaseModel):
    dir: str = ""
    values: dict = {}
    token: str = ""


@app.post("/api/project-config")
async def save_project_config(a: ProjectConfigIn):
    """Save ``<dir>/.mitsu/config.json`` (approval-gated + checkpointed).

    Only allowlisted keys are written; anything else is a 400 listing
    the validation problems.
    """
    start = (a.dir or "").strip() or _project_start_dir()
    if not start:
        raise HTTPException(status_code=400,
                            detail="No project folder (set a workspace first).")
    try:
        project_config.save(start, a.values or {}, a.token,
                            allowed_roots=_allowed_roots())
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if a.token:
            policy.revoke(a.token)
    payload = _project_config_payload(start)
    activity.record("project-config",
                    f"saved project config in {payload.get('root', '')}",
                    detail=payload.get("path", ""))
    return payload


class TermIn(BaseModel):
    cmd: str
    cwd: str = "."
    token: str = ""


@app.post("/api/terminal/run")
async def term_run(t: TermIn):
    """One-shot approval-gated command runner (kept for compatibility)."""
    return await shell_tool.run(t.cmd, cwd=t.cwd, granted_token=t.token,
                                password_provider=_sudo_password_provider,
                                allowed_roots=_allowed_roots())


class SystemTerminalIn(BaseModel):
    cwd: str = ""


@app.post("/api/terminal/system")
async def terminal_system(body: SystemTerminalIn | None = None):
    """Open the user's real desktop terminal emulator in the workspace."""
    import os
    import shutil
    import subprocess

    raw_cwd = ((body.cwd if body else "") or _profile.workspace_dir
               or str(Path.home()))
    try:
        cwd_path = Path(raw_cwd).expanduser().resolve()
    except OSError:
        cwd_path = Path.home()
    roots = _allowed_roots()
    if not cwd_path.is_dir() or not any(
            cwd_path == root or root in cwd_path.parents for root in roots):
        cwd_path = Path.home()

    exe = ""
    args: list[str] = []
    if os.name == "nt":
        for cand in ("wt.exe", "cmd.exe"):
            found = shutil.which(cand)
            if found:
                exe = found
                args = ([found, "-d", str(cwd_path)] if cand == "wt.exe"
                        else [found, "/c", "start", "cmd", "/K", f"cd /d {cwd_path}"])
                break
    elif sys_platform() == "darwin":
        found = shutil.which("open")
        if found:
            exe = found
            args = [found, "-a", "Terminal", str(cwd_path)]
    else:
        named = [
            ("kitty", ["--directory", str(cwd_path)]),
            ("foot", ["--working-directory", str(cwd_path)]),
            ("alacritty", ["--working-directory", str(cwd_path)]),
            ("konsole", ["--workdir", str(cwd_path)]),
            ("wezterm", ["start", "--cwd", str(cwd_path)]),
            ("gnome-terminal", [f"--working-directory={cwd_path}"]),
            ("xterm", []),
        ]
        preferred = (os.environ.get("TERMINAL") or "").strip()
        order = ([preferred] if preferred else []) + [n for n, _ in named]
        table = dict(named)
        for cand in order:
            base = Path(cand).name
            found = shutil.which(cand)
            if not found:
                continue
            exe = found
            args = [found] + table.get(base, [])
            if cand == preferred and base not in table:
                args = [found]
            break
    if not exe:
        return {"ok": False, "error": "No desktop terminal emulator found on PATH."}
    try:
        proc = subprocess.Popen(args or [exe], cwd=str(cwd_path), start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    except Exception as exc:
        return {"ok": False, "error": f"Could not launch {Path(exe).name}: {exc}"}
    activity.record("terminal", f"opened system terminal: {Path(exe).name}",
                    detail=str(cwd_path))
    return {"ok": True, "terminal": Path(exe).name, "cwd": str(cwd_path),
            "pid": proc.pid}


def sys_platform() -> str:
    import sys
    return sys.platform


class TerminalCreateIn(BaseModel):
    name: str = ""
    cwd: str = ""
    workspace: str = ""
    rows: int = 30
    cols: int = 100


class TerminalInputIn(BaseModel):
    data: str = ""


class TerminalKeyIn(BaseModel):
    key: str = ""


class TerminalResizeIn(BaseModel):
    rows: int = 30
    cols: int = 100


def _terminal_or_404(sid: str):
    session = terminal_tools.manager.get_or_none(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="terminal session not found")
    return session


@app.get("/api/terminals")
async def terminals_list():
    return {"sessions": terminal_tools.manager.list(),
            "max": terminal_tools.MAX_SESSIONS,
            "shell": terminal_tools.shell_path()}


@app.post("/api/terminals")
async def terminals_create(body: TerminalCreateIn | None = None):
    body = body or TerminalCreateIn()
    try:
        return terminal_tools.manager.create(
            name=body.name or "", cwd=body.cwd or "",
            workspace=body.workspace or _profile.workspace_dir or "",
            rows=body.rows, cols=body.cols)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/terminals/{sid}")
async def terminals_get(sid: str):
    return _terminal_or_404(sid).snapshot(include_output=True)


@app.delete("/api/terminals/{sid}")
async def terminals_close(sid: str):
    try:
        return terminal_tools.manager.close(sid)
    except KeyError:
        raise HTTPException(status_code=404, detail="terminal session not found")


@app.post("/api/terminals/{sid}/input")
async def terminals_input(sid: str, body: TerminalInputIn):
    _terminal_or_404(sid)
    try:
        terminal_tools.manager.write(sid, body.data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/terminals/{sid}/keys")
async def terminals_key(sid: str, body: TerminalKeyIn):
    _terminal_or_404(sid)
    try:
        terminal_tools.manager.send_key(sid, body.key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/terminals/{sid}/resize")
async def terminals_resize(sid: str, body: TerminalResizeIn):
    _terminal_or_404(sid)
    try:
        terminal_tools.manager.resize(sid, body.rows, body.cols)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True}


@app.post("/api/terminals/{sid}/clear")
async def terminals_clear(sid: str):
    _terminal_or_404(sid)
    terminal_tools.manager.clear(sid)
    return {"ok": True}


@app.websocket("/ws/terminals/{sid}")
async def ws_terminal(ws: WebSocket, sid: str):
    """Stream one live terminal session; input may be sent here or via REST."""
    await ws.accept()
    session = terminal_tools.manager.get_or_none(sid)
    if session is None:
        await _send(ws, {"type": "error", "error": "terminal session not found"})
        try:
            await ws.close(code=4404)
        except Exception:
            pass
        return

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    done = asyncio.Event()

    def _put(event: dict) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except Exception:
                pass
        try:
            queue.put_nowait(event)
        except Exception:
            pass

    def enqueue(event: dict) -> None:
        try:
            loop.call_soon_threadsafe(_put, event)
        except RuntimeError:
            pass

    unsubscribe = terminal_tools.manager.subscribe(sid, enqueue)

    async def send_events() -> None:
        last_output_sent = 0.0
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    if not await _send(ws, {"type": "ping", "t": time.time()}):
                        return
                    continue
                if event.get("type") == "output":
                    # Coalesce reader bursts (e.g. `yes`): drop intermediate
                    # output markers, keep the newest state and any control
                    # event (exit / closed / cleared) in order.
                    trailing: list[dict] = []
                    while True:
                        try:
                            nxt = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if nxt.get("type") != "output":
                            trailing.append(nxt)
                            break
                    for nxt in trailing:
                        try:
                            queue.put_nowait(nxt)
                        except Exception:
                            pass
                    now = time.monotonic()
                    if now - last_output_sent < 0.04 and not trailing:
                        await asyncio.sleep(0.04 - (now - last_output_sent))
                        trailing = []
                        while True:
                            try:
                                nxt = queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                            if nxt.get("type") != "output":
                                trailing.append(nxt)
                        for nxt in trailing:
                            try:
                                queue.put_nowait(nxt)
                            except Exception:
                                pass
                    last_output_sent = time.monotonic()
                kind = event.get("type")
                if kind == "output":
                    payload = {"type": "output", "id": sid,
                               "output": session.output()}
                elif kind == "exit":
                    payload = {"type": "exit",
                               **session.snapshot(include_output=True)}
                elif kind == "cleared":
                    payload = {"type": "cleared", "id": sid}
                elif kind == "closed":
                    payload = {"type": "closed", "id": sid}
                elif kind == "snapshot":
                    payload = {"type": "snapshot",
                               **session.snapshot(include_output=True)}
                else:
                    payload = {"id": sid, **event}
                if not await _send(ws, payload):
                    return
                if kind == "closed":
                    return
        finally:
            done.set()

    async def receive_events() -> None:
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                kind = msg.get("type")
                try:
                    if kind == "input":
                        session.write(str(msg.get("data") or ""))
                    elif kind == "key":
                        session.send_key(str(msg.get("key") or ""))
                    elif kind == "resize":
                        session.resize(int(msg.get("rows") or 30),
                                       int(msg.get("cols") or 100))
                    elif kind == "clear":
                        terminal_tools.manager.clear(sid)
                    elif kind == "ping":
                        await _send(ws, {"type": "pong"})
                except Exception as exc:
                    await _send(ws, {"type": "error", "error": str(exc)})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            done.set()

    send_task = None
    recv_task = None
    try:
        if not await _send(ws, {"type": "snapshot",
                                **session.snapshot(include_output=True)}):
            return
        send_task = asyncio.create_task(send_events())
        recv_task = asyncio.create_task(receive_events())
        await done.wait()
    finally:
        unsubscribe()
        for task in (send_task, recv_task):
            if task is not None:
                task.cancel()
        if send_task is not None or recv_task is not None:
            await asyncio.gather(*[t for t in (send_task, recv_task) if t is not None],
                                 return_exceptions=True)
        try:
            await ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Code intelligence + deep git workflows (workspace-confined)
# ---------------------------------------------------------------------------

def _allowed_roots() -> list[Path]:
    """Folders the local UI/API may inspect or mutate: HOME + workspace."""
    roots: list[Path] = []
    candidates = [Path.home()]
    if (_profile.workspace_dir or "").strip():
        candidates.append(Path(_profile.workspace_dir).expanduser())
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _inside_any(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _ci_http_error(exc: Exception) -> HTTPException:
    from .. import codeintel
    if isinstance(exc, codeintel.ServerUnavailable):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _ci_paths(path: str, root: str = "") -> tuple[str, str | None]:
    raw = str(path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="A source file path is required.")
    roots = _allowed_roots()
    default_base = (Path(_profile.workspace_dir).expanduser()
                    if (_profile.workspace_dir or "").strip() else Path.home())
    root_dir: Path | None = None
    if str(root or "").strip():
        try:
            root_dir = Path(root).expanduser().resolve()
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid root: {exc}")
        if not _inside_any(root_dir, roots):
            raise HTTPException(status_code=403,
                                detail=f"Workspace root is outside the allowed folders: {root_dir}")
        if not root_dir.is_dir():
            raise HTTPException(status_code=400,
                                detail=f"Workspace root is not a folder: {root_dir}")
        base = root_dir
    else:
        base = default_base
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        cand = base / cand
    try:
        file_path = cand.resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid file path: {exc}")
    if not _inside_any(file_path, roots):
        raise HTTPException(status_code=403,
                            detail=f"File is outside the allowed folders: {file_path}")
    if root_dir is not None and file_path != root_dir and root_dir not in file_path.parents:
        raise HTTPException(status_code=403,
                            detail=f"File is outside the requested workspace root: {file_path}")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {file_path}")
    if not file_path.is_file():
        raise HTTPException(status_code=400, detail=f"Not a source file: {file_path}")
    return str(file_path), (str(root_dir) if root_dir else None)


async def _git_endpoint(coro):
    try:
        return await coro
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except git_tools.GitError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class GitIn(BaseModel):
    args: list[str] = []
    cwd: str = "."
    token: str = ""


@app.post("/api/git")
async def git_op(g: GitIn):
    """Legacy read-only git dispatcher (status/diff/log/branch)."""
    return await _git_endpoint(git_tools.run_git(
        g.args, cwd=g.cwd, granted_token=g.token, allowed_roots=_allowed_roots()))


@app.get("/api/codeintel/servers")
async def codeintel_servers():
    from .. import codeintel
    return {"ok": True, "servers": codeintel.detect_servers(),
            "roots": [str(r) for r in _allowed_roots()]}


class CiInstallIn(BaseModel):
    key: str
    token: str = ""


@app.post("/api/codeintel/install")
async def codeintel_install(a: CiInstallIn):
    """Auto-install a language server user-locally (approval-gated).

    Downloads run fixed argv into Mitsu's data dir — no sudo, no shell.
    """
    from ..codeintel import installer as ci_installer
    key = (a.key or "").strip()
    if not a.token or not policy.is_granted(a.token):
        policy.log("codeintel", f"install {key} (denied: no grant)",
                   policy.SENSITIVE, granted=False)
        raise HTTPException(
            status_code=403,
            detail="Installing a language server needs user approval "
                   "(SENSITIVE). Approve in Mitsu first.")
    try:
        out = await ci_installer.install(key)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ci_installer.InstallError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc))
    finally:
        if a.token:
            policy.revoke(a.token)
    policy.log("codeintel", f"installed {key} language server -> "
                            f"{out.get('command', '')}", policy.SENSITIVE)
    activity.record("codeintel", f"installed {key} language server",
                    detail=out.get("command", ""))
    return out


class CiFileIn(BaseModel):
    path: str
    root: str = ""


class CiPosIn(CiFileIn):
    line: int = 0
    character: int = 0


class CiSymbolsIn(CiFileIn):
    query: str = ""
    scope: str = ""


class CiRenameIn(CiPosIn):
    new_name: str = ""
    token: str = ""


@app.post("/api/codeintel/diagnostics")
async def codeintel_diagnostics(a: CiFileIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    try:
        return await codeintel.diagnostics(file, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/definition")
async def codeintel_definition(a: CiPosIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    try:
        return await codeintel.definition(file, a.line, a.character, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/references")
async def codeintel_references(a: CiPosIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    try:
        return await codeintel.references(file, a.line, a.character, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/hover")
async def codeintel_hover(a: CiPosIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    try:
        return await codeintel.hover(file, a.line, a.character, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/completion")
async def codeintel_completion(a: CiPosIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    try:
        return await codeintel.completion(file, a.line, a.character, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/symbols")
async def codeintel_symbols(a: CiSymbolsIn):
    from .. import codeintel
    file, root = _ci_paths(a.path, a.root)
    scope = str(a.scope or "").strip().lower()
    try:
        if a.query.strip() or scope in ("workspace", "project", "all"):
            return await codeintel.workspace_symbols(a.query, file, root)
        return await codeintel.document_symbols(file, root)
    except (codeintel.CodeIntelError, PermissionError) as exc:
        raise _ci_http_error(exc)


@app.post("/api/codeintel/rename")
async def codeintel_rename(a: CiRenameIn):
    from .. import codeintel
    from ..codeintel import service as ci_service
    file, root = _ci_paths(a.path, a.root)
    new_name = str(a.new_name or "").strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="new_name is required.")
    if not a.token or not policy.is_granted(a.token):
        policy.log("codeintel", f"rename to {new_name} (denied: no grant)",
                   policy.CONFIRM, granted=False)
        raise HTTPException(
            status_code=403,
            detail="Renaming code needs user approval (CONFIRM). Approve in Mitsu first.")
    try:
        try:
            plan = await codeintel.rename(file, a.line, a.character, new_name, root)
        except (codeintel.CodeIntelError, PermissionError) as exc:
            raise _ci_http_error(exc)
        roots = _allowed_roots()
        apply_root = Path(root).resolve() if root else ci_service.detect_root(file).resolve()
        if not _inside_any(apply_root, roots):
            raise HTTPException(status_code=403,
                                detail=f"Rename root is outside the allowed folders: {apply_root}")
        try:
            applied = codeintel.apply_workspace_edit(plan, apply_root)
        except (codeintel.CodeIntelError, PermissionError) as exc:
            raise _ci_http_error(exc)
        policy.log("codeintel", f"rename to {new_name} in {apply_root}", policy.CONFIRM)
        return {"ok": True, "server": plan["server"], "new_name": new_name,
                "root": str(apply_root), "changes": plan["changes"],
                "files": applied.get("files"), "edits": applied.get("edits"),
                "applied": applied.get("applied")}
    finally:
        policy.revoke(a.token)


# ---- deep git workflows ----

@app.get("/api/git/status")
async def git_status(cwd: str = "."):
    return await _git_endpoint(git_tools.status(cwd, allowed_roots=_allowed_roots()))


@app.get("/api/git/diff")
async def git_diff(cwd: str = ".", staged: bool = False, ref: str = "",
                   path: str = "", context: int = 3):
    return await _git_endpoint(git_tools.diff(
        cwd, staged=staged, ref=ref, path=path, context=context,
        allowed_roots=_allowed_roots()))


@app.get("/api/git/log")
async def git_log(cwd: str = ".", limit: int = 20, path: str = "",
                  ref: str = "HEAD"):
    return await _git_endpoint(git_tools.log(
        cwd, limit=limit, path=path, ref=ref, allowed_roots=_allowed_roots()))


@app.get("/api/git/branches")
async def git_branches(cwd: str = "."):
    return await _git_endpoint(git_tools.branches(cwd, allowed_roots=_allowed_roots()))


@app.get("/api/git/stashes")
async def git_stashes(cwd: str = "."):
    return await _git_endpoint(git_tools.stashes(cwd, allowed_roots=_allowed_roots()))


@app.get("/api/git/prs")
async def git_prs(cwd: str = ".", limit: int = 10, state: str = "open"):
    return await _git_endpoint(git_tools.pr_list(
        cwd, limit=limit, state=state, allowed_roots=_allowed_roots()))


@app.get("/api/git/worktrees")
async def git_worktrees(cwd: str = "."):
    return await _git_endpoint(git_tools.worktree_list(
        cwd, allowed_roots=_allowed_roots()))


class GitWorktreeIn(BaseModel):
    cwd: str = "."
    name: str = ""
    branch: str = ""
    start_point: str = ""
    session_id: str = ""
    token: str = ""


@app.post("/api/git/worktrees")
async def git_worktree_create(a: GitWorktreeIn):
    try:
        out = await _git_endpoint(git_tools.worktree_create(
            a.cwd, name=a.name, branch=a.branch, start_point=a.start_point,
            token=a.token, allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)
    wt = out.get("worktree") or {}
    if a.session_id and wt.get("path") and _sessions.get(a.session_id):
        _sessions.set_workspace(a.session_id, wt["path"])
        out["session"] = _sessions_mod.meta(_sessions.get(a.session_id))
    activity.record("worktree", f"created worktree {wt.get('branch', '')}",
                    detail=wt.get("path", ""))
    await broadcast({"type": "git.worktrees_changed", "root": out.get("root", "")})
    return out


class GitWorktreeRemoveIn(BaseModel):
    cwd: str = "."
    path: str = ""
    force: bool = False
    token: str = ""


@app.post("/api/git/worktrees/remove")
async def git_worktree_remove(a: GitWorktreeRemoveIn):
    try:
        out = await _git_endpoint(git_tools.worktree_remove(
            a.cwd, path=a.path, force=a.force, token=a.token,
            allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)
    removed = out.get("path", "")
    for s in list(_sessions.sessions):
        if (s.get("workspace_dir") or "") == removed:
            _sessions.set_workspace(s["id"], "")
    activity.record("worktree", f"removed worktree {removed}")
    await broadcast({"type": "git.worktrees_changed", "root": out.get("root", "")})
    return out


class GitWorktreePruneIn(BaseModel):
    cwd: str = "."
    token: str = ""


@app.post("/api/git/worktrees/prune")
async def git_worktree_prune(a: GitWorktreePruneIn):
    try:
        out = await _git_endpoint(git_tools.worktree_prune(
            a.cwd, token=a.token, allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)
    activity.record("worktree", "pruned stale worktree registrations",
                    detail=out.get("root", ""))
    await broadcast({"type": "git.worktrees_changed", "root": out.get("root", "")})
    return out


class GitStageIn(BaseModel):
    cwd: str = "."
    paths: list[str] = []
    all: bool = False
    token: str = ""


@app.post("/api/git/stage")
async def git_stage(a: GitStageIn):
    try:
        return await _git_endpoint(git_tools.stage(
            a.cwd, paths=a.paths, all=a.all, token=a.token,
            allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class GitCommitIn(BaseModel):
    cwd: str = "."
    message: str = ""
    stage_all: bool = False
    amend: bool = False
    token: str = ""


@app.post("/api/git/commit")
async def git_commit(a: GitCommitIn):
    try:
        return await _git_endpoint(git_tools.commit(
            a.cwd, a.message, token=a.token, stage_all=a.stage_all,
            amend=a.amend, allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class GitBranchIn(BaseModel):
    cwd: str = "."
    name: str = ""
    checkout: bool = True
    start_point: str = ""
    token: str = ""


@app.post("/api/git/branch")
async def git_branch(a: GitBranchIn):
    try:
        return await _git_endpoint(git_tools.branch_create(
            a.cwd, a.name, checkout=a.checkout, start_point=a.start_point,
            token=a.token, allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class GitStashIn(BaseModel):
    cwd: str = "."
    action: str = "push"
    message: str = ""
    index: int = 0
    include_untracked: bool = False
    token: str = ""


@app.post("/api/git/stash")
async def git_stash(a: GitStashIn):
    try:
        return await _git_endpoint(git_tools.stash(
            a.cwd, action=a.action, message=a.message, index=a.index,
            include_untracked=a.include_untracked, token=a.token,
            allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class GitPushIn(BaseModel):
    cwd: str = "."
    remote: str = "origin"
    branch: str = ""
    set_upstream: bool = False
    token: str = ""


@app.post("/api/git/push")
async def git_push(a: GitPushIn):
    try:
        return await _git_endpoint(git_tools.push(
            a.cwd, remote=a.remote, branch=a.branch,
            set_upstream=a.set_upstream, token=a.token,
            allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class GitPrIn(BaseModel):
    cwd: str = "."
    title: str = ""
    body: str = ""
    base: str = ""
    head: str = ""
    draft: bool = False
    token: str = ""


@app.post("/api/git/pr")
async def git_pr(a: GitPrIn):
    try:
        return await _git_endpoint(git_tools.pr_create(
            a.cwd, title=a.title, body=a.body, base_branch=a.base,
            head=a.head, draft=a.draft, token=a.token,
            allowed_roots=_allowed_roots()))
    finally:
        if a.token:
            policy.revoke(a.token)


class BuildIn(BaseModel):
    goal: str
    dest: str = ""
    provider: str | None = None
    model: str | None = None
    stages: dict | None = None  # {"implement": {"provider","model"}, ...}
    max_steps: int | None = None


@app.post("/api/build")
async def build(b: BuildIn):
    from ..agents.pipeline import build_project
    from ..providers.registry import resolve_auto
    prov, mod = resolve_auto(b.provider or _profile.default_provider,
                              b.model or _profile.default_model, b.goal, prefer_deep=True)
    sm = {}
    for k, v in (b.stages or {}).items():
        if isinstance(v, dict):
            sp, smod = resolve_auto(v.get("provider", prov), v.get("model", mod),
                                    b.goal, prefer_deep=True)
            sm[k] = (sp, smod)
    dest = (b.dest or "").strip() or (_profile.workspace_dir or "").strip() \
        or str(Path.home() / "Mitsu Workspace")
    task, runner = await build_project(b.goal, dest, _profile, _mem, tasks,
                                       prov, mod, on_event=broadcast,
                                       stage_models=sm or None,
                                       max_steps=b.max_steps)
    activity.record("build", f"build started: {b.goal[:140]}",
                    detail=f"{prov}/{mod} → {dest} · task {task.id}")
    import asyncio as _a
    _a.create_task(runner())
    return {"task_id": task.id, "status": task.status}


# ---- research / browser / desktop ----

from ..automation.scheduler import Scheduler as _Scheduler
from ..pet.pet import Companion as _Companion
from .. import background as _bg
from .. import notifications as _notif

_sched = _Scheduler()
_pet = _Companion()


class ResearchIn(BaseModel):
    question: str
    local_root: str = ""
    docs: list[str] = []
    provider: str | None = None
    model: str | None = None


@app.post("/api/research")
async def research_op(r: ResearchIn):
    from ..research import engine as R
    t = tasks.create(f"Research: {r.question[:60]}", agent="research",
                     model=f"{r.provider or _profile.default_provider}/{r.model or _profile.default_model}")

    async def steps():
        async def gather():
            rep = await R.research(r.question, _profile, _mem,
                                   r.provider or _profile.default_provider,
                                   r.model or _profile.default_model,
                                   r.local_root, r.docs,
                                   on_step=lambda s: broadcast({"type": "activity", "task": t.id, "text": s}))
            t.output = rep.summary
            await broadcast({"type": "research.done", "task": t.id})
            return f"{len(rep.sources)} sources"
        await tasks.run(t, [("research", gather)])
    import asyncio as _a
    _a.create_task(steps())
    return {"task_id": t.id}


@app.get("/api/research/{tid}")
async def research_result(tid: str):
    t = tasks.get(tid)
    return {"status": t.status if t else "missing", "logs": t.logs if t else [],
            "report": t.output if t else ""}


# ---- multi-agent fleet ----

class FleetIn(BaseModel):
    goal: str = ""
    provider: str | None = None
    model: str | None = None
    subtasks: list[dict] | None = None
    max_workers: int = 4
    synthesize: bool = True
    origin: str = "ui"


@app.get("/api/fleet")
async def fleet_runs():
    return {"runs": fleet.list_runs(limit=8), "agents": list_agents()}


@app.post("/api/fleet/start")
async def fleet_start(f: FleetIn):
    from ..providers.registry import resolve_auto
    goal = " ".join((f.goal or "").strip().split())
    if not goal and not f.subtasks:
        raise HTTPException(400, "Tell the fleet what to work on.")
    prov, mod = resolve_auto(f.provider or _profile.default_provider,
                             f.model or _profile.default_model, goal,
                             prefer_deep=True)
    try:
        run = fleet.start(goal, profile=_profile, tm=tasks, provider=prov,
                          model=mod, subtasks=f.subtasks,
                          max_workers=f.max_workers, synthesize=f.synthesize,
                          on_event=broadcast, origin=(f.origin or "ui")[:16])
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    activity.record("fleet", f"fleet started: {goal[:140]}",
                    detail=f"{run.get('id')} · {prov}/{mod} · {f.max_workers} worker(s)")
    return {"ok": True, **run}


@app.get("/api/fleet/{run_id}")
async def fleet_get(run_id: str):
    run = fleet.get(run_id)
    if not run:
        raise HTTPException(404, "No such fleet run.")
    return fleet.public(run)


@app.post("/api/fleet/{run_id}/cancel")
async def fleet_cancel(run_id: str):
    cancelled = fleet.cancel(run_id)
    if not cancelled and fleet.get(run_id) is None:
        raise HTTPException(404, "No such fleet run.")
    return {"ok": True, "cancelled": cancelled}


async def _browser_panel_call(action: str, **kwargs):
    """Run one personal-browser panel action; tell connected UIs so the
    dock can pop open / refresh when Mitsu drives the browser itself."""
    from ..browser.control import run as browser_run
    result = await browser_run(action, **kwargs)
    if result.get("ok") and action in ("panel_open", "panel_navigate",
                                       "goto", "open", "search",
                                       "type_search", "gmail_compose"):
        try:
            await broadcast({"type": "browser.changed", "action": action,
                             "url": result.get("url", "")})
        except Exception:
            pass
    return result


@app.get("/api/browser/status")
async def browser_status():
    """Panel state WITHOUT launching a browser (safe to poll)."""
    return await _browser_panel_call("panel_status")


@app.get("/api/browser/panel")
async def browser_panel():
    """Live viewport snapshot (JPEG) when the browser is open; never launches."""
    return await _browser_panel_call("panel_view")


@app.post("/api/browser/open")
async def browser_open(body: dict | None = None):
    body = body or {}
    return await _browser_panel_call(
        "panel_open", url=str(body.get("url") or ""))


@app.post("/api/browser/navigate")
async def browser_navigate(body: dict):
    url = str((body or {}).get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")
    return await _browser_panel_call("panel_navigate", url=url)


@app.post("/api/browser/back")
async def browser_back():
    return await _browser_panel_call("panel_back")


@app.post("/api/browser/forward")
async def browser_forward():
    return await _browser_panel_call("panel_forward")


@app.post("/api/browser/reload")
async def browser_reload():
    return await _browser_panel_call("panel_reload")


@app.post("/api/browser/focus")
async def browser_focus():
    return await _browser_panel_call("panel_focus")


@app.post("/api/browser/close")
async def browser_close():
    from ..browser.control import run as browser_run
    result = await browser_run("close")
    try:
        await broadcast({"type": "browser.changed", "action": "close",
                         "url": ""})
    except Exception:
        pass
    return result


@app.post("/api/browser/click")
async def browser_click(body: dict):
    body = body or {}
    try:
        x = float(body.get("x"))
        y = float(body.get("y"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="numeric x and y are required")
    try:
        clicks = int(body.get("clicks") or 1)
    except (TypeError, ValueError):
        clicks = 1
    button = str(body.get("button") or "left")
    if button not in ("left", "middle", "right"):
        button = "left"
    return await _browser_panel_call(
        "panel_click_at", x=x, y=y, button=button,
        clicks=max(1, min(3, clicks)))


@app.post("/api/browser/type")
async def browser_type(body: dict):
    body = body or {}
    if "text" not in body:
        raise HTTPException(status_code=400, detail="text is required")
    return await _browser_panel_call(
        "panel_type", text=str(body.get("text") or ""),
        enter=bool(body.get("enter")))


@app.post("/api/browser/key")
async def browser_key(body: dict):
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    return await _browser_panel_call("panel_key", key=key)


@app.post("/api/browser/scroll")
async def browser_scroll(body: dict):
    body = body or {}
    try:
        dx = float(body.get("delta_x") or 0)
        dy = float(body.get("delta_y") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="numeric delta_x/delta_y are required")
    if dx == 0 and dy == 0:
        raise HTTPException(status_code=400, detail="a non-zero delta is required")
    return await _browser_panel_call("panel_scroll", delta_x=dx, delta_y=dy)


# ---- OpenAI-compatible surface (any OpenAI client can talk to Mitsu) ----

def _compat_authorized(request: Request) -> bool:
    key = os.environ.get("MITSU_API_KEY", "").strip()
    if not key:
        return True
    return request.headers.get("authorization", "") == f"Bearer {key}"


@app.post("/api/pilot/stop")
async def pilot_stop():
    """Ask a running pilot-mode loop to stop at its next step."""
    from ..core.paths import data_dir as _dd
    try:
        _dd().mkdir(parents=True, exist_ok=True)
        (_dd() / "pilot_stop").write_text("stop")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    return {"ok": True}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_alias():
    from fastapi.responses import FileResponse as _FR
    ico = UI_DIR / "favicon.ico"
    if ico.exists():
        return _FR(ico)
    svg = UI_DIR / "favicon.svg"
    if svg.exists():
        return _FR(svg)
    raise HTTPException(status_code=404)


@app.get("/v1/models")
async def compat_models(request: Request):
    if not _compat_authorized(request):
        raise HTTPException(status_code=401, detail="invalid API key")
    from ..brain.context import window_for as _window_for
    prov = getattr(_profile, "default_provider", "auto") or "auto"
    model = getattr(_profile, "default_model", "auto") or "auto"
    limit, _src = _window_for(prov, model)
    return {"object": "list", "data": [
        {"id": model, "object": "model", "owned_by": prov,
         "context_length": limit}]}


@app.post("/v1/chat/completions")
async def compat_chat(body: dict, request: Request):
    if not _compat_authorized(request):
        raise HTTPException(status_code=401, detail="invalid API key")
    import time as _time
    from ..brain.context import estimate_tokens as _est
    from ..providers.base import ChatMessage as _CM
    from ..providers.registry import get_provider as _get_provider
    from ..providers.registry import resolve_auto as _resolve_auto
    messages_in = body.get("messages") or []
    if not messages_in:
        raise HTTPException(status_code=400, detail="messages are required")
    msgs = []
    for m in messages_in:
        content = m.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text") or "") for part in content
                if isinstance(part, dict))
        msgs.append(_CM(role=str(m.get("role") or "user"),
                        content=str(content or "")))
    prov_name, model = _resolve_auto(
        getattr(_profile, "default_provider", None),
        getattr(_profile, "default_model", None), "")
    if body.get("model") and body["model"] not in ("auto", model):
        model = str(body["model"])
    created = int(_time.time())
    prompt_tokens = sum(_est(m.content) for m in msgs)
    res = await _get_provider(prov_name).chat(msgs, model)
    text = res.text or ""
    if body.get("stream"):
        async def _stream():
            cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
            def _chunk(delta, finish=None):
                return "data: " + json.dumps({
                    "id": cid, "object": "chat.completion.chunk",
                    "created": created, "model": model,
                    "choices": [{"index": 0, "delta": delta,
                                 "finish_reason": finish}]}) + "\n\n"
            yield _chunk({"role": "assistant", "content": ""})
            for word in text.split(" "):
                if word:
                    yield _chunk({"content": word + " "})
            yield _chunk({}, "stop")
            yield "data: [DONE]\n\n"
        return StreamingResponse(_stream(), media_type="text/event-stream")
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion",
        "created": created, "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant",
                                             "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens,
                  "completion_tokens": _est(text),
                  "total_tokens": prompt_tokens + _est(text)},
    }


@app.get("/api/phone/status")
async def phone_status():
    from .phonelink import paired as _paired
    return {"paired": _paired()}


@app.post("/api/phone/pair")
async def phone_pair():
    from .phonelink import pair as _pair, tailscale_hint as _hint
    return {"key": _pair(), "hint": _hint()}


@app.post("/api/phone/unpair")
async def phone_unpair():
    from .phonelink import unpair as _unpair
    return {"ok": _unpair()}


@app.get("/api/telemetry")
async def telemetry():
    """Local learning-loop dashboard data: traces, skill usage,
    recommendations, routing evals + bench totals."""
    from ..agents.traces import recommendations, summary as _trace_summary
    from ..evals.runner import bench as _bench, run_evals as _evals
    b = _bench()
    return {"traces": _trace_summary(),
            "recommendations": recommendations(),
            "evals": {k: b[k] for k in ("passed", "total", "total_latency_ms",
                                        "total_tokens_est",
                                        "total_cost_usd_est")}}


@app.post("/api/browser/fetch")
async def browser_fetch(body: dict):
    from ..browser.agent import fetch
    return await fetch(body.get("url", ""), body.get("token", ""))


@app.get("/api/desktop/caps")
async def desktop_caps():
    from ..desktop.control import capabilities
    from ..desktop.workspaces import detect
    return {"control": capabilities(), "workspaces": detect()}


@app.post("/api/desktop/plan")
async def desktop_plan(body: dict):
    from ..desktop.control import plan
    return plan(body.get("action", ""), body.get("target", ""))


@app.post("/api/desktop/act")
async def desktop_act(body: dict):
    from fastapi import HTTPException
    from ..desktop.control import act
    try:
        return await act(body.get("action", ""), body.get("target", ""),
                         granted_token=body.get("token", ""))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/desktop/work-focus")
async def work_focus():
    from ..desktop.workspaces import focus_work
    return focus_work()


@app.get("/api/desktop/windows")
async def desktop_windows():
    from ..desktop.control import _windows
    from ..permissions import policy as _pol
    _pol.log("desktop", "list windows", _pol.SAFE)
    return _windows()


@app.post("/api/desktop/shot")
async def desktop_shot(body: dict):
    from fastapi import HTTPException
    from ..desktop.control import act
    try:
        return await act("screenshot", "", granted_token=body.get("token", ""))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


@app.post("/api/desktop/describe")
async def desktop_describe(body: dict):
    """Voice-OS eyes: look at the screen and answer a question about it."""
    from fastapi import HTTPException
    from ..desktop import see as _see
    try:
        return await _see.describe(
            body.get("question") or "What is on my screen?",
            body.get("provider") or _profile.default_provider,
            body.get("model") or _profile.default_model)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


# ---- companion / automations / skills / memory search / notifications ----

@app.get("/api/companion")
async def companion_state():
    _pet.heartbeat(sum(1 for t in tasks.tasks.values() if t.status == "running"))
    return _pet.state()


@app.post("/api/companion")
async def companion_set(body: dict):
    if "enabled" in body:
        _pet.enabled = bool(body["enabled"])
    if body.get("poke"):
        return {"line": _pet.poke()}
    if "notify" in body:
        _pet.notify(body["notify"], body.get("task", ""), body.get("progress", 0.0))
    return _pet.state()


@app.get("/api/automations")
async def automations_list():
    return [r.__dict__ for r in _sched.rules.values()]


@app.post("/api/automations")
async def automations_add(body: dict):
    r = _sched.add(body.get("name", "rule"), body.get("kind", "interval"),
                   body.get("action", "notify"), body.get("payload", {}),
                   int(body.get("every_sec", 3600)), body.get("at", ""))
    return r.__dict__


@app.delete("/api/automations/{rid}")
async def automations_del(rid: str):
    _sched.remove(rid)
    return {"ok": True}


@app.get("/api/skills")
async def skills_list():
    from ..skills.loader import discover
    return discover()


@app.post("/api/skills/{name}")
async def skills_toggle(name: str, body: dict):
    from ..skills.loader import set_enabled
    set_enabled(name, bool(body.get("enabled", True)))
    return {"ok": True}


# ---- MCP servers ----

def _mcp_http_error(exc: Exception) -> HTTPException:
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    from ..mcp.manager import McpNotFound
    if isinstance(exc, McpConfigError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, McpNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, McpError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


class McpServerIn(BaseModel):
    name: str = ""
    transport: str = "stdio"
    command: str = ""
    args: list[str] = []
    env: dict[str, str] = {}
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = {}
    enabled: bool = True
    description: str = ""
    timeout: float = 30.0
    token: str = ""


class McpCallIn(BaseModel):
    server: str = ""
    tool: str = ""
    arguments: dict = {}
    token: str = ""
    timeout: float | None = None


class McpToggleIn(BaseModel):
    enabled: bool = True


class McpResourceIn(BaseModel):
    server: str = ""
    uri: str = ""
    timeout: float | None = None


class McpPromptIn(BaseModel):
    server: str = ""
    name: str = ""
    arguments: dict = {}
    timeout: float | None = None


class TokenIn(BaseModel):
    token: str = ""


@app.get("/api/mcp/servers")
async def mcp_servers_list():
    from ..mcp import manager as mcp_manager
    return {"servers": mcp_manager.list_servers()}


@app.post("/api/mcp/servers")
async def mcp_server_add(a: McpServerIn):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    raw = a.model_dump(exclude={"token"})
    try:
        return await mcp_manager.add_server(raw, a.token)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    finally:
        if a.token:
            policy.revoke(a.token)


@app.delete("/api/mcp/servers/{name}")
async def mcp_server_delete(name: str, a: TokenIn | None = None,
                            token: str = ""):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    tok = (a.token if a else "") or token
    try:
        return await mcp_manager.remove_server(name, tok)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    finally:
        if tok:
            policy.revoke(tok)


@app.post("/api/mcp/servers/{name}/toggle")
async def mcp_server_toggle(name: str, a: McpToggleIn):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        return await mcp_manager.set_enabled(name, a.enabled)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)


@app.get("/api/mcp/servers/{name}/tools")
@app.post("/api/mcp/servers/{name}/tools")
async def mcp_server_tools(name: str, timeout: float | None = None):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        tools = await mcp_manager.list_tools(name, timeout=timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    return {"server": name, "tools": tools}


@app.post("/api/mcp/call")
async def mcp_call(a: McpCallIn):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        return await mcp_manager.call_tool(a.server, a.tool, a.arguments,
                                           a.token, timeout=a.timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    finally:
        if a.token:
            policy.revoke(a.token)


@app.get("/api/mcp/servers/{name}/resources")
async def mcp_server_resources(name: str, timeout: float | None = None):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        resources = await mcp_manager.list_resources(name, timeout=timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    return {"server": name, "resources": resources}


@app.post("/api/mcp/resources/read")
async def mcp_resource_read(a: McpResourceIn):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        return await mcp_manager.read_resource(a.server, a.uri,
                                               timeout=a.timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)


@app.get("/api/mcp/servers/{name}/prompts")
async def mcp_server_prompts(name: str, timeout: float | None = None):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        prompts = await mcp_manager.list_prompts(name, timeout=timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)
    return {"server": name, "prompts": prompts}


@app.post("/api/mcp/prompts/get")
async def mcp_prompt_get(a: McpPromptIn):
    from ..mcp import manager as mcp_manager
    from ..mcp.client import McpError
    from ..mcp.config import McpConfigError
    try:
        return await mcp_manager.get_prompt(a.server, a.name, a.arguments,
                                            timeout=a.timeout)
    except (McpError, McpConfigError, PermissionError) as exc:
        raise _mcp_http_error(exc)


# ---- plugins ----

def _plugin_http_error(exc: Exception) -> HTTPException:
    from ..plugins.manager import PluginError, PluginNotFound
    if isinstance(exc, PluginNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, PluginError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


class PluginInstallIn(BaseModel):
    source: str = ""
    token: str = ""


class PluginToggleIn(BaseModel):
    enabled: bool = True


@app.get("/api/plugins")
async def plugins_list():
    from ..plugins import manager as plugins_manager
    return {"plugins": plugins_manager.discover()}


@app.post("/api/plugins/install")
async def plugins_install(a: PluginInstallIn):
    from ..plugins import manager as plugins_manager
    try:
        return plugins_manager.install_plugin(a.source, a.token)
    except (plugins_manager.PluginError, PermissionError) as exc:
        raise _plugin_http_error(exc)
    finally:
        if a.token:
            policy.revoke(a.token)


@app.post("/api/plugins/{name}/toggle")
async def plugins_toggle(name: str, a: PluginToggleIn):
    from ..plugins import manager as plugins_manager
    from ..mcp import manager as mcp_manager
    try:
        result = plugins_manager.set_enabled(name, a.enabled)
    except (plugins_manager.PluginError, PermissionError) as exc:
        raise _plugin_http_error(exc)
    try:
        await mcp_manager.disconnect_plugin(name)
    except Exception:
        pass
    return result


@app.delete("/api/plugins/{name}")
async def plugins_uninstall(name: str, a: TokenIn | None = None,
                            token: str = ""):
    from ..plugins import manager as plugins_manager
    from ..mcp import manager as mcp_manager
    tok = (a.token if a else "") or token
    try:
        result = plugins_manager.uninstall_plugin(name, tok)
    except (plugins_manager.PluginError, PermissionError) as exc:
        raise _plugin_http_error(exc)
    finally:
        if tok:
            policy.revoke(tok)
    try:
        await mcp_manager.disconnect_plugin(name)
    except Exception:
        pass
    return result


@app.get("/api/memory/search")
async def memory_search(q: str):
    from ..brain.memory.search import search
    return search(_mem, q)


@app.get("/api/notifications")
async def notif_list():
    return _notif.feed()


@app.post("/api/notify")
async def notify(body: dict):
    item = _notif.notify(body.get("title", "Mitsu"), body.get("body", ""))
    await broadcast({"type": "notify", **item})
    return item


@app.post("/api/background")
async def background_set(body: dict):
    _bg.set_enabled(bool(body.get("enabled", True)))
    return {"ok": True, "enabled": body.get("enabled", True)}


@app.get("/api/voice/status")
async def voice_status():
    from ..voice import server_tts as ST
    return {"server": ST.status()}


@app.get("/api/tts")
async def tts(text: str, rate: int = 175, voice: str = "lessac"):
    from fastapi.responses import Response
    from ..voice import server_tts as ST
    try:
        wav = await ST.synthesize(text, rate, voice)
        return Response(content=wav, media_type="audio/wav")
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/stt/status")
async def stt_status():
    from ..voice import server_stt as SST
    return SST.status()


@app.get("/api/stt/doctor")
async def stt_doctor():
    from ..voice import server_stt as SST
    return SST.doctor()


@app.get("/api/setup")
async def setup_status():
    from ..setup import deps as D
    return D.status()


@app.get("/api/setup/os")
async def setup_os():
    from ..setup import deps as D
    return D.platform()


@app.post("/api/setup/install")
async def setup_install(body: dict):
    """Install missing deps as a tracked task (Ollama binary excluded → sudo)."""
    from ..setup import deps as D
    ids = set(body.get("ids", []))
    t = tasks.create("Install dependencies", agent="system", model="setup")
    pips = [i.split("pip:", 1)[1] for i in ids if i.startswith("pip:")]

    async def steps():
        async def pip_step():
            if pips:
                return D.pip_install(pips)
            return "python deps already ok"

        async def piper_step():
            if any(i == "piper" or i.startswith("voice:") for i in ids):
                return D.install_piper()
            return "voices already ok"

        async def whisper_step():
            if "whisper" in ids:
                await broadcast({"type": "activity", "task": t.id, "text": "Downloading whisper… (~145MB)"})
                return D.install_whisper()
            return "whisper already ok"

        async def omodel_step():
            mods = [i.split(":", 1)[1] for i in ids if i.startswith("ollama-model:")]
            outs = []
            for m in mods:
                from ..providers import shop as S
                outs.append(await S.pull(m, lambda line: broadcast(
                    {"type": "activity", "task": t.id, "text": line[-120]})))
            return "; ".join(outs) if outs else "ollama models already ok"
        await tasks.run(t, [("python packages", pip_step), ("voices", piper_step),
                            ("whisper", whisper_step), ("ollama models", omodel_step)])
        await broadcast({"type": "activity", "task": t.id, "kind": "done",
                         "text": f"setup {t.status}"})
    import asyncio as _a
    _a.create_task(steps())
    return {"task_id": t.id}


@app.post("/api/setup/ollama")
async def setup_ollama():
    """Install the Ollama engine itself — the one step that needs sudo."""
    from ..setup import deps as D
    try:
        msg = await D.install_ollama_binary(password_provider=_sudo_password_provider)
        return {"ok": True, "msg": msg}
    except PermissionError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail=str(e))
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail=str(e)[:500])


@app.post("/api/ollama/start")
async def ollama_start():
    """Start a local Ollama that is installed but stopped — user-level, no sudo."""
    from ..providers.registry import ensure_ollama, _ollama_models, clear_probe
    ok = ensure_ollama()
    clear_probe("ollama")
    models = _ollama_models() if ok else []
    return {"ok": ok, "models": models,
            "msg": ("Ollama is up — " + ", ".join(models[:4])) if ok
                   else "Ollama not found or refused to start"}


@app.get("/api/ollama/library")
async def ollama_library(q: str = ""):
    from ..providers import shop as S
    return {"library": S.search(q), "local": S.local()}


@app.post("/api/ollama/pull")
async def ollama_pull(body: dict):
    from ..providers import shop as S
    name = body.get("name", "").strip()
    if not name:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="model name required")
    t = tasks.create(f"Pull {name}", agent="system", model="ollama")

    async def steps():
        async def go():
            return await S.pull(name, lambda line: broadcast(
                {"type": "activity", "task": t.id, "text": line[-120]}))
        await tasks.run(t, [("pull", go)])
    import asyncio as _a
    _a.create_task(steps())
    return {"task_id": t.id}


@app.delete("/api/ollama/local")
async def ollama_rm(name: str):
    from ..providers import shop as S
    return {"ok": True, "msg": await S.remove(name)}


_wake_launched_at = 0.0


def _app_argv(cmd: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.argv[0], cmd]
    exe = shutil.which("mitsu")
    if exe:
        return [exe, cmd]
    return [sys.executable, "-m", "mitsu", cmd]


def _open_app_for_wake() -> None:
    """No UI is connected: saying the wake word should OPEN the Mitsu
    app window (connecting to this already-running server)."""
    global _wake_launched_at
    now = time.time()
    if now - _wake_launched_at < 30:
        return
    _wake_launched_at = now
    try:
        subprocess.Popen(
            _app_argv("native"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def _wake_fire(loop):
    def fire(tag: str):
        word, _, sc = tag.partition(":")
        try:
            score = round(float(sc), 2)
        except ValueError:
            score = 1.0
        asyncio.run_coroutine_threadsafe(
            broadcast({"type": "wake", "word": word, "score": score}), loop)
        if not connected:
            _open_app_for_wake()
    return fire


@app.get("/api/wake")
async def wake_status():
    from ..voice import wake as W
    return W.status()


@app.post("/api/wake")
async def wake_set(body: dict):
    import asyncio as _a
    from ..voice import wake as W
    if body.get("enabled"):
        loop = _a.get_running_loop()
        try:
            W.start(on_wake=_wake_fire(loop))
        except Exception as e:
            raise HTTPException(status_code=503, detail=str(e))
        W.set_enabled_pref(True)
    else:
        W.stop()
        W.set_enabled_pref(False)
    return W.status()


@app.post("/api/wake/enroll")
async def wake_enroll(body: dict):
    """Enroll one 'mitsu' sample from the server mic. Repeat 3x."""
    import asyncio as _a
    from ..voice import enroll as E
    from ..voice import server_stt as SST
    try:
        path = await _a.get_running_loop().run_in_executor(
            None, SST.record, int(body.get("seconds", 4)))
        audio = await _a.get_running_loop().run_in_executor(None, SST.decode, path)
        import os as _os
        try:
            _os.unlink(path)
        except OSError:
            pass
        return E.add_sample(audio)
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/api/wake/templates")
async def wake_templates():
    from ..voice import enroll as E
    st = E.load()
    return {"count": len(st.get("templates", [])), "ready": len(st.get("templates", [])) >= 3,
            "threshold": st.get("threshold", 0.0)}


@app.delete("/api/wake/templates")
async def wake_clear():
    from ..voice import enroll as E
    E.clear()
    return {"ok": True}


class ListenIn(BaseModel):
    seconds: int = 30  # cap for VAD mode
    send_chat: bool = False
    vad: bool = True  # stop automatically on silence (DeepSeek-style)
    always: bool = False  # always-on ears: no early 10 s arm timeout


@app.post("/api/stt/record")
async def stt_record(l: ListenIn):
    """Record from the server mic and transcribe — voice input for app + terminal."""
    import asyncio as _a
    import os as _os
    from ..voice import server_stt as SST
    try:
        if l.vad:
            cap = await _a.get_running_loop().run_in_executor(
                None, SST.record_vad, l.seconds, 1.6,
                l.seconds if l.always else 10.0)
            path, diag = cap["path"], {"stream_sec": cap["stream_sec"],
                                       "heard_speech": cap["heard_speech"]}
            if not cap["heard_speech"]:
                try:
                    _os.unlink(path)
                except OSError:
                    pass
                return {"text": "", "heard_speech": False, **diag}
        else:
            path = await _a.get_running_loop().run_in_executor(None, SST.record, l.seconds)
            diag = {}
        res = await _a.get_running_loop().run_in_executor(None, SST.transcribe_file, path)
        try:
            _os.unlink(path)
        except OSError:
            pass
        res = {**res, **diag}
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(e))
    # Speaker gate: voice-only mode ignores commands that don't verify
    # against the enrolled voiceprint (server-mic transcripts carry the
    # speaker score; browser-mic text has no audio to verify).
    if getattr(_profile, "voice_only", False) and res.get("speaker") is not None \
            and not res["speaker"].get("verified"):
        out = {**res, "speaker_blocked": True}
        if l.send_chat:
            out["reply"] = ("I heard that, but it didn't sound like your "
                            "enrolled voice, so I ignored the command.")
        return out
    if l.send_chat and res["text"]:
        r = await reply(res["text"], _profile, _mem, emotion=res.get("emotion"))
        return {**res, "reply": r.text, "provider": r.provider, "model": r.model}
    return res


@app.on_event("shutdown")
async def _shutdown_mcp():
    try:
        from ..mcp import manager as mcp_manager
        await mcp_manager.disconnect_all()
    except Exception:
        pass


@app.on_event("startup")
async def _start_background():
    import asyncio as _a

    async def chat_fn(prompt: str) -> str:
        r = await reply(prompt, _profile, _mem)
        return r.text

    def context():
        import time as _t
        last = _mem.short[-1].get("ts", 0) if _mem.short else 0
        idle_min = (_t.time() - last) / 60 if last else 0.0
        return tasks, idle_min

    _a.create_task(_bg.loop(_sched, lambda t, b: _notif.notify(t, b), chat_fn, context=context))

    # STT model loads lazily on first transcription (saves ~150MB idle);
    # MITSU_STT_WARM=1 restores the eager warm-up.
    import os as _os_warm
    if _os_warm.environ.get("MITSU_STT_WARM", "").lower() in ("1", "true", "yes", "on"):
        async def _warm_stt():
            try:
                from ..voice import server_stt as _sst
                await _a.get_running_loop().run_in_executor(None, _sst._model)
            except Exception:
                pass
        _a.create_task(_warm_stt())

    async def _warm_ollama():
        # Load the fast local model once so the first spoken turn is not stuck
        # behind a cold 2 GB load. Same context/keep-alive as normal chat, or
        # Ollama would reload on the first real request.
        import os as _os
        if _os.environ.get("MITSU_OLLAMA_WARM", "1").lower() in ("0", "false", "no", "off"):
            return
        try:
            from ..providers.registry import smart_default
            from ..providers.base import ChatMessage
            d = smart_default()
            if d.get("provider") != "ollama":
                return
            p = get_provider("ollama")
            await p.chat([ChatMessage(role="user", content="hi")], d["model"],
                         max_tokens=1, num_ctx=4096, keep_alive="5m")
            try:
                from ..providers.registry import unload_other_models
                unload_other_models(d["model"])
            except Exception:
                pass
        except Exception:
            pass
    _a.create_task(_warm_ollama())

    async def _operative_loop():
        # Persistent scheduled operatives (read-only background agents):
        # tick whatever is due, notify with a one-line summary.
        while True:
            try:
                from ..agents import operative as _op
                from .. import background as _bgmod
                if getattr(_bgmod, "_enabled", True):
                    await _op.run_due(
                        _profile,
                        notify=lambda t, b: _notif.notify(t, b))
            except Exception:
                pass
            await _a.sleep(60)
    _a.create_task(_operative_loop())

    # Telegram channel (only when TELEGRAM_BOT_TOKEN is set; only the
    # configured TELEGRAM_CHAT_ID is obeyed).
    try:
        from ..channels import telegram as _telegram
        if _telegram.enabled():
            async def _telegram_handle(text: str) -> str:
                r = await agent_layer.handle(text, _profile, _mem)
                if isinstance(r, dict):
                    return str(r.get("text") or "")
                return str(getattr(r, "text", "") or "")

            _a.create_task(_telegram.poll_loop(_telegram_handle))
    except Exception:
        pass
    try:
        from ..channels import discord as _discord
        if _discord.enabled():
            async def _discord_handle(text: str) -> str:
                r = await agent_layer.handle(text, _profile, _mem)
                if isinstance(r, dict):
                    return str(r.get("text") or "")
                return str(getattr(r, "text", "") or "")

            _a.create_task(_discord.gateway_loop(_discord_handle))
    except Exception:
        pass

    # Autostarted headless server: resume wake-word listening if the user
    # left it on, so "hey mitsu" opens the app even before any UI loads.
    try:
        from ..voice import wake as _W
        if _W.enabled_pref():
            _W.start(on_wake=_wake_fire(_a.get_running_loop()))
    except Exception:
        pass


if UI_DIR.exists():
    @app.get("/")
    async def index():
        return FileResponse(UI_DIR / "index.html")

    app.mount("/ui", StaticFiles(directory=str(UI_DIR)), name="ui")


def run() -> None:
    import uvicorn
    print(f"Mitsu on http://{APP_HOST}:{APP_PORT}")
    uvicorn.run(app, host=APP_HOST, port=APP_PORT, log_level="info")
