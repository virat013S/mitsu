"""Layered memory: short / project / user-prefs / long-term. JSON file, 0600.

Long-term facts are now collected automatically from ordinary statements
(via :mod:`extract`) instead of waiting for an explicit "remember" command.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from ...core.paths import memory_path
from .extract import extract_facts

MAX_LONG_TERM = 100


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


@dataclass
class MemoryStore:
    short: list[dict] = field(default_factory=list)   # current conversation window
    project: dict = field(default_factory=dict)       # per-project facts
    long_term: list[dict] = field(default_factory=list)  # lasting facts

    @classmethod
    def load(cls) -> "MemoryStore":
        p = memory_path()
        if p.exists():
            try:
                d = json.loads(p.read_text())
                return cls(short=d.get("short", [])[-50:],
                           project=d.get("project", {}),
                           long_term=d.get("long_term", [])[-MAX_LONG_TERM:])
            except Exception:
                return cls()
        return cls()

    def save(self) -> None:
        p = memory_path()
        p.write_text(json.dumps({"short": self.short[-50:], "project": self.project,
                                 "long_term": self.long_term[-MAX_LONG_TERM:]},
                                indent=2))
        try:
            p.chmod(0o600)
        except OSError:
            pass

    def remember_turn(self, role: str, content: str) -> None:
        self.short.append({"role": role, "content": content, "ts": time.time()})
        self.short = self.short[-50:]
        self.save()

    def _add_fact(self, fact: str, slot: str | None = None, *, save: bool = True) -> bool:
        cleaned = (fact or "").strip()
        if not cleaned:
            return False
        key = _norm(cleaned)
        for existing in self.long_term:
            if _norm(existing.get("fact", "")) == key:
                return False
            if slot and existing.get("slot") == slot:
                existing["fact"] = cleaned
                existing["ts"] = time.time()
                if save:
                    self.save()
                return True
        self.long_term.append({"fact": cleaned, "ts": time.time(), "slot": slot})
        self.long_term = self.long_term[-MAX_LONG_TERM:]
        if save:
            self.save()
        return True

    def remember_fact(self, fact: str, slot: str | None = None) -> bool:
        """Store one exact fact. Returns True when something changed."""
        return self._add_fact(fact, slot)

    def auto_remember(self, text: str) -> list[str]:
        """Pull durable facts out of a normal user turn. Saves once."""
        added: list[str] = []
        for item in extract_facts(text):
            if self._add_fact(item["fact"], item.get("slot"), save=False):
                added.append(item["fact"])
        if added:
            self.save()
        return added

    def remember_long(self, fact: str) -> None:
        self.remember_fact(fact)

    def forget_all(self) -> None:
        self.short, self.project, self.long_term = [], {}, []
        self.save()
