"""Mitsu's personal Browser dock: shared live viewport the user can drive
while Mitsu works in the same page, plus autonomous skill selection."""
import asyncio
from pathlib import Path

from mitsu.browser import control


class FakeMouse:
    def __init__(self):
        self.clicks = []
        self.wheels = []

    async def click(self, x, y, button="left", click_count=1):
        self.clicks.append((x, y, button, click_count))

    async def wheel(self, dx, dy):
        self.wheels.append((dx, dy))


class FakeKeyboard:
    def __init__(self):
        self.typed = []
        self.pressed = []

    async def type(self, text):
        self.typed.append(text)

    async def press(self, key):
        self.pressed.append(key)


class FakePage:
    def __init__(self):
        self.url = "https://example.com/"
        self.mouse = FakeMouse()
        self.keyboard = FakeKeyboard()
        self.viewport_size = {"width": 800, "height": 600}

    def is_closed(self):
        return False

    async def title(self):
        return "Example Domain"

    async def evaluate(self, script):
        return {"width": 800, "height": 600}

    async def screenshot(self, **kwargs):
        return b"\xff\xd8fake-jpeg"

    async def wait_for_timeout(self, ms):
        return None


class FakeContext:
    def __init__(self, page):
        self.pages = [page]

    def is_closed(self):
        return False


def _session_with_page(page):
    session = control.BrowserSession()
    session._page = page
    session._context = FakeContext(page)
    session._label = "Brave"
    return session


def test_panel_status_never_launches(monkeypatch):
    session = control.BrowserSession()

    async def boom():
        raise AssertionError("_ensure must not run for a status check")

    monkeypatch.setattr(session, "_ensure", boom)
    result = asyncio.run(session.panel_status())
    assert result["open"] is False


def test_panel_click_type_key_scroll_drive_the_page():
    page = FakePage()
    session = _session_with_page(page)

    out = asyncio.run(session.panel_click_at(120, 45))
    assert out["open"] is True
    assert out["viewport"] == {"width": 800, "height": 600}
    assert out["image"].startswith("data:image/jpeg;base64,")
    assert page.mouse.clicks == [(120.0, 45.0, "left", 1)]

    asyncio.run(session.panel_type("hello", enter=True))
    assert page.keyboard.typed == ["hello"]
    assert page.keyboard.pressed == ["Enter"]

    asyncio.run(session.panel_key("ctrl+c"))
    assert page.keyboard.pressed[-1] == "Control+c"

    asyncio.run(session.panel_scroll(0, 600))
    assert page.mouse.wheels == [(0.0, 600.0)]


def test_run_dispatches_panel_click(monkeypatch):
    page = FakePage()
    session = _session_with_page(page)
    monkeypatch.setattr(control, "get_session", lambda: session)
    monkeypatch.setattr(control, "default_target", lambda prefer="": {
        "exe": "/usr/bin/brave", "name": "Brave", "drivable": True,
        "source": "default"})
    result = asyncio.run(control.run("panel_click_at", x=10, y=20))
    assert result["ok"] is True and result["open"] is True
    assert page.mouse.clicks == [(10.0, 20.0, "left", 1)]


def test_panel_endpoints_validate_and_delegate(monkeypatch):
    from fastapi.testclient import TestClient
    from mitsu.server import api

    calls = []

    async def fake_run(action, **kwargs):
        calls.append((action, kwargs))
        return {"ok": True, "open": True, "url": "https://example.com/",
                "title": "Example", "browser": "Brave"}

    monkeypatch.setattr(control, "run", fake_run)
    client = TestClient(api.app)

    r = client.get("/api/browser/status")
    assert r.status_code == 200 and r.json()["open"] is True

    r = client.post("/api/browser/click", json={"x": 5, "y": 6})
    assert r.status_code == 200
    assert calls[-1][0] == "panel_click_at"

    assert client.post("/api/browser/click", json={"x": 5}).status_code == 400
    assert client.post("/api/browser/type", json={}).status_code == 400
    assert client.post("/api/browser/key", json={"key": " "}).status_code == 400
    assert client.post(
        "/api/browser/scroll", json={"delta_x": 0, "delta_y": 0}
    ).status_code == 400
    r = client.post("/api/browser/type", json={"text": "hi", "enter": True})
    assert r.status_code == 200 and calls[-1][0] == "panel_type"


def test_browser_dock_ui_present():
    root = Path(__file__).resolve().parents[1]
    html = (root / "ui" / "index.html").read_text()
    js = (root / "ui" / "app.js").read_text()
    for element_id in ("browser-toggle", "browserdock", "browser-url",
                       "browserviewport", "browser-type", "browser-key"):
        assert element_id in html, element_id
    for endpoint in ("/api/browser/panel", "/api/browser/click",
                     "/api/browser/type", "/api/browser/key",
                     "/api/browser/scroll", "/api/browser/status"):
        assert endpoint in js, endpoint
    assert "Alt+B" in html and "toggleBrowserDock" in js
    assert "browser.changed" in js
    # Full main-area window pane, not just a bottom strip.
    assert "browser-full" in js
    css = (root / "ui" / "styles.css").read_text()
    assert "body.browser-full .browserdock" in css


def test_personality_knows_shared_browser_and_self_skills():
    from mitsu.brain.personality import system_prompt
    prompt = system_prompt("friendly", "Test")
    assert "personal browser dock" in prompt
    assert "use them by yourself" in prompt


def test_skills_self_select_on_exact_name_match(monkeypatch):
    from mitsu.skills import loader

    fake_items = [{
        "name": "stripe-payments", "description": "Stripe payments checkout",
        "enabled": True, "builtin": False, "source": "opencode",
    }, {
        "name": "kubernetes", "description": "Deploy clusters",
        "enabled": True, "builtin": False, "source": "opencode",
    }]
    monkeypatch.setattr(loader, "discover", lambda: fake_items)
    hits = loader.matching("set up stripe payments for my shop")
    assert [h["name"] for h in hits] == ["stripe-payments"]
    # No exact name match -> external skill stays out of the prompt.
    assert loader.matching("my shop needs a better checkout flow") == []


def test_browser_headless_by_default(monkeypatch):
    monkeypatch.delenv("MITSU_BROWSER_HEADLESS", raising=False)
    monkeypatch.delenv("MITSU_BROWSER_HEADED", raising=False)
    assert control.BrowserSession()._headless is True
    monkeypatch.setenv("MITSU_BROWSER_HEADED", "1")
    assert control.BrowserSession()._headless is False


def test_panel_reports_headless_flag():
    page = FakePage()
    session = _session_with_page(page)
    session._headless = True
    out = asyncio.run(session.panel_status())
    assert out["headless"] is True
