"""Detect fabricated terminal work in plain-chat replies.

Prompt rules alone were not enough: the configured cloud model still wrote
``*(Inspecting hardware specs...)*``, markdown bash blocks and invented
``lscpu`` / ``os-release`` output instead of using the action layer. This
module spots those patterns in a reply that did not come from a real action,
so the caller can replace the lie with an honest approval request or
admission.
"""
from __future__ import annotations

import re

_SHELL_LANGS = {
    "bash", "sh", "shell", "zsh", "fish", "ksh", "dash", "console",
    "terminal", "powershell", "pwsh", "cmd", "bat",
}

_FENCE = re.compile(
    r"```[ \t]*(?P<lang>[A-Za-z0-9_+.-]*)[^\n]*\n(?P<body>.*?)```", re.S)

# Italic/bold parenthetical stage directions, e.g. *(Inspecting specs...)*
_ACTION_WORD = (
    r"Inspecting|Running|Checking|Reading|Searching|Scanning|Opening|"
    r"Pulling|Fetching|Loading|Testing|Executing|Diagnosing|Reviewing|"
    r"Looking|Querying|Analy[sz]ing|Gathering|Collecting|Detecting|Examining"
)
_ITALIC_ASIDE = re.compile(
    rf"(?:\*\([^)\n]*?(?:(?:{_ACTION_WORD})\b|\.\.\.|…)[^)\n]{{0,140}}\)\*|"
    rf"_\([^)\n]*?(?:(?:{_ACTION_WORD})\b|\.\.\.|…)[^)\n]{{0,140}}\)_|"
    rf"\*\[[^\]\n]*?(?:(?:{_ACTION_WORD})\b|\.\.\.|…)[^\]\n]{{0,140}}\]|"
    rf"\*\*\([^)\n]*?(?:(?:{_ACTION_WORD})\b|\.\.\.|…)[^)\n]{{0,140}}\)\*\*)",
    re.I)

# A line that starts like narrated computer work and trails off with "...".
_STAGE_LINE = re.compile(
    r"(?:^|\n)\s*(?:\*|_){0,2}(?:Inspecting|Running|Checking|Reading|"
    r"Searching|Scanning|Opening|Pulling|Fetching|Loading|Testing|Executing|"
    r"Diagnosing|Reviewing|Looking\s+at|Querying|Analy[sz]ing|Gathering|"
    r"Collecting|Detecting|Examining)\b[^\n]{0,140}?(?:\.\.\.|…)"
    r"\s*(?:\*|_){0,2}(?=\n|$)", re.I)

# Sentence-leading "Running `cmd` ..." claims.
_INLINE_RUN = re.compile(
    r"(?:^|\n|[.!?]\s+)(?:Running|Executing|Invoking|Calling)\s+"
    r"`([^`\n]{1,300})`", re.I)

# Sentence-leading "Let me run `cmd`" / "I'll run `cmd`" promises.
_OFFER_RUN = re.compile(
    r"(?:^|\n|[.!?]\s+)(?:Let\s+me|I(?:'ll|\s+will))\s+(?:just\s+)?"
    r"(?:run|execute|invoke|call)\s+`([^`\n]{1,300})`", re.I)

# "Let me pull those up from your machine." — work announced as if starting.
_LET_ME = re.compile(
    r"(?:^|\n|[.!?]\s+)(?:Let\s+me|I(?:'ll|\s+will))\s+(?:just\s+)?"
    r"(?:check|look\s+(?:at|into|up)|pull|inspect|read|run|scan|fetch|grab|"
    r"search|diagnose|query|examine)\b[^\n]{0,100}?\b(?:your|system|"
    r"machine|terminal|command|specs?|files?|output|os|bluetooth|wi-?fi|"
    r"network|disk|memory|cpu|hardware)\b", re.I)

# "I ran those diagnostic commands in your terminal behind the scenes", etc.
_PAST_CLAIM = re.compile(
    r"\bI\s+(?:ran|executed|invoked|checked|inspected|scanned|queried)\b"
    r"[^.\n]{0,100}?\b(?:commands?|terminal|shell|behind\s+the\s+scenes|"
    r"system\s+files?|os-release|/proc|cpuinfo|lscpu|free\s+-h|the\s+output|"
    r"your\s+(?:system|machine|hardware|specs|os|network|bluetooth|wi-?fi|"
    r"disk|memory|cpu|gpu|files?))\b", re.I)
_PAST_INLINE = re.compile(
    r"\bI\s+(?:ran|executed|invoked)\s+`([^`\n]{1,300})`", re.I)


def _clean_command(body: str) -> str:
    lines: list[str] = []
    for line in (body or "").strip().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        stripped = re.sub(r"^(?:\$|>|❯)\s+", "", stripped)
        lines.append(stripped)
    return "\n".join(lines).strip()[:2000]


def _shell_blocks(text: str) -> list[str]:
    commands: list[str] = []
    for match in _FENCE.finditer(text or ""):
        lang = (match.group("lang") or "").strip().lower()
        if lang in _SHELL_LANGS:
            command = _clean_command(match.group("body") or "")
            if command:
                commands.append(command)
    return commands


def inspect(text: str) -> dict | None:
    """Return fabrication details for a plain-chat reply, else ``None``.

    ``command`` is the first plausible command the model claimed to run (or
    proposed as a bash block), so the caller can turn it into a real
    approval-gated action instead of showing invented output.
    """
    value = text or ""
    reasons: list[str] = []
    command = ""
    blocks = _shell_blocks(value)
    if blocks:
        reasons.append("shell code block")
        command = blocks[0]
    match = _INLINE_RUN.search(value)
    if match:
        reasons.append("inline command run claim")
        if not command:
            command = _clean_command(match.group(1))
    match = _OFFER_RUN.search(value)
    if match:
        reasons.append("promised command")
        if not command:
            command = _clean_command(match.group(1))
    match = _PAST_INLINE.search(value)
    if match:
        reasons.append("past command run claim")
        if not command:
            command = _clean_command(match.group(1))
    if _ITALIC_ASIDE.search(value):
        reasons.append("stage direction")
    if _STAGE_LINE.search(value):
        reasons.append("stage direction")
    if _LET_ME.search(value):
        reasons.append("pretended action start")
    if _PAST_CLAIM.search(value):
        reasons.append("past inspection claim")
    if not reasons:
        return None
    return {"kind": reasons[0], "reasons": reasons, "command": command}
