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
