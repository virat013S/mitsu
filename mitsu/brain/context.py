"""Estimated context-window usage for the current chat.

Mitsu keeps a short conversation window plus long-term memory in every
prompt. Providers do not report token counts back to us, so this module
estimates tokens from characters (~4 chars/token) using the same history
and memory limits the chat path uses. The UI shows it as a usage meter.
"""
from __future__ import annotations

import json
import time
import urllib.request

from . import fabrication
from .chat import _ACTION_ECHO, _history, _memory_block
from .personality import system_prompt
from ..core.profile import UserProfile
from ..brain.memory.store import MemoryStore

_STRONG_HINTS = (
    "qwen3.5", "qwen35", "qwen3", "llama3.3", "llama3.1", "mistral",
    "gemma3:4", "gemma3:12", "phi4", "deepseek",
)

# Window sizes for hosted models. These are display estimates, never used
# to truncate or route anything. Provider-reported sizes win when we can
# get them (OpenRouter's public model list, Ollama's /api/show); this
# table is the offline fallback, ordered most-specific first.
_KNOWN_WINDOWS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("gemini",), 1_000_000),
    (("claude",), 200_000),
    (("gpt-5", "gpt-4.1", "o3", "o4"), 128_000),
    (("nemotron-3.5-super", "nemotron-3-super-vl"), 1_048_576),
    (("nemotron-3",), 256_000),
    (("nemotron",), 128_000),
    (("gemma-4", "gemma4", "qwen3.5"), 256_000),
    (("llama3.3", "llama3.1", "llama-3.1", "llama-3.3", "qwen3", "qwen-3"), 128_000),
    (("gpt-4",), 128_000),
    (("deepseek",), 128_000),
    (("llama-3", "llama3", "mistral", "mixtral", "gemma", "qwen", "phi"), 32_000),
)
_DEFAULT_CLOUD_WINDOW = 32_000

_OR_CONTEXTS: dict[str, int] = {}
_OR_FETCHED = False
_OLLAMA_CONTEXTS: dict[str, int] = {}


def _fetch_openrouter_contexts() -> dict[str, int]:
    """Public OpenRouter model list -> {model-id-lower: context_length}.

    Fetched once per process (no key needed); empty on any failure so the
    table fallback applies. Keyed lowercase for case-insensitive lookup.
    """
    global _OR_FETCHED
    if _OR_FETCHED:
        return _OR_CONTEXTS
    _OR_FETCHED = True
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "mitsu-desktop"})
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        for m in data.get("data", []):
            mid = str(m.get("id") or "")
            ctx = m.get("context_length")
            if mid and isinstance(ctx, int) and ctx > 0:
                _OR_CONTEXTS[mid.lower()] = ctx
    except Exception:
        pass
    return _OR_CONTEXTS


def _ollama_native_context(model: str) -> int | None:
    """The local model's native context length via Ollama /api/show."""
    if not model or model == "auto":
        return None
    if model in _OLLAMA_CONTEXTS:
        return _OLLAMA_CONTEXTS[model]
    found = None
    try:
        from ..providers.registry import _ollama_base
        body = json.dumps({"name": model}).encode()
        req = urllib.request.Request(
            _ollama_base() + "/api/show", data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=2) as r:
            info = (json.loads(r.read().decode("utf-8")) or {}).get("model_info") or {}
        for k, v in info.items():
            if k.endswith("context_length") and isinstance(v, int) and v > 0:
                found = v
                break
    except Exception:
        pass
    if found:
        _OLLAMA_CONTEXTS[model] = found
    return found


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def window_for(provider: str, model: str) -> tuple[int, str]:
    """Return (limit, source-label) for the given provider/model."""
    p = (provider or "").lower()
    m = (model or "").lower()
    if p in ("", "auto") or p == "ollama":
        if p in ("", "auto"):
            # Auto routing may land on a hosted model; be conservative.
            return _DEFAULT_CLOUD_WINDOW, "conservative default"
        native = _ollama_native_context(model)
        if native:
            return native, "model native context (Ollama)"
        strong = any(hint in m for hint in _STRONG_HINTS)
        return (8192 if strong else 4096), "ollama num_ctx"
    if p == "openrouter":
        reported = _fetch_openrouter_contexts().get(m)
        if reported:
            return reported, "provider-reported (OpenRouter)"
    for needles, size in _KNOWN_WINDOWS:
        if any(n in m for n in needles):
            return size, "model family"
    return _DEFAULT_CLOUD_WINDOW, "conservative default"


def _resolve(provider: str, model: str) -> tuple[str, str]:
    p = (provider or "").strip()
    m = (model or "").strip()
    if p in ("", "auto"):
        try:
            from ..providers.registry import smart_default
            d = smart_default()
            if not p or p == "auto":
                p = d.get("provider") or "auto"
            if not m or m == "auto":
                m = d.get("model") or "auto"
        except Exception:
            p = p or "auto"
    return p, m


