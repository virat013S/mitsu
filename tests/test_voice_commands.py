"""Saying "open ..." must launch, on both the plain and streaming paths.

The desktop window talks over the WebSocket, which calls reply_stream(). The
launch used to live only in reply(), so spoken commands reached the model
instead of the desktop.
"""
import asyncio

from mitsu.brain import chat as C
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile


def _profile() -> UserProfile:
    return UserProfile(display_name="Test", default_provider="ollama",
                       default_model="test-model")


def _patch_launch(monkeypatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr("mitsu.desktop.control._launch",
                        lambda target: calls.append(target) or {"ok": True})
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    return calls


def test_open_launches_via_reply(monkeypatch):
    calls = _patch_launch(monkeypatch)
    r = asyncio.run(C.reply("open calculator", _profile(), MemoryStore()))
    assert calls == ["calculator"]
    assert "calculator" in r.text.lower()


def test_open_launches_via_stream(monkeypatch):
    calls = _patch_launch(monkeypatch)

    async def run():
        return [ev async for ev in
                C.reply_stream("open calculator", _profile(), MemoryStore())]

    events = asyncio.run(run())
    assert calls == ["calculator"]
    assert events and events[0]["type"] == "message"
    assert "calculator" in events[0]["text"].lower()


def test_stream_forwards_voice_emotion(monkeypatch):
    seen = {}

    async def fake_reply(user_text, profile, mem, provider_name=None, model=None,
                         auto_route=True, emotion=None):
        seen["emotion"] = emotion
        return C.ChatReply(text="ok", provider="x", model="y", route_reason="test")

    monkeypatch.setattr(C, "reply", fake_reply)

    async def run():
        return [ev async for ev in
                C.reply_stream("open calculator", _profile(), MemoryStore(),
                               emotion="sad")]

    events = asyncio.run(run())
    assert seen["emotion"] == "sad"
    assert events[0]["text"] == "ok"


def test_launch_parser_is_conservative():
    from mitsu.brain.chat import _launch_target

    assert _launch_target("open firefox") == "firefox"
    assert _launch_target("open /tmp/a.txt") == "/tmp/a.txt"
    assert _launch_target('open "Visual Studio Code"') == "Visual Studio Code"
    assert _launch_target("run the tests") is None
    assert _launch_target("open the settings") is None
    assert _launch_target("open it") is None


def test_tone_estimate_returns_a_known_label(tmp_path):
    import wave

    import numpy as np

    from mitsu.voice.server_stt import detect_emotion

    sr = 16000
    t = np.arange(sr) / sr
    sig = (0.08 * np.sin(2 * np.pi * 150 * t) * 32767).astype("<i2")
    p = tmp_path / "tone.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(sig.tobytes())
    assert detect_emotion(str(p)) in {"angry", "sad", "happy", "calm", "neutral"}
