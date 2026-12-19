"""Personal in-app terminal sessions: ANSI safety, PTY lifecycle, HTTP/WS API.

These tests exercise the real PTY shell on POSIX (no fake subprocess for the
session tests) so a broken prompt, Ctrl+C, cwd confinement, or exit status is
caught before the UI relies on it.
"""
from __future__ import annotations

import os
import re
import time

import pytest

from mitsu.tools import terminals

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="live PTY session tests need POSIX; Windows pipe fallback is separate",
)


def _wait_for(predicate, timeout: float = 8.0, interval: float = 0.04):
    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _line(token: str) -> re.Pattern:
    return re.compile(r"(?m)^" + re.escape(token) + r"$")


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# ANSI buffer + shell selection (no child process needed)
# ---------------------------------------------------------------------------

def test_ansi_clean_output_strips_escapes_and_control_characters():
    assert terminals.clean_output("\x1b[31mred\x1b[0m") == "red"
    assert terminals.clean_output(
        "\x1b]8;;https://example.com\x07link\x1b]8;;\x07") == "link"
    assert terminals.clean_output("\x1b]0;window title\x1b\\after") == "after"
    assert terminals.clean_output("\x1b[?2004hok\x1b[?2004l") == "ok"
    assert terminals.clean_output("\x1b(0xyz") == "xyz"
    assert terminals.clean_output("a\x00b\x07c\x7fd") == "abcd"


def test_ansi_buffer_carriage_return_backspace_tab_and_erase():
    assert terminals.clean_output("abc\rXY") == "XYc"
    assert terminals.clean_output("ab\bX") == "aX"
    assert terminals.clean_output("a\tb") == "a       b"
    assert terminals.clean_output("one\r\ntwo") == "one\ntwo"
    assert terminals.clean_output("hello world\r\x1b[K") == ""
    assert terminals.clean_output("HELLO\rXY\x1b[K") == "XY"
    assert terminals.clean_output("old\x1b[2Jnew") == "new"


def test_ansi_buffer_is_bounded_and_keeps_newest_output():
    # Tiny values are clamped to safe minimums.
    clamped = terminals.AnsiBuffer(max_chars=10, max_lines=2)
    assert clamped.max_chars == 1024 and clamped.max_lines == 32

    buf = terminals.AnsiBuffer(max_chars=1024, max_lines=32)
    for i in range(100):
        buf.feed(f"line-{i:03d}\n")
    text = buf.text()
    assert len(buf.lines) <= 32
    assert len(text) <= 1024
    assert "line-099" in text
    assert "line-000" not in text

    # A long line wraps at the per-line limit; output stays bounded.
    buf2 = terminals.AnsiBuffer()
    buf2.feed("x" * (terminals.MAX_LINE_CHARS + 50))
    assert len(buf2.lines) == 1
    assert len(buf2.text()) == terminals.MAX_LINE_CHARS + 51


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell selection test")
def test_shell_argv_respects_override_and_avoids_fish(monkeypatch):
    monkeypatch.setenv("MITSU_TERMINAL_SHELL", "bash -lc")
    monkeypatch.setattr(
        terminals, "_resolve_shell",
        lambda raw: "/usr/bin/bash" if raw == "bash" else None)
    assert terminals.shell_argv() == ["/usr/bin/bash", "-lc"]
    assert terminals.shell_path() == "/usr/bin/bash"

    monkeypatch.delenv("MITSU_TERMINAL_SHELL", raising=False)
    monkeypatch.setenv("SHELL", "/usr/bin/fish")

    def resolve(raw):
        return {
            "bash": "/usr/bin/bash",
            "zsh": None,
            "sh": "/bin/sh",
            "/usr/bin/fish": "/usr/bin/fish",
        }.get(raw)

    monkeypatch.setattr(terminals, "_resolve_shell", resolve)
    assert terminals.shell_argv() == ["/usr/bin/bash", "--norc", "--noprofile"]

    def resolve_no_bash(raw):
        return {
            "bash": None,
            "zsh": "/usr/bin/zsh",
            "sh": "/bin/sh",
            "/usr/bin/fish": "/usr/bin/fish",
        }.get(raw)

    monkeypatch.setattr(terminals, "_resolve_shell", resolve_no_bash)
    assert terminals.shell_argv() == ["/usr/bin/zsh", "-f"]

    def resolve_only_sh(raw):
        return {
            "bash": None,
            "zsh": None,
            "sh": "/bin/sh",
            "/usr/bin/fish": "/usr/bin/fish",
        }.get(raw)

    monkeypatch.setattr(terminals, "_resolve_shell", resolve_only_sh)
    assert terminals.shell_argv() == ["/bin/sh"]


