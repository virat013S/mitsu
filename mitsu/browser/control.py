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
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from .default import (default_browser, find_named, open_default,
                      open_named)
from .engines import default_engine, home_url, search_url
from . import profile as profile_mod

_LOCK = asyncio.Lock()
_SESSION: "BrowserSession | None" = None


class ProfileBusy(RuntimeError):
    """The user's real browser profile is open in another process."""

    def __init__(self, pid: int, profile, browser: str):
        super().__init__(f"{browser} is already open with this profile")
        self.pid = pid
        self.profile = str(profile)
        self.browser = browser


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

_LABEL_APPS = (
    ("brave", "brave"),
    ("vivaldi", "vivaldi"),
    ("opera", "opera"),
    ("edge", "edge"),
    ("chromium", "chromium"),
    ("chrome", "chrome"),
    ("firefox", "firefox"),
)


def _app_hint(label: str) -> str:
    low = (label or "").lower()
    for key, hint in _LABEL_APPS:
        if key in low:
            return hint
    return ""


def _focus_result(result: dict, label: str) -> dict:
    """Focus the window a browser action just acted on, then record the truth.

    A successful launch is not the same as a visible window: niri's scrolling
    layout can place a new Brave window in an off-screen column. ``focused``
    records what the compositor actually did, so the reply cannot claim the
    window is in front when it is not.
    """
    if not result.get("ok"):
        return result
    if os.environ.get("PYTEST_CURRENT_TEST"):
        # Tests must never move the real desktop's focus.
        result["focused"] = None
        result["focus_supported"] = False
        return result
    if result.get("headless"):
        result["focused"] = False
        result["focus_supported"] = True
        return result
    title = result.get("title") or ""
    if not label and not title:
        result["focused"] = None
        result["focus_supported"] = False
        return result
    try:
        from ..desktop.control import focus_window
        focus = focus_window(app=_app_hint(label), title=title)
    except Exception as exc:
        focus = {"ok": False, "supported": False, "error": str(exc)}
    result["focused"] = bool(focus.get("ok"))
    result["focus_supported"] = bool(focus.get("supported", False))
    if not focus.get("ok") and focus.get("supported"):
        result["focus_error"] = focus.get("error") or "could not focus the window"
    return result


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


def _launch_kwargs(headless: bool) -> dict:
    """Playwright launch options for a browser the user can actually see.

    Playwright starts Chromium with ``--no-startup-window``. Brave then
    creates pages without ever mapping a window, so Mitsu reported "open"
    while the desktop stayed empty. Let the browser make its first window
    normally instead.

    It also defaults to ``--password-store=basic``, which cannot decrypt a
    real Brave profile's v11 cookies; the user would be signed out of every
    site. Use the desktop keyring and keep the user's extensions, so the
    window really is their browser.
    """
    ignored = ["--no-startup-window", "--disable-extensions"]
    args = ["--start-maximized", "--window-position=0,0"]
    if sys.platform.startswith("linux"):
        ignored += ["--password-store=basic", "--use-mock-keychain"]
        args.append("--password-store=gnome-libsecret")
    return {
        "headless": headless,
        "ignore_default_args": ignored,
        "args": args,
    }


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


def _context_kwargs() -> dict:
    return {
        # No fixed viewport: the page uses the real window size, so a
        # maximized browser is actually maximized.
        "no_viewport": True,
        "locale": "en-US",
        "user_agent": _user_agent(),
    }


def _live_pages(context) -> list:
    try:
        return [page for page in getattr(context, "pages", [])
                if not page.is_closed()]
    except Exception:
        return []


# Kept for callers that only need the path.
_chromium = find_browser


