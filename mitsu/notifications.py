"""Intelligent notifications: OS toast + in-app feed, configurable."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

_feed: list[dict] = []


def _powershell_toast(title: str, body: str) -> None:
    """Windows 10+ toast. PowerShell is present on every supported build."""
    def esc(value: str) -> str:
        return (value or "").replace("'", "''")

    script = (
        "[Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::"
        "GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::"
        "ToastText02);"
        "$x = $t.GetElementsByTagName('text');"
        f"$x.Item(0).AppendChild($t.CreateTextNode('{esc(title)}')) > $null;"
        f"$x.Item(1).AppendChild($t.CreateTextNode('{esc(body)}')) > $null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier('Mitsu').Show("
        "[Windows.UI.Notifications.ToastNotification]::new($t))"
    )
    subprocess.Popen(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL)


def _os_toast(title: str, body: str) -> None:
    """Show a real desktop toast. Kept separate so tests can replace it."""
    try:
        if sys.platform == "win32":
            _powershell_toast(title, body)
        elif sys.platform == "darwin" and shutil.which("osascript"):
            subprocess.Popen(["osascript", "-e",
                              f'display notification "{body}" with title "{title}"'])
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", title, body])
    except Exception:
        pass


def _os_toast_enabled() -> bool:
    """Tests and quiet runs must never pop a real notification."""
    if os.environ.get("MITSU_NO_NOTIFY", "").strip().lower() in {
            "1", "true", "yes", "on"}:
        return False
    # pytest sets this for every test. A stray toast during a test run looks
    # like the app sending garbage to the desktop, so suppress it here too.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def notify(title: str, body: str, *, os_toast: bool | None = None) -> dict:
    item = {"ts": time.time(), "title": title, "body": body}
    _feed.append(item)
    _feed[:] = _feed[-100:]
    if os_toast is None:
        os_toast = _os_toast_enabled()
    if os_toast:
        _os_toast(title, body)
    return item


def feed(limit: int = 50) -> list[dict]:
    return _feed[-limit:]
