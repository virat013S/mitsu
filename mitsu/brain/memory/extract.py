"""Extract durable facts from ordinary conversation.

Memory used to require the literal word "remember". This module reads the
first-person statements people naturally make ("my name is ...", "I use ...",
"I'm working on ...") and turns them into compact facts. It deliberately
skips questions, commands, emotions and anything that looks like a secret.
"""
from __future__ import annotations

import re

# If the turn smells like a credential, store nothing. This is intentionally
# broad: a missed preference is harmless, a stored password is not.
_SECRET = re.compile(
    r"\b(?:password|passwd|passcode|pass phrase|api[\s_-]?key|apikey|"
    r"secret|client[\s_-]?secret|access[\s_-]?token|refresh[\s_-]?token|"
    r"private[\s_-]?key|ssh[\s_-]?key|seed[\s_-]?phrase|mnemonic|"
    r"recovery[\s_-]?code|credit[\s_-]?card|card[\s_-]?number|cvv|"
    r"social[\s_-]?security|ssn|bank[\s_-]?account|routing[\s_-]?number|"
    r"\botp\b|one[\s_-]?time[\s_-]?code|2fa[\s_-]?code)\b",
    re.I,
)

_ACTION_START = re.compile(
    r"^(?:open|launch|start|read|show|list|search|find|look|run|execute|"
    r"write|save|create|delete|remove|take|capture|screenshot|play|stop|"
    r"set|send|download|install|uninstall|forget)\b",
    re.I,
)

_REMEMBER = re.compile(r"^\s*remember\s+(?:that\s+)?(.+?)\s*$", re.I | re.S)

# (pattern, slot, template). slot=None means several facts can coexist.
_PATTERNS: list[tuple[re.Pattern[str], str | None, str]] = [
    (re.compile(r"\bmy name is\s+(.+)", re.I), "name", "User's name is {0}"),
    (re.compile(r"\bcall me\s+(.+)", re.I), "name", "User's name is {0}"),
    (re.compile(r"\bi work on\s+(.+)", re.I), "project",
     "User is working on {0}"),
    (re.compile(r"\bi work (?:at|for)\s+(.+)", re.I), "work", "User works at {0}"),
    (re.compile(r"\bi work as\s+(.+)", re.I), "role", "User works as {0}"),
    (re.compile(r"\bi(?:'m| am) (?:a|an)\s+(.+)", re.I), "role", "User is a {0}"),
    (re.compile(r"\bi live in\s+(.+)", re.I), "location", "User lives in {0}"),
    (re.compile(r"\bi(?:'m| am) from\s+(.+)", re.I), "origin", "User is from {0}"),
    (re.compile(r"\bi(?:'m| am)\s+(\d{1,3})\s+years old", re.I), "age", "User is {0} years old"),
    (re.compile(r"\bmy favou?rite\s+(.+?)\s+is\s+(.+)", re.I), "favorite",
     "User's favorite {0} is {1}"),
    (re.compile(r"\bi (?:like|love|enjoy)\s+(.+)", re.I), None, "User likes {0}"),
    (re.compile(r"\bi prefer\s+(.+)", re.I), None, "User prefers {0}"),
    (re.compile(r"\bi (?:hate|dislike|don't like|do not like)\s+(.+)", re.I), None,
     "User dislikes {0}"),
    (re.compile(r"\bi use\s+(.+)", re.I), None, "User uses {0}"),
    (re.compile(r"\bi(?:'m| am) (?:working on|building|making)\s+(.+)", re.I),
     "project", "User is working on {0}"),
    (re.compile(r"\bi(?:'m| am) learning\s+(.+)", re.I), "learning",
     "User is learning {0}"),
    (re.compile(r"\bmy (?:goal|plan) is\s+(.+)", re.I), "goal", "User's goal is {0}"),
    (re.compile(r"\bmy birthday is\s+(.+)", re.I), "birthday",
     "User's birthday is {0}"),
    (re.compile(r"\bi want to\s+(.+)", re.I), None, "User wants to {0}"),
    (re.compile(r"\bi need to\s+(.+)", re.I), None, "User needs to {0}"),
    (re.compile(r"\bi have (?:a|an|one|two|three|\d+)\s+(.+)", re.I), None,
     "User has {0}"),
]

_BAD_VALUES = {
    "it", "this", "that", "you", "me", "him", "her", "them", "us",
    "a", "an", "the", "yes", "no", "ok", "okay", "fine", "good", "great",
    "bad", "sad", "happy", "angry", "tired", "hungry", "bored", "busy",
    "sorry", "here", "there", "done", "sure", "not", "nothing", "anything",
    "everything", "something", "stuff", "things", "a lot", "a bit",
}

