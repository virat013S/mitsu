from types import SimpleNamespace

from mitsu.agents import pipeline
from mitsu.agents.pipeline import _files_from_answer
from mitsu.core.profile import UserProfile
from mitsu.providers.base import ChatResult


def test_file_map_is_read_from_a_fenced_json_answer():
    text = ('```json\n{"index.html": "<h1>Hi</h1>", '
            '"styles.css": "body{}", "app.js": "console.log(1)"}\n```')
    files = _files_from_answer(text)
    assert files["index.html"] == "<h1>Hi</h1>"
    assert files["styles.css"] == "body{}"


def test_file_map_rejects_escapes_and_prose():
    assert _files_from_answer("I made a page for you.") == {}
    assert _files_from_answer('{"../secret": "x", "ok.txt": "y"}') == {
        "ok.txt": "y"}
    assert _files_from_answer('{"a.txt": 3}') == {}


def test_truncated_json_keeps_the_complete_files():
    text = ('{"index.html": "<h1>Hi</h1>", "styles.css": "body{}", '
            '"app.js": "con')
    files = _files_from_answer(text)
    assert files["index.html"] == "<h1>Hi</h1>"
    assert files["styles.css"] == "body{}"
    assert "app.js" not in files


def test_transient_errors_are_recognised():
    assert pipeline._transient(RuntimeError("503 Service Unavailable"))
    assert pipeline._transient(RuntimeError("rate limit reached"))
    assert not pipeline._transient(RuntimeError("invalid api key"))


def test_stage_falls_back_to_another_ai_when_the_first_fails(monkeypatch):
    calls = []

    async def fake_sleep(_seconds):
        return None

    class Bad:
        async def chat(self, messages, model, **kw):
            calls.append(("bad", model))
            raise RuntimeError("503 Service Unavailable")

    class Good:
        async def chat(self, messages, model, **kw):
            calls.append(("good", model))
            return ChatResult("done", model=model, provider="good")

    monkeypatch.setattr(pipeline.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(pipeline, "get_agent",
                        lambda name: SimpleNamespace(
                            name="coder", system_addendum=""))
    monkeypatch.setattr(pipeline, "_fallback_pairs",
                        lambda provider, model: [("good", "g1")])
    monkeypatch.setattr(pipeline, "get_provider",
                        lambda name: Bad() if name == "gemini" else Good())
    text, provider, model = __import__("asyncio").run(
        pipeline._ask("coding", "write it", UserProfile(),
                      "gemini", "gemini-2.5-flash"))
    assert text == "done"
    assert (provider, model) == ("good", "g1")
    # one retry on the named provider, then the fallback
    assert calls[0] == ("bad", "gemini-2.5-flash")
    assert calls[-1] == ("good", "g1")
