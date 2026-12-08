"""Read unread Gmail messages from the visible Mitsu browser.

This is deliberately page-based: Mitsu uses the browser profile the user has
signed into, so no Google API key, OAuth client, or app password is needed.
The extraction only reads what Gmail already renders. Nothing is sent or
modified.
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

GMAIL_INBOX = "https://mail.google.com/mail/u/0/#inbox"
GMAIL_SIGNIN = (
    "https://accounts.google.com/ServiceLogin?service=mail"
    "&continue=https://mail.google.com/mail/u/0/")

_LOGIN_MARKERS = (
    "input[type='email']",
    "input[name='identifier']",
    "a[href*='ServiceLogin']",
    "form[action*='signin']",
)

_EXTRACT = """(limit) => {
    const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
    const rows = Array.from(document.querySelectorAll('tr.zA'));
    const unread = rows.filter((row) =>
        row.classList.contains('zE') || row.querySelector('.zE'));
    const emails = unread.slice(0, Math.max(limit, 1)).map((row) => {
        const senderNode = row.querySelector(
            '.yW span[email], .yX span[email], .yW span, .yX span');
        const subjectNode = row.querySelector('.y6 span, .y6, .bog');
        const snippetNode = row.querySelector('.y2');
        const timeNode = row.querySelector('.xW span, .xW');
        return {
            sender: clean(senderNode && senderNode.innerText),
            email: senderNode ? (senderNode.getAttribute('email') || '') : '',
            subject: clean(subjectNode && subjectNode.innerText),
            snippet: clean(snippetNode && snippetNode.innerText),
            time: clean(timeNode && timeNode.innerText),
        };
    });
    const badge = document.querySelector(
        'a[href*="#inbox"] .bsU, a[aria-label*="Inbox"] .bsU');
    const body = document.body ? document.body.innerText : '';
    return {
        emails,
        unread_visible: unread.length,
        rows: rows.length,
        badge: badge ? clean(badge.innerText) : '',
        body: body.slice(0, 4000),
        title: document.title,
    };
}"""


def _looks_signed_out(url: str, body: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    if host == "mail.google.com":
        return False
    if host.endswith("google.com"):
        # A fresh profile lands on the Gmail marketing page or Google's
        # account chooser; both mean there is no inbox to read.
        return True
    text = (body or "").lower()
    return ("use your google account" in text
            or "choose an account" in text
            or ("sign in" in text and "create an account" in text))


async def _login_visible(page) -> bool:
    if "accounts.google.com" in (page.url or ""):
        return True
    for selector in _LOGIN_MARKERS:
        try:
            if await page.locator(selector).count():
                return True
        except Exception:
            continue
    return False


async def read_unread(page, limit: int = 10) -> dict:
    """Open Gmail and return the unread rows currently visible.

    ``needs_login`` is true when Google shows its sign-in page. The caller
    should leave the window open so the user can sign in once; the persistent
    Mitsu profile keeps that session for later turns.
    """
    try:
        await page.goto(GMAIL_INBOX, wait_until="domcontentloaded",
                        timeout=45_000)
    except Exception:
        # A slow Gmail load is not fatal if the inbox is already usable.
        pass
    host = (urlparse(page.url or "").hostname or "").lower()
    if host and host != "mail.google.com" and host.endswith("google.com"):
        # Signed out: mail.google.com bounces to Google Workspace's Gmail
        # page. Open the real sign-in form so the user can sign in in the
        # visible window instead of staring at a marketing page.
        if host in {"workspace.google.com", "www.google.com", "google.com"}:
            try:
                await page.goto(GMAIL_SIGNIN, wait_until="domcontentloaded",
                                timeout=45_000)
            except Exception:
                pass
        return {
            "ok": False,
            "needs_login": True,
            "url": page.url,
            "title": await _safe_title(page),
            "error": "Gmail is not signed in.",
        }
    deadline = time.monotonic() + 25
    data: dict = {}
    while time.monotonic() < deadline:
        if await _login_visible(page):
            return {
                "ok": False,
                "needs_login": True,
                "url": page.url,
                "title": await _safe_title(page),
                "error": "Gmail is not signed in.",
            }
        try:
            data = await page.evaluate(_EXTRACT, limit)
        except Exception:
            data = {}
            await asyncio.sleep(0.5)
            continue
        if data.get("rows"):
            break
        body = data.get("body") or ""
        low = body.lower()
        if "no new mail" in low or "your inbox is empty" in low \
                or "nothing here" in low:
            return {
                "ok": True,
                "needs_login": False,
                "emails": [],
                "count": 0,
                "total": 0,
                "url": page.url,
                "title": await _safe_title(page),
            }
        await asyncio.sleep(0.5)
    else:
        data = data or {}
        if not data.get("rows"):
            if _looks_signed_out(page.url, data.get("body", "")):
                return {
                    "ok": False,
                    "needs_login": True,
                    "url": page.url,
                    "title": await _safe_title(page),
                    "error": "Gmail is not signed in.",
                }
            return {
                "ok": False,
                "needs_login": False,
                "url": page.url,
                "title": await _safe_title(page),
                "error": "Gmail is still loading, or its inbox layout changed.",
            }

    emails = (data.get("emails") or [])[:max(1, int(limit or 10))]
    for item in emails:
        snippet = item.get("snippet") or ""
        item["snippet"] = snippet.lstrip("-–— ").strip()
    total = 0
    badge = (data.get("badge") or "").replace(",", "").strip()
    if badge.isdigit():
        total = int(badge)
    if total < len(emails):
        total = data.get("unread_visible") or len(emails)
    return {
        "ok": True,
        "needs_login": False,
        "emails": emails,
        "count": len(emails),
        "total": total,
        "url": page.url,
        "title": await _safe_title(page),
    }


async def _safe_title(page) -> str:
    try:
        return await page.title()
    except Exception:
        return ""
