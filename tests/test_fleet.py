"""Multi-agent fleet orchestration: planning, parallel workers, synthesis.

The fleet is real asynchronous work: a planning turn splits the goal, each
specialist worker runs concurrently in its own child task, research workers
ground themselves in real search results, and a final synthesis turn combines
the surviving reports. Workers only read and report — nothing writes files or
runs commands. These tests pin parallelism, failure isolation, cancellation
and pause, the local/cloud failover boundary, model switching, API routes and
brain routing.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from mitsu.agents import fleet
from mitsu.agents import pipeline
from mitsu.brain import agent
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.permissions import policy
from mitsu.providers.base import ChatResult
from mitsu.server import api
from mitsu.tasks.manager import TaskManager

_REAL_FALLBACK_PAIRS = pipeline._fallback_pairs


class FakeProvider:
    """Async provider whose reply comes from a per-test handler."""

    def __init__(self, name: str, handler, delay: float = 0.0):
        self.name = name
        self.handler = handler
        self.delay = delay
        self.calls: list[dict] = []
        self.active = 0
        self.max_active = 0

    async def chat(self, messages, model, **kw):
        self.calls.append({"model": model, "messages": [m.content for m in messages]})
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            res = self.handler(messages, model, self)
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, BaseException):
                raise res
            return ChatResult(text=res, model=model, provider=self.name)
        finally:
            self.active -= 1


def _install(monkeypatch, providers: dict, delay: float = 0.0) -> dict:
    """Patch fleet.get_provider with a strict name -> FakeProvider map.

    Any provider name not in the map raises during the test, so an unexpected
    cloud fallback fails loudly instead of silently answering.
    """
    made = {name: (p if isinstance(p, FakeProvider) else FakeProvider(name, p, delay))
            for name, p in providers.items()}

    def get_provider(name: str):
        assert name in made, f"unexpected provider requested: {name}"
        return made[name]

    monkeypatch.setattr(fleet, "get_provider", get_provider)
    return made


def _profile(tmp_path, provider: str = "fake", model: str = "m1") -> UserProfile:
    return UserProfile(display_name="Test", default_provider=provider,
                       default_model=model, workspace_dir=str(tmp_path / "ws"))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    monkeypatch.setattr(fleet, "RETRY_DELAY", 0.01)
    monkeypatch.setattr(pipeline, "_fallback_pairs", lambda p, m: [])

    async def _no_search(query, limit=4):
        return []

    monkeypatch.setattr("mitsu.research.engine.web_search", _no_search)
    policy.reset_kill()
    fleet.clear()
    yield
    fleet.clear()
    policy.reset_kill()


def _worker_agent(messages) -> str:
    text = messages[-1].content
    m = re.search(r"agent id: ([a-z]+)", text)
    return m.group(1) if m else ""


def _is_synthesis(messages) -> bool:
    return messages[0].content.strip() == fleet._ROLE_SYNTHESIS


def _is_planner(messages) -> bool:
    return "Split this goal into 2 to 5 independent subtasks" in messages[-1].content


# ---------------------------------------------------------------------------
# planning helpers
# ---------------------------------------------------------------------------

def test_clean_subtasks_and_parse_plan_helpers():
    cleaned = fleet._clean_subtasks([
        {"agent": "research", "prompt": "line one\nline two"},
        {"role": "coding", "task": "outline code", "title": "Code"},
        {"agent": "bogus", "prompt": "ignored"},
        {"agent": "docs", "prompt": "   "},
        "not a dict",
    ])
    assert cleaned == [
        {"agent": "research", "title": "line one", "prompt": "line one\nline two"},
        {"agent": "coding", "title": "Code", "prompt": "outline code"},
    ]

    fenced = ('Here you go:\n```json\n{"subtasks":[{"agent":"docs",'
              '"title":"Docs","prompt":"Write the guide"}]}\n```\nDone.')
    assert fleet._parse_plan(fenced) == [
        {"agent": "docs", "title": "Docs", "prompt": "Write the guide"}]
    assert fleet._parse_plan(
        '[{"agent":"research","prompt":"Find facts"}]') == [
        {"agent": "research", "title": "Find facts", "prompt": "Find facts"}]
    assert fleet._parse_plan("no json here at all") == []
    assert fleet._parse_plan('{"subtasks":[{"agent":"nope","prompt":"x"}]}') == []
    assert fleet._parse_plan("") == []
    assert fleet._clean_subtasks("not a list") == []
    assert fleet._clean_subtasks([{"agent": "docs", "prompt": "x"}] * 9)[-1]
    assert len(fleet._clean_subtasks([{"agent": "docs", "prompt": "x"}] * 9)) == 6

    non_code = fleet._default_subtasks("compare note taking apps")
    assert [s["agent"] for s in non_code] == ["planning", "research", "debugging"]
    code = fleet._default_subtasks("write a python api client")
    assert [s["agent"] for s in code] == [
        "planning", "research", "debugging", "coding"]


def test_public_summary_list_runs_and_prune():
    base = time.time()
    for i in range(32):
        fleet._RUNS[f"r{i}"] = {
            "id": f"r{i}", "goal": f"goal {i}", "status": "completed",
            "origin": "ui", "provider": "fake", "model": "m1",
            "task_id": f"t{i}", "created": base + i, "ended": base + i + 1,
            "progress": 1.0, "output": "done", "error": "",
            "workers": [{
                "id": f"w{i}", "task_id": f"ct{i}", "agent": "research",
                "title": "R", "prompt": "p", "status": "completed",
                "provider": "fake", "model": "m1", "output": "ok",
                "error": "", "sources": [{"title": "s", "url": "u"}],
                "started": base + i, "ended": base + i + 1,
            }],
        }
    fleet._RUNS["active"] = {
        **fleet._RUNS["r31"], "id": "active", "status": "running",
        "task_id": "tactive", "goal": "still going", "workers": [],
    }
    fleet._prune_runs()
    assert len(fleet._RUNS) == fleet.MAX_RUNS
    assert "active" in fleet._RUNS
    assert "r0" not in fleet._RUNS and "r1" not in fleet._RUNS

    runs = fleet.list_runs(limit=2)
    assert [r["id"] for r in runs] == ["active", "r31"]
    assert "output" not in runs[0]
    pub = fleet.public(fleet._RUNS["active"])
    assert pub["origin"] == "ui" and pub["workers"] == []
    assert fleet.public(fleet._RUNS["r31"])["workers"][0]["sources"] == [
        {"title": "s", "url": "u"}]

    async def go():
        assert await fleet.wait("missing", timeout=0.01) is None
    asyncio.run(go())
    assert fleet.get("missing") is None
    assert fleet.cancel("missing") is False
    assert fleet.switch_model("", "m") == []
    assert fleet.switch_model("p", "m", scope="desk") == []


# ---------------------------------------------------------------------------
# parallel execution + synthesis
# ---------------------------------------------------------------------------

def test_parallel_workers_run_together_and_synthesize(monkeypatch, tmp_path):
    async def go():
        starts, ends = [], []
        reports = {
            "research": "Research report: local runtimes need 8 GB.",
            "coding": "Coding report: use ollama with lfm3.",
            "planning": "Planning report: measure tokens per second.",
        }

        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                return "SYNTHESIS: combined recommendation."
            agent_id = _worker_agent(messages)
            starts.append((agent_id, time.monotonic()))
            await asyncio.sleep(0.2)
            ends.append((agent_id, time.monotonic()))
            return reports[agent_id]

        prov = _install(monkeypatch, {"fake": handler})["fake"]
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        t0 = time.monotonic()
        run = fleet.start(
            "compare local LLM runtimes", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1",
            subtasks=[
                {"agent": "research", "title": "Runtimes", "prompt": "research local llm runtimes"},
                {"agent": "coding", "title": "Setup", "prompt": "outline code setup"},
                {"agent": "planning", "title": "Plan", "prompt": "plan steps"},
            ],
            max_workers=3, on_event=on_event, origin="ui")
        assert run["id"].startswith("fl") and run["origin"] == "ui"
        snap = await fleet.wait(run["id"], timeout=6)
        elapsed = time.monotonic() - t0

        assert snap["status"] == "completed", snap
        assert snap["progress"] == 1.0 and snap["error"] == ""
        assert snap["output"] == "SYNTHESIS: combined recommendation."
        assert snap["origin"] == "ui" and snap["provider"] == "fake"
        assert snap["model"] == "m1"
        assert prov.max_active >= 2, "workers did not overlap in parallel"
        assert max(s for _, s in starts) < min(e for _, e in ends)
        assert elapsed < 0.55, f"sequential rather than parallel: {elapsed:.2f}s"

        workers = snap["workers"]
        assert [w["agent"] for w in workers] == ["research", "coding", "planning"]
        assert all(w["status"] == "completed" for w in workers)
        assert all(w["provider"] == "fake" and w["model"] == "m1" for w in workers)
        assert all(w["output"] == reports[w["agent"]] for w in workers)
        assert all(w["started"] and w["ended"] >= w["started"] for w in workers)
        assert all(w["sources"] == [] for w in workers)

        # The synthesis call gets the clean synthesis system prompt and reports.
        synth_calls = [c for c in prov.calls if c["messages"][0] == fleet._ROLE_SYNTHESIS]
        assert len(synth_calls) == 1
        prompt = synth_calls[0]["messages"][1]
        assert "Specialist reports from parallel workers" in prompt
        for report in reports.values():
            assert report in prompt
        assert "One specialist worker" not in synth_calls[0]["messages"][0]

        # Child tasks carry the parent link and readable logs.
        parent = tm.get(snap["task_id"])
        assert parent and parent.agent == "fleet" and parent.parent == ""
        assert parent.status == "completed" and parent.output == snap["output"]
        assert parent.model == "fake/m1" and parent.ended > 0
        for w in workers:
            child = tm.get(w["task_id"])
            assert child and child.parent == snap["task_id"]
            assert child.status == "completed" and child.output == w["output"]
            assert child.ended > 0
            assert any(w["agent"] in line and "[done]" in line for line in child.logs)
        assert any("fleet report ready" in line for line in parent.logs)

        kinds = [e["type"] for e in events]
        assert kinds.count("fleet.plan") == 1
        assert kinds.count("fleet.worker") == 6
        assert kinds.count("fleet.done") == 1
        assert kinds.count("activity") >= 6
        plan_ev = next(e for e in events if e["type"] == "fleet.plan")
        assert plan_ev["task"] == snap["task_id"]
        assert len(plan_ev["run"]["workers"]) == 3
        assert {w["status"] for w in plan_ev["run"]["workers"]} == {"waiting"}
        worker_evs = [e for e in events if e["type"] == "fleet.worker"]
        assert {e["worker"]["status"] for e in worker_evs} == {"running", "completed"}
        assert all(e["task"] == snap["task_id"] for e in worker_evs)
        done_ev = next(e for e in events if e["type"] == "fleet.done")
        assert done_ev["ok"] is True and done_ev["origin"] == "ui"
        assert done_ev["text"] == snap["output"]
        assert done_ev["task"] == snap["task_id"]
        assert done_ev["provider"] == "fake" and done_ev["model"] == "m1"

    asyncio.run(go())


def test_start_falls_back_to_profile_provider_and_defaults(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                return "profile final"
            return "profile worker"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        run = fleet.start(
            "compare editor keymaps", profile=_profile(tmp_path),
            tm=tm, provider="", model="",
            subtasks=[{"agent": "docs", "title": "Docs", "prompt": "do it"}],
            synthesize=True)
        snap = await fleet.wait(run["id"], timeout=4)
        assert snap["status"] == "completed"
        assert snap["provider"] == "fake" and snap["model"] == "m1"
        assert snap["output"] == "profile final"

    asyncio.run(go())


# ---------------------------------------------------------------------------
# planning: LLM plan JSON + deterministic fallback
# ---------------------------------------------------------------------------

def test_planner_json_plan_is_parsed_and_workers_follow_it(monkeypatch, tmp_path):
    async def go():
        plan_json = ('Sure, here is the split:\n```json\n{"subtasks":['
                     '{"agent":"research","title":"Facts","prompt":"Find current facts"},'
                     '{"agent":"docs","title":"Docs","prompt":"Draft docs"}]}\n```')

        async def handler(messages, model, prov):
            if _is_planner(messages):
                assert "Reply with ONLY the JSON object" in messages[0].content
                return plan_json
            if _is_synthesis(messages):
                return "planned final"
            return f"report for {_worker_agent(messages)}: {messages[-1].content[:30]}"

        prov = _install(monkeypatch, {"fake": handler})["fake"]
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start("explain local vector stores", profile=_profile(tmp_path),
                          tm=tm, provider="fake", model="m1",
                          max_workers=2, on_event=on_event)
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        assert [w["agent"] for w in snap["workers"]] == ["research", "docs"]
        assert [w["title"] for w in snap["workers"]] == ["Facts", "Docs"]
        assert [w["prompt"] for w in snap["workers"]] == [
            "Find current facts", "Draft docs"]
        assert snap["output"] == "planned final"
        parent = tm.get(snap["task_id"])
        assert any("[plan] 2 subtask(s) via fake/m1" in line for line in parent.logs)
        plan_call = next(c for c in prov.calls if "Split this goal" in c["messages"][1])
        assert "Available specialist agents" in plan_call["messages"][1]
        assert "research" in plan_call["messages"][1]
        # planning happened before the workers
        assert prov.calls.index(plan_call) < min(
            i for i, c in enumerate(prov.calls)
            if _worker_agent([SimpleNamespace(content=x) for x in c["messages"]]))

    asyncio.run(go())


def test_planner_unusable_reply_and_failure_fall_back_to_default_split(monkeypatch, tmp_path):
    async def go():
        calls = {"n": 0}

        async def handler(messages, model, prov):
            if _is_planner(messages):
                return "I cannot produce JSON today, sorry."
            if _is_synthesis(messages):
                return "default final"
            return f"ok {_worker_agent(messages)}"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        run = fleet.start("compare python web frameworks", profile=_profile(tmp_path),
                          tm=tm, provider="fake", model="m1", max_workers=4)
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        # "python web frameworks" mentions python -> includes coding.
        assert [w["agent"] for w in snap["workers"]] == [
            "planning", "research", "debugging", "coding"]
        parent = tm.get(snap["task_id"])
        assert any("wasn't usable JSON" in line for line in parent.logs)
        assert snap["output"] == "default final"

        async def failing_planner(messages, model, prov):
            if _is_planner(messages):
                raise RuntimeError("planner offline")
            if _is_synthesis(messages):
                return "failure final"
            return f"ok {_worker_agent(messages)}"

        makes = _install(monkeypatch, {"fake": failing_planner})
        tm2 = TaskManager()
        run2 = fleet.start("plan a weekend trip", profile=_profile(tmp_path),
                           tm=tm2, provider="fake", model="m1")
        snap2 = await fleet.wait(run2["id"], timeout=5)
        assert snap2["status"] == "completed"
        assert [w["agent"] for w in snap2["workers"]] == [
            "planning", "research", "debugging"]
        parent2 = tm2.get(snap2["task_id"])
        assert any("planner failed" in line for line in parent2.logs)
        assert makes["fake"].calls  # real provider was attempted

    asyncio.run(go())


def test_explicit_subtasks_validation_and_truncation(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                return "unused"
            return f"ok {_worker_agent(messages)}"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        prof = _profile(tmp_path)
        with pytest.raises(ValueError, match="known agent"):
            fleet.start("goal", profile=prof, tm=tm, provider="fake", model="m1",
                        subtasks=[{"agent": "bogus", "prompt": "x"}])
        with pytest.raises(ValueError, match="known agent"):
            fleet.start("goal", profile=prof, tm=tm, provider="fake", model="m1",
                        subtasks=[{"agent": "research", "prompt": "  "}])
        with pytest.raises(ValueError, match="Tell me what the fleet"):
            fleet.start("   ", profile=prof, tm=tm, provider="fake", model="m1")
        assert tm.tasks == {}, "validation errors must not create tasks"

        real_resolve = fleet.resolve_auto
        monkeypatch.setattr(fleet, "resolve_auto", lambda *a, **k: ("", ""))
        with pytest.raises(ValueError, match="No provider/model"):
            fleet.start("goal", profile=prof, tm=tm, provider="", model="",
                        subtasks=[{"agent": "docs", "prompt": "x"}])
        monkeypatch.setattr(fleet, "resolve_auto", real_resolve)

        subs = [{"agent": "docs", "title": f"T{i}", "prompt": f"P{i}"}
                for i in range(9)]
        run = fleet.start("big goal", profile=prof, tm=tm, provider="fake",
                          model="m1", subtasks=subs, max_workers=4,
                          synthesize=False)
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        assert [w["title"] for w in snap["workers"]] == [f"T{i}" for i in range(6)]
        assert [w["prompt"] for w in snap["workers"]] == [f"P{i}" for i in range(6)]
        assert snap["output"].startswith("Fleet report for: big goal")
        parent = tm.get(snap["task_id"])
        assert any("using 6 caller-supplied subtask(s)" in line for line in parent.logs)
        # Empty subtasks list behaves like no subtasks: planner splits.
        run2 = fleet.start("empty list means plan", profile=prof, tm=tm,
                           provider="fake", model="m1", subtasks=[],
                           synthesize=False)
        snap2 = await fleet.wait(run2["id"], timeout=5)
        assert snap2["status"] == "completed"
        assert [w["agent"] for w in snap2["workers"]] == [
            "planning", "research", "debugging"]

    asyncio.run(go())


# ---------------------------------------------------------------------------
# research grounding
# ---------------------------------------------------------------------------

def test_research_worker_gets_real_search_context_and_sources(monkeypatch, tmp_path):
    async def go():
        queries = []

        async def fake_search(query, limit=4):
            queries.append((query, limit))
            return [
                SimpleNamespace(title="Local LLM guide",
                                url="https://example.test/llm",
                                snippet="Four bit models fit in 8 GB."),
                SimpleNamespace(title="Second source",
                                url="https://example.test/2",
                                snippet="Benchmarks vary."),
            ]

        monkeypatch.setattr("mitsu.research.engine.web_search", fake_search)
        worker_prompts = {}

        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                return "research final"
            agent_id = _worker_agent(messages)
            worker_prompts[agent_id] = messages[-1].content
            return f"{agent_id} report"

        _installed = _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "pick a local model", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", max_workers=2,
            subtasks=[
                {"agent": "research", "title": "Find", "prompt": "find local models"},
                {"agent": "coding", "title": "Script", "prompt": "outline a script"},
            ],
            on_event=on_event)
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        assert len(queries) == 1
        assert "pick a local model" in queries[0][0] and "find local models" in queries[0][0]
        assert queries[0][1] == 4

        research = snap["workers"][0]
        assert research["sources"] == [
            {"title": "Local LLM guide", "url": "https://example.test/llm"},
            {"title": "Second source", "url": "https://example.test/2"},
        ]
        assert "Real web search results" in worker_prompts["research"]
        assert "https://example.test/llm" in worker_prompts["research"]
        assert "Real web search results" not in worker_prompts["coding"]
        assert snap["workers"][1]["sources"] == []

        child = tm.get(research["task_id"])
        assert any("[search] 2 web result(s)" in line for line in child.logs)
        # The synthesis prompt carries the source URLs.
        synthesis_prompt = next(
            c["messages"][1] for c in _installed["fake"].calls
            if c["messages"][0].strip() == fleet._ROLE_SYNTHESIS)
        assert "Sources searched: https://example.test/llm" in synthesis_prompt
        assert snap["output"] == "research final"

    asyncio.run(go())


def test_research_worker_handles_search_failure_and_empty_results(monkeypatch, tmp_path):
    async def go():
        async def failing_search(query, limit=4):
            raise RuntimeError("search down")

        monkeypatch.setattr("mitsu.research.engine.web_search", failing_search)
        seen = []

        async def handler(messages, model, prov):
            seen.append(messages[-1].content)
            return "no sources report"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        run = fleet.start(
            "no web available", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", synthesize=False,
            subtasks=[{"agent": "research", "title": "R", "prompt": "find things"}])
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        assert snap["workers"][0]["status"] == "completed"
        assert snap["workers"][0]["sources"] == []
        assert "A web search was attempted for this subtask" in seen[0]
        child = tm.get(snap["workers"][0]["task_id"])
        assert any("web search failed" in line and "search down" in line
                   for line in child.logs)

        async def empty_search(query, limit=4):
            return []

        monkeypatch.setattr("mitsu.research.engine.web_search", empty_search)
        tm2 = TaskManager()
        run2 = fleet.start(
            "nothing found", profile=_profile(tmp_path), tm=tm2,
            provider="fake", model="m1", synthesize=False,
            subtasks=[{"agent": "research", "title": "R", "prompt": "find things"}])
        snap2 = await fleet.wait(run2["id"], timeout=5)
        assert snap2["status"] == "completed"
        child2 = tm2.get(snap2["workers"][0]["task_id"])
        assert any("[search] no web results" in line for line in child2.logs)

    asyncio.run(go())


# ---------------------------------------------------------------------------
# failure isolation + synthesis failure
# ---------------------------------------------------------------------------

def test_worker_failure_is_isolated_and_reported(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                assert "Research report" in messages[-1].content
                assert "Docs report" in messages[-1].content
                return "mixed final answer"
            agent_id = _worker_agent(messages)
            if agent_id == "coding":
                raise RuntimeError("coding exploded")
            return {"research": "Research report", "docs": "Docs report"}[agent_id]

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "mixed goal", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", max_workers=3, on_event=on_event,
            subtasks=[
                {"agent": "research", "title": "R", "prompt": "research"},
                {"agent": "coding", "title": "C", "prompt": "code"},
                {"agent": "docs", "title": "D", "prompt": "docs"},
            ])
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        statuses = {w["agent"]: w["status"] for w in snap["workers"]}
        assert statuses == {"research": "completed", "coding": "failed",
                            "docs": "completed"}
        failed = next(w for w in snap["workers"] if w["agent"] == "coding")
        assert "RuntimeError: all models failed: coding exploded" in failed["error"]
        assert failed["output"] == "" and failed["ended"] > 0
        assert "mixed final answer" in snap["output"]
        assert ("(Workers that failed: coding — RuntimeError: all models failed: "
                "coding exploded)") in snap["output"]
        child = tm.get(failed["task_id"])
        assert child.status == "failed" and "coding exploded" in child.output
        assert any("[failed] coding:" in line for line in child.logs)
        assert tm.get(snap["task_id"]).status == "completed"
        assert any(e["type"] == "fleet.worker" and e["worker"]["status"] == "failed"
                   for e in events)
        done = next(e for e in events if e["type"] == "fleet.done")
        assert done["ok"] is True and done["text"] == snap["output"]

    asyncio.run(go())


def test_all_workers_failing_fails_the_run_without_synthesis(monkeypatch, tmp_path):
    async def go():
        calls = {"n": 0}

        async def handler(messages, model, prov):
            calls["n"] += 1
            assert not _is_synthesis(messages), "synthesis must not run with no reports"
            raise RuntimeError("provider exploded")

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "doomed goal", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", on_event=on_event,
            subtasks=[{"agent": "research", "title": "R", "prompt": "research"}])
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "failed"
        assert calls["n"] == 1
        assert snap["workers"][0]["status"] == "failed"
        assert snap["error"].startswith("Every fleet worker failed")
        assert "provider exploded" in snap["error"]
        assert snap["output"].startswith("The fleet couldn't produce a report")
        parent = tm.get(snap["task_id"])
        assert parent.status == "failed" and parent.output == snap["output"]
        assert any("[failed] Every fleet worker failed" in line for line in parent.logs)
        done = next(e for e in events if e["type"] == "fleet.done")
        assert done["ok"] is False and done["run"]["status"] == "failed"
        assert done["text"] == snap["output"]

    asyncio.run(go())


def test_synthesis_failure_falls_back_to_structured_report(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                raise RuntimeError("synthesis model down")
            if _is_synthesis(messages):  # pragma: no cover
                return ""
            return f"report from {_worker_agent(messages)}"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "fallback goal", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", on_event=on_event,
            subtasks=[
                {"agent": "research", "title": "Facts", "prompt": "find"},
                {"agent": "docs", "title": "Guide", "prompt": "write"},
            ])
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "completed"
        assert snap["output"].startswith("Fleet report for: fallback goal")
        assert ("(The synthesis model call failed: all models failed: "
                "synthesis model down. Showing the specialist reports directly.)"
                ) in snap["output"]
        assert "## research — Facts" in snap["output"]
        assert "report from research" in snap["output"]
        assert "## docs — Guide" in snap["output"]
        parent = tm.get(snap["task_id"])
        assert any("[synthesis] failed" in line for line in parent.logs)
        done = next(e for e in events if e["type"] == "fleet.done")
        assert done["ok"] is True and done["provider"] == "fake" and done["model"] == "m1"

    asyncio.run(go())


def test_local_ollama_failure_never_falls_back_to_cloud(monkeypatch, tmp_path):
    async def go():
        rows = [
            {"name": "ollama", "kind": "ollama", "local": True, "has_key": True,
             "default_model": "lfm3-omni:2b"},
            {"name": "gemini", "kind": "gemini", "has_key": True,
             "default_model": "gemini-2.5-flash"},
            {"name": "openrouter", "kind": "openrouter", "has_key": True,
             "default_model": "google/gemma"},
        ]
        monkeypatch.setattr(pipeline, "_fallback_pairs", _REAL_FALLBACK_PAIRS)
        monkeypatch.setattr("mitsu.providers.registry.list_configured", lambda: rows)
        monkeypatch.setattr("mitsu.providers.registry.alternate_models",
                            lambda p, m: ["lfm3-omni:2b-alt"] if p == "ollama" else ["cloud-alt"])

        async def local_only_handler(messages, model, prov):
            # The primary and the same-provider local alternate both fail.
            raise RuntimeError(f"local model down ({prov}/{model})")

        cloud_calls = []

        async def cloud_handler(messages, model, prov):
            cloud_calls.append(model)
            return "CLOUD ANSWER THAT MUST NOT BE USED"

        made = _install(monkeypatch, {
            "ollama": local_only_handler,
            "gemini": cloud_handler,
            "openrouter": cloud_handler,
        })
        tm = TaskManager()
        run = fleet.start(
            "outline code", profile=_profile(tmp_path, provider="ollama",
                                            model="lfm3-omni:2b"),
            tm=tm, provider="ollama", model="lfm3-omni:2b",
            subtasks=[{"agent": "coding", "title": "Code", "prompt": "outline code"}])
        snap = await fleet.wait(run["id"], timeout=5)
        assert snap["status"] == "failed"
        assert cloud_calls == []
        assert made["gemini"].calls == [] and made["openrouter"].calls == []
        # Primary + local alternate were attempted, all ollama.
        assert {c["model"] for c in made["ollama"].calls} == {
            "lfm3-omni:2b", "lfm3-omni:2b-alt"}
        assert all(c["messages"][0].startswith("You are Mitsu's Coding Agent")
                   for c in made["ollama"].calls)
        worker = snap["workers"][0]
        assert worker["status"] == "failed"
        assert "all models failed" in worker["error"]
        assert "llama" not in snap["output"].lower() and "cloud" not in snap["output"].lower()
        assert "CLOUD ANSWER" not in snap["output"]
        # The parent task documents the failure.
        parent = tm.get(snap["task_id"])
        assert parent.status == "failed"
        assert any("Every fleet worker failed" in line for line in parent.logs)

    asyncio.run(go())


# ---------------------------------------------------------------------------
# cancellation, pre-start cancel, pause, model switching
# ---------------------------------------------------------------------------

def test_cancel_active_run_stops_workers_and_marks_everything(monkeypatch, tmp_path):
    async def go():
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(messages, model, prov):
            started.set()
            await release.wait()
            return "late answer"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "cancel this", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", max_workers=2, on_event=on_event,
            subtasks=[
                {"agent": "research", "title": "R", "prompt": "r"},
                {"agent": "coding", "title": "C", "prompt": "c"},
            ])
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        assert fleet.get(run["id"])["status"] == "running"
        assert fleet.cancel(run["id"]) is True
        snap = await fleet.wait(run["id"], timeout=4)
        release.set()
        assert snap["status"] == "cancelled"
        assert snap["output"] == "Fleet run cancelled."
        assert snap["ended"] > 0
        assert all(w["status"] == "cancelled" for w in snap["workers"])
        assert all(w["ended"] > 0 for w in snap["workers"])
        parent = tm.get(snap["task_id"])
        assert parent.status == "cancelled" and parent.ended > 0
        assert parent.output == "Fleet run cancelled."
        assert any("[cancelled] fleet run stopped" in line for line in parent.logs)
        for w in snap["workers"]:
            child = tm.get(w["task_id"])
            assert child.status == "cancelled"
        done = next(e for e in events if e["type"] == "fleet.done")
        assert done["ok"] is False and done["run"]["status"] == "cancelled"
        assert done["text"] == "Fleet run cancelled."
        assert fleet.cancel(run["id"]) is False
        assert snap["progress"] <= 0.8

    asyncio.run(go())


def test_cancel_before_coroutine_starts_finishes_cleanly(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            return "should never run"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "cancel immediately", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", on_event=on_event,
            subtasks=[{"agent": "docs", "title": "D", "prompt": "d"}])
        assert fleet.cancel(run["id"]) is True
        await asyncio.sleep(0.05)
        snap = fleet.get(run["id"])
        assert snap["status"] == "cancelled"
        assert snap["output"] == "Fleet run cancelled."
        parent = tm.get(run["task_id"])
        assert parent.status == "cancelled"
        assert any("before it started" in line for line in parent.logs)
        done = [e for e in events if e["type"] == "fleet.done"]
        assert len(done) == 1 and done[0]["ok"] is False
        assert done[0]["run"]["status"] == "cancelled"

    asyncio.run(go())


def test_cancelling_parent_task_stops_the_fleet(monkeypatch, tmp_path):
    async def go():
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(messages, model, prov):
            started.set()
            await release.wait()
            return "late"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        run = fleet.start(
            "cancel via task", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1",
            subtasks=[{"agent": "research", "title": "R", "prompt": "r"}])
        await asyncio.wait_for(started.wait(), timeout=2)
        tm.cancel(run["task_id"])
        snap = await fleet.wait(run["id"], timeout=4)
        release.set()
        assert snap["status"] == "cancelled"
        assert snap["workers"][0]["status"] == "cancelled"
        assert tm.get(run["task_id"]).status == "cancelled"
        assert tm.get(snap["workers"][0]["task_id"]).status == "cancelled"

    asyncio.run(go())


def test_pause_holds_workers_until_resume(monkeypatch, tmp_path):
    async def go():
        calls = []

        async def handler(messages, model, prov):
            calls.append(_worker_agent(messages))
            return "paused worker done"

        _install(monkeypatch, {"fake": handler})
        tm = TaskManager()
        run = fleet.start(
            "pause me", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", synthesize=False,
            subtasks=[{"agent": "docs", "title": "D", "prompt": "d"}])
        tm.pause(run["task_id"])
        await asyncio.sleep(0.2)
        snap = fleet.get(run["id"])
        assert calls == [], "worker must not call the model while paused"
        assert snap["status"] == "running"
        assert tm.get(run["task_id"]).status == "paused"
        assert snap["workers"][0]["status"] == "waiting"
        tm.resume(run["task_id"])
        snap = await fleet.wait(run["id"], timeout=4)
        assert snap["status"] == "completed"
        assert calls == ["docs"]
        assert tm.get(run["task_id"]).status == "completed"
        assert snap["workers"][0]["status"] == "completed"

    asyncio.run(go())


def test_model_switch_on_active_fleet_applies_to_waiting_workers_and_synthesis(monkeypatch, tmp_path):
    async def go():
        gate = asyncio.Event()
        started = asyncio.Event()
        model_calls = []

        async def handler(messages, model, prov):
            model_calls.append((prov.name, model))
            if _is_synthesis(messages):
                return "switched final"
            if model == "m1":
                started.set()
                await gate.wait()
                return "first worker on old model"
            return f"worker on {prov.name}/{model}"

        _install(monkeypatch, {"fake": handler, "fake2": handler})
        tm = TaskManager()
        events = []

        async def on_event(ev):
            events.append(ev)

        run = fleet.start(
            "switch mid-run", profile=_profile(tmp_path), tm=tm,
            provider="fake", model="m1", max_workers=1, on_event=on_event,
            subtasks=[
                {"agent": "research", "title": "First", "prompt": "first"},
                {"agent": "docs", "title": "Second", "prompt": "second"},
            ])
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)
        live = fleet.get(run["id"])
        waiting_tid = live["workers"][1]["task_id"]
        changed = fleet.switch_model("fake2", "m2", scope=waiting_tid)
        assert changed == [{
            "task": run["task_id"], "kind": "fleet",
            "from": "fake/m1", "to": "fake2/m2"}]
        live = fleet.get(run["id"])
        assert live["provider"] == "fake2" and live["model"] == "m2"
        assert live["workers"][1]["provider"] == "fake2"
        assert live["workers"][1]["model"] == "m2"
        parent = tm.get(run["task_id"])
        assert parent.model == "fake2/m2"
        assert any("[model] switched fleet mid-run fake/m1 → fake2/m2" in line
                   for line in parent.logs)
        # Same model again / unrelated scope -> no duplicate changes.
        assert fleet.switch_model("fake2", "m2", scope=run["id"]) == []
        assert fleet.switch_model("fake", "m1", scope="someone-else") == []
        assert live["provider"] == "fake2"

        gate.set()
        snap = await fleet.wait(run["id"], timeout=4)
        assert snap["status"] == "completed"
        assert snap["output"] == "switched final"
        # First worker was already in flight on fake/m1; second worker and
        # synthesis picked up the switched fake2/m2.
        assert model_calls == [
            ("fake", "m1"), ("fake2", "m2"), ("fake2", "m2")]
        assert snap["workers"][0]["provider"] == "fake"
        assert snap["workers"][0]["model"] == "m1"
        assert snap["workers"][1]["provider"] == "fake2"
        assert snap["workers"][1]["model"] == "m2"
        done = next(e for e in events if e["type"] == "fleet.done")
        assert done["provider"] == "fake2" and done["model"] == "m2"

    asyncio.run(go())


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------

def test_rest_fleet_routes_start_status_cancel_and_model_switch(monkeypatch, tmp_path):
    async def go():
        gate = asyncio.Event()
        started = asyncio.Event()

        async def handler(messages, model, prov):
            if _is_synthesis(messages):
                return "API final report"
            if model == "m1" and "slow" in messages[-1].content:
                started.set()
                await gate.wait()
            if model == "m1" and "explode" in messages[-1].content:
                raise RuntimeError("api worker boom")
            return f"api report from {_worker_agent(messages)}"

        _install(monkeypatch, {"fake": handler, "fake2": handler})
        tm = TaskManager()
        prof = _profile(tmp_path)
        monkeypatch.setattr(api, "tasks", tm)
        monkeypatch.setattr(api, "_profile", prof)
        events = []

        async def fake_broadcast(ev):
            events.append(ev)

        monkeypatch.setattr(api, "broadcast", fake_broadcast)

        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://test") as client:
            r = await client.get("/api/fleet")
            assert r.status_code == 200
            body = r.json()
            assert body["runs"] == []
            assert {a["id"] for a in body["agents"]} >= {
                "general", "coding", "planning", "debugging", "docs", "research"}

            r = await client.post("/api/fleet/start", json={"goal": "   "})
            assert r.status_code == 400
            assert "Tell the fleet" in r.json()["detail"]
            r = await client.post("/api/fleet/start", json={
                "goal": "x", "subtasks": [{"agent": "bogus", "prompt": "p"}]})
            assert r.status_code == 400
            assert "known agent" in r.json()["detail"]

            r = await client.post("/api/fleet/start", json={
                "goal": "compare runtimes", "provider": "fake", "model": "m1",
                "synthesize": True, "max_workers": 2,
                "subtasks": [{"agent": "research", "title": "R",
                              "prompt": "research models"}]})
            assert r.status_code == 200
            started_body = r.json()
            assert started_body["ok"] is True
            assert started_body["origin"] == "ui"
            rid = started_body["id"]
            assert rid.startswith("fl") and started_body["task_id"] in tm.tasks
            snap = await fleet.wait(rid, timeout=5)
            assert snap["status"] == "completed"
            assert snap["output"] == "API final report"
            assert snap["origin"] == "ui"
            assert snap["workers"][0]["agent"] == "research"

            r = await client.get(f"/api/fleet/{rid}")
            assert r.status_code == 200 and r.json()["status"] == "completed"
            r = await client.get("/api/fleet/flmissing")
            assert r.status_code == 404
            r = await client.post("/api/fleet/flmissing/cancel")
            assert r.status_code == 404

            r = await client.get("/api/fleet")
            runs = r.json()["runs"]
            assert runs and runs[0]["id"] == rid
            assert runs[0]["workers"] == [
                {"agent": "research", "title": "R", "status": "completed"}]
            assert "output" not in runs[0]

            # Origin is forwarded from the request for chat-originated runs.
            r = await client.post("/api/fleet/start", json={
                "goal": "chat origin", "provider": "fake", "model": "m1",
                "origin": "chat", "synthesize": False,
                "subtasks": [{"agent": "docs", "title": "D", "prompt": "docs"}]})
            assert r.status_code == 200
            rid_chat = r.json()["id"]
            snap_chat = await fleet.wait(rid_chat, timeout=5)
            assert snap_chat["origin"] == "chat"
            assert snap_chat["status"] == "completed"

            # A worker failure through the API keeps the run completed and notes it.
            r = await client.post("/api/fleet/start", json={
                "goal": "api failure isolation", "provider": "fake",
                "model": "m1", "synthesize": False,
                "subtasks": [
                    {"agent": "coding", "title": "Boom", "prompt": "explode"},
                    {"agent": "docs", "title": "Ok", "prompt": "write"},
                ]})
            assert r.status_code == 200
            snap_fail = await fleet.wait(r.json()["id"], timeout=5)
            assert snap_fail["status"] == "completed"
            assert "Workers that failed" in snap_fail["output"]
            assert "api worker boom" in snap_fail["output"]

            # Start a blocked run to test cancel and live model switching.
            r = await client.post("/api/fleet/start", json={
                "goal": "slow task", "provider": "fake", "model": "m1",
                "max_workers": 2, "synthesize": False,
                "subtasks": [
                    {"agent": "research", "title": "Slow", "prompt": "slow one"},
                    {"agent": "docs", "title": "Slow2", "prompt": "slow two"},
                ]})
            assert r.status_code == 200
            slow = r.json()
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.sleep(0.05)

            r = await client.post(f"/api/tasks/{slow['task_id']}/model", json={
                "provider": "fake2", "model": "m2"})
            body = r.json()
            assert body["ok"] is True
            assert any(c["kind"] == "fleet" and c["task"] == slow["task_id"]
                       and c["to"] == "fake2/m2" for c in body["changed"])

            r = await client.post("/api/model/switch", json={
                "provider": "fake", "model": "m1", "task": slow["task_id"]})
            body = r.json()
            assert body["ok"] is True
            assert any(c["kind"] == "fleet" and c["from"] == "fake2/m2"
                       and c["to"] == "fake/m1" for c in body["changed"])

            r = await client.post(f"/api/fleet/{slow['id']}/cancel")
            assert r.status_code == 200 and r.json() == {
                "ok": True, "cancelled": True}
            snap_cancel = await fleet.wait(slow["id"], timeout=4)
            gate.set()
            assert snap_cancel["status"] == "cancelled"
            assert all(w["status"] == "cancelled" for w in snap_cancel["workers"])
            r = await client.post(f"/api/fleet/{slow['id']}/cancel")
            assert r.status_code == 200 and r.json() == {
                "ok": True, "cancelled": False}

        done_events = [e for e in events if e.get("type") == "fleet.done"]
        assert any(e["ok"] is True and e["origin"] == "ui" for e in done_events)
        assert any(e["ok"] is False and e["run"]["status"] == "cancelled"
                   for e in done_events)

    asyncio.run(go())


def test_ws_model_switch_routes_to_active_fleet(monkeypatch, tmp_path):
    # Prepare one active fleet run without starting a background loop; the
    # WS handler only needs the synchronous fleet.switch_model path.
    parent = TaskManager().create("Fleet: ws switch", agent="fleet",
                                  model="fake/m1")
    run = {
        "id": "flws00001", "goal": "ws switch", "origin": "ui",
        "provider": "fake", "model": "m1", "task_id": parent.id,
        "status": "running", "created": time.time(), "ended": 0.0,
        "progress": 0.3, "output": "", "error": "", "workers": [],
        "_subtasks": [], "_task": parent, "_started": True,
    }
    fleet._RUNS[run["id"]] = run
    monkeypatch.setattr(api, "tasks", TaskManager())
    monkeypatch.setattr(api.live_runs, "switch_model",
                        lambda task, p, m, profile=None: {
                            "ok": False, "changed": [],
                            "error": "Nothing is running with a model right now."})
    client = TestClient(api.app)
    with client.websocket_connect("/ws/chat") as ws:
        ws.send_json({"type": "model.switch", "provider": "fake2",
                      "model": "m2", "task": parent.id})
        frames = []
        for _ in range(12):
            frame = ws.receive_json()
            frames.append(frame)
            if frame.get("type") == "idle":
                break
    assert any(f.get("type") == "model.switched" and f.get("ok")
               and any(c["kind"] == "fleet" for c in f.get("changed", []))
               for f in frames)
    msg = next(f for f in frames if f.get("type") == "message")
    assert "Switched" in msg["text"] and "fleet" in msg["text"]
    assert run["provider"] == "fake2" and run["model"] == "m2"


# ---------------------------------------------------------------------------
# brain routing
# ---------------------------------------------------------------------------

def test_brain_fleet_triggers_start_chat_fleet_and_failures(monkeypatch, tmp_path):
    async def go():
        async def handler(messages, model, prov):
            if _is_planner(messages):
                return json.dumps({"subtasks": [
                    {"agent": "docs", "title": "Docs", "prompt": "write docs"}]})
            if _is_synthesis(messages):
                return "brain fleet final"
            return "brain worker report"

        _install(monkeypatch, {"fake": handler})

        async def no_search(query, limit=4):
            return []

        monkeypatch.setattr("mitsu.research.engine.web_search", no_search)
        tm = TaskManager()
        monkeypatch.setattr(api, "tasks", tm)
        events = []

        async def fake_broadcast(ev):
            events.append(ev)

        monkeypatch.setattr(api, "broadcast", fake_broadcast)
        prof = _profile(tmp_path)

        reply = await agent.handle("/fleet compare local runtimes", prof,
                                   MemoryStore(), "fake", "m1")
        assert reply and reply.route == "agent: fleet started"
        m = re.search(r"Started fleet (fl[a-f0-9]+)", reply.text)
        assert m, reply.text
        rid = m.group(1)
        assert reply.activity and f"Fleet {rid} started" in reply.activity[0]
        assert "only read and report" in reply.text
        snap = await fleet.wait(rid, timeout=5)
        assert snap["status"] == "completed"
        assert snap["origin"] == "chat"
        assert snap["output"] == "brain fleet final"
        assert snap["goal"] == "compare local runtimes"
        done = [e for e in events if e.get("type") == "fleet.done"]
        assert done and done[-1]["origin"] == "chat" and done[-1]["ok"] is True
        assert snap["task_id"] in tm.tasks

        # Natural-language triggers route to the fleet too.
        for phrase in [
            "use the fleet to compare note apps",
            "have your agents research local tts engines",
            "run parallel agents to compare terminals",
            "start a multi-agent run to compare editors",
            "use a multi-agent task to compare browsers",
        ]:
            rep = await agent._fleet_action(phrase, prof, None, None, None, [])
            assert rep is not None and rep.route == "agent: fleet started", phrase
            rid2 = re.search(r"Started fleet (fl[a-f0-9]+)", rep.text).group(1)
            snap2 = await fleet.wait(rid2, timeout=5)
            assert snap2["status"] == "completed", phrase
            assert snap2["origin"] == "chat"

        # Full handle routes a natural-language request as well.
        rep = await agent.handle("use the fleet to compare editors", prof,
                                 MemoryStore(), "fake", "m1")
        assert rep and rep.route == "agent: fleet started"
        rid3 = re.search(r"Started fleet (fl[a-f0-9]+)", rep.text).group(1)
        assert (await fleet.wait(rid3, timeout=5))["status"] == "completed"

        # Questions about the topic and empty /fleet do not start a run.
        assert await agent._fleet_action(
            "how does multi-agent orchestration work?", prof, "fake", "m1",
            None, []) is None
        usage = await agent._fleet_action("/fleet", prof, "fake", "m1", None, [])
        assert usage and usage.route == "agent: fleet usage"
        assert "only read and report" in usage.text
        assert len(fleet._RUNS) == 7  # 1 + 5 phrases + 1 full handle

        # start failures surface as a clear reply.
        def boom(*a, **k):
            raise ValueError("no model configured")

        monkeypatch.setattr(fleet, "start", boom)
        failed = await agent._fleet_action("/fleet anything", prof, "fake",
                                           "m1", None, [])
        assert failed and failed.route == "agent: fleet failed"
        assert "no model configured" in failed.text

    asyncio.run(go())
