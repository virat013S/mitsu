"""Shared OpenAI-compatible chat client (OpenAI, OpenRouter, custom endpoints)."""
from __future__ import annotations

import re

import httpx

from .base import ChatMessage, ChatResult, ModelInfo, ProviderError


def _error_message(r: httpx.Response) -> str:
    """Pull the provider's human error out of JSON, or use the raw body."""
    try:
        data = r.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code") or ""
        elif isinstance(err, str):
            msg = err
        else:
            msg = data.get("message") or data.get("detail") or ""
        if msg:
            return str(msg).strip()[:400]
    body = (r.text or "").strip()
    return body[:400] or f"HTTP {r.status_code}"


def _retry_after(r: httpx.Response, message: str) -> int | None:
    """Seconds the provider asked us to wait, if it said so."""
    header = (r.headers.get("retry-after") or "").strip()
    if header.isdigit():
        return int(header)
    for pattern in (r"retry after\s*(\d+)\s*s",
                    r"every\s*(\d+)\s*seconds",
                    r"wait\s*(\d+)\s*s"):
        m = re.search(pattern, message, re.I)
        if m:
            return int(m.group(1))
    return None


class OpenAICompatProvider:
    name = "openai-compat"

    def __init__(self, base_url: str, api_key: str = "", provider: str = "custom"):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._label = provider

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def chat(self, messages: list[ChatMessage], model: str, **kw) -> ChatResult:
        payload = []
        images = kw.get("images") or []
        for m in messages:
            payload.append({"role": m.role, "content": m.content})
        if images:
            for m in reversed(payload):
                if m["role"] == "user":
                    m["content"] = [
                        {"type": "text", "text": m["content"]},
                        *[{"type": "image_url",
                           "image_url": {"url": f"data:image/png;base64,{b}"}} for b in images],
                    ]
                    break
        body = {
            "model": model,
            "messages": payload,
            "temperature": kw.get("temperature", 0.7),
        }
        if kw.get("max_tokens"):
            try:
                body["max_tokens"] = int(kw["max_tokens"])
            except (TypeError, ValueError):
                pass
        if kw.get("reasoning_effort"):
            body["reasoning_effort"] = kw["reasoning_effort"]
        import asyncio as _a
        tries = 1 if kw.get("no_retry") else 2
        for attempt in range(1, tries + 1):
            async with httpx.AsyncClient(timeout=120) as c:
                r = await c.post(
                    f"{self.base_url}/chat/completions",
                    headers=self._headers(),
                    json=body,
                )
                if r.status_code in (402, 429):
                    msg = _error_message(r)
                    retry = _retry_after(r, msg)
                    # A short Retry-After is worth honoring once; a 45-second
                    # free-tier gate is not — answer now and let chat explain.
                    if r.status_code == 429 and retry and retry <= 2 \
                            and attempt < tries:
                        await _a.sleep(retry)
                        continue
                    low = msg.lower()
                    kind = "quota" if any(w in low for w in (
                        "balance", "quota", "credit", "billing")) else "rate_limit"
                    raise ProviderError(self._label, msg, kind=kind,
                                        status=r.status_code,
                                        retry_after=retry)
                if r.status_code in (401, 403):
                    raise ProviderError(self._label, _error_message(r),
                                        kind="auth", status=r.status_code)
                if r.status_code == 404:
                    raise ProviderError(self._label, _error_message(r),
                                        kind="model", status=r.status_code)
                if r.status_code >= 500:
                    raise ProviderError(self._label, _error_message(r),
                                        kind="server", status=r.status_code)
                r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"]
                return ChatResult(text=text, model=model, provider=self._label)

    async def stream(self, messages: list[ChatMessage], model: str, **kw):
        async with httpx.AsyncClient(timeout=120) as c:
            async with c.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json={
                    "model": model,
                    "stream": True,
                    "messages": [{"role": m.role, "content": m.content} for m in messages],
                },
            ) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if line.startswith("data: ") and "[DONE]" not in line:
                        import json as _j
                        try:
                            d = _j.loads(line[6:])
                            delta = d["choices"][0]["delta"].get("content", "")
                            if delta:
                                yield delta
                        except Exception:
                            continue

    async def list_models(self) -> list[ModelInfo]:
        from .builtin import catalog, merge
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.get(f"{self.base_url}/models", headers=self._headers())
                r.raise_for_status()
                live = [ModelInfo(id=m["id"], name=m.get("name", m["id"]))
                        for m in r.json().get("data", [])]
                return merge(live, self._label)
        except Exception:
            return catalog(self._label)
