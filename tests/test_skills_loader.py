"""OpenCode skill discovery and on-demand loading."""
import asyncio

from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.skills import loader


def _write(root, name, description, body="# Steps\nDo the thing."):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")


def test_discovers_opencode_style_skill_and_strips_frontmatter(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    _write(root, "pdfkit", "Merge and split PDF files. Use when handling PDFs.",
           "# PDF\nRun `qpdf --empty`.")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", str(root))

    items = loader.discover()
    by_name = {item["name"]: item for item in items}
    assert "pdfkit" in by_name
    assert "notes" in by_name            # built-ins still load
    assert by_name["pdfkit"]["source"] == "user"
    assert by_name["pdfkit"]["description"].startswith("Merge and split")
    assert by_name["pdfkit"]["summary"]

    body = loader.load("pdfkit")
    assert "qpdf --empty" in body
    assert "description:" not in body


def test_explicit_skill_load_and_toggle(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    _write(root, "pdfkit", "Merge and split PDF files.")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", str(root))

    block = loader.prompt_block("use the pdfkit skill to merge a.pdf")
    assert "qpdf" not in block  # body comes from the test skill
    assert "Do the thing." in block
    assert "[skill: pdfkit]" in block

    loader.set_enabled("pdfkit", False)
    assert loader.explicit("use the pdfkit skill") == ""
    assert "[skill: pdfkit]" not in loader.prompt_block("use the pdfkit skill")
    loader.set_enabled("pdfkit", True)


def test_auto_match_is_conservative(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    _write(root, "pptx", "Create slide decks and presentations.")
    _write(root, "hunt-open-redirect", "Hunt open redirect vulnerabilities in URLs.")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", str(root))

    assert [i["name"] for i in loader.matching("make a powerpoint deck", 1)] == ["pptx"]
    # A message containing "open" must not drag in a security skill.
    assert loader.matching("open brave and search for arch news", 1) == []
    assert loader.prompt_block("open brave and search for arch news") == ""
    # But naming it explicitly always works.
    assert loader.explicit("use the hunt-open-redirect skill") == "hunt-open-redirect"


def test_skill_names_cannot_escape_roots(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    _write(root, "ok", "fine")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", str(root))
    assert loader.load("../etc/passwd") == ""
    assert loader.load("../../etc/passwd") == ""
    assert loader.load("ok; rm -rf /") == ""


def test_agent_lists_skills(tmp_path, monkeypatch):
    from mitsu.brain import agent
    root = tmp_path / "skills"
    _write(root, "pdfkit", "Merge and split PDF files.")
    monkeypatch.setenv("MITSU_SKILLS_DIRS", str(root))
    reply = asyncio.run(agent.handle("list skills", UserProfile(display_name="T"),
                                     MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: skills"
    assert "pdfkit" in reply.text
    assert "2 built-in" in reply.text or "built-in" in reply.text
