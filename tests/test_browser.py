"""Browser control must find a real Chromium on every supported OS.

Chrome is not on PATH on Windows or macOS, so the old PATH-only lookup found
nothing there and the browser action failed with a Playwright error that
gave the user no idea what to install.
"""
import sys

import pytest

from mitsu.browser import control


def test_find_browser_windows_program_files(monkeypatch, tmp_path):
    exe = tmp_path.joinpath("Google", "Chrome", "Application", "chrome.exe")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert control.find_browser() == str(exe)


def test_find_browser_windows_local_appdata(monkeypatch, tmp_path):
    exe = tmp_path.joinpath("BraveSoftware", "Brave-Browser", "Application",
                            "brave.exe")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("PROGRAMFILES", raising=False)
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert control.find_browser() == str(exe)


def test_find_browser_windows_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES(X86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    assert control.find_browser() == ""


def test_find_browser_macos(monkeypatch, tmp_path):
    app = tmp_path / "Google Chrome"
    app.write_text("")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(control, "_MAC_APPS", (str(app),))
    assert control.find_browser() == str(app)


def test_find_browser_linux_uses_path(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(control.shutil, "which",
                        lambda name: "/usr/bin/chromium" if name == "chromium" else None)
    assert control.find_browser() == "/usr/bin/chromium"


@pytest.mark.parametrize("platform,marker", [
    ("win32", "Windows NT 10.0"),
    ("darwin", "Macintosh"),
    ("linux", "X11; Linux"),
])
def test_user_agent_matches_platform(monkeypatch, platform, marker):
    monkeypatch.setattr(sys, "platform", platform)
    ua = control._user_agent()
    assert marker in ua
    assert "Chrome/" in ua


def test_default_target_drives_chromium_default(monkeypatch, tmp_path):
    exe = tmp_path / "brave"
    exe.write_text("")
    monkeypatch.delenv("MITSU_BROWSER", raising=False)
    monkeypatch.setattr(control, "default_browser", lambda: {
        "name": "Brave", "exe": str(exe), "id": "brave-browser.desktop",
        "chromium": True, "via": "xdg-settings"})
    target = control.default_target()
    assert target["drivable"] is True
    assert target["name"] == "Brave"
    assert target["source"] == "default"
    assert target["exe"] == str(exe)


def test_default_target_firefox_falls_back_to_own_chromium(monkeypatch):
    monkeypatch.delenv("MITSU_BROWSER", raising=False)
    monkeypatch.setattr(control, "default_browser", lambda: {
        "name": "Firefox", "exe": "/usr/bin/firefox",
        "id": "firefox.desktop", "chromium": False, "via": "xdg-settings"})
    monkeypatch.setattr(control, "find_browser", lambda: "/usr/bin/chromium")
    target = control.default_target()
    # Unnamed web work must stay in Mitsu's OWN browser, not Firefox.
    assert target["drivable"] is True
    assert target["exe"] == "/usr/bin/chromium"
    assert target["name"] == "chromium"
    assert target["source"] == "fallback"


def test_default_target_override_wins(monkeypatch):
    monkeypatch.setenv("MITSU_BROWSER", "brave")
    monkeypatch.setattr(control.shutil, "which",
                        lambda name: "/usr/bin/brave" if name == "brave" else None)
    target = control.default_target()
    assert target["drivable"] is True
    assert target["source"] == "override"
    assert target["exe"] == "/usr/bin/brave"


def test_default_only_opens_default_and_does_not_claim_typing(monkeypatch):
    import asyncio

    opened = []
    monkeypatch.setattr(control, "default_target", lambda: {
        "exe": "/usr/bin/firefox", "name": "Firefox",
        "drivable": False, "source": "default"})
    monkeypatch.setattr(control, "open_default",
                        lambda url: opened.append(url) or {
                            "ok": True, "name": "Firefox"})

    async def no_read(url):
        return {}

    monkeypatch.setattr(control, "_read_headless", no_read)
    result = asyncio.run(control._default_only("type_search", query="mitsu"))
    assert result["ok"] is True
    assert result["typed"] is False
    assert result["readable"] is False
    assert result["browser"] == "Firefox"
    assert "google.com/search" in opened[0]


def test_run_routes_non_chromium_default_to_the_os(monkeypatch):
    import asyncio

    monkeypatch.setattr(control, "default_target", lambda: {
        "exe": "", "name": "Firefox", "drivable": False, "source": "default"})

    async def fake(action, *, query="", url=""):
        return {"ok": True, "browser": "Firefox", "typed": False,
                "readable": False, "results": [], "url": "x", "query": query}

    monkeypatch.setattr(control, "_default_only", fake)
    result = asyncio.run(control.run("type_search", query="mitsu"))
    assert result["browser"] == "Firefox"
    assert result["typed"] is False


def test_focus_result_records_a_refused_focus(monkeypatch):
    """A launched window that niri will not focus must not look visible."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        "mitsu.desktop.control.focus_window",
        lambda app="", title="": {"ok": False, "supported": True,
                                  "error": "no matching window is open"})
    result = control._focus_result(
        {"ok": True, "browser": "Brave", "title": "Example Domain"}, "Brave")
    assert result["focused"] is False
    assert result["focus_supported"] is True
    assert "no matching window" in result["focus_error"]


def test_focus_result_records_success(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    seen = []

    def fake_focus(app="", title=""):
        seen.append((app, title))
        return {"ok": True, "supported": True, "id": 18}

    monkeypatch.setattr("mitsu.desktop.control.focus_window", fake_focus)
    result = control._focus_result(
        {"ok": True, "browser": "Brave", "title": "Example Domain"}, "Brave")
    assert result["focused"] is True
    assert seen == [("brave", "Example Domain")]


def test_run_honors_a_named_non_chromium_browser(monkeypatch):
    import asyncio

    seen = []

    monkeypatch.setattr(control, "default_target", lambda prefer="": {
        "exe": "", "name": "Firefox", "drivable": False, "source": "named"})

    async def fake_default(action, *, query="", url="", prefer=""):
        seen.append((action, query, prefer))
        return {"ok": True, "browser": "Firefox", "typed": False,
                "readable": False, "results": [], "url": "x", "query": query}

    monkeypatch.setattr(control, "_default_only", fake_default)
    result = asyncio.run(control.run("type_search", query="mitsu",
                                     prefer="firefox"))
    assert result["browser"] == "Firefox"
    assert seen == [("type_search", "mitsu", "firefox")]


def test_open_default_uses_resolved_executable(monkeypatch, tmp_path):
    from mitsu.browser import default as default_mod

    exe = tmp_path / "brave"
    exe.write_text("")
    monkeypatch.setattr(default_mod, "default_browser",
                        lambda: {"name": "Brave", "exe": str(exe)})
    calls = []
    monkeypatch.setattr(default_mod.subprocess, "Popen",
                        lambda argv, **kw: calls.append(argv))
    out = default_mod.open_default("https://example.com")
    assert out == {"ok": True, "name": "Brave"}
    assert calls[0] == [str(exe), "https://example.com"]


def test_capture_b64_keeps_native_resolution(monkeypatch):
    import base64
    import io

    from PIL import Image

    from mitsu.desktop import see

    image = Image.new("RGB", (2560, 1440), "white")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    payload = ("data:image/png;base64,"
               + base64.b64encode(buffer.getvalue()).decode())
    monkeypatch.setattr("mitsu.desktop.control._screenshot",
                        lambda: {"ok": True, "data_url": payload,
                                 "size": image.size})
    raw = base64.b64decode(see.capture_b64())
    assert Image.open(io.BytesIO(raw)).size == (2560, 1440)


def test_session_reopens_after_the_window_is_closed():
    import asyncio

    class FakePage:
        def __init__(self):
            self.closed = False

        def is_closed(self):
            return self.closed

    class FakeContext:
        def __init__(self, page):
            self.page = page
            self.closed = False

        def is_closed(self):
            return self.closed

        async def new_page(self):
            return self.page

    class FakeBrowser:
        def __init__(self):
            self.contexts = 0

        def is_connected(self):
            return True

        async def new_context(self, **kwargs):
            self.contexts += 1
            return FakeContext(FakePage())

    session = control.BrowserSession()
    session._pw = object()  # already started
    session._browser = FakeBrowser()
    old_page = FakePage()
    old_page.closed = True
    old_context = FakeContext(old_page)
    old_context.closed = True
    session._context = old_context
    session._page = old_page

    page = asyncio.run(session._ensure())
    assert not page.is_closed()
    assert page is not old_page
    assert session._browser.contexts == 1


def test_session_reopens_when_the_context_closed_but_page_lags():
    import asyncio

    class FakePage:
        def __init__(self):
            self.closed = False

        def is_closed(self):
            return self.closed

    class FakeContext:
        def __init__(self, page):
            self.page = page
            self.closed = False

        def is_closed(self):
            return self.closed

        async def new_page(self):
            return self.page

    class FakeBrowser:
        def __init__(self):
            self.contexts = 0

        def is_connected(self):
            return True

        async def new_context(self, **kwargs):
            self.contexts += 1
            return FakeContext(FakePage())

    session = control.BrowserSession()
    session._pw = object()
    session._browser = FakeBrowser()
    old_page = FakePage()          # still reports open, as Playwright can
    old_context = FakeContext(old_page)
    old_context.closed = True
    session._context = old_context
    session._page = old_page

    page = asyncio.run(session._ensure())
    assert page is not old_page
    assert not page.is_closed()
    assert session._browser.contexts == 1


def test_default_keeps_the_open_browser_instead_of_relaunching():
    import asyncio

    class FakeBrowser:
        def is_connected(self):
            return True

    class FakePage:
        def is_closed(self):
            return False

    session = control.BrowserSession()
    browser = FakeBrowser()
    page = FakePage()
    session._browser = browser
    session._prefer = "brave"
    session._page = page

    asyncio.run(session.configure(""))
    assert session._browser is browser
    assert session._page is page
    assert session._prefer == ""


def test_bare_open_reuses_the_page_without_navigating():
    import asyncio

    class FakePage:
        url = "https://example.com/"

        def is_closed(self):
            return False

        async def inner_text(self, selector):
            return "already open"

        async def screenshot(self, **kwargs):
            return b"png"

        async def title(self):
            return "Example"

        async def goto(self, *args, **kwargs):
            raise AssertionError("must not navigate")

    session = control.BrowserSession()
    session._page = FakePage()
    result = asyncio.run(session.open())
    assert result["ok"] is True
    assert result["url"] == "https://example.com/"
    assert result["text"] == "already open"


def test_launch_lets_the_browser_create_a_real_window():
    """Playwright's --no-startup-window leaves Brave running with no window.

    The action then claims the browser is open while nothing is on screen.
    """
    kwargs = control._launch_kwargs(False)
    assert kwargs["headless"] is False
    assert "--no-startup-window" in kwargs["ignore_default_args"]
    assert "--start-maximized" in kwargs["args"]


def test_persistent_profile_is_reused_and_its_first_tab_is_kept(monkeypatch,
                                                               tmp_path):
    import asyncio
    from types import SimpleNamespace

    class FakePage:
        def is_closed(self):
            return False

    first = FakePage()
    made = []

    class FakeContext:
        pages = [first]
        browser = None

        def is_closed(self):
            return False

        async def new_page(self):
            made.append(True)
            return FakePage()

    class FakeChromium:
        async def launch_persistent_context(self, profile, **kwargs):
            made.append(profile)
            assert kwargs["no_viewport"] is True
            return FakeContext()

    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MITSU_BROWSER_PROFILE", str(tmp_path / "browser"))
    monkeypatch.setattr(control, "default_target", lambda prefer="": {
        "exe": "", "name": "Brave", "drivable": True, "source": "default"})
    session = control.BrowserSession()
    session._pw = SimpleNamespace(chromium=FakeChromium())

    page = asyncio.run(session._ensure())
    assert page is first
    assert made[0] == str(tmp_path / "browser")
    assert True not in made



def test_brave_result_redirect_becomes_the_displayed_destination():
    assert control._result_url(
        "https://search.brave.com/go/v1#opaque", 
        "github.com \u203a owner \u203a repo") == "https://github.com/owner/repo"


def test_display_url_keeps_a_real_url_untouched():
    assert control._display_url("https://example.com/a/b") == (
        "https://example.com/a/b")


def test_busy_real_profile_asks_before_closing_brave(monkeypatch):
    import asyncio
    from mitsu.brain import agent

    async def busy(action, **kwargs):
        return {"ok": False, "blocked": "profile_busy", "pid": 4242,
                "browser": "Brave", "profile": "/home/u/.config/Brave",
                "error": "Brave is already open with your own profile."}

    monkeypatch.setattr(control, "run", busy)
    reply = asyncio.run(agent._browser_action("open the browser", None, []))
    assert reply is not None
    assert reply.approval is not None
    assert reply.approval["action"] == "browser_takeover"
    assert "your own profile" in reply.text


def test_launch_uses_the_real_keyring_and_keeps_extensions():
    kwargs = control._launch_kwargs(False)
    assert "--disable-extensions" in kwargs["ignore_default_args"]
    assert "--password-store=basic" in kwargs["ignore_default_args"]
    assert "--password-store=gnome-libsecret" in kwargs["args"]
