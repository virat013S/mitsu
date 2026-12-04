"""Concrete provider endpoints. No keys hard-coded; resolved via secrets."""
from __future__ import annotations

import os

import httpx

from .base import ChatMessage, ChatResult, ModelInfo
from .openai_compat import OpenAICompatProvider

ENDPOINTS = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
    "zen": "https://opencode.ai/zen/v1",
    "go": "https://opencode.ai/zen/go/v1",
    "pollinations": "https://text.pollinations.ai/openai",
}

# Curated model IDs per provider so every provider has selectable AIs even
# when its list endpoint is unreachable. Live API results (when available)
# are merged over these. Users can always type a custom ID (see UI).
CATALOG = {
    "openai": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1"],
    # 2.5-flash is live-verified; older 2.0 IDs are retired on the
    # OpenAI-compatible endpoint and must not be first in the picker.
    "gemini": ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.8-flash",
               "gemini-4-argon", "gemini-4-carbon", "gemini-2.5-pro"],
    "anthropic": ["claude-3-5-haiku-latest", "claude-3-5-sonnet-latest",
                  "claude-3-7-sonnet-latest"],
    "openrouter": ["google/gemma-4-26b-a4b-it:free",
                   "google/gemma-4-31b-it:free",
                   "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
                   "nvidia/nemotron-3.5-lightning:free",
                   "nvidia/nemotron-3-super-120b-a12b:free",
                   "nvidia/nemotron-3-ultra-550b-a55b:free",
                   "nvidia/nemotron-3.5-content-safety:free",
                   "cohere/north-mini-code:free",
                   "liquid/lfm-2.5-2.6b:free",
                   "thinkingmachines/inkling-small:free",
                   "thinkingmachines/inkling:free",
                   "poolside/laguna-s-2.1:free",
                   "poolside/laguna-xs-2.1:free",
                   "apodex/apodex-1.1-mini:free",
                   "dots-studio/dots-3-note-preview:free"],
    "zen": ["ling-3.1-flash-free", "mimo-v2.6-flash-free",
            "muse-spark-1.2-contributor-free", "muse-spark-1.3-contributor-free",
            "nemotron-3.5-lightning-free", "jev-1.13-free",
            "step-5-preview-free", "longcat-2.5-preview-free",
            "space-bunny-free",
            "big-pickle", "jev-1.13", "claude-fable-5-1",
            "claude-haiku-4-5", "claude-haiku-5-5", "claude-opus-5-5",
            "claude-opus-5-5-backup", "claude-sonnet-5-5",
            "deepseek-v4.1-flash", "deepseek-v4-pro", "gemini-3.1-pro",
            "gemini-3.5-flash-lite", "gemini-3.8-flash", "glm-5.3",
            "glm-5.3-flash", "gpt-5.3-codex", "gpt-5.3-codex-spark",
            "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.5", "gpt-5.5-pro",
            "gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna", "gpt-5.6-terra",
            "grok-4.7", "grok-build-0.1", "kimi-k2.7-code", "kimi-k3",
            "minimax-m3", "muse-spark-1.3", "mistral-large-4",
            "qwen3.6-plus", "qwen3.8-flash"],
    "go": ["deepseek-v4-flash", "deepseek-v4-flash-vision-exp", "deepseek-flash",
           "deepseek-v4.1-flash", "deepseek-v4-pro", "glm-5.1", "glm-5.2",
           "glm-5.3", "grok-4.6", "grok-4.7",
           "muse-spark-1.2-contributor", "muse-spark-1.3-contributor",
           "glm-5.3-flash", "omen-alpha", "gpt-5.6-luna", "gpt-6-luna",
           "claude-haiku-5-5", "hy3", "hy4-preview", "kimi-k2.6",
           "kimi-k2.7-code", "kimi-k3", "mimo-v2.5", "mimo-v2.6-flash",
           "mimo-v2.5-pro", "mimo-v2.6-pro", "minimax-m2.5", "minimax-m2.7",
           "minimax-m3", "space-bunny", "longcat-2.0",
           "longcat-2.5-preview-free", "step-5-preview-free",
           "qwen3.6-plus", "qwen3.7-max", "qwen3.8-max", "qwen3.8-flash",
           "qwen3.7-plus"],
    "pollinations": ["openai", "openai-fast"],
    "custom": [],
}


