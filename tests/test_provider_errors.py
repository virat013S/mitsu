"""Chosen cloud provider must answer, or say why — never swap in Ollama."""
from __future__ import annotations

import asyncio

import httpx
import pytest

import mitsu.brain.chat as C
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.providers.base import ChatResult, ProviderError


def test_pollinations_402_carries_retry_seconds():
    from mitsu.providers.openai_compat import _error_message, _retry_after

    body = {"status": 402, "success": False,
            "error": {"code": "FREE_LIMIT",
                      "message": "Free limit reached: 1 reply every 45 seconds "
                                 "per IP. Retry after 13s, or get unlimited "
                                 "replies with a Pollinations API key."}}
    r = httpx.Response(402, json=body)
    msg = _error_message(r)
    assert "Free limit reached" in msg
    assert _retry_after(r, msg) == 13
    err = ProviderError("pollinations", msg, kind="rate_limit",
                        status=402, retry_after=13)
    assert "rate-limited" in str(err)
    assert "402" in str(err)
    assert "Retry after 13s" in str(err)


def test_fallback_never_uses_local_ollama(monkeypatch):
    rows = [
        {"name": "pollinations", "kind": "pollinations", "has_key": True,
         "default_model": "openai"},
        {"name": "gemini", "kind": "gemini", "has_key": True,
         "default_model": "gemini-2.5-flash"},
        {"name": "ollama", "kind": "ollama", "has_key": True,
         "default_model": "wizard-vicuna-uncensored:7b"},
    ]
    monkeypatch.setattr("mitsu.providers.registry.list_configured", lambda: rows)

    class P:
        async def chat(self, messages, model, **kw):
            if model.startswith("wizard"):
                return ChatResult("local answer", model=model, provider="ollama")
            return ChatResult("cloud answer", model=model, provider="gemini")

    monkeypatch.setattr(C, "get_provider", lambda name: P())
    r = asyncio.run(C._fallback_chat(
        [], "pollinations", "manual selection",
        "rate-limited", err=ProviderError("pollinations", "free limit",
                                          kind="rate_limit", retry_after=13)))
    assert r is not None
    assert r.provider == "gemini" and r.model == "gemini-2.5-flash"
    assert r.text.startswith("cloud answer")
    assert "didn't answer" in r.text and "pollinations" in r.text


def test_rate_limit_without_cloud_fallback_is_clear_not_ollama(monkeypatch):
    async def no_fallback(*a, **k):
        return None

    class P:
        async def chat(self, messages, model, **kw):
            raise ProviderError("pollinations", "Free limit reached: 1 reply "
                                "every 45 seconds per IP. Retry after 13s.",
                                kind="rate_limit", status=402, retry_after=13)

    monkeypatch.setattr(C, "get_provider", lambda name: P())
    monkeypatch.setattr(C, "_fallback_chat", no_fallback)
    r = asyncio.run(C.reply("hey", UserProfile(), MemoryStore(),
                            "pollinations", "openai", auto_route=False))
    assert "rate-limited" in r.text
    assert "Retry in about 13s" in r.text
    assert "ollama" not in r.text.lower()
    assert r.provider == "pollinations" and r.model == "openai"


def test_local_ollama_failure_stays_local(monkeypatch):
    """Picking local Ollama must never leak the prompt to a cloud fallback."""
    rows = [
        {"name": "gemini", "kind": "gemini", "has_key": True,
         "default_model": "gemini-2.5-flash"},
        {"name": "pollinations", "kind": "pollinations", "has_key": True,
         "default_model": "openai"},
        {"name": "ollama", "kind": "ollama", "local": True,
         "has_key": True, "default_model": "lfm3-omni:2b"},
    ]
    monkeypatch.setattr("mitsu.providers.registry.list_configured", lambda: rows)
    called = []

    class Cloud:
        async def chat(self, messages, model, **kw):
            called.append(("cloud", model))
            return ChatResult("cloud answer", model=model, provider="gemini")

    class Local:
        async def chat(self, messages, model, **kw):
            raise RuntimeError("connection refused on 127.0.0.1:11434")

    monkeypatch.setattr(C, "get_provider",
                        lambda name: Local() if name == "ollama" else Cloud())
    r = asyncio.run(C.reply("hey", UserProfile(), MemoryStore(),
                            "ollama", "lfm3-omni:2b", auto_route=False))
    assert called == []
    assert r.provider == "ollama" and r.model == "lfm3-omni:2b"
    assert "ollama/lfm3-omni:2b" in r.text
    assert "connection refused" in r.text
    assert "didn't answer — this came from" not in r.text
    assert "wasn't sent to a cloud provider" in r.text
    assert C._fallback_candidates("ollama") == []
