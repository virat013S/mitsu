"""Browser control must find a real Chromium on every supported OS.

Chrome is not on PATH on Windows or macOS, so the old PATH-only lookup found
nothing there and the browser action failed with a Playwright error that
gave the user no idea what to install.
"""
import sys

import pytest

from mitsu.browser import control


def test_find_browser_windows_program_files(monkeypatch, tmp_path):
    exe = tmp_path.joinpath("Google", "Chrome", "Application", "chrome.exe")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert control.find_browser() == str(exe)


def test_find_browser_windows_local_appdata(monkeypatch, tmp_path):
    exe = tmp_path.joinpath("BraveSoftware", "Brave-Browser", "Application",
                            "brave.exe")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("PROGRAMFILES", raising=False)
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert control.find_browser() == str(exe)


def test_find_browser_windows_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    assert control.find_browser() == ""


def test_find_browser_macos(monkeypatch, tmp_path):
    app = tmp_path / "Google Chrome"
    app.write_text("")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(control, "_MAC_APPS", (str(app),))
    assert control.find_browser() == str(app)


def test_find_browser_linux_uses_path(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(control.shutil, "which",
                        lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    assert control.find_browser() == "/usr/bin/chromium"


@pytest.mark.parametrize("platform,marker", [
    ("win32", "Windows NT 10.0"),
    ("darwin", "Macintosh"),
    ("linux", "X11; Linux"),
])
def test_user_agent_matches_platform(monkeypatch, platform, marker):
    monkeypatch.setattr(sys, "platform", platform)
    ua = control._user_agent()
    assert marker in ua
    assert "Chrome/" in ua
