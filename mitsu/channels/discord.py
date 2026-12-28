"""Discord channel: talk to Mitsu from Discord (gateway bot).

Setup: create a bot in the Discord Developer Portal, enable the
MESSAGE CONTENT intent there, invite it to your server, then set
DISCORD_BOT_TOKEN and (recommended) DISCORD_USER_ID (your user id) or
DISCORD_CHANNEL_ID. Only that user/channel is obeyed; bots are ignored.
The server starts the gateway loop on startup when the token is set.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.request

_started = False
API = "https://discord.com/api/v10"


def enabled() -> bool:
    return bool(os.environ.get("DISCORD_BOT_TOKEN", "").strip())


def _allowed_user() -> str:
    return os.environ.get("DISCORD_USER_ID", "").strip()


def _allowed_channel() -> str:
    return os.environ.get("DISCORD_CHANNEL_ID", "").strip()


def _http_json(method: str, path: str, payload: dict | None = None,
               timeout: float = 20) -> dict:
    """One REST seam (tests fake this)."""
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    url = API + path
    data = None
    headers = {"Authorization": f"Bot {token}"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _api(method: str, path: str, payload: dict | None = None) -> dict:
    return _http_json(method, path, payload)


async def process_message(data: dict, handle_text) -> dict | None:
    """One MESSAGE_CREATE event -> optional reply payload (pure-ish:
    the only side effects are handle_text + the REST send)."""
    author = data.get("author") or {}
    if author.get("bot"):
        return None
    user_ok = _allowed_user()
    chan_ok = _allowed_channel()
    if user_ok and str(author.get("id") or "") != user_ok:
        return None
    channel_id = str(data.get("channel_id") or "")
    if chan_ok and channel_id != chan_ok:
        return None
    if not user_ok and not chan_ok and data.get("guild_id"):
        # No allowlist configured: only obey DMs, never whole servers.
        return None
    text = str(data.get("content") or "").strip()
    if not text:
        return None
    try:
        reply = await handle_text(text)
    except Exception as exc:
        reply = f"I hit an error: {exc}"
    payload = {"content": str(reply or "")[:2000]}
    try:
        await asyncio.to_thread(
            _api, "POST", f"/channels/{channel_id}/messages", payload)
    except Exception:
        pass
    return {"channel_id": channel_id, "content": payload["content"]}


async def gateway_loop(handle_text) -> None:
    """Discord Gateway connection with heartbeat + reconnect."""
    global _started
    _started = True
    try:
        import websockets
    except Exception:
        return  # no websocket client available; channel stays off
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    seq = None
    session_id = None
    while True:
        try:
            info = await asyncio.to_thread(_api, "GET", "/gateway/bot")
            url = str(info.get("url") or "wss://gateway.discord.gg")
            async with websockets.connect(
                    f"{url}?v=10&encoding=json") as ws:
                heartbeat_task = None
                async for raw in ws:
                    msg = json.loads(raw)
                    op = msg.get("op")
                    seq = msg.get("s", seq)
                    if op == 10:  # Hello -> Identify/start heartbeat
                        interval = float(
                            ((msg.get("d") or {}).get("heartbeat_interval")
                             or 41250)) / 1000.0

                        async def _beat():
                            while True:
                                await asyncio.sleep(interval)
                                try:
                                    await ws.send(json.dumps(
                                        {"op": 1, "d": seq}))
                                except Exception:
                                    return

                        heartbeat_task = asyncio.create_task(_beat())
                        if session_id:
                            await ws.send(json.dumps({
                                "op": 6,
                                "d": {"token": token, "session_id": session_id,
                                      "seq": seq}}))
                        else:
                            await ws.send(json.dumps({
                                "op": 2,
                                "d": {"token": token, "intents": 4609,
                                      "properties": {
                                          "os": "linux",
                                          "browser": "mitsu",
                                          "device": "mitsu"}}}))
                    elif op == 0:
                        event = msg.get("t")
                        data = msg.get("d") or {}
                        if event == "READY":
                            session_id = data.get("session_id")
                        elif event == "MESSAGE_CREATE":
                            await process_message(data, handle_text)
                    elif op == 7:  # reconnect requested
                        break
                if heartbeat_task:
                    heartbeat_task.cancel()
        except Exception:
            await asyncio.sleep(5)
