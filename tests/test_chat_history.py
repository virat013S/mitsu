from mitsu.brain.chat import _history
from mitsu.brain.memory.store import MemoryStore


def test_action_proposals_are_not_replayed_as_chat_history():
    mem = MemoryStore()
    mem.remember_turn("user", "build me a game")
    mem.remember_turn(
        "assistant",
        "I'll build that here with my own coding agents — no OpenCode "
        "window.\n\nTask: a game\nFolder: /tmp")
    mem.remember_turn("user", "make me a sandwich")
    hist = _history(mem, True)
    assert not any("no OpenCode window" in m.content for m in hist)
    assert [m.role for m in hist] == ["user", "user"]


def test_ordinary_conversation_is_kept():
    mem = MemoryStore()
    mem.remember_turn("user", "my name is Virat")
    mem.remember_turn("assistant", "Nice to meet you, Virat.")
    mem.remember_turn("user", "what is 2+2?")
    hist = _history(mem, True)
    assert [m.role for m in hist] == ["user", "assistant", "user"]
