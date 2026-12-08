import asyncio

from mitsu.brain import agent
from mitsu.core.profile import UserProfile
from mitsu.providers.base import ChatResult
from mitsu.providers import registry


class FakeProvider:
    def __init__(self, answer="The answer from the other AI."):
        self.answer = answer
        self.seen = None

    async def chat(self, messages, model, **kw):
        self.seen = {"messages": messages, "model": model, "kw": kw}
        return ChatResult(text=self.answer, model=model, provider="fake")


def test_ai_target_names_real_models():
    assert agent._ai_target("claude to write a poem")[:3] == (
        "zen", "claude-sonnet-5-5", "Claude")
    assert agent._ai_target("deepseek pro to explain rust")[:2] == (
        "zen", "deepseek-v4-pro")
    assert agent._ai_target("a second opinion from grok on this")[:3] == (
        "zen", "grok-4.7", "Grok")
    assert agent._ai_target("my mom to call me")[0] == ""


def test_ask_another_ai_answers_through_its_own_provider(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(agent, "_ai_available", lambda name: True)
    monkeypatch.setattr(registry, "get_provider", lambda name: fake)
    reply = asyncio.run(agent._ai_action(
        "ask claude to explain photosynthesis", UserProfile(), agent.MemoryStore(),
        None, None, None, []))
    assert reply is not None
    assert "The answer from the other AI." in reply.text
    assert "Claude" in reply.text
    assert reply.route == "agent: ask zen"
    assert fake.seen["model"] == "claude-sonnet-5-5"


def test_use_ai_to_build_queues_a_delegated_build(monkeypatch):
    monkeypatch.setattr(agent, "_ai_available", lambda name: True)
    reply = asyncio.run(agent._ai_action(
        "use gemini to build me a landing page", UserProfile(),
        agent.MemoryStore(), None, None, None, []))
    assert reply is not None and reply.approval
    assert reply.approval["action"] == "build_project"
    pending = agent._PENDING[reply.approval["id"]]["args"]
    assert pending["provider"] == "gemini"
    assert pending["goal"] == "landing page"


def test_failed_ai_falls_back_and_scopes_the_win_to_the_other_model(
        monkeypatch):
    class Bad:
        async def chat(self, messages, model, **kw):
            raise RuntimeError("402 balance empty")

    class Good:
        async def chat(self, messages, model, **kw):
            return ChatResult("fallback answer", model=model, provider="gemini")

    monkeypatch.setattr(agent, "_ai_available", lambda name: True)
    monkeypatch.setattr(registry, "get_provider",
                        lambda name: Bad() if name == "zen" else Good())
    monkeypatch.setattr(agent, "_ai_fallback",
                        lambda exclude: ("gemini", "gemini-2.5-flash", "Gemini"))
    reply = asyncio.run(agent._ai_action(
        "ask claude to explain this", UserProfile(), agent.MemoryStore(),
        None, None, None, []))
    assert reply is not None
    assert "could not answer" in reply.text
    assert "402" in reply.text
    assert "fallback answer" in reply.text
    assert reply.route == "agent: ask gemini (fallback)"


def test_unconfigured_ai_is_reported_not_faked(monkeypatch):
    monkeypatch.setattr(agent, "_ai_available", lambda name: False)
    reply = asyncio.run(agent._ai_action(
        "ask claude to explain this", UserProfile(), agent.MemoryStore(),
        None, None, None, []))
    assert reply is not None
    assert "not configured" in reply.text
    assert "won't fake" in reply.text
