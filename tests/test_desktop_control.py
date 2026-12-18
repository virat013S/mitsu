"""Window-control backend selection and the real Hyprland JSON adapter."""
from __future__ import annotations

import json
import subprocess

import pytest

from mitsu.desktop import control


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


CLIENTS = [
    {"address": "0xaaa", "class": "brave-browser", "title": "Search - Brave",
     "mapped": True, "hidden": False, "pid": 111, "workspace": {"id": 1}},
    {"address": "0xbbb", "class": "Alacritty", "title": "shell",
     "mapped": True, "hidden": False, "pid": 222,
     "workspace": {"name": "code"}},
    {"address": "0xccc", "class": "ghost", "title": "unmapped",
     "mapped": False, "hidden": False},
    {"address": "0xddd", "class": "ghost", "title": "hidden",
     "mapped": True, "hidden": True},
]


# ---------------------------------------------------------------------------
# readiness detection
# ---------------------------------------------------------------------------

def test_hypr_ready_requires_binary_and_live_session_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    for name in ("HYPRLAND_INSTANCE_SIGNATURE", "XDG_CURRENT_DESKTOP",
                 "XDG_SESSION_DESKTOP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    assert control._hypr_ready() is False

    monkeypatch.setattr(control.shutil, "which",
                        lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else None)
    assert control._hypr_ready() is False  # binary exists, no session

    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    assert control._hypr_ready() is True
    monkeypatch.delenv("XDG_CURRENT_DESKTOP")

    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "sig")
    assert control._hypr_ready() is True
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE")

    sock = tmp_path / "hypr" / "abc" / ".socket.sock"
    sock.parent.mkdir(parents=True)
    sock.write_text("")
    assert control._hypr_ready() is True


def test_niri_ready_needs_session_not_just_installed_binary(monkeypatch):
    monkeypatch.delenv("NIRI_SOCKET", raising=False)
    monkeypatch.delenv("XDG_CURRENT_DESKTOP", raising=False)
    monkeypatch.delenv("XDG_SESSION_DESKTOP", raising=False)
    monkeypatch.setattr(control.shutil, "which",
                        lambda name: "/usr/bin/niri" if name == "niri" else None)
    assert control._niri_ready() is False
    monkeypatch.setenv("NIRI_SOCKET", "/run/user/1000/niri.sock")
    assert control._niri_ready() is True


def test_capabilities_reports_hyprland_and_niri_takes_precedence(monkeypatch):
    monkeypatch.setattr(control, "_niri_ready", lambda: False)
    monkeypatch.setattr(control, "_hypr_ready", lambda: True)
    caps = control.capabilities()
    assert caps["windows"] is True
    assert caps["windows_backend"] == "hyprland"

    monkeypatch.setattr(control, "_niri_ready", lambda: True)
    assert control.capabilities()["windows_backend"] == "niri"
    assert control._window_backend() == "niri"


def test_unsupported_compositor_is_an_honest_gap(monkeypatch):
    monkeypatch.setattr(control, "_niri_ready", lambda: False)
    monkeypatch.setattr(control, "_hypr_ready", lambda: False)
    assert control._window_backend() is None
    assert control._backend_for("windows") == "system"
    found = control.find_windows(app="browser")
    assert found["ok"] is False and found["supported"] is False
    assert "unsupported" in found["error"]
    focused = control.focus_window(app="browser")
    assert focused["ok"] is False and "no window name" not in focused["error"]
    listed = control._windows()
    assert listed["ok"] is False and "niri or Hyprland" in listed["error"]


# ---------------------------------------------------------------------------
# normalization / alias matching
# ---------------------------------------------------------------------------

def _hypr_backend(monkeypatch, state):
    """Install a fake hyprctl that mutates `state` like Hyprland would."""
    monkeypatch.setattr(control, "_niri_ready", lambda: False)
    monkeypatch.setattr(control, "_hypr_ready", lambda: True)

    calls = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        if args[:2] == ["hyprctl", "clients"]:
            return _cp(json.dumps(state["clients"]))
        if args[:2] == ["hyprctl", "activewindow"]:
            return _cp(json.dumps({"address": state["active"]}))
        if args[:3] == ["hyprctl", "dispatch", "focuswindow"]:
            state["focus_calls"] = state.get("focus_calls", 0) + 1
            addr = args[3].split(":", 1)[1]
            if state.get("focus_works"):
                state["active"] = addr
            return _cp(state.get("dispatch_out", "ok"), state.get("dispatch_rc", 0),
                       state.get("dispatch_err", ""))
        if args[:3] == ["hyprctl", "dispatch", "closewindow"]:
            addr = args[3].split(":", 1)[1]
            state.setdefault("close_calls", []).append(addr)
            if state.get("close_works", True):
                state["clients"] = [w for w in state["clients"]
                                    if w.get("address") != addr]
            return _cp(state.get("close_out", "ok"), state.get("close_rc", 0),
                       state.get("close_err", ""))
        raise AssertionError(f"unexpected command {args!r}")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    return calls


