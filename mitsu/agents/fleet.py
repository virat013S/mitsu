"""Multi-agent fleet orchestration: plan, parallel specialist workers, synthesis.

A fleet run is a parent task with one child task per specialist worker. The
planning agent splits the goal into independent subtasks (or the caller
provides them), the workers run concurrently inside their own task entries,
research workers ground themselves in real web search results, and a final
synthesis turn combines the surviving reports into one answer. Every state
change lands on the task log and is broadcast so the Activity rail and chat
stay live. Nothing here writes files or runs commands; workers only read and
report.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections import OrderedDict

from ..core.profile import UserProfile
from ..providers.base import ChatMessage
from ..providers.registry import get_provider, resolve_auto, resolve_model
from ..tasks.manager import TaskManager
from . import pipeline
from .registry import AGENTS, get_agent

MAX_WORKERS = 4
MAX_SUBTASKS = 6
MAX_RUNS = 30
MAX_REPORT_CHARS = 5000
RETRY_DELAY = 1.0

VALID_AGENTS = {a.id for a in AGENTS}
_STATUS_ACTIVE = ("queued", "planning", "running", "synthesizing")

_RUNS: "OrderedDict[str, dict]" = OrderedDict()
_JOBS: dict[str, asyncio.Task] = {}

_FLEET_SYSTEM = (
    "You are one specialist worker in Mitsu's multi-agent fleet, coordinated "
    "by Mitsu's planning agent. Work independently on your subtask and return "
    "a self-contained report. Never claim you ran commands, edited files, or "
    "verified anything you did not actually do."
)

_ROLE_SYNTHESIS = (
    "You are Mitsu's synthesis agent. You receive independent specialist "
    "reports written for the same goal. Write the single final answer for the "
    "user: lead with the result or plan, merge the concrete details, keep "
    "source URLs that appear in the reports, and say plainly when specialists "
    "disagree. Never invent facts or claim work that was not done."
)


class _Cancelled(Exception):
    """The fleet run or its parent task was cancelled."""


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _clean_subtasks(raw) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        agent = str(item.get("agent") or item.get("role") or "").strip().lower()
        if agent not in VALID_AGENTS:
            continue
        prompt = str(item.get("prompt") or item.get("task") or "").strip()
        if not prompt:
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            title = " ".join(prompt.splitlines()[0].split())[:48]
        out.append({"agent": agent, "title": title[:80], "prompt": prompt[:4000]})
        if len(out) >= MAX_SUBTASKS:
            break
    return out


def _looks_code(goal: str) -> bool:
    text = (goal or "").lower()
    return bool(re.search(
        r"\b(?:code|script|function|class|api|bug|refactor|test|tests|program|"
        r"build|implement|app|website|web app|cli|library|module|python|"
        r"javascript|typescript|rust|golang|java|html|css|sql|repo|repository)"
        r"\b|\.(?:py|js|ts|tsx|go|rs|java|c|cpp|html|css|sh|sql|json|ya?ml)\b",
        text))


def _default_subtasks(goal: str) -> list[dict]:
    """Deterministic specialist split when the planner reply is unusable."""
    goal = goal.strip()
    out = [
        {"agent": "planning", "title": "Plan and risks",
         "prompt": ("Break this goal into a concrete, ordered plan with "
                    "success criteria, key assumptions, and the main risks:\n"
                    + goal)},
        {"agent": "research", "title": "Facts and prior art",
         "prompt": ("Gather the key facts, constraints, and prior art needed "
                    "for this goal. Use the web results if provided and cite "
                    "their URLs:\n" + goal)},
        {"agent": "debugging", "title": "Failure modes and verification",
         "prompt": ("Identify the likely failure modes, edge cases, and how "
                    "to verify the result for this goal:\n" + goal)},
    ]
    if _looks_code(goal):
        out.append({
            "agent": "coding", "title": "Implementation outline",
            "prompt": ("Outline the technical implementation for this goal: "
                       "the files, functions, and tricky details, with "
                       "concrete code sketches where useful. Do not claim to "
                       "have written or run anything:\n" + goal)})
    return out


def _parse_plan(text: str) -> list[dict]:
    """Pull the subtasks array out of a planner reply (fenced or wrapped)."""
    body = (text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", body)
        body = re.sub(r"\n?```\s*$", "", body)
    decoder = json.JSONDecoder()
    candidates: list = []
    try:
        candidates.append(json.loads(body))
    except Exception:
        pass
    for match in re.finditer(r"\{", body):
        try:
            obj, _ = decoder.raw_decode(body[match.start():])
            candidates.append(obj)
        except Exception:
            continue
    for obj in candidates:
        data = obj
        if isinstance(data, dict) and "subtasks" in data:
            data = data["subtasks"]
        cleaned = _clean_subtasks(data)
        if cleaned:
            return cleaned
    return []


def _plan_prompt(goal: str) -> str:
    roles = "\n".join(f"- {a.id}: {a.description}" for a in AGENTS)
    return (
        "Split this goal into 2 to 5 independent subtasks that can run in "
        "parallel and together cover it.\n\n"
        f"Goal: {goal}\n\n"
        f"Available specialist agents:\n{roles}\n\n"
        "Rules: each subtask names exactly one agent id from the list above; "
        "each prompt is self-contained (workers cannot see each other's "
        "work); workers only research, reason, and report — they cannot run "
        "commands or edit files, so do not ask them to. Prefer research for "
        "facts/sources, planning for approach, coding for code or technical "
        "design, debugging for failure modes and verification, docs for "
        "documentation, general otherwise.\n\n"
        "Reply with ONLY a JSON object in this shape:\n"
        '{"subtasks":[{"agent":"research","title":"short label",'
        '"prompt":"what this worker should do"}]}'
    )


def _synthesis_prompt(goal: str, workers: list[dict]) -> str:
    parts = [f"Goal: {goal}", "", "Specialist reports from parallel workers:", ""]
    for w in workers:
        body = (w.get("output") or "").strip()
        if len(body) > MAX_REPORT_CHARS:
            body = body[:MAX_REPORT_CHARS] + "\n…(truncated)"
        parts.append(f"### {w['agent']} — {w['title']} "
                     f"[{w.get('provider', '')}/{w.get('model', '')}]")
        if w.get("sources"):
            urls = ", ".join(s.get("url", "") for s in w["sources"][:5] if s.get("url"))
            if urls:
                parts.append(f"Sources searched: {urls}")
        parts.append(body or "(empty report)")
        parts.append("")
    parts.append(
        "Write the final answer for the user. Lead with the result or plan, "
        "merge the useful concrete details from each report, note any "
        "disagreement between specialists instead of hiding it, keep source "
        "URLs, and do not invent facts or claim work that was not done. "
        "Return prose only, not JSON.")
    return "\n".join(parts)


def _structured_report(goal: str, workers: list[dict],
                       note: str = "") -> str:
    parts = [f"Fleet report for: {goal}"]
    if note:
        parts += ["", note]
    for w in workers:
        if w["status"] == "completed" and w.get("output"):
            parts += ["", f"## {w['agent']} — {w['title']}", w["output"].strip()]
        elif w["status"] == "failed":
            parts += ["", f"## {w['agent']} — {w['title']} (failed)",
                      w.get("error") or "worker failed"]
    return "\n".join(parts).strip()


def public(run: dict) -> dict:
    run["workers"] = run.get("workers") or []
    return {
        "id": run["id"],
        "goal": run["goal"],
        "status": run["status"],
        "origin": run.get("origin", ""),
        "provider": run["provider"],
        "model": run["model"],
        "task_id": run["task_id"],
        "created": run["created"],
        "ended": run["ended"],
        "progress": round(float(run.get("progress", 0.0)), 3),
        "output": run.get("output", ""),
        "error": run.get("error", ""),
        "workers": [{
            "id": w["id"], "task_id": w["task_id"], "agent": w["agent"],
            "title": w["title"], "prompt": w["prompt"], "status": w["status"],
            "provider": w["provider"], "model": w["model"],
            "output": w["output"], "error": w["error"],
            "sources": list(w.get("sources") or []),
            "started": w["started"], "ended": w["ended"],
        } for w in run.get("workers") or []],
    }


def summary(run: dict) -> dict:
    return {
        "id": run["id"], "goal": run["goal"], "status": run["status"],
        "origin": run.get("origin", ""),
        "provider": run["provider"], "model": run["model"],
        "task_id": run["task_id"], "created": run["created"],
        "ended": run["ended"], "progress": round(float(run.get("progress", 0.0)), 3),
        "error": run.get("error", ""),
        "workers": [{"agent": w["agent"], "title": w["title"],
                     "status": w["status"]}
                    for w in run.get("workers") or []],
    }


def get(run_id: str) -> dict | None:
    return _RUNS.get(str(run_id or ""))


def list_runs(limit: int = 8) -> list[dict]:
    runs = list(_RUNS.values())[-max(1, int(limit or 8)):]
    return [summary(r) for r in reversed(runs)]


async def wait(run_id: str, timeout: float | None = None) -> dict | None:
    job = _JOBS.get(str(run_id or ""))
    if job is not None:
        try:
            await asyncio.wait_for(asyncio.shield(job), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
    run = get(run_id)
    return public(run) if run else None


async def _finish_unstarted(run: dict) -> None:
    """Finish a run whose job was cancelled before its coroutine started."""
    ended = time.time()
    run["ended"] = ended
    run["status"] = "cancelled"
    run["output"] = "Fleet run cancelled."
    for w in run.get("workers") or []:
        if w["status"] not in ("completed", "failed"):
            w["status"] = "cancelled"
            if not w["ended"]:
                w["ended"] = ended
    parent = run.get("_task")
    if parent is not None:
        parent.status = "cancelled"
        parent.ended = ended
        parent.output = parent.output or run["output"]
        parent.logs.append("[cancelled] fleet run stopped before it started")
    await _emit(run.get("_on_event"), {
        "type": "fleet.done", "run": public(run), "text": run["output"],
        "ok": False, "task": run["task_id"],
        "origin": run.get("origin", ""), "provider": run["provider"],
        "model": run["model"],
    })


def cancel(run_id: str) -> bool:
    rid = str(run_id or "")
    run = _RUNS.get(rid)
    job = _JOBS.get(rid)
    if run is None and job is None:
        return False
    active = bool((job is not None and not job.done())
                  or (run is not None and run["status"] in _STATUS_ACTIVE))
    if job is not None and not job.done():
        job.cancel()
    if run and run["status"] in _STATUS_ACTIVE:
        run["status"] = "cancelled"
        run["ended"] = time.time()
        if job is not None and not run.get("_started"):
            # The coroutine never ran, so its finally block will not either.
            _JOBS.pop(rid, None)
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(_finish_unstarted(run))
    return active


def clear() -> None:
    """Cancel and forget every run (test/teardown helper)."""
    for job in list(_JOBS.values()):
        try:
            job.cancel()
        except Exception:
            pass
    _JOBS.clear()
    _RUNS.clear()


def switch_model(provider: str, model: str, scope: str = "all") -> list[dict]:
    """Switch the model used by active fleet runs (and not-yet-started workers)."""
    provider, model = str(provider or "").strip(), str(model or "").strip()
    scope = str(scope or "").strip()
    if not provider or not model or scope == "desk":
        return []
    changed: list[dict] = []
    for run in _RUNS.values():
        if run["status"] not in _STATUS_ACTIVE:
            continue
        if scope not in ("", "all", "active", run["id"], run["task_id"]) and \
                not any(w["task_id"] == scope for w in run.get("workers") or []):
            continue
        old = f"{run['provider']}/{run['model']}"
        if old == f"{provider}/{model}":
            continue
        run["provider"], run["model"] = provider, model
        for w in run.get("workers") or []:
            if w["status"] in ("waiting", "running"):
                w["provider"], w["model"] = provider, model
        task = run.get("_task")
        if task is not None:
            task.model = f"{provider}/{model}"
            task.logs.append(
                f"[model] switched fleet mid-run {old} → {provider}/{model}")
        changed.append({"task": run["task_id"], "kind": "fleet",
                        "from": old, "to": f"{provider}/{model}"})
    return changed


# ---------------------------------------------------------------------------
# model calls (cancellation + pause aware, same failover boundary as pipeline)
# ---------------------------------------------------------------------------

def _cancelled(tm: TaskManager, ids: tuple[str, ...]) -> bool:
    return any(tm.is_cancelled(i) for i in ids if i)


async def _wait_paused(tm: TaskManager, pause_id: str,
                       cancel_ids: tuple[str, ...]) -> None:
    while pause_id and tm.is_paused(pause_id):
        if _cancelled(tm, cancel_ids):
            raise _Cancelled()
        await asyncio.sleep(0.15)


async def _call_guarded(messages: list[ChatMessage], prov: str, mod: str,
                        max_tokens: int, tm: TaskManager,
                        cancel_ids: tuple[str, ...]) -> str:
    timeout = 300 if pipeline._primary_is_local(prov) else 120

    async def run_once():
        return await asyncio.wait_for(
            get_provider(prov).chat(messages, mod, max_tokens=max_tokens),
            timeout=timeout)

    job = asyncio.create_task(run_once())
    try:
        while not job.done():
            if _cancelled(tm, cancel_ids):
                job.cancel()
                try:
                    await job
                except BaseException:
                    pass
                raise _Cancelled()
            await asyncio.sleep(0.12)
        res = await job
    finally:
        if not job.done():
            job.cancel()
    text = (getattr(res, "text", "") or "").strip()
    if not text:
        raise RuntimeError("provider returned an empty reply")
    return text


async def _ask_role(agent_id: str, prompt: str, *, provider: str, model: str,
                    tm: TaskManager, pause_id: str,
                    cancel_ids: tuple[str, ...], max_tokens: int = 1024,
                    extra_system: str = "",
                    base_system: str = "") -> tuple[str, str, str]:
    if base_system:
        system = base_system.strip()
    else:
        agent = get_agent(agent_id)
        system = (f"You are Mitsu's {agent.name}. {agent.system_addendum} "
                  f"{_FLEET_SYSTEM}").strip()
    if extra_system:
        system += "\n\n" + extra_system
    messages = [ChatMessage("system", system),
                ChatMessage("user", prompt)]
    attempts: list[tuple[str, str]] = [(provider, model)]
    try:
        for pair in pipeline._fallback_pairs(provider, model):
            if pair not in attempts and all(pair):
                attempts.append(pair)
    except Exception:
        pass
    last_exc: Exception | None = None
    for idx, (prov, mod) in enumerate(attempts[:4]):
        for retry in range(2):
            if _cancelled(tm, cancel_ids):
                raise _Cancelled()
            await _wait_paused(tm, pause_id, cancel_ids)
            try:
                text = await _call_guarded(messages, prov, mod, max_tokens,
                                           tm, cancel_ids)
                return text, prov, mod
            except _Cancelled:
                raise
            except Exception as exc:
                last_exc = exc
                if retry == 0 and idx == 0 and pipeline._transient(exc):
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                break
    raise RuntimeError(f"all models failed: {last_exc}")


async def _emit(on_event, event: dict) -> None:
    if not on_event:
        return
    try:
        await on_event(event)
    except Exception:
        pass


async def _research_context(goal: str, subtask: dict,
                            task) -> tuple[str, list[dict]]:
    """Real web search context for research workers. Failures are logged."""
    query = f"{goal} {subtask.get('prompt', '')}".strip()
    query = " ".join(query.split())[:260] or goal
    try:
        from ..research.engine import web_search
        sources = await asyncio.wait_for(web_search(query, limit=4), timeout=18)
    except Exception as exc:
        task.logs.append(f"[search] web search failed: {type(exc).__name__}: {exc}")
        return "", []
    sources = list(sources or [])
    if not sources:
        task.logs.append("[search] no web results")
        return "", []
    lines = []
    meta = []
    for s in sources[:4]:
        title = getattr(s, "title", "") or ""
        url = getattr(s, "url", "") or ""
        snippet = " ".join((getattr(s, "snippet", "") or "").split())[:260]
        lines.append(f"- {title} — {url}\n  {snippet}")
        meta.append({"title": title[:160], "url": url[:500]})
    task.logs.append(f"[search] {len(sources)} web result(s)")
    block = (
        "Real web search results (DuckDuckGo, just now — may be incomplete; "
        "cite the URLs you use, and say when a claim is from your own "
        "knowledge instead):\n" + "\n".join(lines))
    return block, meta


def _worker_prompt(goal: str, run: dict, index: int, total: int,
                   subtask: dict, web_block: str) -> str:
    titles = [s["title"] for s in run["_subtasks"] if s is not subtask]
    others = "; ".join(titles) if titles else "none"
    agent = get_agent(subtask["agent"])
    parts = [
        f"Goal: {goal}",
        "",
        f"You are {agent.name} (agent id: {agent.id}), worker {index + 1} of "
        f"{total} running in parallel for this goal.",
        f"Your subtask: {subtask['prompt']}",
        f"Other workers cover: {others}.",
    ]
    if subtask["agent"] == "research":
        if web_block:
            parts += ["", web_block]
        else:
            parts += ["", "A web search was attempted for this subtask but "
                          "returned no usable results. Say that sources were "
                          "unavailable rather than inventing citations."]
    parts += ["", "Return a concise, self-contained report with concrete "
                  "details, trade-offs, and recommended steps. Do not ask "
                  "follow-up questions; if something is unknown, state the "
                  "assumption plainly. Return prose only, not JSON."]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------

def start(goal: str = "", *, profile: UserProfile, tm: TaskManager,
          provider: str = "", model: str = "", subtasks=None,
          max_workers: int = MAX_WORKERS, synthesize: bool = True,
          on_event=None, origin: str = "") -> dict:
    """Start a fleet run; returns its public snapshot immediately."""
    goal = " ".join((goal or "").strip().split())
    cleaned = _clean_subtasks(subtasks)
    if subtasks and not cleaned:
        raise ValueError(
            "None of those subtasks named a known agent with a prompt.")
    if not cleaned and not goal:
        raise ValueError("Tell me what the fleet should work on.")
    if cleaned and not goal:
        goal = cleaned[0]["title"]

    provider = str(provider or getattr(profile, "default_provider", "") or "")
    model = str(model or getattr(profile, "default_model", "") or "")
    provider, model = resolve_auto(provider, model, goal, prefer_deep=True)
    if provider and model:
        fixed = resolve_model(provider, model)
        if fixed:
            model = fixed
    if not provider or not model:
        raise ValueError("No provider/model is configured for the fleet.")

    parent = tm.create(f"Fleet: {goal[:52]}", agent="fleet",
                       model=f"{provider}/{model}")
    run = {
        "id": "fl" + uuid.uuid4().hex[:8],
        "goal": goal,
        "origin": str(origin or "")[:16],
        "provider": provider,
        "model": model,
        "task_id": parent.id,
        "status": "queued",
        "created": time.time(),
        "ended": 0.0,
        "progress": 0.0,
        "output": "",
        "error": "",
        "workers": [],
        "_subtasks": cleaned,
        "_task": parent,
        "_on_event": on_event,
        "_started": False,
    }
    _RUNS[run["id"]] = run
    _prune_runs()
    job = asyncio.create_task(_run(run, tm, profile, max(1, min(
        int(max_workers or MAX_WORKERS), MAX_WORKERS)), bool(synthesize),
        on_event))
    _JOBS[run["id"]] = job
    job.add_done_callback(lambda _j, rid=run["id"]: _JOBS.pop(rid, None))
    return public(run)


def _prune_runs() -> None:
    if len(_RUNS) <= MAX_RUNS:
        return
    for rid in list(_RUNS.keys()):
        if len(_RUNS) <= MAX_RUNS:
            break
        run = _RUNS[rid]
        if run["status"] in _STATUS_ACTIVE:
            continue
        _RUNS.pop(rid, None)
        _JOBS.pop(rid, None)


async def _run(run: dict, tm: TaskManager, profile: UserProfile,
               max_workers: int, synthesize: bool, on_event) -> None:
    run["_started"] = True
    parent = run["_task"]
    parent_id = parent.id

    async def activity(text: str, kind: str = "") -> None:
        ev = {"type": "activity", "task": parent_id, "text": text}
        if kind:
            ev["kind"] = kind
        await _emit(on_event, ev)

    def progress() -> float:
        workers = run.get("workers") or []
        if not workers:
            return 0.05
        done = sum(1 for w in workers if w["status"] in (
            "completed", "failed", "cancelled"))
        return round(0.1 + 0.6 * (done / len(workers)), 3)

    async def run_worker(index: int, sub: dict, worker: dict, sem: asyncio.Semaphore):
        task = tm.get(worker["task_id"])
        cancel_ids = (parent_id, worker["task_id"])
        async with sem:
            if _cancelled(tm, cancel_ids):
                worker["status"] = "cancelled"
                if task:
                    tm.cancel(task.id)
                return
            await _wait_paused(tm, parent_id, cancel_ids)
            if _cancelled(tm, cancel_ids):
                worker["status"] = "cancelled"
                if task:
                    tm.cancel(task.id)
                return
            worker["status"] = "running"
            worker["started"] = time.time()
            if task:
                if task.status != "paused":
                    task.status = "running"
                task.logs.append(f"→ {worker['agent']}: {sub['prompt'][:160]}")
            run["progress"] = progress()
            await activity(
                f"Fleet: {worker['agent']} started ({worker['title'][:48]})")
            await _emit(on_event, {"type": "fleet.worker", "run_id": run["id"],
                                   "worker": public(run)["workers"][index],
                                   "task": parent_id,
                                   "progress": run["progress"]})
            web_block, sources = "", []
            try:
                if sub["agent"] == "research" and task:
                    web_block, sources = await _research_context(
                        run["goal"], sub, task)
                if _cancelled(tm, cancel_ids):
                    raise _Cancelled()
                # read the live provider/model so a mid-run switch applies to
                # workers that have not started their call yet
                prov, mod = run["provider"], run["model"]
                prompt = _worker_prompt(run["goal"], run, index,
                                        len(run["_subtasks"]), sub, web_block)
                text, used_p, used_m = await _ask_role(
                    sub["agent"], prompt, provider=prov, model=mod, tm=tm,
                    pause_id=parent_id, cancel_ids=cancel_ids, max_tokens=900)
                worker["status"] = "completed"
                worker["output"] = text
                worker["provider"], worker["model"] = used_p, used_m
                worker["sources"] = sources
                worker["ended"] = time.time()
                if task:
                    task.status = "completed"
                    task.ended = time.time()
                    task.progress = 1.0
                    task.output = text
                    task.model = f"{used_p}/{used_m}"
                    if (used_p, used_m) != (prov, mod):
                        task.logs.append(
                            f"[fallback] {prov}/{mod} failed; worker answered "
                            f"with {used_p}/{used_m}")
            except _Cancelled:
                worker["status"] = "cancelled"
                worker["ended"] = time.time()
                if task:
                    tm.cancel(task.id)
                    task.output = "Fleet worker cancelled."
            except Exception as exc:
                worker["status"] = "failed"
                worker["error"] = f"{type(exc).__name__}: {exc}"
                worker["ended"] = time.time()
                if task:
                    task.status = "failed"
                    task.ended = time.time()
                    task.output = f"Worker failed: {exc}"
            run["progress"] = progress()
            if task is not None and not _cancelled(tm, (parent_id,)):
                if worker["status"] == "completed":
                    task.logs.append(
                        f"[done] {worker['agent']} finished with "
                        f"{worker['provider']}/{worker['model']}")
                elif worker["status"] == "failed":
                    task.logs.append(
                        f"[failed] {worker['agent']}: {worker['error'][:350]}")
                elif worker["status"] == "cancelled":
                    task.logs.append(f"[cancelled] {worker['agent']} stopped")
            total = len(run["_subtasks"])
            done = sum(1 for w in run["workers"] if w["status"] in (
                "completed", "failed", "cancelled"))
            if worker["status"] == "completed":
                await activity(
                    f"Fleet: {worker['agent']} finished ({done}/{total})")
            elif worker["status"] == "failed":
                await activity(
                    f"Fleet: {worker['agent']} failed ({done}/{total})")
            await _emit(on_event, {
                "type": "fleet.worker", "run_id": run["id"],
                "worker": public(run)["workers"][index],
                "task": parent_id, "progress": run["progress"]})

    final_status = "failed"
    final_output = ""
    try:
        if _cancelled(tm, (parent_id,)):
            raise _Cancelled()
        run["status"] = "planning"
        if tm.is_paused(parent_id):
            parent.status = "paused"
        else:
            parent.status = "planning"
        if not run["_subtasks"]:
            await activity("Fleet: planning agent is splitting the goal…")
            parent.logs.append("→ planning agent is splitting the goal")
            try:
                prov, mod = run["provider"], run["model"]
                plan_text, plan_p, plan_m = await _ask_role(
                    "planning", _plan_prompt(run["goal"]),
                    provider=prov, model=mod, tm=tm, pause_id=parent_id,
                    cancel_ids=(parent_id,), max_tokens=900,
                    extra_system="Reply with ONLY the JSON object described.")
                subtasks = _parse_plan(plan_text)
                if subtasks:
                    run["_subtasks"] = subtasks
                    parent.logs.append(
                        f"[plan] {len(subtasks)} subtask(s) via {plan_p}/{plan_m}")
                    await activity(
                        f"Fleet: planned {len(subtasks)} parallel subtasks")
                else:
                    run["_subtasks"] = _default_subtasks(run["goal"])
                    parent.logs.append(
                        "[plan] planner reply wasn't usable JSON — using the "
                        "default specialist split")
            except _Cancelled:
                raise
            except Exception as exc:
                run["_subtasks"] = _default_subtasks(run["goal"])
                parent.logs.append(
                    f"[plan] planner failed ({exc}); using the default "
                    "specialist split")
        else:
            parent.logs.append(
                f"[plan] using {len(run['_subtasks'])} caller-supplied subtask(s)")

        subtasks = run["_subtasks"]
        for sub in subtasks:
            agent = get_agent(sub["agent"])
            child = tm.create(
                f"{agent.name}: {sub['title']}"[:90], agent=agent.id,
                model=f"{run['provider']}/{run['model']}", parent=parent_id)
            run["workers"].append({
                "id": "w" + uuid.uuid4().hex[:6],
                "task_id": child.id,
                "agent": sub["agent"],
                "title": sub["title"],
                "prompt": sub["prompt"],
                "status": "waiting",
                "provider": run["provider"],
                "model": run["model"],
                "output": "",
                "error": "",
                "sources": [],
                "started": 0.0,
                "ended": 0.0,
            })
        run["status"] = "running"
        run["progress"] = progress()
        if not tm.is_paused(parent_id):
            parent.status = "running"
        await _emit(on_event, {"type": "fleet.plan", "run": public(run),
                               "task": parent_id})

        sem = asyncio.Semaphore(max_workers)
        jobs = [
            asyncio.create_task(run_worker(i, sub, worker, sem))
            for i, (sub, worker) in enumerate(zip(subtasks, run["workers"]))
        ]
        try:
            await asyncio.gather(*jobs)
        except asyncio.CancelledError:
            for j in jobs:
                if not j.done():
                    j.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            raise

        if _cancelled(tm, (parent_id,)):
            raise _Cancelled()

        ok_workers = [w for w in run["workers"]
                      if w["status"] == "completed" and w.get("output")]
        failed_workers = [w for w in run["workers"] if w["status"] == "failed"]
        if not ok_workers:
            detail = "; ".join(
                f"{w['agent']}: {w['error']}" for w in failed_workers
            ) or "every worker was cancelled or returned nothing"
            run["error"] = f"Every fleet worker failed ({detail})"
            final_status = "failed"
            final_output = (f"The fleet couldn't produce a report: "
                            f"{run['error']}")
            parent.logs.append(f"[failed] {run['error'][:500]}")
            return

        final_text = ""
        if synthesize:
            run["status"] = "synthesizing"
            run["progress"] = 0.8
            await activity(
                f"Fleet: synthesizing {len(ok_workers)} report(s)…")
            parent.logs.append(
                f"→ synthesizing {len(ok_workers)} report(s) with "
                f"{run['provider']}/{run['model']}")
            await _wait_paused(tm, parent_id, (parent_id,))
            try:
                final_text, sp, sm = await _ask_role(
                    "general", _synthesis_prompt(run["goal"], ok_workers),
                    provider=run["provider"], model=run["model"], tm=tm,
                    pause_id=parent_id, cancel_ids=(parent_id,),
                    max_tokens=1400, base_system=_ROLE_SYNTHESIS)
                final_text = final_text.strip()
                run["synthesis_provider"], run["synthesis_model"] = sp, sm
                parent.logs.append(f"[synthesis] {sp}/{sm}")
            except _Cancelled:
                raise
            except Exception as exc:
                final_text = _structured_report(
                    run["goal"], run["workers"],
                    note=(f"(The synthesis model call failed: {exc}. "
                          "Showing the specialist reports directly.)"))
                run["synthesis_provider"], run["synthesis_model"] = "", ""
                parent.logs.append(f"[synthesis] failed: {exc}")
        else:
            final_text = _structured_report(run["goal"], run["workers"])

        if failed_workers:
            final_text = final_text.rstrip() + (
                "\n\n(Workers that failed: " +
                "; ".join(f"{w['agent']} — {w['error'][:160]}"
                          for w in failed_workers) + ")")
        run["output"] = final_text
        final_output = final_text
        run["progress"] = 1.0
        final_status = "completed"
        parent.logs.append("[done] fleet report ready")
    except (asyncio.CancelledError, _Cancelled):
        final_status = "cancelled"
        final_output = "Fleet run cancelled."
        for w in run["workers"]:
            if w["status"] not in ("completed", "failed"):
                w["status"] = "cancelled"
                w["ended"] = time.time()
                if w["task_id"] in tm.tasks:
                    tm.cancel(w["task_id"])
        parent.logs.append("[cancelled] fleet run stopped")
    except Exception as exc:
        final_status = "failed"
        run["error"] = f"{type(exc).__name__}: {exc}"
        final_output = f"The fleet run failed: {run['error']}"
        parent.logs.append(f"[failed] {run['error'][:500]}")
    finally:
        ended = time.time()
        run["ended"] = ended
        run["status"] = final_status
        run["output"] = final_output
        if final_status == "completed":
            run["progress"] = 1.0
        # Never overwrite a cancelled task from TaskManager; finish the other
        # terminal states explicitly.
        if final_status == "cancelled":
            for w in run["workers"]:
                if w["status"] not in ("completed", "failed"):
                    w["status"] = "cancelled"
                if not w["ended"]:
                    w["ended"] = ended
            if parent.status != "cancelled":
                parent.status = "cancelled"
                parent.ended = ended
            parent.output = parent.output or final_output
        elif final_status == "completed":
            parent.status = "completed"
            parent.ended = ended
            parent.progress = 1.0
            parent.output = final_output
        else:
            parent.status = "failed"
            parent.ended = ended
            parent.progress = 1.0
            parent.output = final_output
        await activity(
            "Fleet: report ready" if final_status == "completed"
            else f"Fleet: {final_status}")
        await _emit(on_event, {
            "type": "fleet.done",
            "run": public(run),
            "text": final_output,
            "ok": final_status == "completed",
            "task": parent_id,
            "origin": run.get("origin", ""),
            "provider": run.get("synthesis_provider") or run["provider"],
            "model": run.get("synthesis_model") or run["model"],
        })
