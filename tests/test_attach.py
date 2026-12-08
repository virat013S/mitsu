import asyncio

from mitsu.brain import agent
from mitsu.core.profile import UserProfile
from mitsu.desktop import see


def _profile():
    return UserProfile()


def test_text_attachment_is_read(tmp_path):
    note = tmp_path / "notes.txt"
    note.write_text("hello from the attached file")
    reply = asyncio.run(agent._attachment_action(
        f"summarise this\n\n[Attached file: {note}]",
        _profile(), "auto", "auto", None, []))
    assert reply is not None
    assert "hello from the attached file" in reply.text
    assert reply.route == "agent: attachment"


def test_image_attachment_uses_the_vision_model(monkeypatch, tmp_path):
    from PIL import Image
    image = tmp_path / "red.png"
    Image.new("RGB", (16, 16), "red").save(image)
    seen = {}

    async def fake_describe(images, question, provider, model, system=""):
        seen["images"] = images
        seen["system"] = system
        return {"text": "a red square", "via": "fake/vision"}

    monkeypatch.setattr(see, "describe_images", fake_describe)
    reply = asyncio.run(agent._attachment_action(
        f"what is this?\n\n[Attached image: {image}]",
        _profile(), "auto", "auto", None, []))
    assert reply is not None
    assert "a red square" in reply.text
    assert seen["images"] and seen["system"]


def test_missing_attachment_is_reported_not_invented(tmp_path):
    missing = tmp_path / "gone.png"
    reply = asyncio.run(agent._attachment_action(
        f"[Attached image: {missing}]", _profile(), "auto", "auto", None, []))
    assert reply is not None
    assert "couldn't find" in reply.text
