"""A real, visible Chromium window that Mitsu can drive.

The old browser tool only fetched HTML with httpx. That is fine for reading a
page, but it cannot show the user anything. This module keeps one Playwright
browser alive so Mitsu can open a window, type into a search box, press Enter,
read the results, and hand back a screenshot. Everything is best-effort: if
Playwright or Chromium is missing the caller gets a clear error instead of a
fake success.
"""
from __future__ import annotations

import asyncio
import base64
import os
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

_LOCK = asyncio.Lock()
_SESSION: "BrowserSession | None" = None


_WIN_TAILS = (
    ("Google", "Chrome", "Application", "chrome.exe"),
    ("Microsoft", "Edge", "Application", "msedge.exe"),
    ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
    ("Chromium", "Application", "chrome.exe"),
)

_MAC_APPS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
)

_LINUX_NAMES = ("chromium", "chromium-browser", "google-chrome",
                "google-chrome-stable", "brave-browser", "microsoft-edge")


def find_browser() -> str:
    """Locate a Chromium-family browser on Linux, macOS, or Windows.

    ``shutil.which`` only sees PATH, which never contains Chrome on Windows
    or macOS. Both install into fixed application folders, so check those
    first and fall back to PATH for package-managed builds.
    """
    if sys.platform == "win32":
        roots = [os.environ.get("PROGRAMFILES"),
                 os.environ.get("PROGRAMFILES(X86)"),
                 os.environ.get("LOCALAPPDATA")]
        for root in roots:
            if not root:
                continue
            for tail in _WIN_TAILS:
                candidate = Path(root).joinpath(*tail)
                if candidate.is_file():
                    return str(candidate)
        for name in ("chrome", "msedge", "brave", "chromium"):
            found = shutil.which(name)
            if found:
                return found
        return ""

    if sys.platform == "darwin":
        for path in _MAC_APPS:
            if Path(path).is_file():
                return path
        return ""

    for name in _LINUX_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return ""


