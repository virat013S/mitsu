"""Telegram channel: long-poll the Bot API and run chats through Mitsu.

Setup: create a bot with @BotFather, set TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID (your numeric chat id — message the bot once to find
it). Only that chat id is obeyed; everyone else is ignored. The server
starts the poll loop on startup when the token is present.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.request

_started = False


def enabled() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())


def _allowed_chat() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def _http_json(method: str, payload: dict | None = None,
               timeout: float = 35) -> dict:
    """One HTTP seam (tests fake this)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _api(method: str, payload: dict | None = None) -> dict:
    return _http_json(method, payload)


async def process_updates(updates: list, handle_text) -> list[dict]:
    """Run one batch: obey only the configured chat, reply via the API.

    handle_text: async (text) -> reply str. Returns sent payloads.
    """
    allowed = _allowed_chat()
    sent: list[dict] = []
    for upd in updates or []:
        msg = upd.get("message") or upd.get("edited_message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        text = str(msg.get("text") or "").strip()
        if not chat_id or not text:
            continue
        if allowed and chat_id != allowed:
            continue
        try:
            reply = await handle_text(text)
        except Exception as exc:
            reply = f"I hit an error: {exc}"
        payload = {"chat_id": chat_id, "text": str(reply or "")[:4000]}
        try:
            await asyncio.to_thread(_api, "sendMessage", payload)
        except Exception:
            pass
        sent.append(payload)
    return sent


async def poll_loop(handle_text) -> None:
    global _started
    _started = True
    offset = 0
    while True:
        try:
            data = await asyncio.to_thread(
                _api, "getUpdates",
                {"offset": offset, "timeout": 30,
                 "allowed_updates": ["message", "edited_message"]})
            updates = data.get("result") or []
            if updates:
                await process_updates(updates, handle_text)
                offset = max(int(u.get("update_id") or 0) for u in updates) + 1
        except Exception:
            await asyncio.sleep(5)
