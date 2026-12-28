"""Secret redaction for tool outputs before they reach a model prompt.

Command output, file reads and web pages can contain API keys, tokens
and passwords. Deskwork observations pass through here so secrets are
never forwarded to a (possibly cloud) model or stored in traces.
"""
from __future__ import annotations

import re

_PATTERNS = (
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]+", re.I),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bgh[posur]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"(?i)\b(password|passwd|pwd|api[_-]?key|apikey|secret|token|access[_-]?token|client[_-]?secret)\b(\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)\b(authorization\s*:\s*)(bearer\s+)?\S+"),
)


def redact(text: str) -> str:
    out = str(text or "")
    for pat in _PATTERNS:
        out = pat.sub(lambda m: (m.group(1) + "[REDACTED]") if m.groups() else "[REDACTED]", out)
        # The key=value pattern keeps the key; the second group may hold
        # the separator only — rebuild cleanly:
    out = re.sub(
        r"(?i)\b(password|passwd|pwd|api[_-]?key|apikey|secret|token|access[_-]?token|client[_-]?secret)\b(\s*[:=]\s*)\S+",
        r"\1\2[REDACTED]", out)
    return out
