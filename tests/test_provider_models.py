"""Provider/model pairing regressions.

The live failure: a Gemini key was correct, but the saved model was
"lfm3-omni:latest" (an Ollama tag) and the picker selected Gemini's first
/models entry ("models/gemini-...-tts"). Both 404 on /chat/completions.
"""
import asyncio
from pathlib import Path

from mitsu.providers.base import ChatResult, ModelInfo
from mitsu.providers.builtin import CATALOG, merge
from mitsu.providers.registry import (
    _VERIFIED_MODEL, _probe_one, alternate_models, resolve_model,
)


def test_foreign_model_never_sent_to_cloud_provider():
    assert resolve_model("gemini", "lfm3-omni:latest") == "gemini-2.5-flash"
    assert resolve_model("anthropic", "lfm3-omni:latest").startswith("claude")
    assert resolve_model("openai", "gemini-2.5-flash").startswith("gpt")
    # Real local tags and custom endpoints are left alone.
    assert resolve_model("ollama", "lfm3-omni:latest") == "lfm3-omni:latest"
    assert resolve_model("custom", "anything-goes") == "anything-goes"


def test_gemini_models_prefix_is_stripped():
    assert resolve_model("gemini", "models/gemini-2.5-flash") == "gemini-2.5-flash"


def test_gemini_catalog_is_safe_and_first():
    ids = [m.id for m in merge([], "gemini")]
    assert ids[0] == "gemini-2.5-flash"
    assert "gemini-2.0-flash" not in ids


def test_merge_strips_prefix_and_drops_non_chat_models():
    live = [
        ModelInfo(id="models/gemini-2.5-flash-preview-tts", name="tts"),
        ModelInfo(id="models/gemini-2.5-flash", name="models/gemini-2.5-flash"),
        ModelInfo(id="models/gemini-3.5-flash", name="gemini-3.5-flash"),
    ]
    ids = [m.id for m in merge(live, "gemini")]
    assert all(not i.startswith("models/") for i in ids)
    assert "gemini-2.5-flash-preview-tts" not in ids
    assert ids[0] == "gemini-2.5-flash"
    assert ids.count("gemini-2.5-flash") == 1
    assert "gemini-3.5-flash" in ids


def test_alternate_models_excludes_current():
    alts = alternate_models("gemini", "gemini-2.5-flash")
    assert alts and "gemini-2.5-flash" not in alts
    assert all(a.startswith(("gemini", "gemma")) for a in alts)


def test_probe_skips_dead_model_and_records_working_one(monkeypatch):
    from mitsu.providers import registry as R
    _VERIFIED_MODEL.pop("gemini", None)
    calls = []

    class P:
        async def chat(self, messages, model, **kw):
            calls.append(model)
            if model != "gemini-2.5-flash":
                raise RuntimeError("404 model not found")
            return ChatResult(text="pong", model=model, provider="gemini")

    monkeypatch.setattr(R, "get_provider", lambda name: P())
    monkeypatch.setattr("mitsu.providers.secrets.load_key", lambda name: "key")
    ok = asyncio.run(_probe_one("gemini", {
        "kind": "gemini", "default_model": "gemini-9.9-dead"}))
    assert ok is True
    assert _VERIFIED_MODEL["gemini"] == "gemini-2.5-flash"
    assert calls[0] == "gemini-9.9-dead"
    assert "gemini-2.5-flash" in calls


def test_chat_fixes_foreign_model_before_calling_provider(monkeypatch):
    import mitsu.brain.chat as C
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.core.profile import UserProfile

    seen = []

    class P:
        async def chat(self, messages, model, **kw):
            seen.append(model)
            return ChatResult(text="pong", model=model, provider="gemini")

    monkeypatch.setattr(C, "get_provider", lambda name: P())
    prof = UserProfile(default_provider="gemini",
                       default_model="lfm3-omni:latest")
    r = asyncio.run(C.reply("say pong", prof, MemoryStore(), auto_route=False))
    assert r.text == "pong"
    assert r.provider == "gemini"
    assert seen == ["gemini-2.5-flash"]
    assert "gemini-2.5-flash" in r.route_reason


def test_provider_list_never_returns_foreign_saved_model(monkeypatch):
    from mitsu.providers import registry as R
    _VERIFIED_MODEL.pop("gemini", None)
    monkeypatch.setattr(R, "configured_providers", lambda: {
        "gemini": {"kind": "gemini", "default_model": "lfm3-omni:latest"},
        "ollama": {"kind": "ollama", "default_model": "lfm3-omni:latest"},
    })
    rows = {row["name"]: row for row in R.list_configured()}
    assert rows["gemini"]["default_model"] == "gemini-2.5-flash"
    assert rows["gemini"]["model_fixed"] is True
    # Local tags are real and must be left alone.
    assert rows["ollama"]["default_model"] == "lfm3-omni:latest"


def test_chat_failover_on_dead_valid_looking_model(monkeypatch):
    import mitsu.brain.chat as C
    from mitsu.brain.memory.store import MemoryStore
    from mitsu.core.profile import UserProfile

    seen = []

    class P:
        async def chat(self, messages, model, **kw):
            seen.append(model)
            if model == "gemini-9.9-dead":
                raise RuntimeError("404 model not found")
            return ChatResult(text="recovered", model=model, provider="gemini")

    monkeypatch.setattr(C, "get_provider", lambda name: P())
    prof = UserProfile(default_provider="gemini",
                       default_model="gemini-9.9-dead")
    r = asyncio.run(C.reply("say pong", prof, MemoryStore(), auto_route=False))
    assert r.text == "recovered"
    assert r.model == "gemini-2.5-flash"
    assert "model failover" in r.route_reason


def test_model_picker_ignores_stale_provider_reply():
    """Slow catalog reply for an old provider must not replace the new one's models."""
    root = Path(__file__).resolve().parents[1]
    js = (root / "ui" / "app.js").read_text(encoding="utf-8")
    body = js.split("async function refreshModels()", 1)[1].split(
        "\n// Live task model", 1)[0]
    assert "const seq = ++refreshModelsSeq;" in body
    assert body.count("seq !== refreshModelsSeq || $('provider').value !== p") == 2
    handler = js.split("$('provider').addEventListener('change'", 1)[1].split(
        "\n});", 1)[0]
    assert "if ($('provider').value !== chosen) return;" in handler