def test_hypr_windows_normalizes_skips_unmapped_and_uses_active(monkeypatch):
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xbbb"}
    _hypr_backend(monkeypatch, state)

    wins = control._hypr_windows()
    assert [w["id"] for w in wins] == ["0xaaa", "0xbbb"]
    assert wins[0]["app_id"] == "brave-browser"
    assert wins[0]["is_focused"] is False and wins[0]["workspace_id"] == 1
    assert wins[1]["is_focused"] is True and wins[1]["workspace_id"] == "code"

    listed = control._windows()
    assert listed["ok"] is True and listed["via"] == "hyprland"
    assert listed["windows"] == [
        {"title": "Search - Brave", "app": "brave-browser", "workspace": 1},
        {"title": "shell", "app": "Alacritty", "workspace": "code"},
    ]

    found = control.find_windows(app="browser")
    assert found["ok"] is True and found["via"] == "hyprland"
    assert [w["id"] for w in found["windows"]] == ["0xaaa"]
    assert found["windows"][0]["focused"] is False
    found = control.find_windows(title="shell")
    assert [w["id"] for w in found["windows"]] == ["0xbbb"]
    assert control.find_windows(app="browser")["ok"] and \
        control.find_windows(app="shell")["windows"][0]["focused"] is True


def test_hypr_focus_falls_back_to_history_when_activewindow_is_blank(monkeypatch):
    clients = [
        {"address": "0x1", "class": "one", "title": "One", "mapped": True,
         "focusHistoryID": 3},
        {"address": "0x2", "class": "two", "title": "Two", "mapped": True,
         "focusHistoryID": 0},
    ]
    monkeypatch.setattr(control, "_niri_ready", lambda: False)
    monkeypatch.setattr(control, "_hypr_ready", lambda: True)
    monkeypatch.setattr(control, "_hypr_clients", lambda: clients)
    monkeypatch.setattr(control, "_hypr_active_address", lambda: "")
    statuses = [w["is_focused"] for w in control._hypr_windows()]
    assert statuses == [False, True]


def test_hypr_errors_are_reported_not_swallowed(monkeypatch):
    monkeypatch.setattr(control, "_niri_ready", lambda: False)
    monkeypatch.setattr(control, "_hypr_ready", lambda: True)
    monkeypatch.setattr(
        control.subprocess, "run",
        lambda args, **kwargs: _cp("", 1, "Hyprland is not running"))
    listed = control._windows()
    assert listed["ok"] is False and "hyprctl query failed" in listed["error"]
    found = control.find_windows(app="browser")
    assert found["ok"] is False and "Hyprland is not running" in found["error"]


# ---------------------------------------------------------------------------
# focus and close with polling
# ---------------------------------------------------------------------------

def test_hypr_focus_dispatches_and_verifies_focus(monkeypatch):
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xaaa"}
    calls = _hypr_backend(monkeypatch, state)
    result = control.focus_window(app="browser")
    assert result["ok"] is True and result["via"] == "hyprland"
    assert result["id"] == "0xaaa" and result["app"] == "brave-browser"
    assert any(c[:3] == ["hyprctl", "dispatch", "focuswindow"] for c in calls)

    # Already-focused match is preferred when two windows match.
    state["clients"].append({"address": "0xbbb", "class": "brave-browser",
                             "title": "Other", "mapped": True, "hidden": False,
                             "focusHistoryID": 1})
    state["active"] = "0xbbb"
    calls.clear()
    result = control.focus_window(app="browser")
    assert result["ok"] is True and result["id"] == "0xbbb"
    assert ["hyprctl", "dispatch", "focuswindow", "address:0xbbb"] in calls


def test_hypr_focus_does_not_claim_unverified_focus(monkeypatch):
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xaaa"}
    _hypr_backend(monkeypatch, state)

    missing = control.focus_window(app="nonexistent-app")
    assert missing["ok"] is False and "no matching window" in missing["error"]

    state["active"] = "0xbbb"
    state["focus_works"] = False
    monkeypatch.setattr(control, "FOCUS_POLL_TIMEOUT", 0.12)
    stuck = control.focus_window(app="browser")
    assert stuck["ok"] is False and stuck["id"] == "0xaaa"
    assert "did not report" in stuck["error"]

    state["dispatch_rc"] = 1
    state["dispatch_err"] = "no such window"
    refused = control.focus_window(app="browser")
    assert refused["ok"] is False and "no such window" in refused["error"]


def test_hypr_close_waits_for_disappearance_and_reports_unclosed(monkeypatch):
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xaaa"}
    _hypr_backend(monkeypatch, state)
    result = control.close_window(app="browser")
    assert result["ok"] is True and result["via"] == "hyprland"
    assert [w["id"] for w in result["closed"]] == ["0xaaa"]
    assert state["close_calls"] == ["0xaaa"]
    assert all(w["id"] != "0xaaa" for w in control._hypr_windows())

    # A dispatch that returns 0 but the window stays open is not a close.
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xbbb",
             "close_works": False}
    _hypr_backend(monkeypatch, state)
    monkeypatch.setattr(control, "CLOSE_POLL_TIMEOUT", 0.12)
    failed = control.close_window(app="shell")
    assert failed["ok"] is False and failed["closed"] == []
    assert "did not close" in failed["error"]

    # A refused dispatch is also reported as a failure.
    state = {"clients": json.loads(json.dumps(CLIENTS)), "active": "0xbbb",
             "close_rc": 1, "close_err": "permission denied"}
    _hypr_backend(monkeypatch, state)
    refused = control.close_window(app="shell")
    assert refused["ok"] is False and "permission denied" in refused["error"]

    assert control.close_window(app="nothing")["ok"] is False