def usage(profile: UserProfile, mem: MemoryStore, provider: str = "",
          model: str = "") -> dict:
    """Estimate tokens currently held in the next prompt for this profile."""
    p, m = _resolve(provider, model)
    local = p == "ollama"
    sys_base = system_prompt(profile.personality, profile.display_name,
                             getattr(profile, "talkativeness", "normal") or "normal",
                             profile.custom_instructions or "")
    hist = _history(mem, local)
    memory_text = _memory_block(mem, 8 if local else 20)
    system_tokens = estimate_tokens(sys_base) + 4
    memory_tokens = estimate_tokens(memory_text)
    history_tokens = sum(estimate_tokens(h.content) + 4 for h in hist)
    used = system_tokens + memory_tokens + history_tokens + 4
    limit, source = window_for(p, m)
    percent = round(min(100.0, (used / limit) * 100.0), 1) if limit else 0.0
    facts = len([f for f in mem.long_term if f.get("fact")])
    return {
        "used": used,
        "used_note": "tokens Mitsu sends each turn (system+memory+history window), not the model's full window",
        "limit": limit,
        "percent": percent,
        "window": source,
        "provider": p,
        "model": m,
        "messages": len(hist) + 1,
        "facts": facts,
        "system": system_tokens,
        "memory": memory_tokens,
        "history": history_tokens,
        "estimated": True,
    }


# --- /compact ---------------------------------------------------------------
# Older turns are folded into ONE summary turn so the next prompt carries the
# gist instead of the full text. The summary is a deterministic extract (one
# clipped line per older turn) — no model call, no invented details, works
# offline with any brain. The last few turns stay verbatim, and long-term
# remembered facts are never touched.

COMPACT_PREFIX = ("[Compacted earlier conversation — summary of older turns, "
                  "kept because the full text was dropped to save context]")
SUMMARY_MAX_CHARS = 1500
_LINE_MAX_CHARS = 180


def _one_line(text: str, limit: int = _LINE_MAX_CHARS) -> str:
    """One clipped line for the summary; code fences are cut off entirely."""
    clean = str(text or "").split("```")[0]
    clean = " ".join(clean.split()).strip()
    if len(clean) > limit:
        return clean[: max(1, limit - 1)].rstrip() + "…"
    return clean


def _clamp_keep(keep: int) -> int:
    k = max(2, min(10, int(keep or 4)))
    return k + (k % 2)  # keep whole exchanges: 2, 4, 6, 8 or 10 turns


def compact_memory(mem: MemoryStore, keep: int = 4) -> dict:
    """Fold all but the last ``keep`` short turns into one summary turn.

    Returns {compacted, kept, summary, summary_lines}. With nothing older
    than the kept tail, ``compacted`` is 0 and the store is left unchanged.
    """
    keep = _clamp_keep(keep)
    turns = list(mem.short or [])
    if len(turns) <= keep:
        return {"compacted": 0, "kept": len(turns), "summary": "",
                "summary_lines": 0}

    older, recent = turns[:-keep], turns[-keep:]
    lines: list[str] = []
    for turn in older:
        if not isinstance(turn, dict):
            continue
        content = str(turn.get("content") or "")
        # A previous summary keeps its payload lines instead of nesting.
        if content.startswith(COMPACT_PREFIX):
            for raw in content[len(COMPACT_PREFIX):].splitlines():
                line = raw.strip().lstrip("-").strip()
                if line:
                    lines.append(line)
            continue
        role = turn.get("role")
        if role not in ("user", "assistant"):
            continue
        # Turns the chat path would never replay (action proposals and
        # fabricated terminal output) must not sneak back in via summary.
        if role == "assistant" and (_ACTION_ECHO.search(content)
                                    or fabrication.inspect(content) is not None):
            continue
        text = _one_line(content)
        if text:
            lines.append(f"{'User' if role == 'user' else 'Mitsu'}: {text}")

    # Cap the summary: always keep the first lines (they set the topic) and
    # fill the rest newest-first, so both ends of the older span survive.
    picked_idx: set[int] = set(range(min(2, len(lines))))
    total = sum(len(lines[i]) + 1 for i in picked_idx)
    for idx in range(len(lines) - 1, -1, -1):
        if idx in picked_idx:
            continue
        if total + len(lines[idx]) + 1 > SUMMARY_MAX_CHARS:
            break
        picked_idx.add(idx)
        total += len(lines[idx]) + 1
    picked = [lines[i] for i in sorted(picked_idx)]

    body = "\n".join(f"- {line}" for line in picked)
    summary = COMPACT_PREFIX + ("\n" + body if body else " (no readable older turns)")
    mem.short = [{"role": "assistant", "content": summary,
                  "ts": time.time(), "compacted": True}, *recent]
    mem.save()
    return {"compacted": len(older), "kept": len(recent), "summary": summary,
            "summary_lines": len(picked)}


def profile_data_dir() -> str:
    """Best-effort location of the data dir for the About pane."""
    try:
        from ..core.paths import data_dir
        return str(data_dir())
    except Exception:
        return ""
