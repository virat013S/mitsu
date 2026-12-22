"""v1.0.67 roadmap #6: full-screen terminal UI (``mitsu tui``).

The TUI is a thin client over the existing server API/WebSocket — it
reuses sessions, chat streaming, approvals (agent + generic), git and
undo endpoints instead of reimplementing the agent. These tests cover
the pure decision/render helpers and the HTTP client; the curses loop
itself is exercised live under a pty in verification.
"""
import httpx
import pytest

from mitsu.tui import app as tui


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_parse_slash():
    assert tui.parse_slash("/new my project") == ("new", "my project")
    assert tui.parse_slash("/quit") == ("quit", "")
    assert tui.parse_slash("/RESUME 2") == ("resume", "2")
    assert tui.parse_slash("hello there") is None
    assert tui.parse_slash("/") is None
    assert tui.parse_slash("") is None
    assert tui.parse_slash("  /undo  ") == ("undo", "")


def test_approval_decision_keys():
    assert tui.approval_decision("y") == "approve"
    assert tui.approval_decision("Y") == "approve"
    assert tui.approval_decision("\n") == "approve"
    assert tui.approval_decision("n") == "deny"
    assert tui.approval_decision("N") == "deny"
    assert tui.approval_decision("x") is None


def test_wrap_text():
    assert tui.wrap_text("short", 80) == ["short"]
    wrapped = tui.wrap_text("one two three four", 7)
    assert all(len(w) <= 7 for w in wrapped) and len(wrapped) > 1
    assert tui.wrap_text("a\n\nb", 80) == ["a", "", "b"]
    assert tui.wrap_text("x", 1) == ["x"]
    # Long unbroken words are hard-wrapped, never dropped.
    assert "".join(tui.wrap_text("abcdefghij", 4)) == "abcdefghij"


def test_format_event():
    assert tui.format_event({"type": "message", "text": "hi there"}) == \
        [("mitsu", "hi there")]
    assert tui.format_event({"type": "activity", "text": "Working…"}) == \
        [("act", "Working…")]
    assert tui.format_event({"type": "idle"}) == []
    assert tui.format_event({"type": "speak", "text": "loud"}) == []
    assert tui.format_event({"type": "message", "text": ""}) == []


def test_prompts_from_message_event():
    msg = {"type": "message", "text": "",
           "approval": {"id": "p1", "summary": "run rm -rf build"}}
    assert tui.approval_prompt(msg) == ("p1", "run rm -rf build")
    msg2 = {"type": "message", "text": "",
            "approval": {"id": "p2", "action": "write file x"}}
    assert tui.approval_prompt(msg2) == ("p2", "write file x")
    assert tui.approval_prompt({"type": "message", "text": "hi"}) is None

    q = {"type": "message", "question": {
        "id": "q1", "text": "Which file?", "options": ["a.py", "b.py"]}}
    assert tui.question_prompt(q) == ("q1", "Which file?", ["a.py", "b.py"])
    q2 = {"type": "message", "question": {"id": "q2", "text": "When?"}}
    assert tui.question_prompt(q2) == ("q2", "When?", [])


def test_resolve_session():
    sessions = [
        {"id": "aaa111", "title": "Fix login bug"},
        {"id": "bbb222", "title": "Write docs"},
    ]
    assert tui.resolve_session("1", sessions)["id"] == "aaa111"
    assert tui.resolve_session("2", sessions)["id"] == "bbb222"
    assert tui.resolve_session("bbb", sessions)["id"] == "bbb222"
    assert tui.resolve_session("docs", sessions)["id"] == "bbb222"
    assert tui.resolve_session("nope", sessions) is None
    assert tui.resolve_session("9", sessions) is None
    assert tui.resolve_session("", sessions) is None


def test_format_status_lines():
    lines = tui.format_status_lines({
        "branch": "main", "clean": False,
        "staged": [{"path": "a"}], "unstaged": [{"path": "b"}, {"path": "c"}],
        "untracked": [], "conflicted": [],
        "head": {"short": "abc1234"},
    })
    joined = "\n".join(lines)
    assert "main" in joined and "abc1234" in joined
    assert "staged 1" in joined and "unstaged 2" in joined
    clean = tui.format_status_lines({"branch": "dev", "clean": True})
    assert "clean" in "\n".join(clean)


def test_ws_url_for():
    assert tui.ws_url_for("http://127.0.0.1:8765") == "ws://127.0.0.1:8765/ws/chat"
    assert tui.ws_url_for("http://127.0.0.1:8765/") == "ws://127.0.0.1:8765/ws/chat"
    assert tui.ws_url_for("https://example.test") == "wss://example.test/ws/chat"


# ---------------------------------------------------------------------------
# API client (mock transport)
# ---------------------------------------------------------------------------

def _client(handler):
    return tui.ApiClient("http://mitsu.test",
                         transport=httpx.MockTransport(handler))


def test_api_client_sessions_and_resume():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/sessions" and request.method == "GET":
            return httpx.Response(200, json={
                "active": "s1", "sessions": [{"id": "s1", "title": "One"}]})
        if request.url.path == "/api/sessions/s1/resume":
            return httpx.Response(200, json={"ok": True, "session": {"id": "s1"}})
        return httpx.Response(404, json={"detail": "nope"})

    client = _client(handler)
    active, sessions = client.sessions()
    assert active == "s1" and sessions[0]["title"] == "One"
    assert client.resume("s1")["id"] == "s1"
    assert ("POST", "/api/sessions/s1/resume") in seen


def test_api_client_approve_and_undo():
    def handler(request):
        if request.url.path == "/api/approve":
            return httpx.Response(200, json={"token": "tok123"})
        if request.url.path == "/api/checkpoints/undo":
            import json as _json
            body = _json.loads(request.content)
            assert body["token"] == "tok123"
            return httpx.Response(200, json={"ok": True, "message": "Restored a.txt."})
        return httpx.Response(404, json={})

    client = _client(handler)
    token = client.approve("undo the last file change")
    assert token == "tok123"
    assert client.undo(token)["message"] == "Restored a.txt."


def test_api_client_error_detail_and_unreachable():
    def handler(request):
        return httpx.Response(400, json={"detail": "Nothing to undo."})

    client = _client(handler)
    with pytest.raises(tui.ApiError, match="Nothing to undo"):
        client.undo("tok")

    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    # health() reports False instead of raising; other calls raise ApiError.
    assert _client(boom).health() is False
    with pytest.raises(tui.ApiError, match="Cannot reach"):
        _client(boom).sessions()


# ---------------------------------------------------------------------------
# CLI + non-tty guard
# ---------------------------------------------------------------------------

def test_cli_tui_subcommand():
    from mitsu.__main__ import build_parser
    args = build_parser().parse_args(["tui", "--url", "http://x:9",
                                      "--provider", "ollama"])
    assert args.cmd == "tui"
    assert args.url == "http://x:9"
    assert args.provider == "ollama"


def test_run_tui_refuses_non_tty(capsys):
    import io
    fake = io.StringIO()  # StringIO.isatty() is False
    rc = tui.run_tui("http://127.0.0.1:9", stdout=fake)
    assert rc == 2
    assert "terminal" in fake.getvalue().lower()
