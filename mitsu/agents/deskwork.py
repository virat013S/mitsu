"""General local-work tool loop for the action layer.

Used for diagnosis/fix-it requests and "do it yourself" follow-ups that the
narrow deterministic handlers do not cover. The first check is a safe,
approval-gated diagnostic command; its real output is fed back to the user's
configured model so it can choose the next command or write/edit a file.
Every side-effecting step still needs a one-click approval; if the model is
unavailable the loop falls back to a bounded diagnostic plan and an honest
summary of what the commands actually showed.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import shlex
import time
from pathlib import Path

from ..permissions import policy
from ..providers.base import ChatMessage
from ..providers.registry import get_provider

MAX_STEPS = 8
MAX_READS = 12
MAX_CMD_CHARS = 3000
CLOUD_TIMEOUT = 14.0
LOCAL_TIMEOUT = 50.0

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
             "dist", "build", ".next", ".cache"}

# ---------------------------------------------------------------------------
# subjects + diagnostic plans (all read-only unless noted)
# ---------------------------------------------------------------------------

SUBJECT_RULES: list[tuple[str, re.Pattern]] = [
    ("bluetooth", re.compile(
        r"\b(?:blue\s*tooth|bluetooth|bluez|earbuds?|ear\s*phones?|earphones?|"
        r"airpods?|pair(?:ed|ing)?)\b|\bwith\s+my\s+ear\b|\bear\b", re.I)),
    ("wifi", re.compile(
        r"\b(?:wi-?fi|wireless|internet|network(?:ing)?|ethernet|online|"
        r"nmcli|dns|router)\b", re.I)),
    ("audio", re.compile(
        r"\b(?:audio|sound|speaker|volume|pipewire|pulseaudio|pactl|wpctl|"
        r"mute|microphone|mic|head\s*phones?|headset)\b", re.I)),
    ("camera", re.compile(
        r"\b(?:camera|webcam|v4l2|video\s*call|cheese)\b", re.I)),
    ("printer", re.compile(
        r"\b(?:printer|printing|cups|lpstat)\b", re.I)),
    ("display", re.compile(
        r"\b(?:display|monitor|screen|resolution|brightness|hdmi|wayland|"
        r"hyprland)\b", re.I)),
    ("disk", re.compile(
        r"\b(?:disk|storage|drive|ssd|nvme|partition|filesystem|disk\s*space)\b",
        re.I)),
    ("performance", re.compile(
        r"\b(?:slow|laggy|lagging|freez(?:e|es|ing)|performance|cpu|ram|"
        r"memory|overheat(?:ing)?|fan|high\s+cpu)\b", re.I)),
    ("input", re.compile(
        r"\b(?:keyboard|mouse|touchpad|trackpad|trackpoint|key\s*presses?)\b",
        re.I)),
    ("packages", re.compile(
        r"\b(?:update|upgrade|package|packages|pacman|dependency|"
        r"dependencies|repo)\b", re.I)),
    ("usb", re.compile(
        r"\b(?:usb|flash\s*drive|external\s+drive|peripheral)\b", re.I)),
    ("system", re.compile(
        r"\b(?:computer|pc|laptop|system|arch|linux|desktop|machine)\b", re.I)),
]

PLANS: dict[str, list[str]] = {
    "work": [],
    "pilot": [],
    "bluetooth": [
        "rfkill list bluetooth 2>/dev/null || rfkill list",
        "systemctl status bluetooth --no-pager -l 2>&1 | head -40",
        "timeout 8s bluetoothctl show 2>&1 | head -40",
        "timeout 8s bluetoothctl devices 2>&1 | head -40",
        "timeout 8s bluetoothctl devices Connected 2>&1 | head -20",
        "wpctl status 2>&1 | head -50",
    ],
    "wifi": [
        "nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status 2>&1 | head -30",
        "nmcli radio 2>&1 | head -10",
        "ip -br addr 2>&1 | head -20",
        "ping -c 2 -W 2 1.1.1.1 2>&1 | head -12",
        "systemctl status NetworkManager --no-pager -l 2>&1 | head -35",
        "resolvectl status 2>&1 | head -30",
    ],
    "audio": [
        "wpctl status 2>&1 | head -60",
        "systemctl --user status pipewire wireplumber pipewire-pulse "
        "--no-pager -l 2>&1 | head -50",
        "pactl info 2>&1 | head -25",
        "pactl list sinks short 2>&1 | head -20",
        "pactl list sources short 2>&1 | head -20",
    ],
    "camera": [
        "ls -l /dev/video* 2>&1 | head -20",
        "v4l2-ctl --list-devices 2>&1 | head -30",
        "id 2>&1; groups 2>&1",
        "lsmod 2>/dev/null | grep -iE 'uvcvideo|videodev' | head -10 || true",
    ],
    "printer": [
        "lpstat -p -d 2>&1 | head -20",
        "systemctl status cups --no-pager -l 2>&1 | head -35",
    ],
    "display": [
        'echo "session=$XDG_SESSION_TYPE wayland=$WAYLAND_DISPLAY '
        'display=$DISPLAY"; hyprctl monitors 2>&1 | head -40',
        "xrandr --query 2>&1 | head -30 || true",
        "ls -l /sys/class/drm/ 2>&1 | head -20",
    ],
    "disk": [
        "df -h 2>&1 | head -20",
        "lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS 2>&1 | head -35",
        "journalctl -k -p warning -b --no-pager 2>&1 | tail -25",
    ],
    "performance": [
        "uptime; free -h; df -h / /home 2>&1 | head -12",
        "ps -eo pid,comm,%cpu,%mem --sort=-%cpu 2>&1 | head -12",
        "systemctl --failed --no-pager --no-legend 2>&1 | head -15",
    ],
    "input": [
        "ls -l /dev/input/ 2>&1 | head -25",
        "libinput list-devices 2>&1 | head -50",
        "dmesg 2>&1 | grep -iE 'input|hid' | tail -20",
    ],
    "packages": [
        "timeout 10s pacman -Qu 2>&1 | head -20",
        "journalctl -p err -b --no-pager 2>&1 | tail -20",
        "df -h / /boot 2>&1 | head -10",
    ],
    "usb": [
        "lsusb 2>&1 | head -30",
        "dmesg 2>&1 | tail -25",
        "lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS 2>&1 | head -30",
    ],
    "system": [
        "uptime; free -h; df -h / /home 2>&1 | head -12",
        "systemctl --failed --no-pager --no-legend 2>&1 | head -20",
        "systemctl --user --failed --no-pager --no-legend 2>&1 | head -20",
        "journalctl -p 3 -b --no-pager -n 25 2>&1 | tail -25",
    ],
}

# ---------------------------------------------------------------------------
# request detection
# ---------------------------------------------------------------------------

_LOCAL_THING = (
    r"(?:bluetooth|blue\s*tooth|wi-?fi|wireless|internet|network|audio|sound|"
    r"speaker|headphones?|earbuds?|earphones?|airpods?|headset|microphone|mic|"
    r"camera|webcam|display|monitor|screen|keyboard|mouse|touchpad|trackpad|"
    r"printer|scanner|usb|battery|charging|disk|storage|drive|graphics|gpu|"
    r"computer|laptop|pc|system|linux)"
)

_BROKEN_THING = re.compile(
    rf"\b(?:my|the|this|our)\s+(?:{_LOCAL_THING}|ear)\b[^.?!\n]{{0,30}}?"
    r"\b(?:doesn'?t|does\s+not|isn'?t|is\s+not|won'?t|will\s+not|"
    r"can'?t|cannot|stopped|failed\s+to|keeps?\s+failing\s+to|refuses?\s+to)\s+"
    r"(?:work(?:ing)?|connect(?:ing)?|pair(?:ing)?|turn(?:ing)?\s+on|"
    r"start(?:ing)?|load(?:ing)?|detect(?:ing)?|play(?:ing)?|sound(?:ing)?|"
    r"charge|charging|boot(?:ing)?|respond(?:ing)?|show(?:ing)?|"
    r"coming\s+on|switch(?:ing)?\s+on)\b",
    re.I,
)

_NOT_WORKING = re.compile(
    rf"\b(?:{_LOCAL_THING}|ear)\b[^.?!\n]{{0,24}}?\b(?:isn'?t|aren'?t|not|"
    r"won'?t)\s+(?:working|connecting|pairing|responding|loading|starting|"
    r"turning\s+on|showing\s+up)|"
    rf"\b(?:{_LOCAL_THING}|ear)\b[^.?!\n]{{0,16}}?\b(?:broken|dead|"
    r"messed\s+up|acting\s+up|unresponsive)\b|"
    rf"\b(?:{_LOCAL_THING}|ear)\b[^.?!\n]{{0,20}}?\b(?:is\s+|are\s+)?"
    r"(?:having\s+(?:a\s+)?(?:problem|issue)|giving\s+me\s+(?:a\s+)?"
    r"(?:problem|issue))\b",
    re.I,
)

_SLOW_THING = re.compile(
    rf"\b(?:{_LOCAL_THING})\b[^.?!\n]{{0,25}}?\b(?:is\s+|feels\s+|runs?\s+)?"
    r"(?:slow|laggy|lagging|freezing|freezes|overheating|hot)\b|"
    r"\b(?:slow|laggy|lagging|freezing|overheating)\s+"
    r"(?:computer|pc|laptop|system|machine)\b",
    re.I,
)

_FIX_THING = re.compile(
    r"^(?:please\s+)?(?:fix|solve|diagnose|troubleshoot|repair|debug|resolve)\s+"
    r"(?:(?:my|the|this|our)\s+)?"
    rf"(?:{_LOCAL_THING})\b",
    re.I,
)

_WHY_THING = re.compile(
    rf"\b(?:why|what(?:'s|\s+is)\s+wrong\s+with)\s+"
    rf"(?:is\s+|isn'?t\s+|doesn'?t\s+|won'?t\s+|can'?t\s+)?"
    rf"(?:my\s+|the\s+|this\s+)?(?:{_LOCAL_THING})\b",
    re.I,
)

_CHECK_THING = re.compile(
    r"\b(?:check|look\s+into|investigate|inspect|figure\s+out|"
    r"see\s+what(?:'s|\s+is)\s+wrong\s+with)\s+"
    rf"(?:why\s+|if\s+)?(?:my\s+|the\s+)?(?:{_LOCAL_THING})\b",
    re.I,
)

_LOCAL_COMMAND = re.compile(
    r"^(?:connect|pair|reconnect|disconnect)\s+(?:to\s+)?(?:my\s+|the\s+)?"
    r"(?:bluetooth|blue\s*tooth|earbuds?|earphones?|airpods?|headphones?|"
    r"headset|wifi|wi-?fi|network|printer|monitor|camera|usb)\b",
    re.I,
)

_DIY_REQUEST = re.compile(
    r"(?:"
    r"\byou\s+(?:can|could|should|must|need\s+to|have\s+to|'re\s+able\s+to|"
    r"are\s+able\s+to)\s+(?:just\s+)?(?:look(?:\s+at)?|check(?:\s+out)?|see|"
    r"try|do|fix|solve|handle|run|use|search|find|inspect|diagnose|"
    r"figure(?:\s+it)?\s+out|test|connect|open)\b[^.?!\n]{0,90}?\b"
    r"(?:yourself|yoursel[fd]|on\s+your\s+own|terminal|shell|"
    r"this\s+(?:computer|machine|system|pc|laptop))\b"
    r"|\b(?:look(?:\s+at|\s+into)?|check(?:\s+out)?|see|try|inspect|diagnose|"
    r"handle|fix|solve|do)\s+(?:it|that|this)(?:\s+out)?\s+(?:by\s+)?"
    r"(?:yourself|yoursel[fd]|on\s+your\s+own)\b"
    r"|\b(?:you|u)\s+(?:have|got)\s+(?:access\s+to\s+)?(?:a\s+|the\s+)?"
    r"(?:terminal|shell|filesystem|file\s+system)\b"
    r"|\byou(?:'ve|\s+have)\s+access\s+to\s+(?:the\s+|a\s+)?"
    r"(?:terminal|shell|filesystem|file\s+system)\b"
    r"|\b(?:use|try)\s+(?:the\s+|your\s+|a\s+)?"
    r"(?:terminal|shell|command\s*line)\b"
    r"|\byou\s+(?:do|fix|check|handle|try|run)\s+(?:it|that|this)\b"
    r"|\bjust\s+do\s+it\s+(?:yourself|by\s+yourself)\b"
    r")",
    re.I,
)

_LOCAL_HINT = re.compile(
    r"\b(?:terminal|shell|command\s*line|filesystem|file\s+system|computer|"
    r"machine|system|pc|laptop|desktop)\b", re.I)


def detect_subject(text: str) -> str | None:
    value = text or ""
    for subject, pattern in SUBJECT_RULES:
        if pattern.search(value):
            return subject
    return None


def local_problem(text: str) -> bool:
    raw = (text or "").strip()
    return any(pattern.search(raw) for pattern in (
        _BROKEN_THING, _NOT_WORKING, _SLOW_THING, _FIX_THING, _WHY_THING,
        _CHECK_THING, _LOCAL_COMMAND))


def diy_request(text: str) -> bool:
    return bool(_DIY_REQUEST.search(text or ""))


def _recent_context(mem, current: str) -> tuple[str | None, str | None]:
    if mem is None:
        return None, None
    fallback: tuple[str | None, str | None] = (None, None)
    items = getattr(mem, "short", None) or []
    for item in reversed(items[-10:]):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = (item.get("content") or "").strip()
        if not content or content == current:
            continue
        subject = detect_subject(content)
        if subject and subject != "system":
            return subject, content
        if (fallback[0] is None and subject == "system"
                and local_problem(content)):
            fallback = ("system", content)
    return fallback


_LEAD_POLITE = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|please|can\s+you|could\s+you|would\s+you|"
    r"will\s+you|i\s+need\s+you\s+to|i\s+want\s+you\s+to|go\s+ahead\s+and|"
    r"just)\s+)+",
    re.I,
)


def plan_request(text: str, mem=None) -> dict | None:
    """Return {subject, goal, context} for local work, or None for chat."""
    raw = " ".join((text or "").strip().split())
    if not raw:
        return None
    probe = _LEAD_POLITE.sub("", raw).strip() or raw
    pilot = re.match(
        r"(?:pilot(?:\s+mode)?|drive\s+(?:my\s+)?(?:computer|pc|desktop)|"
        r"control\s+(?:my\s+)?(?:computer|pc|desktop))\s*[:\-]?\s+(.+)$",
        probe, re.I)
    if pilot:
        return {"subject": "pilot", "goal": pilot.group(1)[:600], "context": ""}
    problem = local_problem(probe)
    diy = diy_request(probe)
    if not problem and not diy:
        return None
    subject = detect_subject(probe)
    context = ""
    if subject is None:
        recent_subject, recent_text = _recent_context(mem, raw)
        if recent_subject:
            subject = recent_subject
            context = recent_text or ""
    if subject is None and diy and _LOCAL_HINT.search(probe):
        subject = "system"
    if subject is None:
        return None
    goal = raw
    if diy and not problem and context:
        goal = f"{context} (follow-up: {raw})"
    return {"subject": subject, "goal": goal[:600], "context": context}


def plan_for(subject: str) -> list[str]:
    if subject in PLANS:
        return list(PLANS[subject])
    if subject in ("work", "pilot", "operative"):
        return []
    return list(PLANS["system"])


def start_state(goal: str, subject: str, provider: str, model: str,
                cwd: str) -> dict:
    return {
        "goal": (goal or "").strip()[:600],
        "subject": subject or "system",
        "provider": provider or "",
        "model": model or "",
        "cwd": cwd or str(Path.home()),
        "plan": plan_for(subject or "system"),
        "ran": [],
        "steps": 0,
        "reads": 0,
        "shown": 0,
        "started": time.time(),
    }


# ---------------------------------------------------------------------------
# tool protocol
# ---------------------------------------------------------------------------

READ_TOOLS = {"list_files", "read_file", "search_files"}
MAX_OBS_CHARS = 2400
MAX_READ_FILE = 12000
RETRY_DELAY = 0.4
STATUS_FRESH = 1800.0

DESK_TOOL_ALIASES = {
    "search": "search_files", "search_files": "search_files",
    "grep": "search_files", "rg": "search_files", "find": "search_files",
    "list": "list_files", "ls": "list_files", "list_dir": "list_files",
    "glob": "list_files",
    "read": "read_file", "cat": "read_file",
    "write": "write_file", "create_file": "write_file",
    "edit": "edit_file", "replace": "edit_file", "patch": "edit_file",
    "shell": "run_command", "bash": "run_command", "cmd": "run_command",
    "command": "run_command", "exec": "run_command",
    "terminal": "run_command",
    "done": "finish", "complete": "finish", "final": "finish",
    "stop": "finish", "answer": "finish",
    "ask_user": "ask_user", "clarify": "ask_user", "question": "ask_user",
    "ask": "ask_user", "askquestion": "ask_user",
}

DESK_SYSTEM = (
    "You are Mitsu's local troubleshooting agent running on the user's own "
    "computer. You have real, approval-gated terminal and filesystem access. "
    "Never say you are a cloud AI, never say you lack access to the machine, "
    "and never narrate an action without calling a tool.\n"
    "Reply with exactly one JSON object and no prose. Tools:\n"
    '{"tool":"run_command","args":{"command":"..."}}\n'
    '{"tool":"read_file","args":{"path":"..."}}\n'
    '{"tool":"list_files","args":{"path":"..."}}\n'
    '{"tool":"search_files","args":{"pattern":"...","path":"..."}}\n'
    '{"tool":"write_file","args":{"path":"...","content":"..."}}\n'
    '{"tool":"edit_file","args":{"path":"...","old":"...","new":"..."}}\n'
    '{"tool":"desktop_type","args":{"text":"...","app":"..."}}\n'
    '{"tool":"desktop_key","args":{"key":"ctrl+t"}}\n'
    '{"tool":"desktop_paste","args":{"app":"..."}}\n'
    '{"tool":"web_search","args":{"query":"..."}}\n'
    '{"tool":"open_url","args":{"url":"..."}}\n'
    '{"tool":"browser_text","args":{}}\n'
    '{"tool":"browser_outline","args":{}}\n'
    '{"tool":"browser_click","args":{"text":"Sign in"}}\n'
    '{"tool":"browser_type","args":{"text":"...","submit":true}}\n'
    '{"tool":"desktop_click","args":{"x":100,"y":200,"button":"left"}}\n'
    '{"tool":"look_at_screen","args":{"question":"..."}}\n'
    '{"tool":"click_by_sight","args":{"what":"the blue Sign in button"}}\n'
    '{"tool":"run_sandbox","args":{"code":"print(41+1)"}}\n'
    '{"tool":"memory_search","args":{"query":"..."}}\n'
    '{"tool":"db_query","args":{"path":"app.db","sql":"SELECT ..."}}\n'
    '{"tool":"calendar_upcoming","args":{"days":7}}\n'
    '{"tool":"http_get","args":{"url":"https://example.com"}}\n'
    '{"tool":"pdf_text","args":{"path":"doc.pdf"}}\n'
    '{"tool":"window_outline","args":{}}\n'
    '{"tool":"window_click","args":{"index":3}}\n'
    '{"tool":"window_type","args":{"index":2,"text":"hello"}}\n'
    '{"tool":"ask_user","args":{"question":"...","options":["..."],"why":"..."}}\n'
    '{"tool":"finish","args":{"summary":"..."}}\n'
    "Rules: use run_command for diagnostics and fixes. Every run_command, "
    "write_file and edit_file waits for the user's one-click approval, so "
    "propose the exact command or edit. desktop_type/desktop_key/"
    "desktop_paste/desktop_click drive the real GUI (pilot mode: type text, press keys, "
    "paste into the focused window or a named app) and likewise wait for "
    "approval one step at a time. Tool results arrive as observations; "
    "base the next step only on those observations. Prefer one small step at "
    "a time. Use ask_user only when a required choice or missing detail "
    "genuinely blocks the next safe step (for example which device to pair); "
    "the user's answer arrives as an observation and you continue. Never ask "
    "for something the observations already answered. Never claim something "
    "is fixed unless an observation shows it. If a page needs login, "
    "open it in Mitsu's own browser, use ask_user to have the user log "
    "in there, then continue yourself — never type passwords, PINs or "
    "codes for the user. "
    "When the checks are enough, call finish with a concise honest summary "
    "of what the observations actually showed and what, if anything, changed. "
    "Do not use sudo unless it is truly required."
)

_LAST: dict = {}


def _arg(args: dict, *names, default=None):
    for name in names:
        if isinstance(args, dict) and name in args and args[name] is not None:
            return args[name]
    return default


def _safe_path(raw, profile):
    from ..brain.agent import safe_path
    return safe_path(raw, profile)


def _is_secret(path) -> bool:
    from ..brain.agent import is_secret_path
    return is_secret_path(path)


def _is_blocked(cmd: str) -> bool:
    from ..brain.agent import _blocked_command
    return _blocked_command(cmd)


def _command_arg(args: dict) -> str:
    raw = _arg(args, "command", "cmd", "script", default="")
    if isinstance(raw, list):
        try:
            raw = shlex.join([str(item) for item in raw])
        except Exception:
            raw = " ".join(str(item) for item in raw)
    if isinstance(raw, dict):
        raw = raw.get("command", raw.get("cmd", ""))
    cmd = str(raw or "").strip()
    if cmd.startswith("```"):
        cmd = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", cmd)
        cmd = re.sub(r"\n?```\s*$", "", cmd).strip()
    if cmd.startswith("$ "):
        cmd = cmd[2:].strip()
    return cmd.strip()


def _bare_json_actions(text: str) -> list[dict]:
    body = (text or "").strip()
    body = re.sub(r"^```[a-zA-Z0-9_+.-]*\s*\n?", "", body)
    body = re.sub(r"\n?```\s*$", "", body).strip()
    try:
        data = json.loads(body)
    except Exception:
        return []
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return []
    if "tool" in data or "name" in data or "action" in data or "function" in data:
        return []
    if "command" in data or "cmd" in data:
        return [{"tool": "run_command", "args": {"command": _command_arg(data)}}]
    if "path" in data and "content" in data:
        return [{"tool": "write_file",
                 "args": {"path": data.get("path", ""),
                          "content": str(data.get("content", ""))}}]
    if "summary" in data or "answer" in data:
        return [{"tool": "finish",
                 "args": {"summary": str(data.get("summary", data.get("answer", "")))} }]
    return []


def parse_desk_actions(text: str) -> list[dict]:
    """Parse one or more model tool calls, tolerant of fences and aliases."""
    try:
        from .coder import parse_actions
        calls = parse_actions(text or "")
    except Exception:
        calls = []
    out: list[dict] = []
    for call in calls:
        tool = str(call.get("tool") or "")
        args = call.get("args") or {}
        if not isinstance(args, dict):
            args = {"value": args}
        if tool == "write_files":
            files = args.get("files")
            if isinstance(files, dict):
                for rel, content in files.items():
                    if isinstance(content, str):
                        out.append({"tool": "write_file",
                                    "args": {"path": str(rel), "content": content}})
            continue
        tool = DESK_TOOL_ALIASES.get(tool, tool)
        out.append({"tool": tool, "args": args})
    if not out:
        out = _bare_json_actions(text)
    return out


# ---------------------------------------------------------------------------
# loop state bookkeeping
# ---------------------------------------------------------------------------

def _add_observation(state: dict, label: str, text: str) -> None:
    from ..core.redact import redact as _redact
    body = _redact(text or "").strip()
    if len(body) > MAX_OBS_CHARS:
        body = body[:MAX_OBS_CHARS] + "\n… (clipped)"
    obs = state.setdefault("observations", [])
    obs.append({"label": label, "text": body})
    if len(obs) > 12:
        del obs[:-12]


def _remember(state: dict, result: dict) -> None:
    _LAST.clear()
    _LAST.update({
        "state": copy.deepcopy(state),
        "text": result.get("text", ""),
        "at": time.time(),
    })


def clear_last() -> None:
    _LAST.clear()


def last_result() -> dict | None:
    if not _LAST:
        return None
    if time.time() - float(_LAST.get("at", 0.0)) > STATUS_FRESH:
        return None
    return copy.deepcopy(_LAST)


# ---------------------------------------------------------------------------
# read-only tools (safe, no approval needed)
# ---------------------------------------------------------------------------

def _list_entries(base: Path, depth: int = 1, limit: int = 80) -> list[str]:
    lines: list[str] = []

    def walk(folder: Path, level: int, prefix: str) -> None:
        try:
            children = sorted(folder.iterdir(),
                              key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            lines.append(f"{prefix}[error: {exc}]")
            return
        for child in children:
            if len(lines) >= limit:
                return
            if child.name in SKIP_DIRS and child.is_dir():
                continue
            lines.append(prefix + child.name + ("/" if child.is_dir() else ""))
            if child.is_dir() and level < depth:
                walk(child, level + 1, prefix + "  ")

    walk(base, 1, "")
    return lines


def _exec_read_tool(state: dict, tool: str, args: dict,
                    profile) -> tuple[str, str]:
    if tool == "list_files":
        raw = str(_arg(args, "path", "dir", "directory", default="") or "").strip()
        base = _safe_path(raw, profile) if raw else Path(state["cwd"]).expanduser()
        label = f"list_files {base}"
        if not base.exists():
            return label, f"error: {base} does not exist"
        if base.is_file():
            return label, f"{base} is a file ({base.stat().st_size} bytes)"
        try:
            depth = int(_arg(args, "depth", default=1) or 1)
        except (TypeError, ValueError):
            depth = 1
        depth = max(1, min(depth, 2))
        entries = _list_entries(base, depth)
        return label, "\n".join(entries) if entries else "(empty folder)"

    if tool == "read_file":
        raw = str(_arg(args, "path", "file", "filename", default="") or "").strip()
        if not raw:
            return "read_file", "error: missing path"
        path = _safe_path(raw, profile)
        label = f"read_file {path}"
        if not path.exists():
            return label, f"error: {path} does not exist"
        if path.is_dir():
            return label, f"error: {path} is a directory; use list_files"
        try:
            data = path.read_bytes()[:240_000]
        except OSError as exc:
            return label, f"error: couldn't read {path}: {exc}"
        if b"\x00" in data[:2000]:
            return label, f"{path} is a binary file ({path.stat().st_size} bytes)"
        text = data.decode("utf-8", "replace")
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
        try:
            max_lines = int(_arg(args, "max_lines", "lines", default=0) or 0)
        except (TypeError, ValueError):
            max_lines = 0
        if max_lines > 0:
            text = "\n".join(text.splitlines()[:max_lines])
        truncated = len(text) > MAX_READ_FILE
        if truncated:
            text = text[:MAX_READ_FILE] + "\n… (truncated)"
        return label, text or "(empty file)"

    if tool == "search_files":
        pattern = str(_arg(args, "pattern", "query", "regex", "text",
                           default="") or "").strip()
        if not pattern:
            return "search_files", "error: missing pattern"
        try:
            rx = re.compile(pattern, re.I)
        except re.error as exc:
            return f"search_files {pattern!r}", f"error: bad regex: {exc}"
        raw = str(_arg(args, "path", "dir", "directory", default="") or "").strip()
        base = _safe_path(raw, profile) if raw else Path(state["cwd"]).expanduser()
        label = f"search_files {pattern!r} in {base}"
        if not base.exists():
            return label, f"error: {base} does not exist"
        files: list[Path] = []
        if base.is_file():
            files = [base]
        else:
            deadline = time.monotonic() + 1.6
            for root, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for name in names:
                    files.append(Path(root) / name)
                    if len(files) >= 2000 or time.monotonic() > deadline:
                        break
                if len(files) >= 2000 or time.monotonic() > deadline:
                    break
        hits: list[str] = []
        for file_path in files[:2000]:
            try:
                if _is_secret(file_path):
                    continue
                if file_path.stat().st_size > 400_000:
                    continue
                data = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:2000]:
                continue
            text = data.decode("utf-8", "replace")
            for number, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{file_path}:{number}: {line.strip()[:180]}")
                    if len(hits) >= 40:
                        break
            if len(hits) >= 40:
                break
            if time.monotonic() > deadline + 1.2:
                break
        return label, ("\n".join(hits) if hits
                       else f"No matches for /{pattern}/ under {base}")

    return tool, f"error: unknown read tool {tool!r}"


# ---------------------------------------------------------------------------
# model turn
# ---------------------------------------------------------------------------

def _build_messages(state: dict) -> list[ChatMessage]:
    system = DESK_SYSTEM
    try:
        from .optimizer import subject_hint as _subject_hint
        _hint = _subject_hint(str(state.get("subject") or ""))
        if _hint:
            system += f" {_hint}"
    except Exception:
        pass
    if state.get("subject") in ("work", "pilot", "operative"):
        system += (
            " This is a general task given as a goal, not only "
            "troubleshooting: decide the steps, tools, skills and order "
            "yourself from the request and each observation. If the goal "
            "needs a website or web app (for example creating an account "
            "or a game server), start with open_url/browser tools there "
            "and use ask_user for the login handoff — do not run system "
            "diagnostics. Do not ask "
            "the user which tool or command to run; only use ask_user "
            "when a required choice genuinely blocks safe progress.")
    messages = [
        ChatMessage(role="system", content=system),
        ChatMessage(role="user",
                    content=(f"User's request: {state['goal']}\n"
                             f"Topic: {state['subject']}\n"
                             f"Working directory: {state['cwd']}")),
    ]
    for item in (state.get("observations") or [])[-8:]:
        messages.append(ChatMessage(
            role="user",
            content=f"Observation from {item.get('label', 'tool')}:\n"
                    f"{item.get('text', '')[:1800]}"))
    messages.append(ChatMessage(
        role="user",
        content=(f"Step {state.get('steps', 0) + 1} of {MAX_STEPS}. "
                 "Reply with the single next tool call as JSON, or call "
                 "finish with a short honest summary based only on the "
                 "observations above.")))
    return messages


async def _ask_model(state: dict, profile) -> dict | None:
    p = str(state.get("provider") or getattr(profile, "default_provider", "") or "").strip()
    m = str(state.get("model") or getattr(profile, "default_model", "") or "").strip()
    if not p or not m or p == "auto" or m == "auto":
        try:
            from ..providers.registry import resolve_auto
            p, m = resolve_auto(p or None, m or None, state.get("goal", ""))
        except Exception:
            pass
    if not p or not m:
        state["model_error"] = "no provider/model configured"
        return None
    state["provider"], state["model"] = p, m
    pairs: list[tuple[str, str]] = [(p, m)]
    try:
        from . import pipeline
        for alt in pipeline._fallback_pairs(p, m):
            if not alt or not alt[0] or not alt[1] or alt in pairs:
                continue
            if alt[0] == "ollama" and p != "ollama":
                continue  # never silently fall back to local Ollama
            pairs.append((alt[0], alt[1]))
            if len(pairs) >= 3:
                break
    except Exception:
        pass
    messages = _build_messages(state)
    errors: list[str] = []
    for index, (prov, mod) in enumerate(pairs):
        tries = 2 if index == 0 else 1
        for attempt in range(tries):
            timeout = LOCAL_TIMEOUT if prov == "ollama" else CLOUD_TIMEOUT
            try:
                result = await asyncio.wait_for(
                    get_provider(prov).chat(messages, mod, max_tokens=700),
                    timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append(f"{prov}/{mod}: {str(exc)[:180]}")
                transient = False
                try:
                    from . import pipeline as _pipeline
                    transient = _pipeline._transient(exc)
                except Exception:
                    pass
                if index == 0 and attempt == 0 and transient:
                    await asyncio.sleep(RETRY_DELAY)
                    continue
                break
            text = (getattr(result, "text", "") or "").strip()
            actions = parse_desk_actions(text)
            if not actions:
                state["model_refused"] = text[:300]
                state["model_error"] = "model replied without a tool call"
                return None
            chosen = actions[0]
            if (prov, mod) != (p, m):
                state["provider"], state["model"] = prov, mod
                state["fallback_model"] = f"{prov}/{mod}"
            return chosen
    state["model_error"] = errors[-1] if errors else "model unavailable"
    return None


# ---------------------------------------------------------------------------
# approvals queued from the loop
# ---------------------------------------------------------------------------

def _queue_command(state: dict, cmd: str, profile, why: str = "") -> dict:
    from ..brain import agent as agent_layer
    clean = " ".join(cmd.split())
    short = clean[:110] + ("…" if len(clean) > 110 else "")
    if cmd in state.get("plan", []):
        summary = f"run diagnostic check `{short}`"
    else:
        summary = f"run `{short}`"
    loop = copy.deepcopy(state)
    approval = agent_layer.queue_action(
        "run_command",
        {"cmd": cmd, "cwd": state.get("cwd") or str(Path.home()), "loop": loop},
        summary, policy.CONFIRM)
    if state.get("steps", 0) == 0 and not state.get("ran"):
        text = (f"I'll start with a real check on this machine:\n\n`{cmd}`\n\n"
                "Approve it and I'll read the actual output and continue from there.")
    elif why:
        text = f"{why}\n\nCommand: `{cmd}`\n\nIt needs your approval before I run it."
    else:
        text = (f"Next check:\n\n`{cmd}`\n\n"
                "Approve it and I'll keep going from the real output.")
    return {"ok": True, "text": text, "route": "agent: desk approval",
            "activity": "Waiting for your approval…", "approval": approval}


def _write_request(state: dict, tool: str, args: dict,
                   profile) -> tuple[dict | None, str]:
    raw_path = str(_arg(args, "path", "file", "filename", default="") or "").strip()
    if not raw_path:
        return None, "error: missing path"
    try:
        path = _safe_path(raw_path, profile)
    except Exception as exc:
        return None, f"error: {exc}"
    if tool == "write_file":
        content = _arg(args, "content", "text", "data", default="")
        content = content if isinstance(content, str) else str(content)
        if path.exists() and path.is_dir():
            return None, f"error: {path} is a directory"
        qargs = {"path": str(path), "content": content, "mode": "w",
                 "loop": copy.deepcopy(state)}
        return {
            "kind": "write_file", "args": qargs,
            "summary": f"write {len(content)} chars to {path}",
        }, ""
    old = _arg(args, "old", "old_string", "find", "search", default="")
    new = _arg(args, "new", "new_string", "replace", "replace_with", default="")
    if not isinstance(old, str) or not old:
        return None, "error: edit_file needs a non-empty 'old' string"
    new = "" if new is None else str(new)
    if not path.exists() or path.is_dir():
        return None, f"error: {path} is not an existing file"
    try:
        body = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"error: couldn't read {path}: {exc}"
    if old not in body:
        return None, f"error: {old[:80]!r} was not found in {path}"
    replace_all = bool(_arg(args, "all", "replace_all", default=False))
    qargs = {"path": str(path), "old": old, "new": new,
             "all": replace_all, "loop": copy.deepcopy(state)}
    return {
        "kind": "edit_file", "args": qargs,
        "summary": f"edit {path} (replace {old[:40]!r})",
    }, ""


def _queue_desktop(state: dict, tool: str, args: dict, profile) -> dict:
    """Queue one approved GUI step (pilot mode) and pause the loop."""
    from ..brain import agent as agent_layer
    action = {"desktop_type": "type", "desktop_key": "key",
              "desktop_paste": "paste", "desktop_click": "click"}[tool]
    qargs: dict = {"action": action, "loop": copy.deepcopy(state)}
    if action == "type":
        text = str(_arg(args, "text", "value", default="") or "")
        qargs["text"] = text
        summary = f"type {text[:60]!r}"
    elif action == "click":
        qargs["x"] = int(_arg(args, "x", default=0) or 0)
        qargs["y"] = int(_arg(args, "y", default=0) or 0)
        btn = str(_arg(args, "button", default="left") or "left")
        qargs["button"] = btn
        summary = f"click at ({qargs['x']}, {qargs['y']})"
    elif action == "key":
        combo = str(_arg(args, "key", "combo", default="") or "")
        qargs["key"] = combo
        summary = f"press {combo}"
    else:
        summary = "paste the clipboard"
    app = str(_arg(args, "app", "application", default="") or "").strip()
    if app:
        qargs["app"] = app
        summary += f" into {app}"
    approval = agent_layer.queue_action(
        "desktop", qargs, summary, policy.SENSITIVE)
    return {"ok": True,
            "text": (f"Pilot step:\n\n{summary}\n\n"
                     "Approve it and I'll do it, then look at the result and "
                     "decide the next step."),
            "route": "agent: pilot approval",
            "activity": "Waiting for your approval…",
            "approval": approval}


def _queue_edit(state: dict, req: dict, profile) -> dict:
    from ..brain import agent as agent_layer
    approval = agent_layer.queue_action(
        req["kind"], req["args"], req["summary"], policy.CONFIRM)
    text = (f"I want to change a file:\n\n`{req['summary']}`\n\n"
            "Approve it and I'll apply it and verify the result.")
    return {"ok": True, "text": text, "route": "agent: desk approval",
            "activity": "Waiting for your approval…", "approval": approval}


# ---------------------------------------------------------------------------
# deterministic plan fallback + findings
# ---------------------------------------------------------------------------

def _plan_decision(state: dict) -> dict | None:
    done = {str(item.get("cmd") or "") for item in state.get("ran") or []}
    for cmd in state.get("plan") or []:
        if cmd not in done:
            return {"tool": "run_command", "args": {"command": cmd}}
    return None


def _wants_fix(goal: str) -> bool:
    return bool(re.search(
        r"\b(?:fix|solve|repair|resolve|troubleshoot|debug|unblock|reconnect|"
        r"connect|enable|turn\s+on)\b|doesn'?t\s+work|does\s+not\s+work|"
        r"not\s+working|won'?t\s+(?:work|connect|pair)|"
        r"can'?t\s+(?:connect|pair|get\s+\S+\s+to\s+work)",
        goal or "", re.I))


def _ran_outputs(state: dict) -> str:
    return "\n".join(str(item.get("output") or "")
                     for item in state.get("ran") or [])


def _bluetooth_blocked(output: str, kind: str) -> bool:
    """True only when *Bluetooth* itself is blocked (not Wi-Fi nearby)."""
    blocks = re.split(r"(?m)^(?=\d+:\s*[^:\n]+:\s*)", output or "")
    pattern = re.compile(rf"(?i){kind}\s*blocked:\s*yes")
    for block in blocks:
        if re.search(r"(?i)bluetooth|hci\d|bluez", block) and pattern.search(block):
            return True
    return False


def _findings(state: dict) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        if line not in seen:
            seen.add(line)
            out.append(line)

    for entry in state.get("ran") or []:
        cmd = str(entry.get("cmd") or "")
        low_cmd = cmd.lower()
        output = str(entry.get("output") or "")
        low = output.lower()
        if _bluetooth_blocked(output, "soft"):
            add("rfkill shows Bluetooth is soft-blocked in software.")
        if _bluetooth_blocked(output, "hard"):
            add("rfkill shows a hardware block (switch/BIOS) is active.")
        if "powered: no" in low and "bluetoothctl" in low_cmd:
            add("The Bluetooth controller is powered off.")
        if "no default controller available" in low:
            add("BlueZ reports no Bluetooth controller is available.")
        if "bluetooth" in low_cmd and re.search(r"Active:\s*(?:failed|inactive)",
                                                output, re.I):
            add("The Bluetooth service is not running (inactive/failed).")
        if "bluetooth" in low_cmd and ("could not be found" in low
                                       or "not-found" in low):
            add("The bluetooth systemd service was not found.")
        if ("bluetoothctl devices connected" in low_cmd and "not found" not in low
                and not re.search(r"(?im)^\s*Device\s+\S+", output)):
            add("No Bluetooth device is currently connected.")
        if ("bluetoothctl devices" in low_cmd
                and "connected" not in low_cmd
                and "not found" not in low
                and not re.search(r"(?im)^\s*Device\s+\S+", output)):
            add("No paired Bluetooth devices are listed.")
        if "/dev/video" in low_cmd and ("no such file" in low
                                        or output.strip().startswith("total 0")):
            add("No camera device (/dev/video*) was found.")
        match = re.search(r"([\w.+/-]+): command not found", output)
        if match:
            add(f"`{match.group(1)}` is not installed, so that check could not run.")
        if entry.get("rc") not in (0, None) and not output.strip():
            first = cmd.split()[0] if cmd.split() else "the command"
            add(f"`{first}` exited with code {entry.get('rc')} and printed nothing.")
    return out


def _suggested_fix(state: dict) -> dict | None:
    entries = state.get("ran") or []
    for entry in entries:
        if _bluetooth_blocked(str(entry.get("output") or ""), "soft"):
            return {"cmd": "rfkill unblock bluetooth",
                    "why": "rfkill shows Bluetooth is soft-blocked."}
    for entry in entries:
        cmd = str(entry.get("cmd") or "").lower()
        output = str(entry.get("output") or "")
        if ("bluetoothctl" in cmd and "show" in cmd
                and re.search(r"powered:\s*no", output, re.I)):
            return {"cmd": "bluetoothctl power on",
                    "why": "the Bluetooth controller is powered off."}
    return None


def _evidence_lines(state: dict) -> list[str]:
    lines: list[str] = []
    for entry in (state.get("ran") or [])[-8:]:
        cmd = " ".join(str(entry.get("cmd") or "").split())
        rc = entry.get("rc")
        head = f"- `{cmd}` (exit {rc})" if rc is not None else f"- `{cmd}`"
        output = " ".join(str(entry.get("output") or "").split())
        if output:
            if len(output) > 260:
                output = output[:260] + "…"
            head += f": {output}"
        else:
            head += ": (no output)"
        lines.append(head)
    return lines


def _final_result(state: dict, summary: str = "") -> dict:
    state["finished"] = True
    ran = state.get("ran") or []
    changes = state.get("changes") or []
    findings = _findings(state)
    evidence = _evidence_lines(state)
    body = (summary or state.get("model_summary") or "").strip()
    parts: list[str] = []
    if body:
        parts.append(body)
        if not changes:
            parts.append("No changes were made — those were read-only checks.")
    else:
        if not ran and not changes:
            parts.append("I couldn't run any checks yet, so I have nothing "
                         "real to report.")
        else:
            count = len(ran)
            parts.append(f"I ran {count} real diagnostic check"
                         f"{'s' if count != 1 else ''} on your "
                         f"{state.get('subject') or 'system'}. Here's what "
                         "the actual output showed:")
            if findings:
                parts.append("\n".join(f"- {line}" for line in findings))
            elif ran:
                parts.append("Nothing obvious stood out in the raw output.")
            if not changes:
                parts.append("No changes were made — those were read-only checks.")
    if evidence:
        parts.append("What I ran:\n" + "\n".join(evidence))
    if changes:
        lines = []
        for change in changes:
            status = "succeeded" if change.get("ok") else "failed"
            lines.append(f"- `{change.get('detail')}` — {status}")
        parts.append("Changes I made:\n" + "\n".join(lines))
    if not changes:
        fix = _suggested_fix(state)
        if fix and not state.get("fix_queued"):
            parts.append(f"Next step I can take with your approval: "
                         f"`{fix['cmd']}` ({fix['why']})")
    text = "\n\n".join(part for part in parts if part).strip()
    result = {"ok": True, "text": text, "route": "agent: desk work",
              "activity": "Finished the checks."}
    _remember(state, result)
    _record_trace(state, text)
    return result


def _record_trace(state: dict, text: str) -> None:
    """Append one JSONL trace line per finished loop (local, best-effort)."""
    try:
        import json as _json
        from ..core.paths import data_dir as _data_dir
        folder = _data_dir() / "traces"
        folder.mkdir(parents=True, exist_ok=True)
        tools = [str(o.get("label") or "").split(" ")[0]
                 for o in (state.get("observations") or [])]
        line = {"ts": time.time(), "subject": state.get("subject"),
                "goal": str(state.get("goal") or "")[:200],
                "steps": state.get("steps", 0), "tools": tools,
                "summary": str(text or "")[:300]}
        with (folder / "deskwork.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps(line) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# loop driver
# ---------------------------------------------------------------------------

def _mouse_pos():
    try:
        import subprocess as _sp
        out = _sp.run(["xdotool", "getmouselocation"], capture_output=True,
                      text=True, timeout=3).stdout
        vals = {}
        for part in out.split():
            if ":" in part:
                k, v = part.split(":", 1)
                vals[k.strip()] = int(v)
        return (vals["x"], vals["y"])
    except Exception:
        return None


async def _advance(state: dict, profile) -> dict:
    while state.get("steps", 0) < MAX_STEPS:
        if state.get("subject") == "pilot":
            try:
                from ..core.paths import data_dir as _dd_stop
                _stop_file = _dd_stop() / "pilot_stop"
                if _stop_file.exists():
                    _stop_file.unlink()
                    return {"ok": True,
                            "text": "Pilot stopped from the Mitsu UI — "
                                    "you have control again.",
                            "route": "agent: pilot stopped",
                            "activity": "Pilot stopped (UI)."}
            except Exception:
                pass
            pos = _mouse_pos()
            prev = state.get("pilot_mouse")
            if pos is not None and prev is not None and (
                    abs(pos[0] - prev[0]) > 40 or abs(pos[1] - prev[1]) > 40):
                return {"ok": True,
                        "text": "Pilot stopped because you moved the mouse "
                                "— you have control again.",
                        "route": "agent: pilot stopped",
                        "activity": "Pilot stopped (mouse moved)."}
            if pos is not None:
                state["pilot_mouse"] = pos
        decision: dict | None = None
        if not state.get("model_down"):
            decision = await _ask_model(state, profile)
            if decision is None:
                state["model_down"] = True
        if decision is None:
            decision = _plan_decision(state)
            if decision is None:
                if (state.get("model_down") and not state.get("fix_queued")
                        and _wants_fix(state.get("goal", ""))):
                    fix = _suggested_fix(state)
                    if fix:
                        state["fix_queued"] = True
                        why = (f"The checks show {fix['why']} "
                               "I can apply the fix with your approval:")
                        return _queue_command(state, fix["cmd"], profile, why=why)
                return _final_result(state)
        tool = str(decision.get("tool") or "")
        args = decision.get("args") or {}
        if not isinstance(args, dict):
            args = {}

        if tool == "finish":
            summary = str(_arg(args, "summary", "message", "answer", "text",
                               default="") or "").strip()
            state["model_summary"] = summary
            return _final_result(state, summary=summary)

        if tool == "ask_user":
            question = str(_arg(args, "question", "text", "prompt", "message",
                                default="") or "").strip()
            state["steps"] = state.get("steps", 0) + 1
            if not question:
                _add_observation(state, "ask_user", "error: missing question")
                continue
            options = _arg(args, "options", "choices", default=None)
            why = str(_arg(args, "why", "context", "reason", "detail",
                           default="") or "").strip()
            from . import questions as _questions
            qpub = _questions.create_desk(
                question, options, why, state=copy.deepcopy(state),
                agent="deskwork")
            text = question
            if why:
                text = f"{why}\n\n{question}"
            return {"ok": True, "text": text, "route": "agent: desk question",
                    "activity": "Waiting for your answer…", "question": qpub}

        from . import loopguard as _guard
        verdict, reason = _guard.check(state, tool, args)
        if verdict == "block":
            state["steps"] = state.get("steps", 0) + 1
            _add_observation(
                state, tool,
                f"error: loop guard stopped this step ({reason}). "
                "Choose a different step or finish.")
            continue
        if verdict == "warn":
            _add_observation(state, tool, f"warning: {reason}")

        if tool == "look_at_screen":
            state["steps"] = state.get("steps", 0) + 1
            question = str(_arg(args, "question", "prompt", "what", default="")
                           or "What is on the screen right now? "
                              "Describe the visible apps, windows and important text.")
            try:
                from ..desktop import see as _see
                res = await _see.describe(
                    question, str(state.get("provider") or ""),
                    str(state.get("model") or ""))
                _add_observation(state, "look_at_screen",
                                 str(res.get("text") or res)[:2500])
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool == "click_by_sight":
            state["steps"] = state.get("steps", 0) + 1
            what = str(_arg(args, "what", "target", "text", default="") or "").strip()
            if not what:
                _add_observation(state, tool, "error: missing what to click")
                continue
            try:
                import base64 as _b64
                import io as _io
                import json as _json
                from PIL import Image as _Image
                from ..desktop import see as _see
                shot = _see.capture_b64()
                with _Image.open(_io.BytesIO(_b64.b64decode(shot))) as im:
                    width, height = im.size
                prompt = (
                    f"Find this UI element: {what}. Reply with ONLY a JSON "
                    "object {\"x\":<0..1>,\"y\":<0..1>} giving its center "
                    "as fractions of image width and height.")
                res = await _see.describe_images(
                    [shot], prompt, str(state.get("provider") or ""),
                    str(state.get("model") or ""))
                raw = str(res.get("text") or "")
                start, end = raw.find("{"), raw.rfind("}")
                coords = _json.loads(raw[start:end + 1]) if start >= 0 else {}
                fx = max(0.0, min(1.0, float(coords.get("x"))))
                fy = max(0.0, min(1.0, float(coords.get("y"))))
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
                continue
            return _queue_desktop(
                state, "desktop_click",
                {"x": int(fx * width), "y": int(fy * height),
                 "button": str(_arg(args, "button", default="left") or "left")},
                profile)

        if tool == "run_sandbox":
            state["steps"] = state.get("steps", 0) + 1
            from . import sandbox as _sandbox
            code = str(_arg(args, "code", "script", default="") or "")
            if not code.strip():
                _add_observation(state, tool, "error: missing code")
                continue
            try:
                timeout = int(_arg(args, "timeout", default=15) or 15)
            except (TypeError, ValueError):
                timeout = 15
            res = _sandbox.run_code(code, timeout=timeout)
            _add_observation(
                state, f"run_sandbox ({res.get('engine', '')})",
                (res.get("stdout") or "") + (res.get("stderr") or "")
                + (f"\nerror: {res.get('error')}" if res.get("error") else ""))
            continue

        if tool == "db_query":
            state["steps"] = state.get("steps", 0) + 1
            db_path = str(_arg(args, "path", "db", "database", default="") or "").strip()
            sql = str(_arg(args, "sql", "query", default="") or "").strip()
            if not db_path or not sql:
                _add_observation(state, tool, "error: missing path/sql")
                continue
            if not re.match(r"^\s*(select|with|pragma)\b", sql, re.I):
                _add_observation(state, tool,
                                 "error: db_query is read-only (SELECT/WITH/PRAGMA only)")
                continue
            try:
                import sqlite3 as _sq
                con = _sq.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    cur = con.execute(sql)
                    rows = cur.fetchmany(20)
                    cols = [d[0] for d in (cur.description or [])]
                finally:
                    con.close()
                body = (" | ".join(cols) + "\n" if cols else "") + "\n".join(
                    " | ".join(str(r[i]) for i in range(len(cols))) for r in rows)
                _add_observation(state, f"db_query {db_path}", body or "(no rows)")
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool == "calendar_upcoming":
            state["steps"] = state.get("steps", 0) + 1
            try:
                days_n = int(_arg(args, "days", default=7) or 7)
            except (TypeError, ValueError):
                days_n = 7
            lines: list[str] = []
            try:
                from ..connectors import google as _gcal
                if _gcal.status().get("connected"):
                    cal = _gcal.calendar_upcoming(days=days_n)
                    if cal.get("ok"):
                        lines = [f"{e.get('start', '')} — {e.get('summary', '')}"
                                 for e in cal.get("events") or []]
            except Exception:
                lines = []
            if not lines:
                try:
                    import datetime as _dt
                    from ..core.paths import data_dir as _dd
                    from ..brain.agent import _ics_upcoming
                    ics = _dd() / "calendar.ics"
                    if ics.exists():
                        evs = _ics_upcoming(
                            ics.read_text(encoding="utf-8", errors="replace"),
                            _dt.datetime.now(), days=days_n)
                        lines = [f"{d:%a %d %b %H:%M} — {t}" for d, t in evs]
                except Exception:
                    lines = []
            _add_observation(state, "calendar_upcoming",
                             "\n".join(lines) or "no upcoming events found")
            continue

        if tool == "http_get":
            state["steps"] = state.get("steps", 0) + 1
            url = str(_arg(args, "url", "href", default="") or "").strip()
            if not url:
                _add_observation(state, tool, "error: missing url")
                continue
            try:
                import urllib.request as _ureq
                req = _ureq.Request(url, headers={"User-Agent": "Mitsu/1.0"})
                with _ureq.urlopen(req, timeout=20) as r:
                    body = r.read(20000).decode("utf-8", "replace")
                    final = r.geturl()
                text = re.sub(r"<[^>]+>", " ", body)
                text = re.sub(r"\s+", " ", text).strip()[:4000]
                _add_observation(state, f"http_get {url[:80]}",
                                 f"final: {final}\n{text}")
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool == "pdf_text":
            state["steps"] = state.get("steps", 0) + 1
            raw_path = str(_arg(args, "path", "file", default="") or "").strip()
            if not raw_path:
                _add_observation(state, tool, "error: missing path")
                continue
            try:
                import shutil as _sh
                import subprocess as _spp
                path = _safe_path(raw_path, profile)
                pdftotext = _sh.which("pdftotext")
                if not pdftotext:
                    _add_observation(state, tool,
                                     "error: pdftotext not installed (poppler-utils)")
                    continue
                cp = _spp.run([pdftotext, str(path), "-"], capture_output=True,
                              timeout=30)
                _add_observation(state, f"pdf_text {path.name}",
                                 cp.stdout.decode("utf-8", "replace")[:6000]
                                 or "error: pdf had no extractable text")
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool == "window_outline":
            state["steps"] = state.get("steps", 0) + 1
            try:
                from ..desktop.control import window_outline as _wo
                res = _wo()
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
                continue
            if not res.get("ok"):
                _add_observation(state, tool, f"error: {res.get('error')}")
            else:
                _add_observation(state, "window_outline",
                                 "\n".join(res.get("controls") or []) or "(empty)")
            continue

        if tool in ("window_click", "window_type"):
            state["steps"] = state.get("steps", 0) + 1
            try:
                idx = int(_arg(args, "index", "n", default=0) or 0)
            except (TypeError, ValueError):
                _add_observation(state, tool, "error: index must be a number")
                continue
            qargs = {"action": "uia_click" if tool == "window_click" else "uia_type",
                     "index": idx, "loop": copy.deepcopy(state)}
            if tool == "window_type":
                qargs["text"] = str(_arg(args, "text", "value", default="") or "")
            from ..brain import agent as _agent_layer
            approval = _agent_layer.queue_action(
                "desktop", qargs,
                f"{'click' if tool == 'window_click' else 'type into'} "
                f"Windows control #{idx}", policy.SENSITIVE)
            return {"ok": True,
                    "text": "Windows GUI step needs your approval.",
                    "route": "agent: pilot approval",
                    "activity": "Waiting for your approval…",
                    "approval": approval}

        if tool == "memory_search":
            state["steps"] = state.get("steps", 0) + 1
            query = str(_arg(args, "query", "q", "search", default="") or "").strip()
            if not query:
                _add_observation(state, tool, "error: missing query")
                continue
            try:
                from ..brain.memory.index import search_documents
                hits = search_documents(
                    query, getattr(profile, "workspace_dir", "") or state.get("cwd", ""),
                    limit=5)
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
                continue
            if not hits:
                _add_observation(state, tool, f"no memory/document hits for {query!r}")
            else:
                _add_observation(state, "memory_search", "\n".join(
                    f"{h.get('title', '')} ({h.get('path', '')})"
                    + (f": {h.get('snippet', '')}" if h.get("snippet") else "")
                    for h in hits))
            continue

        if tool in ("desktop_type", "desktop_key", "desktop_paste", "desktop_click"):
            if tool == "desktop_type" and not str(
                    _arg(args, "text", "value", default="") or ""):
                state["steps"] = state.get("steps", 0) + 1
                _add_observation(state, tool, "error: missing text")
                continue
            if tool == "desktop_click":
                try:
                    int(_arg(args, "x", default=0) or 0)
                    int(_arg(args, "y", default=0) or 0)
                except (TypeError, ValueError):
                    state["steps"] = state.get("steps", 0) + 1
                    _add_observation(state, tool, "error: x/y must be numbers")
                    continue
            if tool == "desktop_key" and not str(
                    _arg(args, "key", "combo", default="") or ""):
                state["steps"] = state.get("steps", 0) + 1
                _add_observation(state, tool, "error: missing key combo")
                continue
            return _queue_desktop(state, tool, args, profile)

        if tool == "web_search":
            state["steps"] = state.get("steps", 0) + 1
            query = str(_arg(args, "query", "q", "search", default="") or "").strip()
            if not query:
                _add_observation(state, tool, "error: missing query")
                continue
            try:
                from ..research.engine import web_search as _ws
                sources = await _ws(query, limit=5)
            except Exception as exc:
                sources = []
                _add_observation(state, tool, f"error: {exc}")
                continue
            if not sources:
                _add_observation(state, tool, f"no web results for {query!r}")
            else:
                lines = [f"{i}. {src.title} — {src.url}"
                         for i, src in enumerate(sources, 1)]
                _add_observation(state, f"web_search {query!r}", "\n".join(lines))
            continue

        if tool == "browser_outline":
            state["steps"] = state.get("steps", 0) + 1
            try:
                from ..browser.control import run as _browser_run
                result = await _browser_run("outline")
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
                continue
            if not result.get("ok"):
                _add_observation(state, tool,
                                 f"error: {result.get('error') or 'outline failed'}")
                continue
            lines = [f"page: {result.get('title', '')} — {result.get('url', '')}"]
            for h in (result.get("headings") or [])[:6]:
                lines.append(f"heading: {h}")
            for c in (result.get("controls") or [])[:15]:
                lines.append(f"control: {c.get('tag', '')} {c.get('label', '')}".strip())
            for link in (result.get("links") or [])[:15]:
                lines.append(f"link: {link.get('text', '')} -> {link.get('href', '')}")
            _add_observation(state, "browser_outline", "\n".join(lines))
            continue

        if tool in ("browser_click", "browser_type"):
            state["steps"] = state.get("steps", 0) + 1
            try:
                from ..browser.control import run as _browser_run
                if tool == "browser_click":
                    target = str(_arg(args, "text", "target", "label",
                                      default="") or "").strip()
                    if not target:
                        _add_observation(state, tool, "error: missing text/target")
                        continue
                    result = await _browser_run("click", target=target)
                    _add_observation(
                        state, f"browser_click {target!r}",
                        f"clicked on {result.get('url', '')}"
                        + (f" error: {result.get('error')}" if not result.get("ok") else ""))
                else:
                    text = str(_arg(args, "text", "value", default="") or "")
                    if not text:
                        _add_observation(state, tool, "error: missing text")
                        continue
                    result = await _browser_run(
                        "panel_type", text=text,
                        enter=bool(_arg(args, "submit", "enter", default=False)))
                    _add_observation(
                        state, "browser_type",
                        f"typed into the page at {result.get('url', '')}"
                        + (f" error: {result.get('error')}" if not result.get("ok") else ""))
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool in ("open_url", "browser_text"):
            state["steps"] = state.get("steps", 0) + 1
            try:
                from ..browser.control import run as _browser_run
                if tool == "open_url":
                    url = str(_arg(args, "url", "href", default="") or "").strip()
                    if not url:
                        _add_observation(state, tool, "error: missing url")
                        continue
                    result = await _browser_run("goto", url=url)
                    _add_observation(
                        state, f"open_url {url[:80]}",
                        f"opened {result.get('url', url)}"
                        f" — {result.get('title', '')}"
                        + (f" error: {result.get('error')}" if not result.get("ok") else ""))
                else:
                    result = await _browser_run("text")
                    _add_observation(
                        state, "browser_text",
                        str(result.get("text") or result.get("error") or "")[:3000])
            except Exception as exc:
                _add_observation(state, tool, f"error: {exc}")
            continue

        if tool in READ_TOOLS:
            state["steps"] = state.get("steps", 0) + 1
            if state.get("reads", 0) >= MAX_READS:
                _add_observation(state, tool, "error: read limit reached")
                continue
            state["reads"] = state.get("reads", 0) + 1
            try:
                label, text = _exec_read_tool(state, tool, args, profile)
            except Exception as exc:
                label, text = tool, f"error: {exc}"
            _add_observation(state, label, text)
            continue

        if tool == "run_command":
            cmd = _command_arg(args)
            if not cmd:
                state["steps"] = state.get("steps", 0) + 1
                _add_observation(state, "run_command",
                                 "error: missing command")
                continue
            if _is_blocked(cmd):
                state["steps"] = state.get("steps", 0) + 1
                _add_observation(state, f"run_command `{cmd[:100]}`",
                                 "error: blocked by the destructive-command blocklist")
                continue
            return _queue_command(state, cmd, profile)

        if tool in ("write_file", "edit_file"):
            req, error = _write_request(state, tool, args, profile)
            if req is None:
                state["steps"] = state.get("steps", 0) + 1
                _add_observation(state, tool, error)
                continue
            return _queue_edit(state, req, profile)

        state["steps"] = state.get("steps", 0) + 1
        _add_observation(state, f"tool {tool or '?'}",
                         f"error: unknown tool {tool!r}; use run_command, "
                         "read_file, list_files, search_files, write_file, "
                         "edit_file, desktop_type, desktop_key, "
                         "desktop_paste, web_search, open_url, "
                         "browser_text, browser_outline, browser_click, "
                         "browser_type, desktop_click, look_at_screen, "
                         "click_by_sight, run_sandbox, memory_search, "
                         "db_query, calendar_upcoming, http_get, pdf_text, "
                         "window_outline, window_click, window_type, "
                         "or finish")
    return _final_result(state)


def _clip_cmd(cmd: str) -> str:
    clean = " ".join((cmd or "").split())
    return clean[:140]


def cancelled(state: dict, kind: str, summary: str = "") -> dict:
    """Stop a desk-work loop after the user denied the waiting approval.

    Record what really ran before the denial so a later \"done?\" / \"status\"
    stays truthful instead of falling through to a chat model.
    """
    new_state = copy.deepcopy(state or {})
    new_state["finished"] = True
    new_state["cancelled"] = True
    ran = new_state.get("ran") or []
    changes = new_state.get("changes") or []
    text = "Okay, I won't do that."
    if summary:
        text += f" I stopped before: {summary}."
    if ran:
        text += (f" Before stopping I ran {len(ran)} real check"
                 f"{'s' if len(ran) != 1 else ''}.")
    if changes:
        parts = []
        for change in changes:
            status = "succeeded" if change.get("ok") else "failed"
            parts.append(f"`{change.get('detail')}` ({status})")
        text += " Changes made before stopping: " + "; ".join(parts) + "."
    else:
        text += " No changes were made."
    result = {"ok": False, "text": text, "route": "agent: approval denied",
              "activity": "Cancelled"}
    _remember(new_state, result)
    return result


async def answer_question(state: dict, answer: str, profile) -> dict:
    """Resume a desk-work loop after the user answered ask_user."""
    new_state = copy.deepcopy(state or {})
    new_state["steps"] = new_state.get("steps", 0) + 1
    cleaned = " ".join(str(answer or "").split())[:2000]
    new_state.setdefault("answers", []).append(cleaned)
    _add_observation(new_state, "user_answer",
                     f"The user answered your question: {cleaned or '(no answer given)'}")
    return await _advance(new_state, profile)


def set_model(provider: str, model: str) -> bool:
    """Update the remembered desk-work state after a mid-task model switch."""
    if not _LAST or not isinstance(_LAST.get("state"), dict):
        return False
    state = _LAST["state"]
    if not isinstance(state, dict):
        return False
    old = f"{state.get('provider', '')}/{state.get('model', '')}"
    state["provider"], state["model"] = provider, model
    state.pop("fallback_model", None)
    obs = state.setdefault("observations", [])
    obs.append({
        "label": "model_switch",
        "text": (f"The user switched the active model to {provider}/{model}. "
                 "Continue this task with that model."),
    })
    if len(obs) > 12:
        del obs[:-12]
    _LAST["at"] = time.time()
    return True


async def continue_after(state: dict, kind: str, args: dict, result: dict,
                         profile, raw: dict | None = None) -> dict:
    """Record a real approved step's result and decide what happens next."""
    from ..brain import agent as _agent_cls  # noqa: F401  (ensures module ready)
    new_state = copy.deepcopy(state or {})
    ok = bool(result.get("ok"))
    if kind == "run_command":
        cmd = str(args.get("cmd") or "")
        rc = raw.get("rc") if isinstance(raw, dict) else None
        if isinstance(raw, dict):
            out = str(raw.get("stdout") or "").strip()
            err = str(raw.get("stderr") or "").strip()
            output = "\n".join(part for part in (
                out[:1500] if out else "",
                ("stderr:\n" + err[:800]) if err else "",
            ) if part) or "(no output)"
            obs_text = f"command: {cmd}\nrc: {rc}\n{output}"
            entry_ok = ok and rc in (0, None)
        else:
            output = str(result.get("text") or "")
            obs_text = output
            entry_ok = ok
        entry = {"cmd": cmd, "rc": rc, "ok": entry_ok,
                 "output": output[:1800], "text": str(result.get("text") or "")[:600]}
        new_state.setdefault("ran", []).append(entry)
        if cmd not in (new_state.get("plan") or []):
            new_state.setdefault("changes", []).append({
                "kind": "command", "detail": _clip_cmd(cmd), "ok": entry_ok})
        _add_observation(new_state, f"run_command `{_clip_cmd(cmd)}`", obs_text)
    else:
        path = str(args.get("path") or "")
        detail = f"{kind} {path}"
        new_state.setdefault("changes", []).append({
            "kind": kind, "detail": detail, "ok": ok})
        obs_text = str(result.get("text") or "")
        _add_observation(new_state, detail, obs_text)
    new_state["steps"] = new_state.get("steps", 0) + 1
    return await _advance(new_state, profile)