def default_target(prefer: str = "") -> dict:
    """Which browser an action should show, and whether Mitsu can drive it.

    ``prefer`` names a specific browser ("brave", "firefox", "edge", ...).
    ``source`` is ``named`` for that case, ``default`` when this came from the
    desktop's https association, ``override`` for ``MITSU_BROWSER``, and
    ``fallback`` when no default could be read. Only Chromium-family browsers
    expose the DevTools protocol Playwright needs; Firefox and Safari are
    opened through the OS instead of being silently replaced.
    """
    requested = re.sub(r"\s+", " ", (prefer or "").strip().lower())
    if requested and requested not in {"browser", "web browser", "default",
                                       "default browser", "web"}:
        found = find_named(requested)
        if not found:
            return {"exe": "", "name": requested.title(),
                    "drivable": False, "source": "missing"}
        return {"exe": found["exe"], "name": found["name"],
                "drivable": bool(found.get("chromium") and found.get("exe")),
                "note": found.get("note", ""), "source": "named"}

    override = os.environ.get("MITSU_BROWSER", "").strip()
    if override:
        exe = shutil.which(override) or override
        return {"exe": exe, "name": Path(exe).name or override,
                "drivable": bool(exe), "source": "override"}

    try:
        info = default_browser()
    except Exception:
        info = {}
    if info.get("chromium") and info.get("exe") and Path(info["exe"]).is_file():
        return {"exe": info["exe"], "name": info.get("name") or "your browser",
                "drivable": True, "source": "default"}
    if info.get("id") and not info.get("chromium"):
        # Mitsu's OWN browser: a non-Chromium system default (Firefox/
        # Safari) must not hijack web work into the user's browser.
        # Fall through to Mitsu's own Chromium below; an explicitly
        # NAMED browser ("open in Firefox") still returns above.
        pass

    exe = find_browser()
    return {"exe": exe, "name": Path(exe).name if exe else "Chromium",
            "drivable": bool(exe), "source": "fallback" if exe else "none"}


def _decode_bing(url: str) -> str:
    """Unwrap the redirect links search engines put in result markup."""
    if "bing.com/ck/a" in url:
        try:
            token = parse_qs(urlparse(url).query).get("u", [""])[0]
            if token.startswith("a1"):
                pad = "=" * (-len(token[2:]) % 4)
                return base64.urlsafe_b64decode(token[2:] + pad).decode(
                    "utf-8", "replace")
        except Exception:
            return url
    if "duckduckgo.com/l/" in url:
        target = parse_qs(urlparse(url).query).get("uddg", [""])[0]
        if target.startswith(("http://", "https://")):
            return target
    if "google.com/url" in url:
        target = parse_qs(urlparse(url).query).get("q", [""])[0]
        if target.startswith(("http://", "https://")):
            return target
    return url


def _display_url(cite: str) -> str:
    """Turn "github.com › owner › repo" into a real link."""
    value = (cite or "").strip()
    if not value:
        return ""
    value = value.replace("›", "/").replace("\u203a", "/")
    value = re.sub(r"\s*/\s*", "/", value)
    value = re.sub(r"\s+", "", value)
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    return value


def _result_url(url: str, cite: str) -> str:
    """Prefer a real destination over an engine's redirect hop."""
    if "search.brave.com/go" in (url or ""):
        return _display_url(cite) or url
    return _decode_bing(url)


def _normalise_url(value: str) -> str:
    value = (value or "").strip().strip("\"'")
    if not value:
        return "about:blank"
    if not value.startswith(("http://", "https://", "about:")):
        value = "https://" + value
    return value


def _normalise_key(key: str) -> str:
    """Map friendly key names to Playwright key names."""
    value = (key or "").strip()
    named = {
        "enter": "Enter", "return": "Enter", "tab": "Tab",
        "escape": "Escape", "esc": "Escape", "backspace": "Backspace",
        "delete": "Delete", "del": "Delete", "space": " ",
        "arrowup": "ArrowUp", "arrowdown": "ArrowDown",
        "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
        "up": "ArrowUp", "down": "ArrowDown",
        "left": "ArrowLeft", "right": "ArrowRight",
        "pageup": "PageUp", "pagedown": "PageDown",
        "home": "Home", "end": "End",
    }
    parts = [p.strip() for p in value.replace("+", "\u0001").split("\u0001")]
    out = []
    for part in parts:
        low = part.lower()
        if low in ("ctrl", "control"):
            out.append("Control")
        elif low == "alt":
            out.append("Alt")
        elif low == "shift":
            out.append("Shift")
        elif low in ("cmd", "meta", "win", "super"):
            out.append("Meta")
        elif low in named:
            out.append(named[low])
        else:
            out.append(part)
    return "+".join(out) if out else value


