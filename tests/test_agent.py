"""Real desktop actions: disk search, app launching, approvals, memory.

These are the failures that made Mitsu answer "auto-ok" to a file search and
pretend an app had opened: chat had no action layer, and the launcher passed
a spoken name straight to gtk-launch. The tests below pin the behaviour that
matters: the agent runs before the model, reports real paths, and never
executes a risky action without a one-shot approval.
"""
import asyncio
import os
import re
import time

import pytest

from mitsu.brain import agent
from mitsu.brain.memory.extract import contains_secret
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.permissions import policy


def _profile(workspace) -> UserProfile:
    return UserProfile(display_name="Test", default_provider="ollama",
                       default_model="test-model", workspace_dir=str(workspace))


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    policy.reset_kill()
    yield
    policy.reset_kill()


@pytest.fixture
def term_mgr(tmp_path, monkeypatch):
    from mitsu.tools import terminals
    mgr = terminals.TerminalManager(home=tmp_path)
    monkeypatch.setattr(terminals, "manager", mgr)
    yield mgr
    mgr.close_all()


def _wait_for(predicate, timeout: float = 8.0, interval: float = 0.04):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def test_auto_memory_extracts_and_skips_secrets(monkeypatch):
    mem = MemoryStore()
    added = mem.auto_remember("my name is Virat and I work on Mitsu")
    assert "User's name is Virat" in added
    assert any("Mitsu" in fact for fact in added)
    assert mem.auto_remember("my password is hunter2") == []
    assert mem.auto_remember("what is my name?") == []
    assert mem.auto_remember("remind me to call mom") == []
    assert contains_secret("api key sk-abcdefghijklmnopqrstuvwxyz")


def test_auto_memory_dedupes_and_replaces_slots(monkeypatch):
    mem = MemoryStore()
    mem.auto_remember("my name is Ann")
    mem.auto_remember("my name is Ann")
    names = [f["fact"] for f in mem.long_term if f.get("slot") == "name"]
    assert names == ["User's name is Ann"]
    mem.auto_remember("my name is Bea")
    names = [f["fact"] for f in mem.long_term if f.get("slot") == "name"]
    assert names == ["User's name is Bea"]


def test_find_searches_disk_and_reports_real_path(monkeypatch, tmp_path):
    wanted = tmp_path / "hee-hee_hanush.txt"
    wanted.write_text("hello")
    monkeypatch.setattr(agent, "_find_files", lambda query, profile, **kw: [wanted])

    reply = asyncio.run(agent.handle(
        "find hee-hee_hanush in my disk", _profile(tmp_path), MemoryStore()))

    assert reply is not None
    assert reply.route == "agent: file search"
    assert str(wanted) in reply.text
    assert any("Searching your disk" in line for line in reply.activity)