def _free(i: str) -> bool:
    return i.endswith(":free") or i.endswith("-free")


# Live /models feeds contain audio, image and embedding models that 404 or
# return the wrong shape on /chat/completions. The picker must not offer them.
_NON_CHAT = ("embedding", "embed-", "-embed", "rerank", "tts", "transcribe",
             "image", "lyria", "nano-banana", "veo", "imagen", "aqa",
             "audio", "speech")


def normalize_id(kind: str, model_id: str) -> str:
    """Gemini lists `models/gemini-2.5-flash`; chat wants the bare id."""
    mid = (model_id or "").strip()
    if kind == "gemini" and mid.startswith("models/"):
        mid = mid[7:]
    return mid


def chat_capable(kind: str, model_id: str) -> bool:
    if kind != "gemini":
        return True
    low = normalize_id(kind, model_id).lower()
    return not any(token in low for token in _NON_CHAT)


def catalog(kind: str) -> list[ModelInfo]:
    return [ModelInfo(id=m, name=m, installed=False,
                      # local models and keyless cloud cost nothing
                      free=_free(m) or kind in ("ollama", "pollinations"))
            for m in CATALOG.get(kind, [])]


def merge(live: list[ModelInfo], kind: str) -> list[ModelInfo]:
    """Catalog first, then live extras.

    The first entry is what the UI selects, so it must be a known chat model.
    Live lists are useful but often lead with a TTS/image model or an ID in
    the wrong format (Gemini's `models/` prefix).
    """
    cleaned: list[ModelInfo] = []
    seen: set[str] = set()
    for m in live:
        mid = normalize_id(kind, m.id)
        if not mid or mid in seen or not chat_capable(kind, mid):
            continue
        seen.add(mid)
        m.id = mid
        if not m.name or m.name.startswith("models/"):
            m.name = mid
        if not m.free and (_free(mid) or kind in ("ollama", "pollinations")):
            m.free = True
        cleaned.append(m)
    out = catalog(kind)
    out_ids = {m.id for m in out}
    return out + [m for m in cleaned if m.id not in out_ids]


def make_openai_compat(kind: str, api_key: str = "", base_url: str = "") -> OpenAICompatProvider:
    base = base_url or ENDPOINTS.get(kind, base_url)
    if kind == "anthropic":
        return AnthropicProvider(api_key)
    return OpenAICompatProvider(base_url=base, api_key=api_key, provider=kind)


class AnthropicProvider:
    """Minimal Anthropic Messages API adapter."""

    name = "anthropic"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key

    async def chat(self, messages: list[ChatMessage], model: str, **kw) -> ChatResult:
        system = "\n".join(m.content for m in messages if m.role == "system")
        rest = []
        images = kw.get("images") or []
        for m in messages:
            if m.role != "system":
                rest.append({"role": m.role, "content": m.content})
        if images:
            for m in reversed(rest):
                if m["role"] == "user":
                    m["content"] = [
                        {"type": "text", "text": m["content"]},
                        *[{"type": "image",
                           "source": {"type": "base64", "media_type": "image/png",
                                      "data": b}} for b in images],
                    ]
                    break
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={"model": model, "max_tokens": kw.get("max_tokens", 1024),
                      "system": system, "messages": rest},
            )
            r.raise_for_status()
            blocks = r.json().get("content", [])
            text = "".join(b.get("text", "") for b in blocks)
            return ChatResult(text=text, model=model, provider="anthropic")

    async def stream(self, messages, model, **kw):
        res = await self.chat(messages, model, **kw)
        yield res.text

    async def list_models(self) -> list[ModelInfo]:
        return catalog("anthropic")  # no public list endpoint; curated IDs + free entry


