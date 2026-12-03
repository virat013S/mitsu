"""Resolve the OS default web browser.

Mitsu used to always launch its own Chromium, even when the user's default
browser was Brave or Edge. This module asks the desktop which browser owns
``https`` and returns a real executable path, so the window that opens is the
browser the user actually uses.
"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Names that identify a Chromium-family browser. Only these can be driven by
# Playwright; Firefox and Safari are opened through the OS instead.
_CHROMIUM_HINTS = ("chrome", "chromium", "brave", "msedge", "edge",
                   "vivaldi", "opera", "yandex")

_FRIENDLY = (
    ("brave", "Brave"),
    ("msedge", "Microsoft Edge"),
    ("edge", "Microsoft Edge"),
    ("vivaldi", "Vivaldi"),
    ("opera", "Opera"),
    ("chromium", "Chromium"),
    ("chrome", "Google Chrome"),
    ("firefox", "Firefox"),
    ("safari", "Safari"),
)


def _friendly(*values: str) -> str:
    blob = " ".join(v for v in values if v).lower()
    for needle, label in _FRIENDLY:
        if needle in blob:
            return label
    return values[0] if values and values[0] else "browser"


def _is_chromium(*values: str) -> bool:
    blob = " ".join(v for v in values if v).lower()
    return any(hint in blob for hint in _CHROMIUM_HINTS)


def _exe_from_command(command: str) -> str:
    command = (command or "").strip()
    if not command:
        return ""
    if command[0] in "\"'":
        quote = command[0]
        end = command.find(quote, 1)
        if end > 0:
            return command[1:end]
    head = command.split(" ", 1)[0]
    return head.strip('"')


def _desktop_exec(desktop_id: str) -> tuple[str, str]:
    """(executable, desktop id) for a .desktop file, or ('', id)."""
    if not desktop_id:
        return "", ""
    dirs = [
        Path.home() / ".local/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
        Path.home() / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
    ]
    for directory in dirs:
        path = directory / desktop_id
        if not path.is_file():
            continue
        try:
            for line in path.read_text(errors="replace").splitlines():
                if line.startswith("Exec="):
                    exe = _exe_from_command(line[5:])
                    if exe:
                        return exe, desktop_id
        except OSError:
            continue
    return "", desktop_id


def _linux_default() -> dict:
    desktop_id = ""
    try:
        cp = subprocess.run(["xdg-settings", "get", "default-web-browser"],
                            capture_output=True, text=True, timeout=10)
        if cp.returncode == 0:
            desktop_id = (cp.stdout or "").strip()
    except Exception:
        pass
    if not desktop_id:
        for conf in (Path.home() / ".config/mimeapps.list",
                     Path.home() / ".local/share/applications/mimeapps.list"):
            try:
                for line in conf.read_text(errors="replace").splitlines():
                    if line.startswith("x-scheme-handler/https="):
                        desktop_id = line.split("=", 1)[1].split(";")[0].strip()
                        break
            except OSError:
                continue
    exe, desktop_id = _desktop_exec(desktop_id)
    if not exe:
        return {}
    resolved = shutil.which(exe) or (exe if Path(exe).is_file() else "")
    return {
        "name": _friendly(desktop_id, exe),
        "exe": resolved,
        "id": desktop_id,
        "chromium": _is_chromium(desktop_id, exe),
        "via": "xdg-settings",
    }


def _mac_default() -> dict:
    domain = "com.apple.LaunchServices/com.apple.launchservices.secure"
    try:
        cp = subprocess.run(["defaults", "export", domain, "-"],
                            capture_output=True, timeout=10)
        data = plistlib.loads(cp.stdout)
    except Exception:
        return {}
    bundle = ""
    for handler in data.get("LSHandlers", []) or []:
        if handler.get("LSHandlerURLScheme") == "https":
            bundle = (handler.get("LSHandlerRoleAll")
                      or handler.get("LSHandlerRoleViewer") or "")
            break
    if not bundle:
        return {}
    try:
        found = subprocess.run(["mdfind", f"kMDItemCFBundleIdentifier == '{bundle}'"],
                               capture_output=True, text=True, timeout=10)
        app = next((Path(line) for line in (found.stdout or "").splitlines()
                    if line.endswith(".app")), None)
    except Exception:
        app = None
    exe = ""
    if app is not None:
        try:
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            binary = info.get("CFBundleExecutable") or app.stem
            exe = str(app / "Contents/MacOS" / binary)
        except Exception:
            exe = ""
    return {
        "name": _friendly(bundle, app.name if app else ""),
        "exe": exe,
        "id": bundle,
        "chromium": _is_chromium(bundle, exe),
        "via": "LaunchServices",
    }


def _win_default() -> dict:
    try:
        import winreg
    except ImportError:
        return {}
    prog = ""
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations"
                r"\UrlAssociations\https\UserChoice") as key:
            prog = winreg.QueryValueEx(key, "ProgId")[0]
    except OSError:
        return {}
    command = ""
    for root in (winreg.HKEY_CLASSES_ROOT, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, rf"{prog}\shell\open\command") as key:
                command = winreg.QueryValueEx(key, "")[0]
                break
        except OSError:
            continue
    exe = _exe_from_command(command)
    return {
        "name": _friendly(prog, exe),
        "exe": exe,
        "id": prog,
        "chromium": _is_chromium(prog, exe),
        "via": "UserChoice",
    }


def default_browser() -> dict:
    """{'name', 'exe', 'id', 'chromium', 'via'} for the default browser.

    Returns an empty dict when the desktop cannot tell us. Callers must treat
    that as "unknown", not as "no browser installed".
    """
    try:
        if sys.platform == "win32":
            return _win_default()
        if sys.platform == "darwin":
            return _mac_default()
        return _linux_default()
    except Exception:
        return {}


_NAMED = {
    "brave": {
        "name": "Brave", "chromium": True,
        "linux": ("brave", "brave-browser", "brave-browser-stable"),
        "linux_paths": ("/opt/brave-bin/brave",),
        "mac": ("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",),
        "windows": (("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),),
    },
    "chrome": {
        "name": "Google Chrome", "chromium": True,
        "linux": ("google-chrome", "google-chrome-stable"),
        "linux_paths": ("/opt/google/chrome/chrome",),
        "mac": ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",),
        "windows": (("Google", "Chrome", "Application", "chrome.exe"),),
    },
    "chromium": {
        "name": "Chromium", "chromium": True,
        "linux": ("chromium", "chromium-browser"),
        "linux_paths": ("/usr/lib/chromium/chromium",),
        "mac": ("/Applications/Chromium.app/Contents/MacOS/Chromium",),
        "windows": (("Chromium", "Application", "chrome.exe"),),
    },
    "edge": {
        "name": "Microsoft Edge", "chromium": True,
        "linux": ("microsoft-edge", "microsoft-edge-stable"),
        "linux_paths": ("/opt/microsoft/msedge/msedge",),
        "mac": ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",),
        "windows": (("Microsoft", "Edge", "Application", "msedge.exe"),),
    },
    "firefox": {
        "name": "Firefox", "chromium": False,
        "linux": ("firefox",),
        "linux_paths": ("/usr/lib/firefox/firefox",),
        "mac": ("/Applications/Firefox.app/Contents/MacOS/firefox",),
        "windows": (("Mozilla Firefox", "firefox.exe"),),
    },
    "safari": {
        "name": "Safari", "chromium": False,
        "linux": (),
        "mac": ("/Applications/Safari.app/Contents/MacOS/Safari",),
        "windows": (),
    },
    "vivaldi": {
        "name": "Vivaldi", "chromium": True,
        "linux": ("vivaldi", "vivaldi-stable"),
        "linux_paths": ("/opt/vivaldi/vivaldi",),
        "mac": ("/Applications/Vivaldi.app/Contents/MacOS/Vivaldi",),
        "windows": (("Vivaldi", "Application", "vivaldi.exe"),),
    },
    "opera": {
        "name": "Opera", "chromium": True,
        "linux": ("opera",),
        "linux_paths": ("/usr/lib/x86_64-linux-gnu/opera/opera",),
        "mac": ("/Applications/Opera.app/Contents/MacOS/Opera",),
        "windows": (("Programs", "Opera", "opera.exe"),),
    },
}


def _canonical(name: str) -> str:
    value = re.sub(r"\s+", " ", (name or "").strip().lower())
    value = re.sub(r"\s+(?:web\s+)?browser$", "", value)
    return {
        "google chrome": "chrome",
        "microsoft edge": "edge",
        "ms edge": "edge",
        "opera gx": "opera",
    }.get(value, value)


def _named_exe(spec: dict) -> str:
    if sys.platform == "win32":
        roots = [os.environ.get("PROGRAMFILES"),
                 os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")]
        for root in roots:
            if not root:
                continue
            for tail in spec.get("windows", ()):
                candidate = Path(root).joinpath(*tail)
                if candidate.is_file():
                    return str(candidate)
        return ""

    if sys.platform == "darwin":
        for path in spec.get("mac", ()):
            if Path(path).is_file():
                return path
        return ""

    for name in spec.get("linux", ()):
        found = shutil.which(name)
        if found:
            return found
    for path in spec.get("linux_paths", ()):
        if Path(path).is_file():
            return path
    return ""


def _friendly_name(name: str) -> str:
    key = _canonical(name)
    spec = _NAMED.get(key)
    if spec:
        return spec["name"]
    return (name or "browser").strip().title()


def find_named(name: str) -> dict:
    """Resolve a spoken browser name to a real executable.

    Returns ``{'name', 'exe', 'chromium', 'note'}`` or an empty dict when the
    browser is not installed. ``chrome`` falls back to Chromium (with a note)
    because that is what most Linux users mean when Chrome is absent.
    """
    key = _canonical(name)
    if key == "chrome":
        exact = _named_exe(_NAMED["chrome"])
        if exact:
            return {"name": "Google Chrome", "exe": exact, "chromium": True}
        closest = _named_exe(_NAMED["chromium"])
        if closest:
            return {"name": "Chromium", "exe": closest, "chromium": True,
                    "note": "Chrome is not installed; using Chromium."}
        return {}
    spec = _NAMED.get(key)
    if not spec:
        return {}
    exe = _named_exe(spec)
    if not exe:
        return {}
    return {"name": spec["name"], "exe": exe,
            "chromium": bool(spec["chromium"])}


def open_named(name: str, url: str) -> dict:
    """Open ``url`` in a specific browser, not the desktop default."""
    label = _friendly_name(name)
    info = find_named(name)
    if not info:
        return {"ok": False, "name": label,
                "error": f"{label} is not installed."}
    label = info["name"]
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-a", label, url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        else:
            subprocess.Popen([info["exe"], url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True, "name": label, "note": info.get("note", "")}
    except Exception as exc:
        return {"ok": False, "name": label, "error": str(exc)}


def open_default(url: str) -> dict:
    """Open ``url`` in the OS default browser, visibly.

    Returns ``{'ok', 'name', 'error'}``. When the desktop cannot be asked for
    an executable the OS opener is used, which is exactly what a click on a
    link would do.
    """
    info = default_browser()
    name = info.get("name") or "your default browser"
    exe = info.get("exe") or ""
    try:
        if exe and Path(exe).is_file():
            subprocess.Popen([exe, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
            return {"ok": True, "name": name}
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            opener = shutil.which("xdg-open")
            if not opener:
                return {"ok": False, "name": name,
                        "error": "xdg-open is not installed"}
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True, "name": name}
    except Exception as exc:
        return {"ok": False, "name": name, "error": str(exc)}