def _user_agent() -> str:
    """A browser-like UA that matches the host OS, so sites serve the same
    layout a real browser on that machine would get."""
    if sys.platform == "win32":
        platform = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        platform = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        platform = "X11; Linux x86_64"
    return (f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")


# Kept for callers that only need the path.
_chromium = find_browser


def _decode_bing(url: str) -> str:
    """Bing wraps result links in /ck/a?u=a1<base64>. Unwrap them."""
    if "bing.com/ck/a" not in url:
        return url
    try:
        token = parse_qs(urlparse(url).query).get("u", [""])[0]
        if token.startswith("a1"):
            pad = "=" * (-len(token[2:]) % 4)
            return base64.urlsafe_b64decode(token[2:] + pad).decode("utf-8", "replace")
    except Exception:
        pass
    return url


def _normalise_url(value: str) -> str:
    value = (value or "").strip().strip("\"'")
    if not value:
        return "https://www.bing.com/"
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    return value


class BrowserSession:
    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._headless = os.environ.get("MITSU_BROWSER_HEADLESS", "").lower() in {
            "1", "true", "yes", "on"}

    async def _ensure(self):
        if self._page is not None and not self._page.is_closed():
            return self._page
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed. Run `pip install playwright` "
                "and `playwright install chromium`.") from exc
        if self._pw is None:
            self._pw = await async_playwright().start()
        if self._browser is None or not self._browser.is_connected():
            executable = find_browser()
            kwargs = {"headless": self._headless, "args": ["--start-maximized"]}
            if executable:
                kwargs["executable_path"] = executable
            try:
                self._browser = await self._pw.chromium.launch(**kwargs)
            except Exception:
                # A desktop session may not expose a display (SSH, CI). Fall
                # back to a headless browser so the action still works, but
                # the screenshot is what the user sees.
                kwargs["headless"] = True
                try:
                    self._browser = await self._pw.chromium.launch(**kwargs)
                except Exception as exc:
                    raise RuntimeError(
                        "No Chromium browser is available. Install Chrome, "
                        "Chromium, Brave, or Edge, or run "
                        "`python -m playwright install chromium` and try "
                        f"again. ({exc})") from exc
            self._context = None
            self._page = None
        if self._context is None:
            self._context = await self._browser.new_context(
                viewport={"width": 1280, "height": 800},
                locale="en-US",
                user_agent=_user_agent(),
            )
        self._page = await self._context.new_page()
        return self._page

    async def open(self, url: str = "") -> dict:
        page = await self._ensure()
        target = _normalise_url(url) if url else "https://www.bing.com/"
        await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(800)
        return await self._snapshot(page)

    async def goto(self, url: str) -> dict:
        page = await self._ensure()
        await page.goto(_normalise_url(url), wait_until="domcontentloaded",
                        timeout=30_000)
        await page.wait_for_timeout(1200)
        return await self._snapshot(page)

    async def search(self, query: str) -> dict:
        page = await self._ensure()
        url = "https://www.bing.com/search?q=" + quote_plus(query)
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(1800)
        return await self._results(page, query)

    async def type_search(self, query: str) -> dict:
        """Open Bing, click the search box, type visibly, then press Enter."""
        page = await self._ensure()
        await page.goto("https://www.bing.com/", wait_until="domcontentloaded",
                        timeout=30_000)
        await page.wait_for_timeout(800)
        box = None
        for selector in ("textarea[name='q']", "input[name='q']",
                         "input[type='search']", "#sb_form_q"):
            locator = page.locator(selector).first
            try:
                if await locator.count():
                    box = locator
                    break
            except Exception:
                continue
        if box is None:
            return {"ok": False, "error": "could not find the Bing search box"}
        await box.click()
        await box.fill("")
        await box.type(query, delay=45)
        await page.wait_for_timeout(250)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(2200)
        return await self._results(page, query)

    async def click(self, target: str) -> dict:
        page = await self._ensure()
        try:
            await page.get_by_text(target, exact=False).first.click(timeout=5_000)
        except Exception:
            await page.click(target, timeout=5_000)
        await page.wait_for_timeout(1200)
        return await self._snapshot(page)

    async def screenshot(self) -> dict:
        page = await self._ensure()
        data = await page.screenshot(type="png", full_page=False)
        return {"ok": True, "url": page.url, "title": await page.title(),
                "image": "data:image/png;base64," + base64.b64encode(data).decode()}

    async def text(self) -> dict:
        page = await self._ensure()
        body = await page.inner_text("body")
        return {"ok": True, "url": page.url, "title": await page.title(),
                "text": body[:12_000]}

    async def close(self) -> dict:
        for obj in (self._page, self._context, self._browser):
            try:
                if obj is not None:
                    await obj.close()
            except Exception:
                pass
        self._page = self._context = self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        return {"ok": True}

    async def _results(self, page, query: str) -> dict:
        results = await page.evaluate("""() => {
            const out = [];
            for (const item of document.querySelectorAll('li.b_algo')) {
                const a = item.querySelector('h2 a');
                if (!a) continue;
                const title = (a.innerText || '').trim();
                const url = a.href || '';
                const cite = (item.querySelector('cite')?.innerText || '').trim();
                const snippet = (item.querySelector('.b_caption p')?.innerText || '').trim();
                if (title && url) out.push({title, url, cite, snippet});
                if (out.length >= 8) break;
            }
            return out;
        }""")
        for item in results:
            item["url"] = _decode_bing(item.get("url", ""))
        body = await page.inner_text("body")
        shot = await page.screenshot(type="png", full_page=False)
        return {
            "ok": True,
            "url": page.url,
            "title": await page.title(),
            "query": query,
            "results": results,
            "text": body[:12_000],
            "image": "data:image/png;base64," + base64.b64encode(shot).decode(),
        }

    async def _snapshot(self, page) -> dict:
        body = await page.inner_text("body")
        shot = await page.screenshot(type="png", full_page=False)
        return {
            "ok": True,
            "url": page.url,
            "title": await page.title(),
            "text": body[:12_000],
            "image": "data:image/png;base64," + base64.b64encode(shot).decode(),
        }


def get_session() -> BrowserSession:
    global _SESSION
    if _SESSION is None:
        _SESSION = BrowserSession()
    return _SESSION


async def run(action: str, **kwargs) -> dict:
    """Run one browser action under a lock so two turns cannot fight."""
    session = get_session()
    async with _LOCK:
        try:
            if action == "open":
                return await session.open(kwargs.get("url", ""))
            if action == "goto":
                return await session.goto(kwargs.get("url", ""))
            if action == "search":
                return await session.search(kwargs.get("query", ""))
            if action == "type_search":
                return await session.type_search(kwargs.get("query", ""))
            if action == "click":
                return await session.click(kwargs.get("target", ""))
            if action == "screenshot":
                return await session.screenshot()
            if action == "text":
                return await session.text()
            if action == "close":
                return await session.close()
            return {"ok": False, "error": f"unknown browser action {action!r}"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
