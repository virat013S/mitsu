"""Secure desktop control. Permission-gated; dry-run planning first.

Backends (best available, Wayland-aware):
  launch  → niri spawn / gtk-launch / xdg-open / open (mac) / start (win)
  type/key → wtype (Wayland) / xdotool (X11) / powershell (win) — optional
Everything destructive or session-wide is SENSITIVE and needs a grant token.
`plan()` never touches the system — the UI shows the plan for approval.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from ..permissions import policy

SYS = platform.system().lower()
DE = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
SESSION = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
FOCUS_POLL_TIMEOUT = 1.0
CLOSE_POLL_TIMEOUT = 1.5


def _niri_ready() -> bool:
    """True when niri is installed AND this session is actually niri."""
    if not shutil.which("niri"):
        return False
    if (os.environ.get("NIRI_SOCKET") or "").strip():
        return True
    desk = ((os.environ.get("XDG_CURRENT_DESKTOP") or "") + " "
            + (os.environ.get("XDG_SESSION_DESKTOP") or "")).lower()
    return "niri" in desk


def _hypr_ready() -> bool:
    """True when hyprctl can actually talk to a running Hyprland session."""
    if not shutil.which("hyprctl"):
        return False
    if (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip():
        return True
    desk = ((os.environ.get("XDG_CURRENT_DESKTOP") or "") + " "
            + (os.environ.get("XDG_SESSION_DESKTOP") or "")).lower()
    if "hyprland" in desk:
        return True
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        return any((runtime / "hypr").glob("*/.socket.sock"))
    except OSError:
        return False


def capabilities() -> dict:
    yd = shutil.which("ydotool")
    niri = _niri_ready()
    hypr = _hypr_ready()
    return {
        "os": SYS, "desktop": DE or "unknown", "session": SESSION or "unknown",
        "launch": True,
        "type": bool(shutil.which("wtype") or yd or shutil.which("xdotool")),
        # Windows uses System.Drawing and macOS ships screencapture, so the
        # Linux helper list is not the whole story.
        "screenshot": (os.name == "nt" or SYS == "darwin"
                       or bool(shutil.which("grim") or shutil.which("gnome-screenshot")
                               or shutil.which("scrot") or shutil.which("import"))),
        "click": bool(yd or shutil.which("xdotool")),
        "click_note": "" if yd else "click needs ydotool or xdotool (not installed)",
        "windows": niri or hypr,
        "windows_backend": "niri" if niri else "hyprland" if hypr else "",
        "workspaces": DE in ("kde", "gnome") or "niri" in DE or niri,
    }


def plan(action: str, target: str = "", **kw) -> dict:
    level = {"launch": policy.CONFIRM, "close": policy.CONFIRM,
             "windows": policy.SAFE, "screenshot": policy.CONFIRM,
             "type": policy.SENSITIVE, "key": policy.SENSITIVE,
             "click": policy.SENSITIVE}.get(action, policy.SENSITIVE)
    return {"action": action, "target": target, "level": level,
            "impact": f"{action}: {target}".strip(),
            "backend": _backend_for(action)}


def _backend_for(action: str) -> str:
    if action == "launch":
        if shutil.which("niri") and os.environ.get("NIRI_SOCKET"):
            return "niri spawn"
        return {"linux": "xdg-open/gtk-launch", "darwin": "open",
                "windows": "start"}.get(SYS, "xdg-open")
    if action in ("type", "key"):
        if shutil.which("wtype"):
            return "wtype"
        if shutil.which("ydotool"):
            return "ydotool"
        if shutil.which("xdotool"):
            return "xdotool"
        return "none"
    if action == "click":
        if shutil.which("ydotool"):
            return "ydotool"
        if shutil.which("xdotool"):
            return "xdotool"
        return "none"
    if action in ("windows", "close"):
        if _niri_ready():
            return "niri"
        if _hypr_ready():
            return "hyprland"
    return "system"


async def act(action: str, target: str = "", granted_token: str = "", **kw) -> dict:
    p = plan(action, target, **kw)
    if not granted_token or not policy.is_granted(granted_token):
        policy.log("desktop", f"{action} {target} (denied: no grant)", p["level"], granted=False)
        raise PermissionError(f"desktop {action} needs approval ({p['level']}).")
    policy.log("desktop", f"{action} {target}", p["level"])
    if action == "launch":
        return _launch(target)
    if action == "windows":
        return _windows()
    if action == "screenshot":
        return _screenshot()
    if action in ("type", "key", "click", "close"):
        return _automation_stub(action, target, **kw)
    raise ValueError(f"unknown desktop action {action}")


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    return str(value or "").strip()


def _niri_windows() -> list[dict]:
    cp = subprocess.run(["niri", "msg", "-j", "windows"], capture_output=True,
                        timeout=10)
    if cp.returncode != 0:
        raise RuntimeError(_text(cp.stderr) or "niri could not list windows")
    import json as _j
    return _j.loads(cp.stdout or "[]")


def _hypr_clients() -> list[dict]:
    cp = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True,
                        timeout=10)
    if cp.returncode != 0:
        raise RuntimeError(_text(cp.stderr) or "hyprctl could not list windows")
    import json as _j
    data = _j.loads(cp.stdout or b"[]")
    return data if isinstance(data, list) else []


def _hypr_active_address() -> str:
    try:
        cp = subprocess.run(["hyprctl", "activewindow", "-j"],
                            capture_output=True, timeout=10)
        if cp.returncode != 0:
            return ""
        import json as _j
        data = _j.loads(cp.stdout or b"{}")
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("address") or "")


def _hypr_windows() -> list[dict]:
    """Normalize Hyprland clients to the same shape as niri windows."""
    clients = _hypr_clients()
    active = _hypr_active_address()
    out: list[dict] = []
    for w in clients:
        if not isinstance(w, dict):
            continue
        if w.get("mapped") is False or w.get("hidden") is True:
            continue
        addr = str(w.get("address") or "")
        app = str(w.get("class") or w.get("initialClass") or "")
        ws = w.get("workspace") if isinstance(w.get("workspace"), dict) else {}
        focused = bool((active and addr == active)
                       or (not active and w.get("focusHistoryID") == 0))
        out.append({
            "id": addr, "title": str(w.get("title") or ""),
            "app_id": app, "is_focused": focused,
            "workspace_id": ws.get("name") or ws.get("id") or "",
            "address": addr, "pid": w.get("pid"),
        })
    return out


def _window_backend() -> str | None:
    if _niri_ready():
        return "niri"
    if _hypr_ready():
        return "hyprland"
    return None


def _windows() -> dict:
    """Read-only window list (SAFE). niri or Hyprland JSON, else clear gap."""
    backend = _window_backend()
    if backend == "niri":
        try:
            wins = _niri_windows()
            return {"ok": True, "via": "niri",
                    "windows": [{"title": w.get("title", ""), "app": w.get("app_id", ""),
                                 "workspace": w.get("workspace_id", "")} for w in wins]}
        except Exception as e:
            return {"ok": False, "error": f"niri query failed: {e}"}
    if backend == "hyprland":
        try:
            wins = _hypr_windows()
            return {"ok": True, "via": "hyprland",
                    "windows": [{"title": w.get("title", ""), "app": w.get("app_id", ""),
                                 "workspace": w.get("workspace_id", "")} for w in wins]}
        except Exception as e:
            return {"ok": False, "error": f"hyprctl query failed: {e}"}
    return {"ok": False, "error": "window listing needs niri or Hyprland "
                                  "(this compositor unsupported)"}


# Spoken app names do not always match a compositor's app_id. "browser" has
# to find brave-browser/chromium/google-chrome, and "terminal" has to find
# whichever terminal is actually running.
_APP_ALIASES = {
    "browser": ("brave-browser", "chromium", "google-chrome", "microsoft-edge",
                "firefox", "vivaldi", "opera"),
    "web browser": ("brave-browser", "chromium", "google-chrome",
                    "microsoft-edge", "firefox", "vivaldi", "opera"),
    "brave": ("brave-browser", "brave"),
    "chrome": ("google-chrome", "chrome"),
    "google chrome": ("google-chrome", "chrome"),
    "chromium": ("chromium",),
    "edge": ("microsoft-edge", "edge"),
    "microsoft edge": ("microsoft-edge", "edge"),
    "firefox": ("firefox",),
    "vivaldi": ("vivaldi",),
    "opera": ("opera",),
    "terminal": ("alacritty", "kitty", "foot", "konsole", "gnome-terminal",
                 "xterm", "wezterm"),
    "shell": ("alacritty", "kitty", "foot", "konsole", "gnome-terminal",
              "xterm", "wezterm"),
    "files": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "files"),
    "file manager": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm", "files"),
}


def _window_matches(win: dict, app: str, title: str) -> bool:
    app_id = str(win.get("app_id") or "").lower()
    win_title = str(win.get("title") or "").lower()
    needle = (app or "").strip().lower()
    title_needle = (title or "").strip().lower()
    if title_needle and title_needle in win_title:
        return True
    if not needle:
        return False
    aliases = _APP_ALIASES.get(needle, (needle,))
    return (any(alias in app_id for alias in aliases)
            or needle in win_title)


def find_windows(app: str = "", title: str = "") -> dict:
    """Return the real windows matching an app name or title."""
    backend = _window_backend()
    if backend is None:
        return {"ok": False, "supported": False,
                "error": "window lookup needs niri or Hyprland "
                         "(this compositor is unsupported)"}
    try:
        raw = _niri_windows() if backend == "niri" else _hypr_windows()
        wins = [w for w in raw if _window_matches(w, app, title)]
    except Exception as exc:
        return {"ok": False, "supported": True, "error": str(exc)}
    return {"ok": True, "supported": True, "via": backend,
            "windows": [{"id": w.get("id"), "title": w.get("title", ""),
                         "app": w.get("app_id", ""),
                         "focused": bool(w.get("is_focused"))} for w in wins]}


def focus_window(app: str = "", title: str = "") -> dict:
    """Bring a real window to the front and verify it got focus.

    Niri's scrolling layout can put a newly launched browser in an off-screen
    column. Launcher success alone is not enough: the user cannot see a page
    that is on another column. This focuses it and checks the compositor's
    answer so Mitsu never says "opened" while the window stays hidden.
    """
    if not (app or title):
        return {"ok": False, "supported": True, "error": "no window name given"}

    if _niri_ready():
        found = find_windows(app=app, title=title)
        if not found.get("ok"):
            return found
        hits = found.get("windows") or []
        if not hits:
            return {"ok": False, "supported": True,
                    "error": "no matching window is open"}
        # Prefer a title match, then the newest window. Newer window IDs are
        # issued in creation order, which picks Mitsu's fresh browser over an
        # older window of the same app.
        title_needle = (title or "").strip().lower()
        if title_needle:
            titled = [w for w in hits
                      if title_needle in str(w.get("title") or "").lower()]
            if titled:
                hits = titled
        target = max(hits, key=lambda w: int(w.get("id") or 0))
        try:
            cp = subprocess.run(["niri", "msg", "action", "focus-window",
                                 "--id", str(target["id"])],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc)}
        if cp.returncode != 0:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False, "supported": True,
                    "error": err or "niri refused to focus the window"}
        # A zero exit code is not proof. Ask niri which window is focused now,
        # so the reply cannot call a window visible that never came forward.
        import time
        deadline = time.monotonic() + FOCUS_POLL_TIMEOUT
        while time.monotonic() < deadline:
            try:
                current = next((w for w in _niri_windows()
                                if w.get("id") == target["id"]), None)
            except Exception:
                current = None
            if current is not None and current.get("is_focused"):
                return {"ok": True, "supported": True, "id": target["id"],
                        "title": current.get("title", ""),
                        "app": current.get("app_id", "")}
            time.sleep(0.05)
        return {"ok": False, "supported": True, "id": target["id"],
                "error": "the compositor did not report the window as focused"}

    if _hypr_ready():
        found = find_windows(app=app, title=title)
        if not found.get("ok"):
            return found
        hits = found.get("windows") or []
        if not hits:
            return {"ok": False, "supported": True,
                    "error": "no matching window is open"}
        target = next((w for w in hits if w.get("focused")), hits[0])
        address = str(target.get("id") or "")
        try:
            cp = subprocess.run(["hyprctl", "dispatch", "focuswindow",
                                 f"address:{address}"],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc)}
        if cp.returncode != 0:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False, "supported": True,
                    "error": err or "hyprctl refused to focus the window"}
        import time
        deadline = time.monotonic() + FOCUS_POLL_TIMEOUT
        while time.monotonic() < deadline:
            try:
                current = next((w for w in _hypr_windows()
                                if w.get("id") == address), None)
            except Exception:
                current = None
            if current is not None and current.get("is_focused"):
                return {"ok": True, "supported": True, "id": address,
                        "title": current.get("title", ""),
                        "app": current.get("app_id", ""),
                        "via": "hyprland"}
            time.sleep(0.05)
        return {"ok": False, "supported": True, "id": address,
                "error": "Hyprland did not report the window as focused"}

    if SYS == "darwin":
        if not app:
            return {"ok": False, "supported": False, "error": "app name needed"}
        try:
            cp = subprocess.run(["osascript", "-e",
                                 f'tell application "{app}" to activate'],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc)}
        if cp.returncode == 0:
            return {"ok": True, "supported": True, "app": app}
        return {"ok": False, "supported": True,
                "error": ((cp.stderr or "") + (cp.stdout or "")).strip()
                or f"macOS could not focus {app}"}

    if os.name == "nt":
        target = app or title
        script = (
            "$ws=New-Object -ComObject WScript.Shell;"
            f"if($ws.AppActivate('{target}')){{exit 0}}else{{exit 1}}"
        )
        try:
            cp = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                 "-Command", script],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc)}
        if cp.returncode == 0:
            return {"ok": True, "supported": True, "app": target}
        return {"ok": False, "supported": True,
                "error": f"Windows could not focus {target}"}

    if shutil.which("wmctrl") and title:
        try:
            cp = subprocess.run(["wmctrl", "-a", title], capture_output=True,
                                text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc)}
        if cp.returncode == 0:
            return {"ok": True, "supported": True, "title": title}
        return {"ok": False, "supported": True,
                "error": ((cp.stderr or "") + (cp.stdout or "")).strip()
                or f"wmctrl could not focus {title}"}

    return {"ok": False, "supported": False,
            "error": "window focus needs niri, wmctrl, macOS, or Windows"}


def close_window(app: str = "", title: str = "") -> dict:
    """Close real windows matching an app name. Used only after approval."""
    found = find_windows(app=app, title=title)
    if not found.get("ok"):
        return found
    hits = found.get("windows") or []
    if not hits:
        return {"ok": False, "supported": True,
                "error": "no matching window is open"}
    backend = found.get("via") or _window_backend()
    closed = []
    if backend == "hyprland":
        import time
        for win in hits:
            address = str(win.get("id") or "")
            try:
                cp = subprocess.run(["hyprctl", "dispatch", "closewindow",
                                     f"address:{address}"],
                                    capture_output=True, text=True, timeout=10)
            except Exception as exc:
                return {"ok": False, "supported": True, "error": str(exc),
                        "closed": closed}
            if cp.returncode != 0:
                continue
            deadline = time.monotonic() + CLOSE_POLL_TIMEOUT
            gone = False
            while time.monotonic() < deadline:
                try:
                    if not any(w.get("id") == address for w in _hypr_windows()):
                        gone = True
                        break
                except Exception:
                    pass
                time.sleep(0.05)
            if gone:
                closed.append(win)
        if not closed:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False, "supported": True,
                    "error": (f"Hyprland did not close the window"
                              f"{': ' + err if err else ''}"), "closed": []}
        return {"ok": True, "supported": True, "via": "hyprland",
                "closed": closed}

    for win in hits:
        try:
            cp = subprocess.run(["niri", "msg", "action", "close-window",
                                 "--id", str(win["id"])],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "supported": True, "error": str(exc),
                    "closed": closed}
        if cp.returncode == 0:
            closed.append(win)
    if not closed:
        return {"ok": False, "supported": True,
                "error": "niri refused to close the window", "closed": []}
    return {"ok": True, "supported": True, "via": "niri", "closed": closed}


def _shot_windows(out: Path):
    """Capture the whole virtual desktop (every monitor) via System.Drawing."""
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
        "$g=[System.Drawing.Graphics]::FromImage($bmp);"
        "$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size);"
        f"$bmp.Save('{out}',[System.Drawing.Imaging.ImageFormat]::Png);"
        "$g.Dispose();$bmp.Dispose()"
    )
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, timeout=30)


def _screenshot() -> dict:
    """Capture the entire desktop at native resolution.

    No downscaling and no single-window crop: "what is on my screen" has to
    see the real pixels, including a second monitor and a 4K panel. Every
    backend below captures the full virtual desktop by default.
    """
    import base64
    import tempfile
    fd, name = tempfile.mkstemp(suffix=".png", prefix="mitsu-shot-")
    os.close(fd)
    out = Path(name)
    try:
        cp = None
        if os.name == "nt":
            cp = _shot_windows(out)
        elif SYS == "darwin":
            # -x silences the shutter, -o drops the window shadow, and with
            # no -D flag screencapture writes every display into one image.
            cp = subprocess.run(["screencapture", "-x", "-o", str(out)],
                                capture_output=True, timeout=25)
        elif shutil.which("grim"):
            cp = subprocess.run(["grim", str(out)], capture_output=True, timeout=20)
        elif shutil.which("gnome-screenshot"):
            cp = subprocess.run(["gnome-screenshot", "-f", str(out)],
                                capture_output=True, timeout=20)
        elif shutil.which("scrot"):
            cp = subprocess.run(["scrot", "-o", str(out)], capture_output=True, timeout=20)
        elif shutil.which("import"):
            cp = subprocess.run(["import", "-window", "root", str(out)],
                                capture_output=True, timeout=20)
        else:
            return {"ok": False, "error": "no screenshot tool "
                                          "(grim/gnome-screenshot/scrot/import)"}
        if cp is None or cp.returncode != 0:
            return {"ok": False, "error": "screenshot tool failed (headless?)"}
        from PIL import Image
        im = Image.open(out)
        data = base64.b64encode(out.read_bytes()).decode()
        return {"ok": True, "data_url": "data:image/png;base64," + data,
                "size": im.size, "pixels": im.size[0] * im.size[1]}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass


def _launch(target: str) -> dict:
    """Resolve a spoken app name, file, folder or URL and actually start it.

    The old version handed the raw phrase to ``niri spawn``/``gtk-launch`` and
    returned ``ok`` without checking. Multi-word names failed and "chrome"
    silently did nothing. ``apps.launch`` reads the installed .desktop
    entries, reports what it really opened, and returns a clear error when
    nothing matched.
    """
    from . import apps
    return apps.launch(target)


_KEY_ALIASES = {
    "enter": "Return", "return": "Return", "esc": "Escape",
    "escape": "Escape", "tab": "Tab", "space": "space",
    "spacebar": "space", "backspace": "BackSpace", "delete": "Delete",
    "del": "Delete", "insert": "Insert", "home": "Home", "end": "End",
    "page up": "Prior", "pageup": "Prior", "page down": "Next",
    "pagedown": "Next", "up": "Up", "down": "Down", "left": "Left",
    "right": "Right", "super": "Super_L", "win": "Super_L",
    "windows": "Super_L", "cmd": "Super_L", "command": "Super_L",
    "meta": "Super_L", "logo": "Super_L", "ctrl": "Control_L",
    "control": "Control_L", "alt": "Alt_L", "option": "Alt_L",
    "shift": "Shift_L", "caps lock": "Caps_Lock", "capslock": "Caps_Lock",
    "print screen": "Print", "printscreen": "Print", "menu": "Menu",
    "pause": "Pause", "break": "Break", "/": "slash", "?": "question",
    ".": "period", ",": "comma", ";": "semicolon", "'": "apostrophe",
    "`": "grave", "-": "minus", "=": "equal", "[": "bracketleft",
    "]": "bracketright", "\\": "backslash",
}
_MODIFIER_KEYS = {
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt",
    "shift": "shift", "super": "logo", "win": "logo", "windows": "logo",
    "cmd": "logo", "command": "logo", "meta": "logo", "logo": "logo",
}


def _key_token(part: str) -> str | None:
    low = part.lower()
    if low in _KEY_ALIASES:
        return _KEY_ALIASES[low]
    if len(part) == 1:
        return part
    if re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", low):
        return low.upper()
    return None


def key_args(combo: str) -> list[str] | None:
    """Turn "ctrl+alt+t" into wtype arguments, or None when unknown."""
    raw = " ".join((combo or "").split())
    if not raw:
        return None
    low = raw.lower()
    if low in _KEY_ALIASES:
        return ["-k", _KEY_ALIASES[low]]
    if "+" in raw:
        parts = [part.strip() for part in raw.split("+") if part.strip()]
    elif " " in raw:
        parts = raw.split()
    else:
        token = _key_token(raw)
        return ["-k", token] if token else None
    mods: list[str] = []
    key = ""
    for part in parts:
        mod = _MODIFIER_KEYS.get(part.lower())
        if mod:
            mods.append(mod)
            continue
        token = _key_token(part)
        if token is None:
            return None
        key = token
    if not key:
        if not mods:
            return None
        last = mods.pop()
        key = {"ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L",
               "logo": "Super_L"}.get(last, last)
    args: list[str] = []
    for mod in mods:
        args += ["-M", mod]
    args += ["-k", key]
    for mod in reversed(mods):
        args += ["-m", mod]
    return args


def copy_text(text: str) -> dict:
    """Put text on the Wayland (or X11) clipboard."""
    commands: list[list[str]] = []
    if shutil.which("wl-copy"):
        commands.append(["wl-copy"])
    if shutil.which("xclip"):
        commands.append(["xclip", "-selection", "clipboard"])
    if shutil.which("xsel"):
        commands.append(["xsel", "--clipboard", "--input"])
    if not commands:
        return {"ok": False,
                "error": "no clipboard tool (install wl-clipboard or xclip)"}
    error = ""
    for argv in commands:
        try:
            if argv[0] == "wl-copy":
                # wl-copy forks and stays alive as the clipboard owner. With
                # captured pipes, run() would wait for the daemon and time
                # out even though the copy already succeeded.
                cp = subprocess.run(argv, input=text, text=True,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=5)
            else:
                cp = subprocess.run(argv, input=text, text=True,
                                    capture_output=True, timeout=5)
        except Exception as exc:
            error = str(exc)
            continue
        if cp.returncode == 0:
            return {"ok": True, "via": argv[0], "chars": len(text)}
        error = ((cp.stderr or "") + (cp.stdout or "")).strip()
    return {"ok": False, "error": error or "clipboard write failed"}


def paste_text() -> dict:
    """Read the current clipboard text."""
    commands: list[list[str]] = []
    if shutil.which("wl-paste"):
        commands.append(["wl-paste", "--no-newline"])
    if shutil.which("xclip"):
        commands.append(["xclip", "-selection", "clipboard", "-o"])
    if shutil.which("xsel"):
        commands.append(["xsel", "--clipboard", "--output"])
    if not commands:
        return {"ok": False,
                "error": "no clipboard tool (install wl-clipboard or xclip)"}
    error = ""
    for argv in commands:
        try:
            cp = subprocess.run(argv, capture_output=True, text=True,
                                timeout=5)
        except Exception as exc:
            error = str(exc)
            continue
        if cp.returncode == 0:
            return {"ok": True, "via": argv[0], "text": cp.stdout}
        error = ((cp.stderr or "") + (cp.stdout or "")).strip()
    return {"ok": False, "error": error or "clipboard read failed"}


def window_outline(max_depth: int = 2, limit: int = 60) -> dict:
    """Foreground-window control outline. Windows: UI Automation when
    the `uiautomation` package is present. Linux/macOS: not available
    (browser outline covers web pages there)."""
    if SYS != "windows":
        return {"ok": False,
                "error": "window outline is Windows-only; on this OS use "
                         "browser_outline for pages or look_at_screen for the desktop"}
    try:
        import uiautomation as uia
    except Exception:
        return {"ok": False,
                "error": "uiautomation package not installed (pip install uiautomation)"}
    try:
        root = uia.GetForegroundControl()
        lines: list[str] = []

        def walk(ctrl, depth):
            if len(lines) >= limit or depth > max_depth:
                return
            try:
                name = (ctrl.Name or "").strip()
                ctype = ctrl.ControlTypeName or ""
            except Exception:
                return
            if name:
                lines.append(f"{ctype}: {name[:80]}")
            try:
                for child in ctrl.GetChildren() or []:
                    walk(child, depth + 1)
            except Exception:
                return

        walk(root, 0)
        return {"ok": True, "controls": lines}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _uia_controls(limit: int = 60):
    """Foreground UIA controls as (node, label) pairs (Windows only)."""
    import uiautomation as uia
    root = uia.GetForegroundControl()
    out = []

    def walk(ctrl):
        if len(out) >= limit:
            return
        try:
            name = (ctrl.Name or "").strip()
        except Exception:
            return
        if name:
            out.append((ctrl, name))
        try:
            for child in ctrl.GetChildren() or []:
                walk(child)
        except Exception:
            return

    walk(root)
    return out


def uia_click(index: int) -> dict:
    if SYS != "windows":
        return {"ok": False, "error": "UIA click is Windows-only"}
    try:
        ctrls = _uia_controls()
        ctrl, _label = ctrls[int(index) - 1]
        ctrl.Click()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def uia_type(index: int, text: str) -> dict:
    if SYS != "windows":
        return {"ok": False, "error": "UIA type is Windows-only"}
    try:
        ctrls = _uia_controls()
        ctrl, _label = ctrls[int(index) - 1]
        ctrl.SetFocus()
        ctrl.SendKeys(text, interval=0.01)
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _automation_stub(action: str, target: str, **kw) -> dict:
    backend = _backend_for(action)
    if backend in (None, "none"):
        return {"ok": False,
                "error": "no automation backend (install wtype or xdotool); "
                         "action not taken"}
    if action == "type":
        if backend == "wtype":
            args = ["wtype", "--", target]
        elif backend == "ydotool":
            args = ["ydotool", "type", target]
        else:
            args = ["xdotool", "type", "--", target]
    elif action == "key":
        if backend == "wtype":
            key = key_args(target)
            if not key:
                return {"ok": False, "error": f"I don't know the key {target!r}."}
            args = ["wtype", *key]
        elif backend == "xdotool":
            args = ["xdotool", "key", "--", target]
        else:
            return {"ok": False,
                    "error": "key combinations need wtype or xdotool"}
    elif action == "click":
        try:
            cx = int(kw.get("x"))
            cy = int(kw.get("y"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "click needs integer x/y coordinates"}
        btn = str(kw.get("button") or "left").lower()
        if backend == "ydotool":
            move = subprocess.run(
                ["ydotool", "mousemove", "--absolute", str(cx), str(cy)],
                capture_output=True, text=True, timeout=10)
            if move.returncode != 0:
                err = ((move.stderr or "") + (move.stdout or "")).strip()
                return {"ok": False, "error": err or "ydotool mousemove failed"}
            hexbtn = {"left": "0xC0", "right": "0xC1",
                      "middle": "0xC2"}.get(btn, "0xC0")
            args = ["ydotool", "click", hexbtn]
        elif backend == "xdotool":
            xbtn = {"left": "1", "middle": "2", "right": "3"}.get(btn, "1")
            args = ["xdotool", "mousemove", str(cx), str(cy), "click", xbtn]
        else:
            return {"ok": False,
                    "error": "clicking needs ydotool or xdotool "
                             "(wtype cannot click); action not taken"}
    else:
        return {"ok": False, "error": f"unknown desktop action {action!r}"}
    try:
        cp = subprocess.run(args, capture_output=True, text=True, timeout=15)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    out = ((cp.stderr or "") + (cp.stdout or "")).strip()
    return {"ok": cp.returncode == 0, "via": backend, "rc": cp.returncode,
            "error": "" if cp.returncode == 0 else (out or "the backend failed")}
