"""Real desktop launching must report the truth, not wait on GUI lifetimes.

On Linux ``xdg-open`` execs the registered application in place, so the
opener process stays alive for as long as the folder window or browser does.
The old synchronous wait hit a 10 second timeout and told the user opening a
folder failed while Nautilus was already on screen.
"""
import os
import time

import pytest

from mitsu.desktop import apps

POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix", reason="exec-based opener scripts need a POSIX shell")


def _script(tmp_path, name: str, body: str):
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


def _use_opener(monkeypatch, script):
    monkeypatch.setattr(apps, "SYS", "linux")
    monkeypatch.setattr(apps, "OPENER_GRACE", 0.25)
    monkeypatch.setattr(apps, "_has_display", lambda: True)
    monkeypatch.setattr(
        apps.shutil, "which",
        lambda name: str(script) if name == "xdg-open" else None)


@POSIX_ONLY
def test_running_folder_opener_is_success_not_a_timeout(monkeypatch, tmp_path):
    marker = tmp_path / "opened"
    target = tmp_path / "folder"
    target.mkdir()
    opener = _script(
        tmp_path, "fake-xdg-open",
        f'printf "%s" "$1" > "{marker}"\nexec sleep 30')
    _use_opener(monkeypatch, opener)

    started = time.monotonic()
    result = apps._open_path(target)
    elapsed = time.monotonic() - started
    try:
        assert result["ok"] is True, result
        assert result["via"] == "xdg-open"
        assert result["resolved"] == str(target)
        assert marker.read_text() == str(target)
        # Real GUI opener: still running after the grace period, not killed
        # and not reported as the old 10s timeout.
        assert elapsed < 2, elapsed
    finally:
        try:
            os.kill(result["pid"], 15)
        except (KeyError, ProcessLookupError):
            pass


@POSIX_ONLY
def test_running_url_opener_is_success_not_a_timeout(monkeypatch, tmp_path):
    marker = tmp_path / "opened-url"
    opener = _script(
        tmp_path, "fake-xdg-open",
        f'printf "%s" "$1" > "{marker}"\nexec sleep 30')
    _use_opener(monkeypatch, opener)

    started = time.monotonic()
    result = apps._open_url("https://example.com/a/b?q=1")
    elapsed = time.monotonic() - started
    try:
        assert result["ok"] is True, result
        assert result["resolved"] == "https://example.com/a/b?q=1"
        assert marker.read_text() == "https://example.com/a/b?q=1"
        assert elapsed < 2, elapsed
    finally:
        try:
            os.kill(result["pid"], 15)
        except (KeyError, ProcessLookupError):
            pass


@POSIX_ONLY
def test_opener_that_fails_immediately_reports_its_error(monkeypatch, tmp_path):
    opener = _script(
        tmp_path, "fake-xdg-open",
        'printf "%s" "no handler for that target" >&2\nexit 3')
    _use_opener(monkeypatch, opener)

    result = apps._open_path(tmp_path)
    assert result["ok"] is False
    assert "no handler for that target" in result["error"]


@POSIX_ONLY
def test_gtk_launch_gui_app_does_not_block_on_inherited_stdio(monkeypatch, tmp_path):
    marker = tmp_path / "launched"
    childpid = tmp_path / "childpid"
    launcher = _script(
        tmp_path, "gtk-launch",
        f'printf "%s" "$1" > "{marker}"\nsleep 20 &\necho $! > "{childpid}"\nexit 0')
    monkeypatch.setattr(apps, "SYS", "linux")
    monkeypatch.setattr(apps, "OPENER_GRACE", 0.25)
    monkeypatch.setattr(apps, "_has_display", lambda: True)
    monkeypatch.setattr(
        apps.shutil, "which",
        lambda name: str(launcher) if name == "gtk-launch" else None)

    entry = apps.AppEntry(id="org.example.Slow", name="Slow App",
                          exec="/nonexistent/slow-app",
                          path=tmp_path / "slow.desktop")

    def fail_exec_argv(entry):
        raise AssertionError("a successful gtk-launch must not spawn again")

    monkeypatch.setattr(apps, "_exec_argv", fail_exec_argv)
    started = time.monotonic()
    result = apps._launch_entry(entry)
    elapsed = time.monotonic() - started
    try:
        assert result["ok"] is True, result
        assert result["via"] == "gtk-launch"
        assert result["resolved"] == "Slow App"
        assert marker.read_text() == "org.example.Slow"
        assert elapsed < 2, elapsed
    finally:
        try:
            os.kill(int(childpid.read_text()), 15)
        except (OSError, ValueError):
            pass