_TRANSIENT = re.compile(
    r"^(?:a\s+)?(?:bit|little|lot|ton|bunch)\b|"
    r"^(?:question|feeling|idea|problem|hard time|good time|feeling)\b",
    re.I,
)

_NAME_BAD = re.compile(
    r"\b(?:is|am|are|was|were|not|no|just|only|really|very|so|too|"
    r"fine|good|bad|sad|happy|angry|tired|hungry|busy|sorry|done|here|"
    r"there|back|home|okay|ok)\b",
    re.I,
)


def contains_secret(text: str) -> bool:
    """True when the text looks like it carries a credential."""
    return bool(_SECRET.search(text or ""))


# The literal value after a credential word, so an echo can be scrubbed.
_SECRET_VALUE = re.compile(
    r"\b(?:password|passwd|passcode|pass\s?phrase|api[\s_-]?key|secret|"
    r"token|private[\s_-]?key|seed[\s_-]?phrase|mnemonic|recovery[\s_-]?code|"
    r"cvv|pin)\b\s*(?:is|are|was|:|=)\s*(\S+)",
    re.I,
)


def secret_values(text: str) -> list[str]:
    """Credential values mentioned in the text, for redaction."""
    found: list[str] = []
    for match in _SECRET_VALUE.finditer(text or ""):
        value = match.group(1).strip("\"'.,;:()[]")
        if len(value) >= 3 and value not in found:
            found.append(value)
    return found


def redact_values(text: str, values: list[str]) -> str:
    """Mask any of ``values`` that appear in ``text``."""
    out = text or ""
    for value in values:
        out = re.sub(re.escape(value), "[redacted]", out, flags=re.I)
    return out


def _clean(value: str) -> str:
    value = value.strip().strip("\"'").strip()
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"^[:\-–—]+\s*", "", value)
    value = re.sub(r"[.!,;]+$", "", value).strip()
    value = re.sub(r"\s+(?:please|thanks|thank you|ok|okay)$", "", value,
                   flags=re.I).strip()
    return value[:160]


def _clauses(text: str) -> list[str]:
    """Split compound first-person statements without breaking 'pizza and pasta'."""
    parts = re.split(r"(?:[;!?]+|\s+and\s+(?=(?:i|my|we)\b))", text, flags=re.I)
    return [part.strip() for part in parts if part.strip()]


def _valid(value: str, pattern: re.Pattern[str], slot: str | None) -> bool:
    if not value or len(value) < 2 or len(value) > 160:
        return False
    if "?" in value:
        return False
    low = value.lower().strip()
    if low in _BAD_VALUES:
        return False
    if _TRANSIENT.search(low) and slot in (None, "role", "project", "learning"):
        return False
    if slot == "name":
        if _NAME_BAD.search(value):
            return False
        words = value.split()
        if len(words) > 5:
            return False
        if not all(re.search(r"[A-Za-z]", word) for word in words):
            return False
    if slot is None and low in ("you", "it", "that", "this"):
        return False
    return True


def extract_facts(text: str, *, _allow_remember: bool = True) -> list[dict]:
    """Return [{"fact": ..., "slot": ...}] for durable first-person facts."""
    raw = (text or "").strip()
    if not raw or len(raw) > 1200:
        return []
    if _SECRET.search(raw):
        return []
    if "?" in raw:
        return []

    if _allow_remember:
        match = _REMEMBER.match(raw)
        if match:
            inner = match.group(1).strip()
            inner = re.sub(r"^(?:this|that)\s*[:\-]\s*", "", inner, flags=re.I)
            inner = re.sub(r"^that\s+", "", inner, flags=re.I).strip()
            facts = extract_facts(inner, _allow_remember=False)
            if facts:
                return facts
            cleaned = _clean(inner)
            if cleaned and len(cleaned) >= 3 and not _SECRET.search(cleaned):
                return [{"fact": cleaned, "slot": None}]
            return []

    if _ACTION_START.match(raw):
        return []

    out: list[dict] = []
    seen: set[str] = set()
    for clause in _clauses(raw):
        for pattern, slot, template in _PATTERNS:
            match = pattern.search(clause)
            if not match:
                continue
            groups = [_clean(group) for group in match.groups()]
            if not groups or not all(_valid(group, pattern, slot) for group in groups):
                continue
            fact_slot = slot
            if slot == "favorite" and groups:
                fact_slot = "favorite:" + re.sub(r"[^a-z0-9]+", " ", groups[0].lower()).strip()
            try:
                fact = template.format(*groups)
            except (IndexError, KeyError):
                continue
            key = fact.lower()
            if key not in seen:
                seen.add(key)
                out.append({"fact": fact, "slot": fact_slot})
            break  # one fact per clause is enough
        if len(out) >= 5:
            break
    return out