async def begin(req: dict, profile, provider_name: str | None = None,
                model: str | None = None):
    """Start a desk-work loop: queue the first real diagnostic approval."""
    from ..brain.agent import AgentReply
    clear_last()
    p = (provider_name or getattr(profile, "default_provider", "") or "").strip()
    m = (model or getattr(profile, "default_model", "") or "").strip()
    if not p or not m or p == "auto" or m == "auto":
        try:
            from ..providers.registry import resolve_auto
            p, m = resolve_auto(p or None, m or None, req.get("goal", ""))
        except Exception:
            pass
    cwd = str(Path.home())
    workspace = getattr(profile, "workspace_dir", "") or ""
    if workspace:
        try:
            candidate = Path(workspace).expanduser()
            if candidate.is_dir():
                cwd = str(candidate)
        except OSError:
            pass
    state = start_state(req.get("goal", ""), req.get("subject", "system"),
                        p, m, cwd)
    plan = state["plan"]
    first = next((cmd for cmd in plan if not _is_blocked(cmd)), "")
    if not first:
        result = _final_result(state)
        return AgentReply(result["text"], result["route"],
                          [result.get("activity", "Nothing to run.")])
    result = _queue_command(state, first, profile)
    return AgentReply(result["text"], result["route"],
                      [result.get("activity", "Waiting for your approval…")],
                      approval=result.get("approval"),
                      question=result.get("question"))


# ---------------------------------------------------------------------------
# status follow-ups ("done?", "did you do it?")
# ---------------------------------------------------------------------------

_STATUS_RE = re.compile(
    r"^(?:(?:so|well|ok(?:ay)?|and|hey)[,\s]+)?"
    r"(?:(?:is\s+it|are\s+you|did\s+you|have\s+you|you|"
    r"what(?:'s|\s+is)\s+the)\s*)?"
    r"(?:done|finished|fixed|solved|working(?:\s+now)?|do\s+it|"
    r"finish(?:\s+it)?|fix\s+(?:it|my\s+[a-z]+)|check(?:\s+it)?|"
    r"look(?:\s+at\s+it)?|status|result|find\s+anything|"
    r"what\s+did\s+you\s+find|what\s+happened)"
    r"(?:\s+(?:yet|now|already))?[?.!]*$",
    re.I,
)


def is_status_request(text: str) -> bool:
    value = " ".join((text or "").strip().split())
    return bool(value) and bool(_STATUS_RE.match(value))
