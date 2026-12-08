"""Provider abstraction. Every model speaks through ChatProvider."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol


@dataclass
class ChatMessage:
    role: str  # system | user | assistant
    content: str


@dataclass
class ChatResult:
    text: str
    model: str
    provider: str


@dataclass
class ModelInfo:
    id: str
    name: str
    context: int = 0
    installed: bool = True  # False = known catalog entry, not confirmed available
    free: bool = False  # True = costs nothing (OpenRouter :free, Zen -free, Ollama)


class ChatProvider(Protocol):
    name: str

    async def chat(self, messages: list[ChatMessage], model: str, **kw) -> ChatResult: ...
    async def stream(self, messages: list[ChatMessage], model: str, **kw) -> AsyncIterator[str]: ...
    async def list_models(self) -> list[ModelInfo]: ...


class ProviderError(RuntimeError):
    """A provider answered with a real error instead of a reply.

    ``kind`` lets chat decide between a quick "wait N seconds" message and a
    failover, without guessing from a stack-trace string. ``retry_after`` is
    the provider's own advice, in seconds, when it gave one.
    """

    def __init__(self, provider: str, message: str, *, kind: str = "unknown",
                 status: int | None = None, retry_after: int | None = None):
        self.provider = provider
        self.message = (message or "").strip()
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        label = f"{provider}: " if provider else ""
        detail = self.message or f"HTTP {status}" if status else self.message
        if kind in ("rate_limit", "quota"):
            head = f"{label}{'out of quota' if kind == 'quota' else 'rate-limited'}"
        elif kind == "auth":
            head = f"{label}auth failed"
        elif kind == "model":
            head = f"{label}model rejected"
        else:
            head = f"{label}provider error"
        code = f" (HTTP {status})" if status else ""
        super().__init__(f"{head}{code} — {detail}" if detail else f"{head}{code}")


@dataclass
class ProviderConfig:
    name: str
    kind: str  # openai | gemini | anthropic | openrouter | ollama | custom
    base_url: str = ""
    api_key: str = ""  # resolved at runtime from keyring; never persisted in plaintext config
    default_model: str = ""
    extra: dict = field(default_factory=dict)