def test_manager_resolves_cwd_inside_home_and_workspace(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    (work / "file.txt").write_text("x")
    mgr = terminals.TerminalManager(home=home)

    assert mgr.home == home.resolve()
    assert mgr.resolve_cwd("", str(work)) == work.resolve()
    assert mgr.resolve_cwd("sub", str(work)) == (work / "sub").resolve()
    assert mgr.resolve_cwd(str(work / "sub"), str(work)) == (work / "sub").resolve()
    assert mgr.resolve_cwd(str(home), str(work)) == home.resolve()
    # Without a workspace the manager is confined to home alone.
    with pytest.raises(ValueError, match="outside"):
        mgr.resolve_cwd(str(work / "sub"))

    with pytest.raises(ValueError, match="outside"):
        mgr.resolve_cwd(str(other), str(work))
    with pytest.raises(ValueError, match="outside"):
        mgr.resolve_cwd("../other", str(work))
    with pytest.raises(ValueError, match="not a folder"):
        mgr.resolve_cwd(str(work / "file.txt"), str(work))
    with pytest.raises(ValueError, match="does not exist"):
        mgr.resolve_cwd(str(work / "missing"), str(work))
    with pytest.raises(ValueError, match="not valid"):
        mgr.resolve_cwd("bad\nname", str(work))


# ---------------------------------------------------------------------------
# live PTY-backed manager/session tests
# ---------------------------------------------------------------------------

@POSIX_ONLY
def test_manager_caps_sessions_cleans_names_and_notifies(tmp_path, monkeypatch):
    monkeypatch.setattr(terminals, "MAX_SESSIONS", 2)
    mgr = terminals.TerminalManager(home=tmp_path)
    events: list[tuple[str, str]] = []
    mgr.add_listener(lambda action, meta: events.append((action, meta["id"])))
    try:
        a = mgr.create(name="  Alpha  ", rows=30, cols=100)
        b = mgr.create(name="Beta")
        assert a["id"] != b["id"]
        assert a["id"].startswith("t_")
        assert a["name"] == "Alpha"
        assert a["shell"] and a["status"] == "running"
        assert a["rows"] == 30 and a["cols"] == 100
        assert "output" in a

        listed = mgr.list()
        assert len(listed) == 2
        assert all("output" not in item for item in listed)
        assert "output" in mgr.get(a["id"])

        with pytest.raises(RuntimeError, match="Too many"):
            mgr.create()

        pid = mgr.get_or_none(a["id"]).pid
        closed = mgr.close(a["id"])
        assert closed["id"] == a["id"]
        assert mgr.get_or_none(a["id"]) is None
        assert not _pid_alive(pid)
        with pytest.raises(KeyError):
            mgr.close(a["id"])

        c = mgr.create(name="Gamma")
        assert mgr.get_or_none(c["id"]) is not None
        assert [e[0] for e in events] == ["created", "created", "closed", "created"]
        assert events[0][1] == a["id"] and events[2][1] == a["id"]
        assert mgr.resize(c["id"], 40, 120)["rows"] == 40
        assert mgr.get(c["id"])["cols"] == 120
        with pytest.raises(ValueError):
            mgr.resize(c["id"], 1, 100)
        with pytest.raises(ValueError):
            mgr.resize(c["id"], 30, 1)
    finally:
        mgr.close_all()
    assert mgr.list() == []


@POSIX_ONLY
def test_session_runs_commands_interrupts_clears_and_reports_exit(tmp_path):
    mgr = terminals.TerminalManager(home=tmp_path)
    try:
        first = mgr.create(name="One")
        second = mgr.create(name="Two")
        a = mgr.get_or_none(first["id"])
        b = mgr.get_or_none(second["id"])
        assert a is not None and b is not None
        events: list[dict] = []
        unsubscribe = mgr.subscribe(a.id, lambda ev: events.append(ev))
        try:
            mgr.write(a.id, "printf 'MITSU_A_%s\\n' 42\r")
            assert _wait_for(lambda: _line("MITSU_A_42").search(a.output()))
            assert "MITSU_A_42" not in b.output()
            assert _wait_for(lambda: any(e.get("type") == "output" for e in events))
            # Subscriber events are markers, not raw terminal output.
            assert all("output" not in e and "code" not in e
                       for e in events if e.get("type") == "output")

            # Ctrl+C interrupts a foreground sleep and the shell keeps working.
            mgr.write(a.id, "echo BEFORE_SLEEP_1; sleep 20\r")
            assert _wait_for(lambda: _line("BEFORE_SLEEP_1").search(a.output()))
            time.sleep(0.15)
            keyed = mgr.send_key(a.id, "ctrl+c")
            assert keyed["id"] == a.id and keyed["status"] == "running"
            mgr.write(a.id, "printf 'AFTER_CTRL_C_%s\\n' ok\r")
            assert _wait_for(
                lambda: _line("AFTER_CTRL_C_ok").search(a.output()), timeout=5.0)

            with pytest.raises(ValueError):
                mgr.send_key(a.id, "definitely-not-a-key")
            with pytest.raises(ValueError):
                mgr.write(a.id, "x" * (terminals.MAX_INPUT_CHARS + 1))

            mgr.write(a.id, "printf 'CLEAR_ME_%s\\n' 7\r")
            assert _wait_for(lambda: _line("CLEAR_ME_7").search(a.output()))
            mgr.clear(a.id)
            assert "CLEAR_ME_7" not in a.output()
            assert _wait_for(lambda: any(e.get("type") == "cleared" for e in events))

            # Closing one session leaves the other running and reaps the child.
            b_pid = b.pid
            mgr.close(b.id)
            assert mgr.get_or_none(b.id) is None
            assert not _pid_alive(b_pid)
            assert a.status == "running"

            mgr.write(a.id, "exit 7\r")
            assert _wait_for(lambda: a.status == "exited" and a.exit_code == 7)
            assert _wait_for(lambda: any(e.get("type") == "exit" for e in events))
            with pytest.raises(RuntimeError):
                mgr.write(a.id, "echo nope\r")
            assert mgr.close(a.id)["id"] == a.id
            assert mgr.get_or_none(a.id) is None
            assert not _pid_alive(a.pid)
        finally:
            unsubscribe()
    finally:
        mgr.close_all()


# ---------------------------------------------------------------------------
# HTTP + WebSocket routes
# ---------------------------------------------------------------------------

@pytest.fixture
def api_term(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from mitsu.server import api

    mgr = terminals.TerminalManager(home=tmp_path)
    monkeypatch.setattr(terminals, "manager", mgr)
    client = TestClient(api.app)
    yield client, mgr, tmp_path
    mgr.close_all()


@POSIX_ONLY
def test_terminal_http_api_lifecycle(api_term):
    client, mgr, tmp_path = api_term
    r = client.get("/api/terminals")
    assert r.status_code == 200
    listing = r.json()
    assert listing["sessions"] == []
    assert listing["max"] == terminals.MAX_SESSIONS
    assert listing["shell"]

    r = client.post("/api/terminals", json={"workspace": str(tmp_path),
                                            "name": "API shell"})
    assert r.status_code == 200
    created = r.json()
    sid = created["id"]
    assert created["name"] == "API shell"
    assert created["status"] == "running"
    assert created["cwd"] == str(tmp_path.resolve())

    # Bad cwd and bad input are rejected cleanly.
    r = client.post("/api/terminals", json={"cwd": str(tmp_path.parent),
                                            "workspace": str(tmp_path)})
    assert r.status_code == 400
    assert client.post("/api/terminals/t_missing/input",
                       json={"data": "x"}).status_code == 404

    listing = client.get("/api/terminals").json()
    assert len(listing["sessions"]) == 1
    assert "output" not in listing["sessions"][0]
    full = client.get(f"/api/terminals/{sid}")
    assert full.status_code == 200 and "output" in full.json()

    def output() -> str:
        return client.get(f"/api/terminals/{sid}").json().get("output", "")

    r = client.post(f"/api/terminals/{sid}/input",
                    json={"data": "printf 'HTTP_%s\\n' 42\r"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert _wait_for(lambda: _line("HTTP_42").search(output()))

    r = client.post(f"/api/terminals/{sid}/resize",
                    json={"rows": 40, "cols": 120})
    assert r.status_code == 200
    snap = client.get(f"/api/terminals/{sid}").json()
    assert snap["rows"] == 40 and snap["cols"] == 120
    assert client.post(f"/api/terminals/{sid}/resize",
                       json={"rows": 2, "cols": 120}).status_code == 400

    assert client.post(f"/api/terminals/{sid}/keys",
                       json={"key": "ctrl+c"}).status_code == 200
    assert client.post(f"/api/terminals/{sid}/keys",
                       json={"key": "bogus-key"}).status_code == 400
    assert client.post(f"/api/terminals/{sid}/input",
                       json={"data": "x" * (terminals.MAX_INPUT_CHARS + 10)}
                       ).status_code == 400

    r = client.post(f"/api/terminals/{sid}/clear")
    assert r.status_code == 200
    assert "HTTP_42" not in output()

    r = client.post(f"/api/terminals/{sid}/input", json={"data": "exit 9\r"})
    assert r.status_code == 200
    assert _wait_for(
        lambda: client.get(f"/api/terminals/{sid}").json().get("status") == "exited")
    snap = client.get(f"/api/terminals/{sid}").json()
    assert snap["exit_code"] == 9
    assert client.post(f"/api/terminals/{sid}/input",
                       json={"data": "echo nope\r"}).status_code == 409
    assert client.post(f"/api/terminals/{sid}/keys",
                       json={"key": "ctrl+c"}).status_code == 409

    assert client.delete(f"/api/terminals/{sid}").status_code == 200
    assert client.get(f"/api/terminals/{sid}").status_code == 404
    assert client.delete(f"/api/terminals/{sid}").status_code == 404
    assert client.post(f"/api/terminals/{sid}/clear").status_code == 404


@POSIX_ONLY
def test_terminal_one_shot_runner_keeps_requiring_a_grant(api_term):
    client, _mgr, tmp_path = api_term
    body = {"cmd": "printf 'ONESHOT_%s\\n' 99", "cwd": str(tmp_path)}
    with pytest.raises(PermissionError):
        client.post("/api/terminal/run", json=body)
    token = "oneshot-token-" + str(os.getpid())
    from mitsu.permissions import policy
    policy.grant(token)
    try:
        r = client.post("/api/terminal/run", json={**body, "token": token})
        assert r.status_code == 200
        result = r.json()
        assert result["rc"] == 0 and "ONESHOT_99" in result["stdout"]
    finally:
        policy.revoke(token)


@POSIX_ONLY
def test_terminal_env_uses_a_utf8_locale_for_cli_apps(monkeypatch, tmp_path):
    monkeypatch.setenv("LANG", "en_IN")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_CTYPE", raising=False)
    mgr = terminals.TerminalManager()
    try:
        sid = mgr.create(workspace=str(tmp_path))["id"]
        mgr.write(sid, "locale charmap\r")
        assert _wait_for(lambda: "UTF-8" in mgr.get(sid)["output"])
        out = mgr.get(sid)["output"]
        assert "ANSI_X3.4-1968" not in out
        assert "ASCII" not in out.split("UTF-8", 1)[0].rsplit("\n", 1)[-1]
    finally:
        mgr.close_all()


@POSIX_ONLY
def test_terminal_websocket_snapshot_stream_and_errors(api_term):
    from concurrent.futures import CancelledError as FutureCancelled

    client, mgr, tmp_path = api_term
    sid = client.post("/api/terminals", json={"workspace": str(tmp_path)}).json()["id"]
    try:
        body_done = False
        try:
            with client.websocket_connect(f"/ws/terminals/{sid}") as ws:
                first = ws.receive_json()
                assert first["type"] == "snapshot"
                assert first["id"] == sid and "output" in first
                ws.send_json({"type": "ping"})
                assert ws.receive_json()["type"] == "pong"

                ws.send_json({"type": "input",
                              "data": "for i in 1 2 3; do echo WS_$i; done\r"})
                out = ""
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    message = ws.receive_json()
                    if message.get("type") == "output":
                        out = message.get("output", "")
                        if all(f"WS_{i}" in out for i in (1, 2, 3)):
                            break
                assert all(f"WS_{i}" in out for i in (1, 2, 3))

                ws.send_json({
                    "type": "input",
                    "data": "for i in $(seq 1 80); do echo BURST_$i; done\r",
                })
                out = ""
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    message = ws.receive_json()
                    if message.get("type") == "output":
                        out = message.get("output", "")
                        if "BURST_80" in out:
                            break
                assert "BURST_80" in out and "BURST_1" in out

                ws.send_json({"type": "key", "key": "definitely-not-a-key"})
                message = {"type": "output"}
                for _ in range(20):
                    message = ws.receive_json()
                    if message.get("type") == "error":
                        break
                assert message.get("type") == "error"
                assert "unknown key" in message.get("error", "").lower()
                body_done = True
        except FutureCancelled:
            # Starlette's TestClient WebSocket teardown occasionally cancels
            # its portal future while closing an already-finished session.
            # Only ignore it when every assertion in the body had passed.
            if not body_done:
                raise

        with client.websocket_connect("/ws/terminals/t_missing") as ws:
            message = ws.receive_json()
            assert message == {"type": "error", "error": "terminal session not found"}
    finally:
        client.delete(f"/api/terminals/{sid}")
