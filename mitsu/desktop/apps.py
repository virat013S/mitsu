"""Find and launch real desktop applications.

The old launcher handed the raw phrase to ``gtk-launch``/``niri spawn``.
That fails for "google chrome" (spaces), silently fails for "chrome" when
only Chromium is installed, and still reports success because the spawn
itself exited 0. This module reads the installed ``.desktop`` entries,
matches a spoken name to a real application, and only reports success when
something was actually started.

Nothing here needs root. Paths outside the user's home are never opened by
the agent-facing helpers unless the caller passes them explicitly.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ..core.localeenv import utf8_env

# os.uname() is Unix-only; importing this module on Windows used to crash
# before the app even started.
SYS = "windows" if os.name == "nt" else (
    "darwin" if sys.platform == "darwin" else "linux")

# How long to wait for an opener (xdg-open) to fail before assuming it has
# become the GUI app. xdg-open execs the app in place on most desktops, so its
# process stays alive as long as the file manager or browser window does. A
# synchronous wait used to hit its 10s timeout and report failure while the
# folder was already on screen.
OPENER_GRACE = 0.6

# Windows has no .desktop files, so a short shell-name map is the practical
# equivalent of the aliases below. ShellExecute resolves these through App
# Paths (calc, notepad, msedge, ...).
WIN_ALIASES = {
    "calculator": "calc",
    "calc": "calc",
    "notepad": "notepad",
    "paint": "mspaint",
    "file explorer": "explorer",
    "explorer": "explorer",
    "command prompt": "cmd",
    "cmd": "cmd",
    "powershell": "powershell",
    "terminal": "wt",
    "task manager": "taskmgr",
    "settings": "ms-settings:",
    "control panel": "control",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
}

# Common spoken names → desktop ids / names / executable names.
# The first entry that exists wins. "default" means the configured browser.
ALIASES: dict[str, list[str]] = {
    "chrome": ["google-chrome", "chromium", "brave-browser", "brave"],
    "google chrome": ["google-chrome", "chromium", "brave-browser", "brave"],
    "browser": ["default"],
    "web browser": ["default"],
    "vscode": ["code", "code-oss", "codium"],
    "vs code": ["code", "code-oss", "codium"],
    "visual studio code": ["code", "code-oss", "codium"],
    "code": ["code", "code-oss", "codium"],
    "terminal": ["alacritty", "kitty", "foot", "konsole", "gnome-terminal"],
    "console": ["alacritty", "kitty", "foot", "konsole", "gnome-terminal"],
    "files": ["org.gnome.Nautilus", "nautilus", "org.kde.dolphin", "dolphin", "thunar"],
    "file manager": ["org.gnome.Nautilus", "nautilus", "org.kde.dolphin", "dolphin", "thunar"],
    "settings": ["systemsettings", "gnome-control-center", "gnome-settings"],
    "control panel": ["systemsettings", "gnome-control-center"],
    "calculator": ["gnome-calculator", "kcalc", "galculator"],
    "calc": ["gnome-calculator", "kcalc", "galculator"],
    "text editor": ["org.gnome.TextEditor", "gedit", "kate", "code", "code-oss"],
    "editor": ["org.gnome.TextEditor", "gedit", "kate", "code", "code-oss"],
    "music": ["spotify", "spotify-launcher", "rhythmbox"],
    "mail": ["thunderbird", "org.gnome.Evolution"],
    "photos": ["org.gnome.Loupe", "eog", "gwenview"],
    "videos": ["vlc", "mpv"],
    "discord": ["discord"],
    "steam": ["steam"],
    "notes": ["org.gnome.Notes", "gnome-notes", "joplin"],
}

# Website shortcuts for "open youtube" (apps always win over sites).
SITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chat.openai.com",
    "maps": "https://maps.google.com",
    "reddit": "https://www.reddit.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "wikipedia": "https://www.wikipedia.org",
    "spotify web": "https://open.spotify.com",
    "netflix": "https://www.netflix.com",
    "drive": "https://drive.google.com",
    "calendar": "https://calendar.google.com",
    # AI tools people open by name; "Google AI Studio" is the common one.
    "ai studio": "https://aistudio.google.com",
    "google ai studio": "https://aistudio.google.com",
    "google ai studios": "https://aistudio.google.com",
    "aistudio": "https://aistudio.google.com",
    "gemini": "https://gemini.google.com",
    "claude": "https://claude.ai",
    "perplexity": "https://www.perplexity.ai",
    "hugging face": "https://huggingface.co",
    "huggingface": "https://huggingface.co",
    "openai": "https://openai.com",
    "notion": "https://www.notion.so",
    "figma": "https://www.figma.com",
    "canva": "https://www.canva.com",
    "discord": "https://discord.com/app",
    "slack": "https://app.slack.com",
    "whatsapp": "https://web.whatsapp.com",
    "telegram": "https://web.telegram.org",
    "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com",
    "linkedin": "https://www.linkedin.com",
    "tiktok": "https://www.tiktok.com",
    "amazon": "https://www.amazon.com",
    "stack overflow": "https://stackoverflow.com",
    "stackoverflow": "https://stackoverflow.com",
    "hacker news": "https://news.ycombinator.com",
    "translate": "https://translate.google.com",
}

_TLDS = {
    "com", "org", "net", "io", "dev", "ai", "co", "me", "app", "xyz",
    "edu", "gov", "info", "biz", "tv", "gg", "so", "sh", "uk", "de",
    "fr", "in", "us", "ca", "au", "jp", "nl", "se", "no", "es", "it",
}


@dataclass
class AppEntry:
    id: str
    name: str
    exec: str
    path: Path
    terminal: bool = False
    nodisplay: bool = False


_CACHE: tuple[float, list[AppEntry]] | None = None
_CACHE_TTL = 30.0


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def application_dirs() -> list[Path]:
    """Directories that hold .desktop files, in priority order."""
    override = os.environ.get("MITSU_APP_DIRS")
    if override:
        return [Path(p).expanduser() for p in override.split(os.pathsep) if p]

    home = Path.home()
    xdg_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    dirs: list[Path] = [xdg_home / "applications"]
    for d in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        if d:
            dirs.append(Path(d) / "applications")
    dirs += [
        home / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
    ]

    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        try:
            key = str(d.resolve())
        except OSError:
            continue
        if key in seen or not d.is_dir():
            continue
        seen.add(key)
        out.append(d)
    return out


def _parse_desktop(path: Path, base: Path) -> AppEntry | None:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return None

    inside = False
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line == "[Desktop Entry]":
            inside = True
            continue
        if line.startswith("[") and line.endswith("]"):
            if inside:
                break
            continue
        if not inside or not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values.setdefault(key, val)

    if values.get("Type", "Application") != "Application":
        return None
    if values.get("Hidden", "").lower() == "true":
        return None
    if not values.get("Exec"):
        return None

    name = values.get("Name[en]") or values.get("Name") or path.stem
    try:
        rel = path.relative_to(base)
    except ValueError:
        rel = Path(path.name)
    desktop_id = str(rel.with_suffix("")).replace(os.sep, "-")
    return AppEntry(
        id=desktop_id,
        name=name,
        exec=values["Exec"],
        path=path,
        terminal=values.get("Terminal", "").lower() == "true",
        nodisplay=values.get("NoDisplay", "").lower() == "true",
    )


def find_apps(refresh: bool = False) -> list[AppEntry]:
    global _CACHE
    now = time.time()
    if not refresh and _CACHE and now - _CACHE[0] < _CACHE_TTL:
        return _CACHE[1]

    found: list[AppEntry] = []
    for directory in application_dirs():
        try:
            paths = directory.rglob("*.desktop")
        except OSError:
            continue
        for path in paths:
            entry = _parse_desktop(path, directory)
            if entry is not None:
                found.append(entry)

    seen: set[str] = set()
    unique: list[AppEntry] = []
    for entry in found:
        if entry.id in seen:
            continue
        seen.add(entry.id)
        unique.append(entry)
    unique.sort(key=lambda e: (e.nodisplay, e.name.lower()))
    _CACHE = (now, unique)
    return unique


def refresh() -> None:
    global _CACHE
    _CACHE = None


def _exec_name(entry: AppEntry) -> str:
    try:
        argv = shlex.split(entry.exec)
    except ValueError:
        return ""
    return Path(argv[0]).name if argv else ""


def _matches(entry: AppEntry, needle: str) -> bool:
    want = normalize(needle)
    if not want:
        return False
    fields = {normalize(entry.id), normalize(entry.name), normalize(_exec_name(entry))}
    return want in fields or any(f.startswith(want + " ") for f in fields)


def _score(entry: AppEntry, query: str) -> int:
    q = normalize(query)
    if not q:
        return 0
    fields = [normalize(entry.id), normalize(entry.name), normalize(_exec_name(entry))]
    if q in fields:
        return 100
    if any(f.startswith(q + " ") for f in fields):
        return 90
    if any(f.startswith(q) for f in fields):
        return 80
    if any(q in f for f in fields):
        return 60
    tokens = q.split()
    haystack = " ".join(fields)
    if tokens and all(token in haystack for token in tokens):
        return 50
    return 0


def _default_browser_id() -> str:
    if SYS != "linux":
        return ""
    try:
        out = subprocess.run(
            ["xdg-settings", "get", "default-web-browser"],
            capture_output=True, text=True, timeout=5,
        )
        return (out.stdout or "").strip()
    except Exception:
        return ""


def _default_browser(apps: list[AppEntry]) -> AppEntry | None:
    wanted = _default_browser_id()
    if wanted:
        stem = wanted[:-8] if wanted.endswith(".desktop") else wanted
        for entry in apps:
            if entry.id == stem or normalize(entry.id) == normalize(stem) \
                    or normalize(entry.name) == normalize(stem):
                return entry
    browser = os.environ.get("BROWSER", "").split(":")[0].strip()
    if browser:
        needle = Path(browser).name
        for entry in apps:
            if _matches(entry, needle):
                return entry
    for name in ("firefox", "chromium", "brave-browser", "google-chrome",
                 "epiphany", "falkon", "vivaldi"):
        for entry in apps:
            if _matches(entry, name):
                return entry
    return None


def _which_executable(name: str) -> str | None:
    raw = (name or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    if os.sep in raw or (os.altsep and os.altsep in raw):
        return None
    return shutil.which(raw)


def _executable_entry(exe: str) -> AppEntry:
    """A PATH-only executable runs in a terminal, never with null stdio."""
    name = Path(exe).name
    return AppEntry(id=name, name=name, exec=exe, path=Path(exe),
                    terminal=True)


def resolve(query: str) -> tuple[AppEntry | None, str, list[AppEntry]]:
    """Return (app, note, alternatives).

    ``note`` is a user-facing correction such as "Chrome isn't installed,
    so I used Chromium". ``alternatives`` are close matches to offer when
    nothing was good enough.
    """
    raw = (query or "").strip().strip("\"'")
    raw = re.sub(r"^(?:the|my|a|an)\s+", "", raw, flags=re.I).strip()
    if not raw:
        return None, "", []

    apps = find_apps()
    want = normalize(raw)

    # 1. Exact id / name / executable. Never let a fuzzy hit outrank this.
    exact = [entry for entry in apps
             if want in {normalize(entry.id), normalize(entry.name),
                         normalize(_exec_name(entry))}]
    if exact:
        # A real name match beats an app that merely runs the same binary:
        # "Konsole" must not resolve to an entry whose Exec is `konsole`.
        def rank(entry: AppEntry) -> int:
            if normalize(entry.name) == want:
                return 0
            if normalize(entry.id) == want:
                return 1
            return 2

        exact.sort(key=lambda e: (rank(e), e.nodisplay, e.name.lower()))
        return exact[0], "", exact[1:6]

    scored = [(score, entry) for entry in apps if (score := _score(entry, raw))]
    scored.sort(key=lambda pair: (-pair[0], pair[1].nodisplay, pair[1].name.lower()))

    # 2. Spoken aliases. "chrome" must resolve to a real browser, not any
    #    desktop entry whose name happens to contain the word.
    alias = ALIASES.get(want)
    if alias:
        for wanted in alias:
            if wanted == "default":
                entry = _default_browser(apps)
                if entry is not None:
                    return entry, "", []
                continue
            matches = [entry for entry in apps if _matches(entry, wanted)]
            if matches:
                matches.sort(key=lambda e: (e.nodisplay, e.name.lower()))
                best = matches[0]
                note = ""
                if want in ("chrome", "google chrome") \
                        and not _matches(best, "google-chrome"):
                    note = "Google Chrome isn't installed, so I used the closest browser."
                return best, note, matches[1:4]
        # The alias is known but none of its targets exist. Be honest
        # instead of falling through to an unrelated fuzzy match.
        return None, f"I couldn't find a {raw} app.", [entry for _, entry in scored[:5]]

    # 2b. A real executable on PATH beats a weak substring match against an
    # unrelated desktop entry ("git" must not open BoxBuddy because its app id
    # contains "github"). Strong name-prefix desktop matches still win, so
    # "open brave" keeps opening the Brave browser instead of /usr/bin/brave.
    exe = _which_executable(raw)
    if exe and (not scored or scored[0][0] < 80):
        return _executable_entry(exe), "", [entry for _, entry in scored[:5]]

    # 3. Fuzzy name match.
    if scored and scored[0][0] >= 50:
        best = scored[0][1]
        return best, "", [entry for _, entry in scored[1:6]]

    stripped = re.sub(r"^(?:the|my|a|an)\s+", "", raw, flags=re.I).strip()
    if stripped and stripped.lower() != raw.lower():
        return resolve(stripped)

    if exe:
        return _executable_entry(exe), "", []

    suggestions = [entry for score, entry in scored[:6]]
    return None, "", suggestions


def suggest(query: str, limit: int = 5) -> list[str]:
    entry, _, alternatives = resolve(query)
    names: list[str] = []
    if entry is not None:
        names.append(entry.name)
    for alt in alternatives:
        if alt.name not in names:
            names.append(alt.name)
    return names[:limit]


def looks_like_url(value: str) -> str | None:
    raw = (value or "").strip().strip("<>\"'")
    if not raw:
        return None
    if re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.I) or raw.lower().startswith("mailto:"):
        return raw
    if raw.startswith("www."):
        return "https://" + raw
    if " " not in raw and "." in raw:
        host = raw.split("/", 1)[0]
        tld = host.rsplit(".", 1)[-1].lower()
        if tld in _TLDS:
            return "https://" + raw
    return None


def site_url(value: str) -> str | None:
    return SITES.get(normalize(value))


def resolve_path(value: str, bases: list[Path] | None = None) -> Path | None:
    raw = os.path.expanduser((value or "").strip().strip("\"'"))
    if not raw:
        return None
    bases = [b.expanduser() for b in (bases or [])]
    candidates: list[Path] = []
    if raw.startswith(("/", "~", "./", "../")):
        candidates.append(Path(raw))
    else:
        candidates += [base / raw for base in bases]
        candidates += [
            Path.cwd() / raw,
            Path.home() / raw,
            Path.home() / "Desktop" / raw,
            Path.home() / "Documents" / raw,
            Path.home() / "Downloads" / raw,
        ]

    for path in candidates:
        try:
            if path.exists():
                return path
        except OSError:
            continue

    # case-insensitive sibling match (notes.md vs Notes.md)
    if not raw.startswith(("/", "~")):
        for base in [*bases, Path.cwd(), Path.home(), Path.home() / "Desktop",
                     Path.home() / "Documents", Path.home() / "Downloads"]:
            try:
                if not base.is_dir():
                    continue
                for child in base.iterdir():
                    if child.name.lower() == raw.lower():
                        return child
            except OSError:
                continue
    return None


def _has_display() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def _desktop_spawn(command: list[str],
                   env: dict[str, str] | None = None) -> dict:
    """Spawn through the running compositor when the server has no display."""
    child_env = utf8_env() if env is None else env
    command = list(command)
    # hyprctl/niri spawn inside the compositor session, whose environment
    # may still carry a broken locale; pass UTF-8 overrides through env(1).
    env_bin = shutil.which("env") or next(
        (p for p in ("/usr/bin/env", "/bin/env") if os.path.isfile(p)), None)
    if env_bin:
        overrides = [
            f"{key}={child_env[key]}"
            for key in ("LANG", "LC_ALL", "LC_CTYPE")
            if child_env.get(key) and child_env.get(key) != os.environ.get(key)
        ]
        if overrides:
            command = [env_bin, *overrides, *command]
    if shutil.which("niri") and os.environ.get("NIRI_SOCKET"):
        argv = ["niri", "msg", "action", "spawn", "--", *command]
    elif shutil.which("hyprctl") and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        argv = ["hyprctl", "dispatch", "exec", "--", *command]
    else:
        return {"ok": False, "error": "no graphical session (DISPLAY/WAYLAND_DISPLAY missing)"}
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except Exception as exc:
        return {"ok": False, "error": f"compositor launch failed: {exc}"}
    out = ((cp.stdout or "") + (cp.stderr or "")).strip()
    if cp.returncode != 0 or "error" in out.lower():
        return {"ok": False, "error": out or f"compositor launch failed ({cp.returncode})"}
    return {"ok": True, "via": "niri spawn" if argv[0] == "niri" else "hyprctl exec"}


def _spawn(argv: list[str], env: dict[str, str] | None = None) -> dict:
    if not argv:
        return {"ok": False, "error": "nothing to run"}
    child_env = utf8_env() if env is None else env
    if not _has_display():
        return _desktop_spawn(argv, env=child_env)
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
    except FileNotFoundError:
        return {"ok": False, "error": f"{argv[0]} is not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "via": "spawn", "pid": proc.pid}


def _terminal_commands(argv: list[str]) -> list[tuple[str, list[str]]]:
    """Candidate (terminal name, argv) commands that run ``argv`` in a terminal.

    ``$TERMINAL`` wins, then the freedesktop default-terminal helper
    (``xdg-terminal-exec``), then common terminal emulators. Each candidate
    uses its own argument syntax; callers try them in order so a broken
    default helper falls through to an emulator that actually opens.
    """
    if not argv:
        return []
    candidates: list[tuple[str, str, list[str]]] = []
    override = (os.environ.get("TERMINAL") or "").strip()
    if override:
        try:
            parts = shlex.split(override)
        except ValueError:
            parts = [override]
        if parts:
            head = parts[0]
            if os.path.isabs(head):
                exe = head if (os.path.isfile(head) and os.access(head, os.X_OK)) else None
            else:
                exe = shutil.which(head)
            if exe:
                candidates.append((exe, Path(exe).name, parts[1:]))
    for name in ("xdg-terminal-exec", "alacritty", "kitty", "foot",
                 "konsole", "gnome-terminal", "kgx", "ptyxis", "xterm"):
        exe = shutil.which(name)
        if exe:
            candidates.append((exe, name, []))

    out: list[tuple[str, list[str]]] = []
    seen: set[tuple[str, ...]] = set()
    for exe, base, extra in candidates:
        base = base.lower()
        if base in ("alacritty", "konsole", "xterm"):
            cmd = [exe, *extra, "-e", *argv]
        elif base in ("gnome-terminal", "kgx", "ptyxis",
                      "xdg-terminal-exec"):
            cmd = [exe, *extra, "--", *argv]
        else:
            # kitty, foot and unknown $TERMINAL values take the command
            # directly (kitty btop, foot btop); extra flags go before it.
            cmd = [exe, *extra, *argv]
        key = tuple(cmd)
        if key not in seen:
            seen.add(key)
            out.append((base, cmd))
    return out


def _terminal_wrap(argv: list[str]) -> list[str] | None:
    """Return the first command that wraps ``argv`` in a terminal, if any."""
    commands = _terminal_commands(argv)
    return commands[0][1] if commands else None


def _launch_in_terminal(argv: list[str], target: str) -> dict:
    """Open ``argv`` in a real terminal window and verify it stayed up."""
    if SYS != "linux":
        return _spawn(argv)
    commands = _terminal_commands(argv)
    if not commands:
        return {"ok": False,
                "error": "no terminal emulator is installed to run it"}
    errors: list[str] = []
    for name, cmd in commands:
        if _has_display():
            result = _run_opener(cmd, target, via="terminal")
        else:
            result = _desktop_spawn(cmd)
        if result.get("ok"):
            result["terminal"] = name
            return result
        errors.append(f"{name}: {result.get('error') or 'failed'}")
    return {"ok": False,
            "error": "could not start a terminal (" + "; ".join(errors[:3]) + ")"}


def _exec_argv(entry: AppEntry) -> list[str]:
    try:
        argv = shlex.split(entry.exec)
    except ValueError:
        return []
    cleaned: list[str] = []
    for token in argv:
        token = re.sub(r"%[a-zA-Z]", "", token)
        if token:
            cleaned.append(token)
    if not cleaned:
        return []
    if not (shutil.which(cleaned[0]) or os.path.isabs(cleaned[0])):
        return []
    return cleaned


def _launch_entry(entry: AppEntry) -> dict:
    if SYS == "darwin":
        for args in (["open", "-a", entry.name], ["open", str(entry.path)]):
            try:
                cp = subprocess.run(args, capture_output=True, text=True, timeout=10)
                if cp.returncode == 0:
                    return {"ok": True, "via": "open -a", "resolved": entry.name}
            except Exception:
                continue
        return {"ok": False, "error": f"macOS could not launch {entry.name}"}

    if SYS == "windows":
        try:
            os.startfile(str(entry.path))  # type: ignore[attr-defined]
            return {"ok": True, "via": "startfile", "resolved": entry.name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    gtk_launch = shutil.which("gtk-launch")

    # Terminal apps (btop, nvim, yazi, vim, ...) must run inside a real
    # terminal. Never trust gtk-launch's Terminal=true handoff: a broken
    # default terminal can exit 0 without opening a window. Try the
    # available terminal emulators directly and report their real errors.
    if entry.terminal:
        argv = _exec_argv(entry)
        if not argv:
            return {"ok": False, "resolved": entry.name,
                    "error": f"{entry.name} has no runnable Exec line"}
        result = _launch_in_terminal(argv, entry.name)
        result["resolved"] = entry.name
        result["id"] = entry.id
        if not result.get("ok"):
            result["error"] = (f"could not open {entry.name} in a terminal: "
                               f"{result.get('error') or 'launcher failed'}")
        return result

    # Linux: gtk-launch knows how to handle DBusActivatable and desktop-file
    # IDs. It also returns a real exit status.
    if gtk_launch:
        if _has_display():
            result = _run_opener([gtk_launch, entry.id], entry.name,
                                 via="gtk-launch")
            if result.get("ok"):
                result["resolved"] = entry.name
                result["id"] = entry.id
                return result
        else:
            spawned = _desktop_spawn(["gtk-launch", entry.id])
            if spawned.get("ok"):
                spawned["resolved"] = entry.name
                return spawned

    argv = _exec_argv(entry)
    if not argv:
        return {"ok": False, "error": f"{entry.name} has no runnable Exec line"}
    result = _spawn(argv)
    result["resolved"] = entry.name
    return result


def _run_opener(argv: list[str], target: str,
                via: str = "xdg-open", env: dict[str, str] | None = None) -> dict:
    """Start a desktop opener without waiting for the GUI app to close.

    ``xdg-open`` does not fork-and-return for a file, folder, or URL on most
    Linux desktops: its shell script ``exec``s the registered application, so
    the opener process lives for as long as the window does. ``gtk-launch``
    also passes its stdio to the app it starts, so a pipe-based wait blocks
    until the window closes. Give an immediate failure a short grace period,
    then treat a still-running opener as the real app. The child also gets a
    UTF-8 locale when the server's inherited one is not usable (terminal
    emulators and TUI apps fail to start under e.g. ``LANG=en_IN``).
    """
    child_env = utf8_env() if env is None else env
    try:
        with tempfile.TemporaryFile() as errf:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errf,
                start_new_session=True,
                env=child_env,
            )
            try:
                code = proc.wait(timeout=OPENER_GRACE)
            except subprocess.TimeoutExpired:
                # It handed off to (or became) the GUI app; reap it in the
                # background instead of leaving a zombie.
                threading.Thread(target=proc.wait, daemon=True).start()
                return {"ok": True, "via": via, "resolved": target,
                        "pid": proc.pid}
            errf.seek(0)
            error = errf.read().decode(errors="replace").strip()
    except FileNotFoundError:
        return {"ok": False, "error": f"{argv[0]} is not installed"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if code != 0:
        return {"ok": False, "error": error or f"could not open {target}"}
    # The opener exited cleanly after handing the target to an already-running
    # app (common when the browser is open); that is a real success.
    return {"ok": True, "via": via, "resolved": target}


def _open_url(url: str) -> dict:
    try:
        if SYS == "darwin":
            cp = subprocess.run(["open", url], capture_output=True, text=True, timeout=10)
        elif SYS == "windows":
            os.startfile(url)  # type: ignore[attr-defined]
            return {"ok": True, "via": "startfile", "resolved": url}
        else:
            opener = shutil.which("xdg-open")
            if opener is None:
                return {"ok": False, "error": "xdg-open is not installed"}
            if not _has_display():
                res = _desktop_spawn([opener, url])
                res["resolved"] = url
                return res
            return _run_opener([opener, url], url)
        if cp.returncode != 0:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False, "error": err or f"could not open {url}"}
        return {"ok": True, "via": "xdg-open", "resolved": url}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _open_path(path: Path) -> dict:
    if SYS == "linux":
        opener = shutil.which("xdg-open")
        if opener is None:
            return {"ok": False, "error": "xdg-open is not installed"}
        if not _has_display():
            res = _desktop_spawn([opener, str(path)])
            res["resolved"] = str(path)
            return res
        return _run_opener([opener, str(path)], str(path))
    try:
        if SYS == "darwin":
            cp = subprocess.run(["open", str(path)], capture_output=True, text=True, timeout=10)
        elif SYS == "windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return {"ok": True, "via": "startfile", "resolved": str(path)}
        else:
            cp = subprocess.run([opener, str(path)], capture_output=True, text=True, timeout=10)
        if cp.returncode != 0:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False, "error": err or f"could not open {path}"}
        return {"ok": True, "via": "xdg-open", "resolved": str(path)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def launch(target: str, bases: list[Path] | None = None) -> dict:
    """Launch an app, file, folder, or URL. Never claims a fake success."""
    raw = (target or "").strip().strip("\"'")
    if not raw:
        return {"ok": False, "error": "no target"}

    url = looks_like_url(raw)
    if url:
        return _open_url(url)

    path = resolve_path(raw, bases=bases)
    if path is not None:
        return _open_path(path)

    entry, note, alternatives = resolve(raw)
    if entry is not None:
        result = _launch_entry(entry)
        if note:
            result["note"] = note
        if alternatives:
            result["alternatives"] = [alt.name for alt in alternatives]
        return result

    site = site_url(raw)
    if site:
        return _open_url(site)

    # A bare domain we did not recognise: let xdg-open try it only when it
    # looks like a hostname, never for a random sentence.
    if " " not in raw and "." in raw and not raw.startswith(("/", "~", ".")):
        return _open_url("https://" + raw)

    # Windows and macOS launch apps by shell name, not by .desktop entry.
    if SYS == "windows":
        wanted = WIN_ALIASES.get(raw.lower(), raw)
        try:
            os.startfile(wanted)  # type: ignore[attr-defined]
            return {"ok": True, "via": "startfile", "resolved": raw}
        except OSError as exc:
            return {"ok": False,
                    "error": f"I couldn't open {raw!r}: {exc}"}
    if SYS == "darwin":
        try:
            cp = subprocess.run(["open", "-a", raw], capture_output=True,
                                text=True, timeout=10)
            if cp.returncode == 0:
                return {"ok": True, "via": "open -a", "resolved": raw}
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False,
                    "error": err or f"macOS could not open {raw!r}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    return {
        "ok": False,
        "error": f"I couldn't find an app called {raw!r}.",
        "suggestions": [entry.name for entry in alternatives][:5],
    }


def launch_with(app_query: str, file_path: str) -> dict:
    """Open a file in a named app instead of its default handler."""
    raw_app = (app_query or "").strip().strip("\"'")
    path = Path(os.path.expanduser((file_path or "").strip().strip("\"'")))
    if not raw_app:
        return {"ok": False, "error": "no app named"}
    if not path.exists():
        return {"ok": False, "error": f"{path} doesn't exist"}
    entry, note, alternatives = resolve(raw_app)
    if entry is None:
        return {"ok": False,
                "error": f"I couldn't find an app called {raw_app!r}.",
                "suggestions": [item.name for item in alternatives][:5]}

    if SYS == "darwin":
        try:
            cp = subprocess.run(["open", "-a", entry.name, str(path)],
                                capture_output=True, text=True, timeout=10)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if cp.returncode != 0:
            err = ((cp.stderr or "") + (cp.stdout or "")).strip()
            return {"ok": False,
                    "error": err or f"macOS could not open {path} in {entry.name}"}
        result = {"ok": True, "via": "open -a"}
    else:
        argv = _exec_argv(entry)
        if not argv:
            return {"ok": False,
                    "error": f"{entry.name} has no runnable Exec line"}
        argv.append(str(path))
        if entry.terminal:
            result = _launch_in_terminal(argv, f"{entry.name} with {path.name}")
        else:
            result = _spawn(argv)
    result["resolved"] = f"{entry.name} with {path.name}"
    if note:
        result["note"] = note
    return result