class OllamaProvider:
    """First-class local provider. Uses /api/chat + /api/tags."""

    name = "ollama"

    def __init__(self, base_url: str = ""):
        self.base_url = (base_url or os.environ.get("OLLAMA_HOST")
                         or "http://127.0.0.1:11434").rstrip("/")
        if "://" not in self.base_url:
            self.base_url = "http://" + self.base_url

    def _payload(self, messages: list[ChatMessage], model: str,
                 stream: bool, kw: dict) -> dict:
        payload = [{"role": m.role, "content": m.content} for m in messages]
        images = kw.get("images") or []
        if images and payload:
            # attach to the last user message (Ollama vision: gemma3, llava, moondream…)
            for m in reversed(payload):
                if m["role"] == "user":
                    m["images"] = images
                    break
        options = {
            "num_ctx": int(kw.get("num_ctx")
                           or os.environ.get("MITSU_OLLAMA_NUM_CTX") or 4096),
            "num_predict": int(kw.get("max_tokens") or kw.get("num_predict")
                               or os.environ.get("MITSU_OLLAMA_NUM_PREDICT") or 256),
            "temperature": float(kw.get("temperature", 0.7)),
            "top_p": float(kw.get("top_p", 0.9)),
        }
        if os.environ.get("MITSU_OLLAMA_NUM_THREAD"):
            options["num_thread"] = int(os.environ["MITSU_OLLAMA_NUM_THREAD"])
        body = {
            "model": model,
            "stream": stream,
            "messages": payload,
            "options": options,
            "keep_alive": str(kw.get("keep_alive")
                              or os.environ.get("MITSU_OLLAMA_KEEP_ALIVE") or "30m"),
        }
        think = kw.get("think")
        if think is None and any(x in model.lower() for x in ("qwen3", "qwen35", "thinking")):
            # Qwen3 can burn the whole token budget in a hidden reasoning block.
            # Fast local answers default to no-think; MITSU_OLLAMA_THINK=1 opts in.
            think = os.environ.get("MITSU_OLLAMA_THINK", "0").lower() in ("1", "true", "yes", "on")
        if think is not None:
            body["think"] = bool(think)
        return body

    async def chat(self, messages: list[ChatMessage], model: str, **kw) -> ChatResult:
        async with httpx.AsyncClient(timeout=float(kw.get("timeout", 300))) as c:
            r = await c.post(f"{self.base_url}/api/chat",
                             json=self._payload(messages, model, False, kw))
            r.raise_for_status()
            data = r.json()
            if data.get("error"):
                raise RuntimeError(str(data["error"])[:300])
            return ChatResult(text=data.get("message", {}).get("content", ""),
                              model=model, provider="ollama")

    async def stream(self, messages: list[ChatMessage], model: str, **kw):
        import json as _j
        async with httpx.AsyncClient(timeout=float(kw.get("timeout", 300))) as c:
            async with c.stream("POST", f"{self.base_url}/api/chat",
                                json=self._payload(messages, model, True, kw)) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        d = _j.loads(line)
                    except Exception:
                        continue
                    if d.get("error"):
                        raise RuntimeError(str(d["error"])[:300])
                    chunk = d.get("message", {}).get("content", "")
                    if chunk:
                        yield chunk
                    if d.get("done"):
                        break

    async def list_models(self) -> list[ModelInfo]:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(f"{self.base_url}/api/tags")
                r.raise_for_status()
                # Only show what is actually on disk; the model shop handles
                # downloads. Listing catalog IDs here caused 404s on selection.
                return [ModelInfo(id=m["name"], name=m["name"], free=True)
                        for m in r.json().get("models", []) if m.get("name")]
        except Exception:
            # Local models vary by machine; never invent installed IDs.
            return []

    async def health(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{self.base_url}/api/tags")
                return r.status_code == 200
        except Exception:
            return False