def test_find_does_not_capture_chat_questions(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    reply = asyncio.run(agent._find_action(
        "find the bug in this code", profile, MemoryStore(), None, []))
    assert reply is None


def test_empty_find_asks_for_a_name():
    reply = asyncio.run(agent.handle("findddd", _profile("/tmp"), MemoryStore()))
    assert reply is not None
    assert "what should i look for" in reply.text.lower()


def test_open_resolves_and_calls_launcher(monkeypatch, tmp_path):
    calls: list[str] = []
    monkeypatch.setattr(
        "mitsu.desktop.control._launch",
        lambda target: calls.append(target) or {"ok": True, "resolved": "Calculator"})

    reply = asyncio.run(agent.handle("open calculator", _profile(tmp_path),
                                     MemoryStore()))
    assert reply is not None and "opening" in reply.text.lower()
    assert calls == ["calculator"]


def test_open_test_file_is_not_rejected_as_tests(monkeypatch, tmp_path):
    wanted = tmp_path / "test.txt"
    wanted.write_text("x")
    calls: list[str] = []
    monkeypatch.setattr(
        "mitsu.desktop.control._launch",
        lambda target: calls.append(target) or {"ok": True, "resolved": str(wanted)})

    reply = asyncio.run(agent.handle("open test.txt", _profile(tmp_path),
                                     MemoryStore()))
    assert reply is not None
    assert calls and calls[0].endswith("test.txt")


def test_write_requires_approval_then_writes(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    propose = agent._write_action("write hello to notes.txt", profile, MemoryStore())
    assert propose is not None and propose.approval
    pid = propose.approval["id"]
    assert not (tmp_path / "notes.txt").exists()

    # A blank token denies and does not create the file.
    denied = asyncio.run(agent.execute_pending(pid, "", profile))
    assert "won't" in denied["text"].lower()
    assert not (tmp_path / "notes.txt").exists()


def test_write_approval_token_is_one_shot(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    propose = agent._write_action("write hello to notes.txt", profile, MemoryStore())
    pid = propose.approval["id"]

    # An invalid token must not consume the pending action.
    bad = asyncio.run(agent.execute_pending(pid, "not-a-token", profile))
    assert "fresh approval" in bad["text"].lower()

    token = "test-token"
    policy.grant(token)
    ok = asyncio.run(agent.execute_pending(pid, token, profile))
    assert ok["ok"] is True
    assert (tmp_path / "notes.txt").read_text() == "hello"
    assert not policy.is_granted(token)


def test_run_waits_for_approval_and_blocks_destructive(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    blocked = agent._run_action("run rm -rf /", profile)
    assert blocked is not None
    assert "blocklist" in blocked.text.lower()

    propose = agent._run_action("run echo hello", profile)
    assert propose is not None and propose.approval
    token = "run-token"
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert "hello" in result["text"]


def test_walk_find_fallback_finds_nested_name(tmp_path):
    wanted = tmp_path / "a" / "b" / "hee-hee_hanush.txt"
    wanted.parent.mkdir(parents=True)
    wanted.write_text("x")
    found = agent._walk_find("hee-hee_hanush", [str(tmp_path)], [],
                             20, 5)
    assert wanted in found


def test_secret_files_are_not_read(tmp_path):
    secret = tmp_path / ".env"
    secret.write_text("API_KEY=do-not-read")
    reply = asyncio.run(agent.handle(f"read {secret}", _profile(tmp_path),
                                     MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: read denied"
    assert "do-not-read" not in reply.text


def test_app_resolver_prefers_exact_and_alias(monkeypatch, tmp_path):
    from mitsu.desktop import apps

    monkeypatch.setenv("MITSU_APP_DIRS", str(tmp_path))
    (tmp_path / "settings.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Settings\nExec=/bin/true\n")
    (tmp_path / "accessibility.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Accessibility\nExec=/bin/true\n")
    (tmp_path / "chromium.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Chromium\nExec=/bin/true\n")
    apps.refresh()
    try:
        entry, note, _ = apps.resolve("settings")
        assert entry is not None and entry.name == "Settings" and not note
        entry, note, _ = apps.resolve("the settings")
        assert entry is not None and entry.name == "Settings"
        entry, note, _ = apps.resolve("chrome")
        assert entry is not None and entry.name == "Chromium"
        assert "closest browser" in note
    finally:
        apps.refresh()


def test_chat_agent_reply_does_not_call_model(monkeypatch):
    import mitsu.brain.chat as chat

    async def fake_handle(text, profile, mem, provider=None, model=None, **kw):
        return agent.AgentReply("Found it.", "agent: file search")

    def no_provider(name):
        raise AssertionError("the model must not run for a disk action")

    monkeypatch.setattr(chat.agent_layer, "handle", fake_handle)
    monkeypatch.setattr(chat, "get_provider", no_provider)

    reply = asyncio.run(chat.reply("find notes.txt in my disk",
                                   _profile("/tmp"), MemoryStore()))
    assert reply.text == "Found it."
    assert reply.route_reason == "agent: file search"


def test_chat_stream_emits_agent_message(monkeypatch):
    import mitsu.brain.chat as chat

    async def fake_handle(text, profile, mem, provider=None, model=None, **kw):
        return agent.AgentReply("Found it.", "agent: file search",
                                activity=["Searching your disk…"])

    def no_provider(name):
        raise AssertionError("the model must not run for a disk action")

    monkeypatch.setattr(chat.agent_layer, "handle", fake_handle)
    monkeypatch.setattr(chat, "get_provider", no_provider)

    async def run():
        return [event async for event in chat.reply_stream(
            "find notes.txt in my disk", _profile("/tmp"), MemoryStore())]

    events = asyncio.run(run())
    assert events[0]["type"] == "activity"
    assert events[-1]["type"] == "message"
    assert events[-1]["text"] == "Found it."


def test_name_is_saved_from_conversation(monkeypatch):
    import mitsu.brain.chat as chat
    from mitsu.providers.base import ChatResult

    class P:
        async def chat(self, messages, model, **kw):
            return ChatResult(text="Nice to meet you.", model=model, provider="ollama")

    monkeypatch.setattr(chat, "get_provider", lambda name: P())
    profile = _profile("/tmp")
    mem = MemoryStore()
    reply = asyncio.run(chat.reply("my name is Virat", profile, mem,
                                   auto_route=False))
    assert reply.text == "Nice to meet you."
    assert profile.display_name == "Virat"
    assert any("Virat" in fact["fact"] for fact in mem.long_term)


def test_work_action_builds_locally_instead_of_opening_opencode(tmp_path):
    profile = _profile(tmp_path)
    propose = agent._work_action("build a dashboard for my notes", profile)
    assert propose is not None and propose.approval
    assert propose.approval["action"] == "build_project"
    assert propose.approval["level"] == policy.SENSITIVE
    assert "no OpenCode window" in propose.text
    # Plain chat is not hijacked into a coding task.
    assert agent._work_action("make a sandwich", profile) is None
    # An explicit /work request still uses OpenCode, but headless.
    explicit = agent._work_action("opencode write a haiku about code", profile)
    assert explicit is not None and explicit.approval
    assert explicit.approval["action"] == "run_opencode"


def test_opencode_approval_runs_and_reports_tools(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    propose = agent._work_action("opencode add a docstring", profile)
    assert propose is not None and propose.approval

    fake_cli = tmp_path / "opencode"
    fake_cli.write_text("")
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(fake_cli))

    class FakeStream:
        def __init__(self, lines):
            self.lines = list(lines)

        async def readline(self):
            return self.lines.pop(0) if self.lines else ""

        async def read(self):
            return ""

    class FakeProc:
        returncode = 0

        def __init__(self, lines):
            self.stdout = FakeStream(lines)
            self.stderr = FakeStream([])

        async def wait(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    seen = {}

    async def fake_exec(*args, **kwargs):
        seen.update(kwargs)
        return FakeProc([
            '{"type":"text","part":{"text":"Done."}}\n',
            '{"type":"tool_use","part":{"tool":"read"}}\n',
        ])

    monkeypatch.setattr(agent.asyncio, "create_subprocess_exec", fake_exec)
    token = "work-token"
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(
        propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert "Done." in result["text"]
    assert "Tools used: read" in result["text"]
    assert seen["cwd"] == str(tmp_path)
    assert seen["env"]["PWD"] == str(tmp_path)


def test_opencode_quota_error_is_honest(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    propose = agent._work_action("opencode add a docstring", profile)
    assert propose is not None and propose.approval

    fake_cli = tmp_path / "opencode"
    fake_cli.write_text("")
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(fake_cli))

    class FakeStream:
        def __init__(self, lines):
            self.lines = list(lines)

        async def readline(self):
            return self.lines.pop(0) if self.lines else ""

        async def read(self):
            return ""

    class FakeProc:
        returncode = 0

        def __init__(self, lines):
            self.stdout = FakeStream(lines)
            self.stderr = FakeStream([])

        async def wait(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    async def fake_exec(*args, **kwargs):
        return FakeProc([
            '{"type":"error","error":{"message":"credit_balance_exhausted"}}\n',
        ])

    monkeypatch.setattr(agent.asyncio, "create_subprocess_exec", fake_exec)
    token = "quota-token"
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(
        propose.approval["id"], token, profile))
    assert result["ok"] is False
    assert result["route"] == "agent: opencode quota"
    assert "out of credits" in result["text"].lower()


def test_work_dir_prefers_workspace_and_git_root(tmp_path):
    profile = _profile(tmp_path)
    assert agent._work_dir("fix app.py", profile) == str(tmp_path)

    empty = _profile("")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    target = repo / "src" / "app.py"
    target.write_text("x")
    assert agent._work_dir(f"fix {target}", empty) == str(repo)

    fallback = agent._work_dir("fix the bug", empty)
    assert fallback.endswith("Mitsu Workspace")


def test_save_this_to_a_file_uses_a_real_default_path(tmp_path):
    profile = _profile(tmp_path)
    mem = MemoryStore()
    mem.short.append({"role": "assistant", "content": "the draft"})
    reply = agent._write_action("save this to a file", profile, mem)
    assert reply is not None and reply.approval
    pending = agent._PENDING[reply.approval["id"]]
    assert pending["args"]["content"] == "the draft"
    assert pending["args"]["path"].startswith(str(tmp_path))
    assert pending["args"]["path"].endswith(".txt")


def test_save_this_to_a_named_file(tmp_path):
    profile = _profile(tmp_path)
    mem = MemoryStore()
    mem.short.append({"role": "assistant", "content": "named draft"})
    reply = agent._write_action("save this to a file named notes.txt", profile, mem)
    assert reply is not None and reply.approval
    pending = agent._PENDING[reply.approval["id"]]
    assert pending["args"]["path"] == str(tmp_path / "notes.txt")
    assert pending["args"]["content"] == "named draft"


def test_create_file_without_text_asks_for_text(tmp_path):
    profile = _profile(tmp_path)
    reply = agent._write_action("create a file", profile, MemoryStore())
    assert reply is not None
    assert "what should i write" in reply.text.lower()


def test_save_text_to_a_file_asks_for_the_missing_detail(tmp_path):
    profile = _profile(tmp_path)
    reply = agent._write_action("save text to a file", profile, MemoryStore())
    assert reply is not None
    assert "file name" in reply.text.lower()


def test_browser_search_opens_types_and_reports_results(monkeypatch, tmp_path):
    calls: list[tuple[str, dict]] = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "url": "https://www.bing.com/search?q=hello+world",
                "title": "hello world - Search",
                "results": [{"title": "Hello, world", "url": "https://example.com",
                             "snippet": "A small program."}],
                "image": "data:image/png;base64,AAA"}

    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent.handle("open browser and type hello world",
                                     _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: browser search"
    assert "hello world" in reply.text
    assert "Hello, world" in reply.text
    assert reply.image == "data:image/png;base64,AAA"
    assert calls == [("type_search", {"query": "hello world"})]


def test_named_browser_compound_command_searches_in_that_browser(monkeypatch, tmp_path):
    """'open brave and search for …' must drive Brave, not the app launcher."""
    calls: list[tuple[str, dict]] = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "url": "https://www.bing.com/search?q=arch+linux",
                "title": "arch linux - Search", "browser": "Brave",
                "results": [], "text": "results", "focused": True}

    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent.handle(
        "can you open brave and search for arch linux news",
        _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: browser search"
    assert calls == [("type_search", {"query": "arch linux news",
                                      "prefer": "brave"})]
    assert "brought its window to the front" in reply.text


def test_named_browser_go_to_uses_that_browser(monkeypatch, tmp_path):
    calls: list[tuple[str, dict]] = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "url": "https://example.com",
                "title": "Example Domain", "browser": "Firefox",
                "results": [], "text": "", "focused": False,
                "focus_supported": True}

    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent.handle("go to example.com in firefox",
                                     _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert calls == [("goto", {"url": "example.com", "prefer": "firefox"})]
    assert "couldn't bring its window to the front" in reply.text


def test_plain_open_url_hands_off_to_the_default_browser(monkeypatch):
    opened: list[str] = []

    def fake_do_open(target, emit, activity, mem=None):
        opened.append(target)
        return agent.AgentReply(f"Opening {target}.",
                                f"agent: opened {target}")

    async def fail_browser_run(action, **kwargs):
        raise AssertionError(
            "a plain URL open must not drive the managed browser window")

    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    monkeypatch.setattr("mitsu.browser.control.run", fail_browser_run)
    reply = asyncio.run(agent._browser_action(
        "open https://example.com", None, []))
    assert reply is not None
    assert reply.route == "agent: opened https://example.com"
    assert opened == ["https://example.com"]


def test_plain_open_url_falls_back_when_default_opener_fails(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_do_open(target, emit, activity, mem=None):
        return agent.AgentReply("no opener", f"agent: open failed ({target})")

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "url": kwargs.get("url"), "title": "Example"}

    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent._browser_action(
        "go to example.com", None, []))
    assert reply is not None
    assert reply.route == "agent: opened example.com"
    assert calls == [("goto", {"url": "example.com"})]


def test_plain_search_stays_a_chat_web_search(monkeypatch, tmp_path):
    """Only a named or explicit browser should open a browser window."""
    calls: list[tuple[str, dict]] = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True}

    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent._browser_action(
        "search for arch linux news", None, []))
    assert reply is None
    assert calls == []


@pytest.mark.parametrize("spoken,expected", [
    ("Brave", "brave"),
    ("brave browser", "brave"),
    ("Google Chrome", "chrome"),
    ("Microsoft Edge", "edge"),
    ("Firefox", "firefox"),
    ("the browser", ""),
    ("web browser", ""),
    ("my browser", ""),
])
def test_browser_prefer_maps_spoken_names(spoken, expected):
    assert agent._browser_prefer(spoken) == expected


def test_volume_is_a_real_action_not_a_refusal(monkeypatch, tmp_path):
    monkeypatch.setattr("mitsu.desktop.system.change_volume",
                        lambda delta: {"ok": True, "percent": 45,
                                       "muted": False})
    reply = asyncio.run(agent.handle("turn up the volume",
                                     _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: volume"
    assert "45%" in reply.text


def test_volume_failure_names_the_real_cause(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "mitsu.desktop.system.change_volume",
        lambda delta: {"ok": False, "error": "wpctl is not installed"})
    reply = asyncio.run(agent.handle("turn up the volume",
                                     _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: volume failed"
    assert "wpctl is not installed" in reply.text


def test_unknown_action_gets_an_honest_capability_reply(tmp_path):
    # "hibernate" has no built-in action and no work-loop tool path, so it
    # must still get the honest unsupported reply. (Installs etc. are now
    # genuinely attempted by the autonomous work loop.)
    reply = asyncio.run(agent.handle("hibernate the laptop", _profile(tmp_path),
                                     MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: unsupported action"
    assert "won't pretend" in reply.text


def test_edit_replaces_text_after_approval(monkeypatch, tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("hello world\n")
    profile = _profile(tmp_path)
    propose = agent._edit_action("replace hello with goodbye in notes.txt", profile)
    assert propose is not None and propose.approval
    assert propose.approval["action"] == "edit_file"
    token = "edit-token"
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert target.read_text() == "goodbye world\n"


def test_edit_reports_missing_text_without_changing_file(tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("hello world\n")
    reply = agent._edit_action("replace nope with yes in notes.txt",
                               _profile(tmp_path))
    assert reply is not None
    assert "couldn't find" in reply.text.lower()
    assert target.read_text() == "hello world\n"


def test_code_action_drafts_a_file_change_with_backup(monkeypatch, tmp_path):
    target = tmp_path / "app.py"
    target.write_text("def hello():\n    return 'hi'\n")

    class FakeProvider:
        async def chat(self, messages, model, **kw):
            from mitsu.providers.base import ChatResult
            return ChatResult(text="```python\ndef hello():\n    return 'hello'\n```",
                              model=model, provider="fake")

    monkeypatch.setattr("mitsu.providers.registry.get_provider",
                        lambda name: FakeProvider())
    reply = asyncio.run(agent._code_action(
        "fix the greeting in app.py", _profile(tmp_path), "fake", "fake-model",
        None, []))
    assert reply is not None and reply.approval
    token = "code-token"
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(reply.approval["id"], token,
                                               _profile(tmp_path)))
    assert result["ok"] is True
    assert target.read_text() == "def hello():\n    return 'hello'\n"
    assert (tmp_path / "app.py.mitsu.bak").read_text() == \
        "def hello():\n    return 'hi'\n"


def test_code_phrasing_with_trailing_instruction_stays_in_mitsu(monkeypatch, tmp_path):
    """'fix X in app.py to do Y' must not fall through to OpenCode.

    The filename regex used to swallow "to return hello" into the path, so
    the suffix check failed and the request was handed to OpenCode instead
    of being drafted here.
    """
    target = tmp_path / "app.py"
    target.write_text("def hello():\n    return 'hi'\n")

    class FakeProvider:
        async def chat(self, messages, model, **kw):
            from mitsu.providers.base import ChatResult
            return ChatResult(text="def hello():\n    return 'hello'\n",
                              model=model, provider="fake")

    monkeypatch.setattr("mitsu.providers.registry.get_provider",
                        lambda name: FakeProvider())
    reply = asyncio.run(agent._code_action(
        "fix the greeting in app.py to return hello",
        _profile(tmp_path), "fake", "fake-model", None, []))
    assert reply is not None
    assert reply.route == "agent: code approval"
    assert reply.approval["action"] == "write_file"
    queued = agent._PENDING[reply.approval["id"]]
    assert queued["args"]["path"] == str(target)


def test_code_phrasing_with_file_first_parses(tmp_path):
    assert agent._split_path_instruction("app.py to return hello",
                                         "the greeting") == (
        "app.py", "the greeting to return hello")
    match = agent._CODE_TARGET.match("fix app.py so it returns hello")
    assert match and match.group(1) == "app.py"


def test_remember_turn_keeps_credentials_off_disk(monkeypatch):
    mem = MemoryStore()
    mem.remember_turn("user", "my password is hunter2")
    mem.remember_turn("assistant", "I'll keep hunter2 in mind for later.")
    blob = " ".join(t["content"] for t in mem.short)
    assert "hunter2" not in blob
    assert "credential" in mem.short[0]["content"]
    # The conversation still exists, it is just scrubbed.
    assert len(mem.short) == 2


def test_remember_turn_leaves_normal_text_alone(monkeypatch):
    mem = MemoryStore()
    mem.remember_turn("user", "my name is Mitsuki")
    mem.remember_turn("assistant", "Nice to meet you, Mitsuki.")
    assert mem.short[0]["content"] == "my name is Mitsuki"
    assert mem.short[1]["content"] == "Nice to meet you, Mitsuki."


def test_build_a_game_is_real_work_not_chat(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    monkeypatch.setattr(agent, "queue_action",
                        lambda kind, args, summary, level: {
                            "id": "p1", "action": kind, "summary": summary,
                            "level": level, "args": args})
    reply = agent._work_action(
        "Can you build a game for Karana like Fruit Ninja right now?", profile)
    assert reply is not None
    assert reply.approval["action"] == "build_project"
    assert "Fruit Ninja" in reply.approval["args"]["goal"]
    # Ordinary chat still stays chat.
    assert agent._work_action("make a sandwich", profile) is None
    assert agent._work_action("write a poem about rain", profile) is None


def test_open_after_site_name_opens_the_real_site(monkeypatch, tmp_path):
    calls: list[str] = []

    def fake_do_open(target, emit, activity, mem=None):
        calls.append(target)
        return agent.AgentReply(f"Opening {target}.", f"agent: opened {target}")

    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    reply = asyncio.run(agent._open_action(
        "Google AI Studios, open the website now.",
        _profile(tmp_path), MemoryStore(), None, []))
    assert reply is not None
    assert calls == ["https://aistudio.google.com"]


def test_google_open_request_is_not_treated_as_a_search(monkeypatch):
    reply = asyncio.run(agent._web_search_action(
        "Google AI Studios, open the website now.", None, []))
    assert reply is None


def test_unknown_open_target_searches_and_opens_the_top_result(monkeypatch,
                                                               tmp_path):
    from mitsu.research.engine import Source

    async def fake_search(query, limit=5):
        assert query == "Air Studio course"
        return [Source(title="AI Studio course", url="https://example.com/course",
                       snippet="Enrollment is open.")]

    def fake_do_open(target, emit, activity, mem=None):
        if target.startswith("http"):
            return agent.AgentReply(f"Opening {target}.",
                                    f"agent: opened {target}")
        return agent.AgentReply(
            "I couldn't find an app called 'Air Studio course'.",
            "agent: open failed (Air Studio course)")

    monkeypatch.setattr("mitsu.research.engine.web_search", fake_search)
    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    reply = asyncio.run(agent._open_action(
        "Open Air Studio course and let me know that if I can still use it or not.",
        _profile(tmp_path), MemoryStore(), None, []))
    assert reply is not None
    assert "top result" in reply.text
    assert "https://example.com/course" in reply.text


def test_open_followup_is_answered_from_the_page(monkeypatch, tmp_path):
    from mitsu.research.engine import Source

    async def fake_search(query, limit=5):
        return [Source(title="Course", url="https://example.com/course",
                       snippet="")]

    async def fake_run(action, **kwargs):
        assert action == "goto"
        return {"ok": True, "url": "https://example.com/course",
                "title": "Course", "text": "Enrollment closes in 2027."}

    async def fake_answer(question, page, provider, model):
        # The polite frame is stripped; the model gets the real question.
        assert question == "if I can still use it or not."
        assert "2027" in page["text"]
        return "Yes — enrollment closes in 2027."

    monkeypatch.setattr("mitsu.research.engine.web_search", fake_search)
    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    monkeypatch.setattr(agent, "_answer_from_page", fake_answer)
    reply = asyncio.run(agent._open_action(
        "Open Air Studio course and let me know that if I can still use it or not.",
        _profile(tmp_path), MemoryStore(), None, []))
    assert reply is not None
    assert "enrollment closes in 2027" in reply.text.lower()


def test_answer_from_page_resolves_auto_provider(monkeypatch):
    calls: dict = {}

    class FakeProvider:
        async def chat(self, messages, model):
            from mitsu.providers.base import ChatResult
            calls["model"] = model
            calls["question"] = messages[-1].content
            return ChatResult(text="Yes.", model=model, provider="gemini")

    monkeypatch.setattr("mitsu.providers.registry.smart_default",
                        lambda: {"provider": "gemini",
                                 "model": "gemini-2.5-flash"})
    monkeypatch.setattr("mitsu.providers.registry.get_provider",
                        lambda name: FakeProvider())
    answer = asyncio.run(agent._answer_from_page(
        "can I still use it?",
        {"url": "https://example.com", "text": "Enrollment is open."},
        None, None))
    assert answer == "Yes."
    assert calls["model"] == "gemini-2.5-flash"
    assert "can I still use it?" in calls["question"]


def test_open_url_falls_back_to_browser_when_xdg_open_hangs(monkeypatch):
    def fake_do_open(target, emit, activity, mem=None):
        return agent.AgentReply(
            f"Command ['/usr/bin/xdg-open', '{target}'] timed out after 10 seconds",
            f"agent: open failed ({target})")

    async def fake_run(action, **kwargs):
        assert action == "goto"
        assert kwargs["url"] == "https://aistudio.google.com"
        return {"ok": True, "url": "https://aistudio.google.com",
                "title": "AI Studio"}

    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent._open_url_target(
        "https://aistudio.google.com", None, []))
    assert reply.route == "agent: opened https://aistudio.google.com"


def test_open_url_keeps_the_error_when_the_browser_fails_too(monkeypatch):
    def fake_do_open(target, emit, activity, mem=None):
        return agent.AgentReply("timed out", f"agent: open failed ({target})")

    async def fake_run(action, **kwargs):
        return {"ok": False, "error": "no browser"}

    monkeypatch.setattr(agent, "_do_open", fake_do_open)
    monkeypatch.setattr("mitsu.browser.control.run", fake_run)
    reply = asyncio.run(agent._open_url_target(
        "https://aistudio.google.com", None, []))
    assert reply.route == "agent: open failed (https://aistudio.google.com)"


def test_answer_from_page_keeps_a_named_provider_on_its_own_model(monkeypatch):
    calls: dict = {}

    class FakeProvider:
        async def chat(self, messages, model):
            from mitsu.providers.base import ChatResult
            calls["model"] = model
            return ChatResult(text="Yes.", model=model, provider="gemini")

    # The local default must not leak into a named cloud provider.
    monkeypatch.setattr("mitsu.providers.registry.smart_default",
                        lambda: {"provider": "ollama",
                                 "model": "lfm3-omni:latest"})
    monkeypatch.setattr("mitsu.providers.registry.get_provider",
                        lambda name: FakeProvider())
    answer = asyncio.run(agent._answer_from_page(
        "can I still use it?", {"text": "Enrollment is open."}, "gemini", None))
    assert answer == "Yes."
    assert calls["model"] == "gemini-2.5-flash"


def test_app_named_like_another_exec_keeps_its_own_entry(monkeypatch, tmp_path):
    from mitsu.desktop import apps

    monkeypatch.setenv("MITSU_APP_DIRS", str(tmp_path))
    (tmp_path / "konsole.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Konsole\nExec=/bin/true\n")
    (tmp_path / "anifetch.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Anifetch\n"
        "Exec=konsole --hold -e anifetch\n")
    apps.refresh()
    try:
        entry, _, _ = apps.resolve("Konsole")
        assert entry is not None
        assert entry.name == "Konsole"
    finally:
        apps.refresh()


def test_type_action_queues_approval_with_text(monkeypatch, tmp_path):
    from mitsu.desktop import apps

    entry = apps.AppEntry(id="kate", name="Kate", exec="/bin/true",
                          path=tmp_path / "kate.desktop")
    monkeypatch.setattr(agent.app_tools, "resolve",
                        lambda query: (entry, "", []))
    reply = agent._desktop_action("type hello world into Kate")
    assert reply is not None and reply.approval
    assert reply.route == "agent: type approval"
    queued = agent._PENDING[reply.approval["id"]]["args"]
    assert queued == {"action": "type", "text": "hello world", "app": "Kate"}


def test_key_action_queues_a_real_key_combo():
    reply = agent._desktop_action("press ctrl+alt+t")
    assert reply is not None and reply.approval
    queued = agent._PENDING[reply.approval["id"]]["args"]
    assert queued == {"action": "key", "key": "ctrl+alt+t"}


def test_unknown_key_is_not_claimed():
    assert agent._desktop_action("press the button in the app") is None


def test_clipboard_copy_and_read(monkeypatch):
    monkeypatch.setattr("mitsu.desktop.control.copy_text",
                        lambda text: {"ok": True, "chars": len(text)})
    copied = agent._desktop_action("copy hello there to the clipboard")
    assert copied is not None and "copied" in copied.text.lower()

    monkeypatch.setattr("mitsu.desktop.control.paste_text",
                        lambda: {"ok": True, "text": "hello there"})
    read = agent._desktop_action("what's on my clipboard?")
    assert read is not None and "hello there" in read.text


def test_make_folder_needs_approval_then_creates_it(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    propose = agent._file_op_action("make a folder called mitsu-test", profile)
    assert propose is not None and propose.approval
    assert not (tmp_path / "mitsu-test").exists()

    token = "mkdir-token"
    policy.grant(token)
    result = asyncio.run(
        agent.execute_pending(propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert (tmp_path / "mitsu-test").is_dir()


def test_move_and_trash_real_files(monkeypatch, tmp_path):
    profile = _profile(tmp_path)
    source = tmp_path / "draft.txt"
    source.write_text("x")

    propose = agent._file_op_action("rename draft.txt to final.txt", profile)
    assert propose is not None and propose.approval
    token = "move-token"
    policy.grant(token)
    result = asyncio.run(
        agent.execute_pending(propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert (tmp_path / "final.txt").exists()
    assert not source.exists()

    monkeypatch.setattr(
        agent, "_trash_file",
        lambda path: (path.unlink(), {"ok": True})[1])
    propose = agent._file_op_action("delete final.txt", profile)
    assert propose is not None and propose.approval
    token = "trash-token"
    policy.grant(token)
    result = asyncio.run(
        agent.execute_pending(propose.approval["id"], token, profile))
    assert result["ok"] is True
    assert not (tmp_path / "final.txt").exists()


def test_open_file_with_named_app(monkeypatch, tmp_path):
    from mitsu.desktop import apps

    report = tmp_path / "report.txt"
    report.write_text("x")
    entry = apps.AppEntry(id="kate", name="Kate", exec="/bin/true",
                          path=tmp_path / "kate.desktop")
    monkeypatch.setattr(agent.app_tools, "resolve",
                        lambda query: (entry, "", []))
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        agent.app_tools, "launch_with",
        lambda app, path: calls.append((app, path)) or {"ok": True})
    reply = asyncio.run(agent._open_action(
        "open report.txt with Kate", _profile(tmp_path), MemoryStore(), None, []))
    assert reply is not None
    assert reply.route == "agent: opened with app"
    assert calls == [("Kate", str(report))]


def test_trash_falls_back_to_the_xdg_trash(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    victim = tmp_path / "old.txt"
    victim.write_text("bye")

    result = agent._trash_file(victim)
    assert result["ok"] is True
    assert not victim.exists()
    trashed = tmp_path / ".local" / "share" / "Trash" / "files" / "old.txt"
    assert trashed.read_text() == "bye"
    info = tmp_path / ".local" / "share" / "Trash" / "info" / "old.txt.trashinfo"
    assert "DeletionDate=" in info.read_text()


def test_key_args_maps_spoken_keys_to_wtype():
    from mitsu.desktop.control import key_args

    assert key_args("enter") == ["-k", "Return"]
    assert key_args("super") == ["-k", "Super_L"]
    assert key_args("page down") == ["-k", "Next"]
    assert key_args("ctrl+alt+t") == [
        "-M", "ctrl", "-M", "alt", "-k", "t", "-m", "alt", "-m", "ctrl"]
    assert key_args("ctrl+shift") == [
        "-M", "ctrl", "-k", "Shift_L", "-m", "ctrl"]
    assert key_args("not a real key name") is None


def _no_external_launch(monkeypatch) -> list[str]:
    calls: list[str] = []

    def launch(target):
        calls.append(target)
        return {"ok": True}

    monkeypatch.setattr("mitsu.desktop.control._launch", launch)
    monkeypatch.setattr("mitsu.desktop.apps.launch", launch)
    return calls


POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="live personal terminal sessions need POSIX PTYs")


@POSIX_ONLY
def test_open_terminal_opens_a_personal_in_app_session(monkeypatch, tmp_path,
                                                       term_mgr):
    calls = _no_external_launch(monkeypatch)
    profile = _profile(tmp_path)
    for phrase in ("open terminal", "open a new terminal.",
                   "launch my personal shell"):
        reply = asyncio.run(agent.handle(phrase, profile, MemoryStore()))
        assert reply is not None, phrase
        assert reply.route == "agent: terminal opened", (phrase, reply.text)
        assert reply.approval is None
        assert "terminal dock" in reply.text.lower()

    assert calls == []  # never launches the external terminal app
    sessions = term_mgr.list()
    assert len(sessions) == 3
    assert all(s["status"] == "running" for s in sessions)
    assert all(s["cwd"] == str(tmp_path.resolve()) for s in sessions)


@POSIX_ONLY
def test_open_terminal_and_run_requires_approval_then_sends(monkeypatch,
                                                            tmp_path,
                                                            term_mgr):
    calls = _no_external_launch(monkeypatch)
    profile = _profile(tmp_path)
    phrase = "open a terminal and run printf 'TOKEN_%s\\n' ABCD"
    reply = asyncio.run(agent.handle(phrase, profile, MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: terminal approval"
    assert reply.approval and reply.approval["action"] == "terminal_run"
    assert reply.approval["level"] == policy.CONFIRM
    assert "printf" in reply.approval["summary"]
    assert calls == []

    pid = reply.approval["id"]
    queued = agent._PENDING[pid]
    sid = queued["args"]["id"]
    cmd = queued["args"]["cmd"]
    assert cmd == "printf 'TOKEN_%s\\n' ABCD"
    session = term_mgr.get_or_none(sid)
    assert session is not None and session.status == "running"
    time.sleep(0.1)
    assert not re.search(r"(?m)^TOKEN_ABCD$", session.output())

    token = "term-send-" + pid
    policy.grant(token)
    result = asyncio.run(agent.execute_pending(pid, token, profile))
    assert result["ok"] is True
    assert result["route"] == "agent: terminal command sent"
    assert sid in result["text"]
    assert not policy.is_granted(token)
    assert _wait_for(lambda: re.search(r"(?m)^TOKEN_ABCD$", session.output()))

    # The approval is one-shot: replaying the same pending id is expired.
    replay = asyncio.run(agent.execute_pending(pid, token, profile))
    assert replay["ok"] is False and "expired" in replay["route"]


@POSIX_ONLY
def test_open_terminal_and_run_phrasings_queue_the_right_command(
        monkeypatch, tmp_path, term_mgr):
    _no_external_launch(monkeypatch)
    profile = _profile(tmp_path)
    cases = {
        "open a terminal, run echo P1": "echo P1",
        "open terminal to run echo P2.": "echo P2",
        "open a new shell and execute echo P3": "echo P3",
    }
    for phrase, expected in cases.items():
        reply = asyncio.run(agent.handle(phrase, profile, MemoryStore()))
        assert reply is not None and reply.approval, phrase
        assert reply.approval["action"] == "terminal_run"
        pid = reply.approval["id"]
        assert agent._PENDING[pid]["args"]["cmd"] == expected, (phrase, reply.text)
        agent._PENDING.pop(pid, None)
    assert len(term_mgr.list()) == 3


@POSIX_ONLY
def test_open_terminal_blocks_destructive_command_before_creating(
        monkeypatch, tmp_path, term_mgr):
    calls = _no_external_launch(monkeypatch)
    reply = asyncio.run(agent.handle("open a terminal and run rm -rf /",
                                     _profile(tmp_path), MemoryStore()))
    assert reply is not None
    assert reply.route == "agent: terminal command blocked"
    assert reply.approval is None
    assert "blocklist" in reply.text.lower()
    assert calls == []
    assert term_mgr.list() == []


@POSIX_ONLY
def test_terminal_approval_denial_and_closed_session_are_honest(
        monkeypatch, tmp_path, term_mgr):
    _no_external_launch(monkeypatch)
    profile = _profile(tmp_path)

    denied_reply = asyncio.run(agent.handle(
        "open terminal and run echo NEVER_SENT", profile, MemoryStore()))
    assert denied_reply is not None and denied_reply.approval
    pid = denied_reply.approval["id"]
    sid = agent._PENDING[pid]["args"]["id"]
    session = term_mgr.get_or_none(sid)
    denied = asyncio.run(agent.execute_pending(pid, "", profile))
    assert denied["ok"] is False and "won't" in denied["text"].lower()
    time.sleep(0.1)
    assert "NEVER_SENT" not in session.output()

    closed_reply = asyncio.run(agent.handle(
        "open terminal and run echo GONE_SOON", profile, MemoryStore()))
    assert closed_reply is not None and closed_reply.approval
    closed_pid = closed_reply.approval["id"]
    closed_sid = agent._PENDING[closed_pid]["args"]["id"]
    term_mgr.close(closed_sid)
    token = "term-closed-" + closed_pid
    policy.grant(token)
    result = asyncio.run(
        agent.execute_pending(closed_pid, token, profile))
    assert result["ok"] is False
    assert result["route"] == "agent: terminal missing"
    assert "closed" in result["text"].lower()
    assert not policy.is_granted(token)