def gmail_compose_url(to: str = "", subject: str = "", body: str = "") -> str:
    """Gmail deep link that opens a prefilled compose window (draft only)."""
    from .email import GMAIL_INBOX
    base = GMAIL_INBOX.split("#")[0] + "#compose"
    params = []
    if to:
        params.append("to=" + quote(to, safe="@._-"))
    if subject:
        params.append("su=" + quote(subject, safe=""))
    if body:
        params.append("body=" + quote(body, safe=""))
    return base + ("?" + "&".join(params) if params else "")


class BrowserSession:
    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._label = ""
        self._prefer = ""
        self._persistent = True
        self._restore_session = False
        # Headless by default: Mitsu's browser lives INSIDE the Mitsu
        # window (the Browser dock viewport) and never pops a separate
        # window on the desktop. MITSU_BROWSER_HEADED=1 opts back into a
        # visible Chromium window (e.g. for CAPTCHA solving by hand).
        _headed = os.environ.get("MITSU_BROWSER_HEADED", "").lower() in {
            "1", "true", "yes", "on"}
        _headless_env = os.environ.get(
            "MITSU_BROWSER_HEADLESS", "").lower() in {"1", "true", "yes", "on"}
        self._headless = _headless_env or not _headed

    def _profile_dir(self):
        """The profile the person already uses, with all their logins."""
        target = default_target(self._prefer)
        return profile_mod.profile_dir(target.get("name", ""),
                                       target.get("exe", ""))

    def _engine(self) -> dict:
        target = default_target(self._prefer)
        return default_engine(target.get("name", ""), target.get("exe", ""))

    def _alive(self) -> bool:
        if self._context is not None and not self._context.is_closed():
            return True
        return bool(self._browser is not None and self._browser.is_connected())

    def has_page(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    async def configure(self, prefer: str) -> None:
        """Switch to a named browser, without relaunching the current one.

        Going back to "default" must not close the window the user is
        already looking at. Only an explicit switch to a different browser
        closes the old session.
        """
        want = (prefer or "").strip().lower()
        if want == self._prefer:
            return
        if not want and self._alive():
            self._prefer = ""
            return
        if self._page is not None or self._browser is not None \
                or self._context is not None:
            await self.close()
        self._prefer = want

    async def _ensure(self):
        # Check the context before the page: right after a window closes the
        # page can still report is_closed() == False for a moment.
        if self._context is not None and self._context.is_closed():
            self._context = None
            self._page = None
        if self._context is not None and not self._context.is_closed():
            if self._page is not None and not self._page.is_closed():
                return self._page
            # A persistent context already has the browser's first tab; use
            # it instead of opening a second blank window beside it. When
            # the previous session restored real tabs, open a fresh tab for
            # Mitsu instead of hijacking one of the user's.
            pages = _live_pages(self._context)
            blank = next((p for p in pages
                          if (p.url or "") in ("", "about:blank")), None)
            if blank is not None:
                self._page = blank
            else:
                self._page = await self._context.new_page()
            return self._page
        if self._page is not None and not self._page.is_closed() \
                and self._browser is not None and self._browser.is_connected():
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
            target = default_target(self._prefer)
            executable = target["exe"] if target["drivable"] else find_browser()
            self._label = (target["name"] if target["drivable"]
                           else Path(executable).name if executable else "Chromium")
            profile = self._profile_dir()
            owner = profile_mod.lock_pid(profile)
            if owner is not None:
                raise ProfileBusy(owner, profile, self._label)
            kwargs = _launch_kwargs(self._headless)
            if self._restore_session:
                kwargs["args"] = kwargs["args"] + ["--restore-last-session"]
            kwargs.update(_context_kwargs())
            if executable:
                kwargs["executable_path"] = executable
            try:
                self._context = await self._pw.chromium.launch_persistent_context(
                    str(profile), **kwargs)
                self._browser = self._context.browser
                self._persistent = True
                self._restore_session = False
            except Exception:
                # A distro wrapper or an old build can refuse Playwright's
                # flags. Retry with the browser Playwright ships before
                # falling back to a headless one, and say what is missing if
                # neither works.
                kwargs.pop("executable_path", None)
                self._label = "Chromium"
                try:
                    self._context = await self._pw.chromium.launch_persistent_context(
                        str(profile), **kwargs)
                    self._browser = self._context.browser
                    self._persistent = True
                    self._restore_session = False
                except Exception:
                    kwargs["headless"] = True
                    self._label = "headless Chromium"
                    self._persistent = False
                    try:
                        self._context = await self._pw.chromium.launch_persistent_context(
                            str(profile), **kwargs)
                        self._browser = self._context.browser
                    except Exception as exc:
                        raise RuntimeError(
                            "No usable Chromium browser was found. Install "
                            "Chrome, Chromium, Brave, or Edge, or run "
                            "`python -m playwright install chromium` and try "
                            f"again. ({exc})") from exc
        if self._context is None:
            self._context = await self._browser.new_context(**_context_kwargs())
        pages = _live_pages(self._context)
        self._page = pages[0] if pages else await self._context.new_page()
        return self._page

    async def open(self, url: str = "") -> dict:
        # A bare "open the browser" reuses the window that is already open
        # instead of spawning another Brave window.
        if not url and self.has_page():
            return await self._snapshot(self._page)
        page = await self._ensure()
        engine = self._engine()
        target = _normalise_url(url) if url else home_url(engine)
        await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(800)
        result = await self._snapshot(page)
        result["engine"] = engine.get("name", "")
        result["search_home"] = home_url(engine)
        return result

    async def goto(self, url: str) -> dict:
        page = await self._ensure()
        target = _normalise_url(url) if url else home_url(self._engine())
        await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(1200)
        return await self._snapshot(page)

    async def search(self, query: str) -> dict:
        page = await self._ensure()
        engine = self._engine()
        url = search_url(query, engine)
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(1800)
        return await self._results(page, query, engine=engine)

    async def type_search(self, query: str) -> dict:
        """Open the default engine, type in its box, then press Enter."""
        page = await self._ensure()
        engine = self._engine()
        home = home_url(engine)
        await page.goto(home, wait_until="domcontentloaded", timeout=30_000)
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
            # The engine home has no box we can drive (or it is a minimal
            # page). Use its recorded search URL, which still honors the
            # user's default engine.
            await page.goto(search_url(query, engine),
                            wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(1800)
            result = await self._results(page, query, engine=engine)
            result["typed"] = False
            return result
        await box.click()
        await box.fill("")
        await box.type(query, delay=45)
        await page.wait_for_timeout(250)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(2200)
        return await self._results(page, query, engine=engine)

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

    # -- personal-browser panel (the visible viewport inside Mitsu) ------
    # The panel and Mitsu drive the SAME Playwright page: whatever the
    # user clicks/types in the dock happens in the browser Mitsu is
    # working in, and Mitsu's own actions show up on the next refresh.

    async def panel(self, include_image: bool = True) -> dict:
        if not self.has_page():
            return {"ok": True, "open": False, "url": "", "title": "",
                    "browser": self._label or "Chromium",
                    "headless": self._headless, "persistent": self._persistent}
        page = self._page
        result: dict = {"ok": True, "open": True, "url": page.url,
                        "browser": self._label,
                        "headless": bool(getattr(self, "_headless", False)) or self._label.startswith("headless"),
                        "persistent": self._persistent}
        try:
            result["title"] = await page.title()
        except Exception:
            result["title"] = ""
        viewport = {"width": 0, "height": 0}
        try:
            dims = await page.evaluate(
                "() => ({width: window.innerWidth || 0, "
                "height: window.innerHeight || 0})")
            if isinstance(dims, dict):
                viewport = {"width": int(dims.get("width") or 0),
                            "height": int(dims.get("height") or 0)}
        except Exception:
            pass
        if not viewport["width"]:
            try:
                size = page.viewport_size or {}
                viewport = {"width": int(size.get("width") or 0),
                            "height": int(size.get("height") or 0)}
            except Exception:
                pass
        result["viewport"] = viewport
        if include_image:
            try:
                shot = await page.screenshot(type="jpeg", quality=55)
                result["image"] = ("data:image/jpeg;base64,"
                                   + base64.b64encode(shot).decode())
            except Exception as exc:
                result["image_error"] = f"{type(exc).__name__}: {exc}"
        return result

    async def panel_status(self) -> dict:
        """Open/closed + where, WITHOUT launching a browser."""
        return await self.panel(include_image=False)

    async def panel_navigate(self, url: str = "") -> dict:
        page = await self._ensure()
        target = _normalise_url(url) if (url or "").strip() else home_url(self._engine())
        await page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(800)
        return await self.panel()

    async def panel_back(self) -> dict:
        page = await self._ensure()
        try:
            await page.go_back(wait_until="domcontentloaded", timeout=15_000)
        except Exception:
            pass
        await page.wait_for_timeout(500)
        return await self.panel()

    async def panel_forward(self) -> dict:
        page = await self._ensure()
        try:
            await page.go_forward(wait_until="domcontentloaded", timeout=15_000)
        except Exception:
            pass
        await page.wait_for_timeout(500)
        return await self.panel()

    async def panel_reload(self) -> dict:
        page = await self._ensure()
        try:
            await page.reload(wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            pass
        await page.wait_for_timeout(600)
        return await self.panel()

    async def panel_click_at(self, x: float, y: float, button: str = "left",
                             clicks: int = 1) -> dict:
        page = await self._ensure()
        await page.mouse.click(max(0.0, float(x)), max(0.0, float(y)),
                               button=button or "left",
                               click_count=max(1, min(3, int(clicks or 1))))
        await page.wait_for_timeout(700)
        return await self.panel()

    async def panel_type(self, text: str, enter: bool = False) -> dict:
        page = await self._ensure()
        if text:
            await page.keyboard.type(text)
        if enter:
            await page.keyboard.press("Enter")
        await page.wait_for_timeout(450)
        return await self.panel()

    async def panel_key(self, key: str) -> dict:
        page = await self._ensure()
        await page.keyboard.press(_normalise_key(key))
        await page.wait_for_timeout(450)
        return await self.panel()

    async def outline(self) -> dict:
        """Structured page outline (headings/links/controls) so an agent
        can ground its next click/type without guessing from raw text."""
        page = await self._ensure()
        data = await page.evaluate("""() => {
            const clean = (v) => (v || '').replace(/\\s+/g, ' ').trim();
            const heads = [...document.querySelectorAll('h1,h2,h3')]
                .slice(0, 8).map(h => clean(h.innerText)).filter(Boolean);
            const links = [...document.querySelectorAll('a[href]')]
                .slice(0, 40)
                .map(a => ({text: clean(a.innerText || a.getAttribute('aria-label')).slice(0, 80),
                            href: a.href || ''}))
                .filter(x => x.text);
            const controls = [...document.querySelectorAll(
                    'button, input, select, textarea, [role="button"]')]
                .slice(0, 40)
                .map(el => ({tag: el.tagName.toLowerCase(),
                             label: clean(el.innerText || el.getAttribute('aria-label')
                                          || el.getAttribute('placeholder')
                                          || el.value || '').slice(0, 80),
                             type: el.getAttribute('type') || ''}))
                .filter(x => x.label);
            return {headings: heads, links, controls};
        }""")
        data = data or {}
        return {"ok": True, "url": page.url,
                "title": await page.title(),
                "headings": data.get("headings") or [],
                "links": data.get("links") or [],
                "controls": data.get("controls") or []}

    async def panel_scroll(self, delta_x: float = 0.0,
                           delta_y: float = 0.0) -> dict:
        page = await self._ensure()
        await page.mouse.wheel(float(delta_x or 0), float(delta_y or 0))
        await page.wait_for_timeout(350)
        return await self.panel()

    async def gmail_compose(self, to: str = "", subject: str = "",
                            body: str = "") -> dict:
        """Open Gmail's compose window prefilled. NEVER sends: the user
        reviews/edits and presses Send themselves."""
        from .email import GMAIL_INBOX, _looks_signed_out
        page = await self._ensure()
        url = gmail_compose_url(to=to, subject=subject, body=body)
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_timeout(2500)
        result = await self._snapshot(page)
        if "accounts.google.com" in (page.url or ""):
            result.update({"ok": False, "needs_login": True,
                           "error": "Gmail isn't signed in in the Mitsu browser."})
            return result
        result["compose"] = True
        result["to"] = to
        result["subject"] = subject
        return result

    async def unread_email(self, limit: int = 10) -> dict:
        """Read unread Gmail rows from the signed-in Mitsu profile."""
        from .email import read_unread
        page = await self._ensure()
        result = await read_unread(page, limit=limit)
        result["browser"] = self._label
        result["headless"] = self._label.startswith("headless")
        result["persistent"] = self._persistent
        return result

    async def reset_after_crash(self) -> None:
        """Drop a page the browser closed on its own and keep the session.

        Brave can close the initial Playwright page while it finishes its own
        startup. The context is still usable, so a fresh page is enough; a
        dead context or browser is restarted from scratch.
        """
        if self._context is not None and not self._context.is_closed():
            self._page = None
            return
        await self.close()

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

    async def _results(self, page, query: str, engine: dict | None = None) -> dict:
        results = await _extract_results(page)
        for item in results:
            item["url"] = _result_url(item.get("url", ""), item.get("cite", ""))
        body = await page.inner_text("body")
        shot = await page.screenshot(type="png", full_page=False)
        return {
            "ok": True,
            "url": page.url,
            "title": await page.title(),
            "query": query,
            "browser": self._label,
            "engine": (engine or {}).get("name", ""),
            "headless": bool(getattr(self, "_headless", False)) or self._label.startswith("headless"),
            "typed": True,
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
            "browser": self._label,
            "headless": bool(getattr(self, "_headless", False)) or self._label.startswith("headless"),
            "text": body[:12_000],
            "image": "data:image/png;base64," + base64.b64encode(shot).decode(),
        }


async def _extract_results(page) -> list[dict]:
    return await page.evaluate("""() => {
        const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
        const seen = new Set();
        const out = [];
        const configs = [
            ['li.b_algo', 'h2 a', 'h2 a', '.b_caption p', 'cite'],
            ['div.MjjYud', 'h3', 'a', '.VwiC3b', 'cite'],
            ['div.g', 'h3', 'a', '.VwiC3b', 'cite'],
            ['article[data-testid="result"]', 'h2', 'a[data-testid="result-title-a"]', '.result__snippet', '.result__url'],
            ['div.snippet', '.title', 'a', '.generic-snippet, .snippet-description, .snippet-content', '.url-wrapper, .snippet-url'],
            ['div.result', 'h2 a', 'h2 a', '.result__snippet', '.result__url']
        ];
        for (const [container, titleSel, linkSel, snippetSel, urlSel] of configs) {
            for (const item of document.querySelectorAll(container)) {
                const a = item.querySelector(linkSel);
                if (!a) continue;
                const url = a.href || '';
                if (!/^https?:/i.test(url) || seen.has(url)) continue;
                const titleNode = item.querySelector(titleSel) || a;
                const title = clean(titleNode.innerText || titleNode.textContent);
                if (!title) continue;
                const citeNode = item.querySelector(urlSel) || item.querySelector('cite');
                const snippetNode = item.querySelector(snippetSel);
                seen.add(url);
                out.push({
                    title,
                    url,
                    cite: clean(citeNode && citeNode.innerText),
                    snippet: clean(snippetNode && snippetNode.innerText)
                });
                if (out.length >= 10) return out;
            }
        }
        return out;
    }""")


async def _read_headless(url: str) -> dict:
    """Read a page with a hidden Chromium when the visible browser is not
    scriptable (Firefox, Safari). Empty dict when no Chromium is available."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {}
    exe = find_browser()
    try:
        async with async_playwright() as pw:
            kwargs = {"headless": True}
            if exe:
                kwargs["executable_path"] = exe
            browser = await pw.chromium.launch(**kwargs)
            try:
                page = await browser.new_page(locale="en-US",
                                              user_agent=_user_agent())
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                await page.wait_for_timeout(1800)
                results = await _extract_results(page)
                for item in results:
                    item["url"] = _result_url(item.get("url", ""),
                                              item.get("cite", ""))
                body = await page.inner_text("body")
                shot = await page.screenshot(type="png", full_page=False)
                return {
                    "title": await page.title(),
                    "results": results,
                    "text": body[:12_000],
                    "image": "data:image/png;base64,"
                             + base64.b64encode(shot).decode(),
                }
            finally:
                await browser.close()
    except Exception:
        return {}


async def _default_only(action: str, *, query: str = "", url: str = "",
                        prefer: str = "") -> dict:
    """Show the page in the user's own browser and read it separately.

    Firefox and Safari cannot be driven, but the user still asked to see their
    default browser. Open the real window through the OS, then quote results
    from a hidden Chromium when one exists. ``readable`` says whether that
    second half worked, so the reply never pretends to have read the window.
    """
    target = default_target(prefer) if prefer else default_target()
    name = target["name"]
    engine = default_engine(name, target.get("exe", ""))
    if action == "open":
        page_url = home_url(engine)
    elif action in ("search", "type_search"):
        page_url = search_url(query, engine)
    else:
        page_url = _normalise_url(url)

    if prefer and target.get("source") == "named":
        opened = open_named(prefer, page_url)
    else:
        opened = open_default(page_url)
    if not opened.get("ok"):
        return {"ok": False,
                "error": opened.get("error") or f"could not open {name}"}
    name = opened.get("name") or name
    read = (await _read_headless(page_url)
            if action in ("search", "type_search", "goto") else {})
    return {
        "ok": True,
        "url": page_url,
        "title": read.get("title") or name,
        "browser": name,
        "engine": engine.get("name", ""),
        "typed": False,
        "readable": bool(read),
        "results": read.get("results", []),
        "text": read.get("text", ""),
        "image": read.get("image"),
    }


def get_session() -> BrowserSession:
    global _SESSION
    if _SESSION is None:
        _SESSION = BrowserSession()
    return _SESSION


def has_page() -> bool:
    """True when Mitsu has a visible browser window it can close."""
    return _SESSION is not None and _SESSION.has_page()


def page_label() -> str:
    """The browser name of the page Mitsu currently has open, if any."""
    return _SESSION._label if _SESSION is not None and _SESSION.has_page() else ""


async def run(action: str, prefer: str = "", **kwargs) -> dict:
    """Run one browser action under a lock so two turns cannot fight.

    ``prefer`` names a browser the user asked for ("brave", "firefox", ...).
    It is resolved fresh each turn, so a spoken browser name is honored even
    when it is not the desktop default. A browser can close the page it
    handed us during its own startup; that is retried once instead of being
    reported as a failed action.
    """
    session = get_session()
    async with _LOCK:
        result = await _run_once(session, action, prefer, **kwargs)
        retryable = action in {"open", "goto", "search", "type_search",
                               "screenshot", "text", "email_unread",
                               "gmail_compose", "outline", "panel_open",
                               "panel_navigate", "panel_back",
                               "panel_forward", "panel_reload"}
        for attempt in range(2):
            error = str(result.get("error") or "")
            crashed = ("has been closed" in error
                       or "ERR_ABORTED" in error)
            if (not retryable or result.get("ok") or action == "close"
                    or not crashed):
                break
            if attempt == 0:
                await session.reset_after_crash()
            else:
                await session.close()
            result = await _run_once(session, action, prefer, **kwargs)
        return result


async def takeover(pid: int) -> dict:
    """Close the browser that owns the profile, after the user approves.

    The next launch uses the same profile and asks Chromium to restore the
    previous session, so the person keeps their tabs and logins.
    """
    session = get_session()
    await session.close()
    if not pid:
        session._restore_session = True
        return {"ok": True}
    stopped = await asyncio.to_thread(profile_mod.stop, int(pid))
    if not stopped:
        return {
            "ok": False,
            "error": ("The browser did not close. Close it yourself and ask "
                      "me again; I won't force-kill a browser with your tabs "
                      "in it."),
        }
    session._restore_session = True
    return {"ok": True}


async def _run_once(session: "BrowserSession", action: str, prefer: str,
                    **kwargs) -> dict:
    try:
        if action == "close":
            return await session.close()
        await session.configure(prefer)
        target = default_target(prefer) if prefer else default_target()
        if target.get("source") == "missing":
            return {"ok": False,
                    "error": f"{target['name']} is not installed."}
        if action == "panel_status":
            return await session.panel_status()
        if action == "panel_view":
            return await session.panel(include_image=True)
        _panel_actions = {"panel_open", "panel_navigate", "panel_back",
                          "panel_forward", "panel_reload", "panel_click_at",
                          "panel_type", "panel_key", "panel_scroll",
                          "panel_focus"}
        if action in _panel_actions:
            if not target["drivable"] and not session.has_page():
                return {
                    "ok": False, "open": False,
                    "error": (f"Mitsu's personal Browser dock needs a "
                              f"Chromium-family browser; {target['name']} "
                              "cannot be driven. Make Chromium (Brave, "
                              "Chrome, Edge, or Chromium) the default, "
                              "then ask again."),
                }
            if action in ("panel_open", "panel_navigate"):
                result = await session.panel_navigate(
                    str(kwargs.get("url") or ""))
            elif action == "panel_back":
                result = await session.panel_back()
            elif action == "panel_forward":
                result = await session.panel_forward()
            elif action == "panel_reload":
                result = await session.panel_reload()
            elif action == "panel_click_at":
                result = await session.panel_click_at(
                    float(kwargs.get("x") or 0), float(kwargs.get("y") or 0),
                    str(kwargs.get("button") or "left"),
                    int(kwargs.get("clicks") or 1))
            elif action == "panel_type":
                result = await session.panel_type(
                    str(kwargs.get("text") or ""),
                    bool(kwargs.get("enter")))
            elif action == "panel_key":
                result = await session.panel_key(
                    str(kwargs.get("key") or ""))
            elif action == "panel_scroll":
                result = await session.panel_scroll(
                    float(kwargs.get("delta_x") or 0),
                    float(kwargs.get("delta_y") or 0))
            else:  # panel_focus: bring the real window forward
                result = await session.panel(include_image=False)
                return _focus_result(
                    result, result.get("browser") or target["name"])
            if target.get("note"):
                result["note"] = target["note"]
            return result
        if action in {"open", "goto", "search", "type_search"}:
            if not target["drivable"]:
                # Firefox or Safari: show the page in that real window;
                # quote it from a hidden Chromium when one exists.
                if prefer:
                    result = await _default_only(
                        action, query=kwargs.get("query", ""),
                        url=kwargs.get("url", ""), prefer=prefer)
                else:
                    result = await _default_only(
                        action, query=kwargs.get("query", ""),
                        url=kwargs.get("url", ""))
                if target.get("note"):
                    result["note"] = target["note"]
                return _focus_result(
                    result, result.get("browser") or target["name"])
        if action in {"click", "screenshot", "text", "outline"}:
            if not target["drivable"] and not session.has_page():
                return {
                    "ok": False,
                    "error": f"{target['name']} cannot be driven directly. "
                             "Ask me to open a page first; I will show it "
                             "there and read it separately.",
                }
        if action == "gmail_compose" and not target["drivable"]:
            url = gmail_compose_url(to=str(kwargs.get("to") or ""),
                                    subject=str(kwargs.get("subject") or ""),
                                    body=str(kwargs.get("body") or ""))
            result = await _default_only("goto", url=url,
                                         prefer=prefer if prefer else "")
            result["compose"] = True
            return _focus_result(result, result.get("browser") or target["name"])
        if action == "email_unread" and not target["drivable"]:
            return {
                "ok": False,
                "error": f"{target['name']} cannot be read directly. Make a "
                         "Chromium browser (Brave, Chrome, Edge, or Chromium) "
                         "the default, then ask again.",
            }
        if action == "open":
            result = await session.open(kwargs.get("url", ""))
        elif action == "goto":
            result = await session.goto(kwargs.get("url", ""))
        elif action == "search":
            result = await session.search(kwargs.get("query", ""))
        elif action == "type_search":
            result = await session.type_search(kwargs.get("query", ""))
        elif action == "email_unread":
            result = await session.unread_email(limit=kwargs.get("limit", 10))
        elif action == "gmail_compose":
            result = await session.gmail_compose(
                to=str(kwargs.get("to") or ""),
                subject=str(kwargs.get("subject") or ""),
                body=str(kwargs.get("body") or ""))
        elif action == "click":
            result = await session.click(kwargs.get("target", ""))
        elif action == "screenshot":
            result = await session.screenshot()
        elif action == "text":
            result = await session.text()
        elif action == "outline":
            result = await session.outline()
        else:
            return {"ok": False, "error": f"unknown browser action {action!r}"}
        if target.get("note"):
            result["note"] = target["note"]
        if action in ("open", "panel_focus"):
            return _focus_result(
                result, result.get("browser") or target["name"])
        # Drive actions (search/click/goto/...) happen inside Mitsu's
        # dock: never steal focus to a separate browser window.
        result["focused"] = False
        result["focus_supported"] = True
        return result
    except ProfileBusy as exc:
        return {
            "ok": False,
            "blocked": "profile_busy",
            "pid": exc.pid,
            "profile": exc.profile,
            "browser": exc.browser,
            "error": (f"{exc.browser} is already open with your own "
                      "profile, and Chromium allows one process per "
                      "profile."),
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