@POSIX_ONLY
def test_failed_gtk_launch_falls_back_to_direct_spawn(monkeypatch, tmp_path):
    launcher = _script(
        tmp_path, "gtk-launch",
        'printf "%s" "no such application" >&2\nexit 2')
    monkeypatch.setattr(apps, "SYS", "linux")
    monkeypatch.setattr(apps, "OPENER_GRACE", 0.25)
    monkeypatch.setattr(apps, "_has_display", lambda: True)
    monkeypatch.setattr(
        apps.shutil, "which",
        lambda name: str(launcher) if name == "gtk-launch" else None)
    monkeypatch.setattr(apps, "_exec_argv", lambda entry: ["/bin/true"])
    entry = apps.AppEntry(id="org.example.Fallback", name="Fallback App",
                          exec="/bin/true", path=tmp_path / "fallback.desktop")

    result = apps._launch_entry(entry)
    assert result["ok"] is True, result
    assert result["via"] == "spawn"
    assert result["resolved"] == "Fallback App"


@POSIX_ONLY
def test_opener_that_hands_off_cleanly_is_success(monkeypatch, tmp_path):
    marker = tmp_path / "handed-off"
    opener = _script(
        tmp_path, "fake-xdg-open",
        f'printf "%s" "$1" > "{marker}"\nexit 0')
    _use_opener(monkeypatch, opener)

    result = apps._open_url("https://example.com/")
    assert result["ok"] is True, result
    assert result["resolved"] == "https://example.com/"
    assert marker.read_text() == "https://example.com/"


@POSIX_ONLY
def test_terminal_desktop_entry_wraps_in_terminal(monkeypatch, tmp_path):
    """Terminal=true desktop entries open inside a real terminal, not null stdio."""
    calls: list[list[str]] = []

    def fake_run_opener(argv, target, via="xdg-open", env=None):
        calls.append(list(argv))
        return {"ok": True, "via": via, "terminal": "alacritty", "pid": 999}

    monkeypatch.setattr(apps, "SYS", "linux")
    monkeypatch.setattr(apps, "_has_display", lambda: True)
    monkeypatch.setattr(apps, "_run_opener", fake_run_opener)
    # Only alacritty and btop are "installed"; alacritty takes `-e <cmd>`.
    def fake_which(name):
        if name == "alacritty":
            return "/usr/bin/alacritty"
        if name == "btop":
            return "/usr/bin/btop"
        return None
    monkeypatch.setattr(apps.shutil, "which", fake_which)

    entry = apps.AppEntry(id="org.example.Btop", name="btop++",
                          exec="btop", path=tmp_path / "btop.desktop",
                          terminal=True)

    result = apps._launch_entry(entry)
    assert result["ok"] is True, result
    assert result["terminal"] == "alacritty"
    # alacritty -e btop: argv ends with btop
    assert calls and calls[0][-1] == "btop" and "alacritty" in calls[0][0]


@POSIX_ONLY
def test_bare_cli_executable_marked_terminal(monkeypatch):
    """A PATH-only executable with no desktop entry runs in a terminal."""
    monkeypatch.setattr(apps, "find_apps", lambda: [])
    monkeypatch.setattr(
        apps.shutil, "which",
        lambda name: "/usr/bin/lazygit" if name == "lazygit" else None)

    entry, note, _ = apps.resolve("lazygit")
    assert entry is not None
    assert entry.terminal is True
    assert entry.exec == "/usr/bin/lazygit"
    assert note == ""


@POSIX_ONLY
def test_terminal_launch_failure_reported_honestly(monkeypatch, tmp_path):
    """When no terminal emulator exists, opening a terminal app fails honestly."""
    monkeypatch.setattr(apps, "SYS", "linux")
    monkeypatch.setattr(apps, "_has_display", lambda: True)
    # btop is installed but no terminal emulator is available.
    def fake_which(name):
        if name == "btop":
            return "/usr/bin/btop"
        return None
    monkeypatch.setattr(apps.shutil, "which", fake_which)

    entry = apps.AppEntry(id="org.example.Btop", name="btop++",
                          exec="btop", path=tmp_path / "btop.desktop",
                          terminal=True)

    result = apps._launch_entry(entry)
    assert result["ok"] is False, result
    assert "terminal" in (result.get("error") or "").lower()
    assert result.get("resolved") == "btop++"


@POSIX_ONLY
def test_external_launch_gets_utf8_env(monkeypatch, tmp_path):
    """External launches get a UTF-8 locale even when LANG=en_IN is inherited."""
    monkeypatch.setenv("LANG", "en_IN")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_CTYPE", raising=False)

    captured: dict = {}

    class FakeProc:
        pid = 123

    def fake_popen(argv, **kwargs):
        captured["argv"] = list(argv)
        captured["env"] = dict(kwargs.get("env") or {})
        return FakeProc()

    monkeypatch.setattr(apps, "_has_display", lambda: True)
    monkeypatch.setattr(apps.subprocess, "Popen", fake_popen)

    entry = apps.AppEntry(id="org.example.Btop", name="btop++",
                          exec="btop", path=tmp_path / "btop.desktop",
                          terminal=False)

    result = apps._spawn(["btop"])
    assert result["ok"] is True
    env = captured["env"]
    assert env.get("LANG") == "C.UTF-8", env
    # Existing LC_* vars, if any, are also forced to UTF-8.
    for key in ("LC_ALL", "LC_CTYPE"):
        if key in env:
            assert env[key] == "C.UTF-8", env
