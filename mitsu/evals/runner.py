"""Offline routing evals: does Mitsu pick the right action for a phrase?

A fixed set of representative utterances checked against the pure
routing classifiers (task detection, deskwork subjects, briefing /
research / reminder patterns). No model calls, no network — this is
the regression net for "Mitsu should understand what to run by
itself". Run with `mitsu eval`.
"""
from __future__ import annotations


def _cases():
    from ..brain import agent as A
    from ..agents import deskwork

    def task(text):
        return A._looks_like_task(text)

    def subject(text):
        req = deskwork.plan_request(text)
        return req["subject"] if req else None

    return [
        ("task: download invoice", task("download the invoice and save it"), True),
        ("task: set up reminder", task("set up a reminder for standup"), True),
        ("task: question excluded", task("what is the capital of France?"), False),
        ("task: explain excluded", task("explain how transformers work"), False),
        ("task: greeting excluded", task("hello there"), False),
        ("subject: wifi", subject("fix my wifi, it drops"), "wifi"),
        ("subject: pilot", subject("pilot mode: open Kate and type hi"), "pilot"),
        ("subject: chat", subject("hello"), None),
        ("briefing match", bool(A._BRIEFING_RE.search("give me my morning briefing")), True),
        ("briefing no-match", bool(A._BRIEFING_RE.search("hello")), False),
        ("research match", bool(A._RESEARCH_RE.match("research nemotron context")), True),
        ("research no-match", bool(A._RESEARCH_RE.match("search for cats")), False),
        ("remind-in match", bool(A._REMIND_IN.match("remind me in 5 minutes to stretch")), True),
        ("remind-at match", bool(A._REMIND_AT.match("remind me at 9am to call mom")), True),
    ]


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
