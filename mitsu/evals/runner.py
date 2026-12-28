"""Offline routing evals: does Mitsu pick the right action for a phrase?

A fixed set of representative utterances checked against the pure
routing classifiers (task detection, deskwork subjects, briefing /
research / reminder patterns). No model calls, no network — this is
the regression net for "Mitsu should understand what to run by
itself". Run with `mitsu eval`.
"""
from __future__ import annotations


def _case_fns():
    from ..brain import agent as A
    from ..agents import deskwork

    def task(text):
        return lambda: A._looks_like_task(text)

    def subject(text):
        def go():
            req = deskwork.plan_request(text)
            return req["subject"] if req else None
        return go

    return [
        ("task: download invoice", task("download the invoice and save it"), True),
        ("task: set up reminder", task("set up a reminder for standup"), True),
        ("task: question excluded", task("what is the capital of France?"), False),
        ("task: explain excluded", task("explain how transformers work"), False),
        ("task: greeting excluded", task("hello there"), False),
        ("subject: wifi", subject("fix my wifi, it drops"), "wifi"),
        ("subject: pilot", subject("pilot mode: open Kate and type hi"), "pilot"),
        ("subject: chat", subject("hello"), None),
        ("briefing match", lambda: bool(A._BRIEFING_RE.search("give me my morning briefing")), True),
        ("briefing no-match", lambda: bool(A._BRIEFING_RE.search("hello")), False),
        ("research match", lambda: bool(A._RESEARCH_RE.match("research nemotron context")), True),
        ("research no-match", lambda: bool(A._RESEARCH_RE.match("search for cats")), False),
        ("remind-in match", lambda: bool(A._REMIND_IN.match("remind me in 5 minutes to stretch")), True),
        ("remind-at match", lambda: bool(A._REMIND_AT.match("remind me at 9am to call mom")), True),
    ]


def _cases():
    return [(name, fn(), want) for name, fn, want in _case_fns()]


def bench() -> dict:
    """Routing evals with efficiency metrics (estimates, labeled as such):
    per-case latency, token estimate (~4 chars/token of the utterance +
    result), a $3/1M-token cost proxy, and an energy proxy (8 W draw x
    elapsed). Proxies for comparing routing overhead, not measurements
    of a model run."""
    import time as _time
    from ..brain.context import estimate_tokens
    rows = []
    for name, fn, want in _case_fns():
        t0 = _time.perf_counter()
        got = fn()
        ms = (_time.perf_counter() - t0) * 1000.0
        toks = estimate_tokens(name + " " + str(got))
        rows.append({"case": name, "ok": got == want,
                     "latency_ms": round(ms, 3), "tokens_est": toks,
                     "cost_usd_est": round(toks * 3 / 1_000_000, 8),
                     "energy_mj_est": round(ms * 8, 2)})
    total_ms = sum(r["latency_ms"] for r in rows)
    return {"cases": rows, "total": len(rows),
            "passed": sum(1 for r in rows if r["ok"]),
            "total_latency_ms": round(total_ms, 3),
            "total_tokens_est": sum(r["tokens_est"] for r in rows),
            "total_cost_usd_est": round(sum(r["cost_usd_est"] for r in rows), 8),
            "note": "estimates: latency is real; tokens/cost/energy are proxies"}


def run_evals() -> dict:
    cases = _cases()
    failures = []
    passed = 0
    for name, got, want in cases:
        if got == want:
            passed += 1
        else:
            failures.append({"case": name, "got": got, "want": want})
    return {"total": len(cases), "passed": passed, "failed": len(failures),
            "failures": failures, "ok": not failures}
