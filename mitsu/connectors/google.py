"""Google connector: Gmail read + Calendar via OAuth (installed-app flow).

Credentials come from the user's own Google Cloud client
(~/.config/mitsu/google_client.json or GOOGLE_CLIENT_ID/SECRET env).
Tokens live in data_dir()/google_token.json (0600). When not connected,
callers fall back to the signed-in browser / local calendar.ics —
nothing here throws at import or call time without a clear status.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

from ..core.paths import data_dir

SCOPES = ("https://www.googleapis.com/auth/gmail.readonly "
          "https://www.googleapis.com/auth/calendar.readonly")
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def _token_path() -> Path:
    return data_dir() / "google_token.json"


def _client_path() -> Path:
    value = os.environ.get("XDG_CONFIG_HOME", "").strip()
    home = Path(value).expanduser() if value else Path.home() / ".config"
    return home / "mitsu" / "google_client.json"


def client_config() -> dict:
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if cid and secret:
        return {"client_id": cid, "client_secret": secret}
    try:
        data = json.loads(_client_path().read_text())
        installed = data.get("installed") or data.get("web") or data
        return {"client_id": str(installed.get("client_id") or ""),
                "client_secret": str(installed.get("client_secret") or "")}
    except Exception:
        return {"client_id": "", "client_secret": ""}


def _load_token() -> dict:
    try:
        data = json.loads(_token_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_token(token: dict) -> None:
    path = _token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token))
    try:
        path.chmod(0o600)
    except OSError:
        pass


def status() -> dict:
    cfg = client_config()
    tok = _load_token()
    return {"connected": bool(tok.get("refresh_token") or tok.get("access_token")),
            "client_configured": bool(cfg["client_id"] and cfg["client_secret"]),
            "token_file": str(_token_path()),
            "client_file": str(_client_path())}


def _http_json(method: str, url: str, headers: dict | None = None,
               form: dict | None = None, timeout: float = 20) -> dict:
    """One HTTP seam (tests fake this)."""
    data = None
    hdrs = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _access_token() -> str:
    tok = _load_token()
    access = str(tok.get("access_token") or "")
    expiry = float(tok.get("expiry") or 0)
    if access and expiry > time.time() + 60:
        return access
    refresh = str(tok.get("refresh_token") or "")
    cfg = client_config()
    if not refresh or not cfg["client_id"]:
        return ""
    fresh = _http_json("POST", _TOKEN_URL, form={
        "grant_type": "refresh_token", "refresh_token": refresh,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"]})
    tok["access_token"] = str(fresh.get("access_token") or "")
    tok["expiry"] = time.time() + int(fresh.get("expires_in") or 3600)
    if fresh.get("refresh_token"):
        tok["refresh_token"] = fresh["refresh_token"]
    _save_token(tok)
    return tok["access_token"]


def _api_get(url: str) -> dict:
    token = _access_token()
    if not token:
        return {}
    return _http_json("GET", url,
                      headers={"Authorization": f"Bearer {token}"})


def gmail_unread(limit: int = 5) -> dict:
    if not status()["connected"]:
        return {"ok": False, "connected": False,
                "error": "Google not connected (mitsu connect google)"}
    try:
        listing = _api_get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages"
            f"?q=is:unread&maxResults={int(limit)}")
        out = []
        for ref in (listing.get("messages") or [])[:limit]:
            mid = ref.get("id")
            if not mid:
                continue
            msg = _api_get(
                "https://gmail.googleapis.com/gmail/v1/users/me/messages/"
                f"{mid}?format=metadata&metadataHeaders=From&metadataHeaders=Subject")
            headers = {}
            for h in ((msg.get("payload") or {}).get("headers") or []):
                headers[str(h.get("name", "")).lower()] = str(h.get("value") or "")
            out.append({"sender": headers.get("from", ""),
                        "subject": headers.get("subject", ""),
                        "snippet": str(msg.get("snippet") or "")[:200]})
        return {"ok": True, "connected": True, "emails": out,
                "total": len(out)}
    except Exception as exc:
        return {"ok": False, "connected": True,
                "error": f"{type(exc).__name__}: {exc}"}


def calendar_upcoming(days: int = 7) -> dict:
    if not status()["connected"]:
        return {"ok": False, "connected": False,
                "error": "Google not connected (mitsu connect google)"}
    try:
        import datetime as _dt
        now = _dt.datetime.now(_dt.timezone.utc)
        until = now + _dt.timedelta(days=int(days or 7))
        q = urllib.parse.urlencode({
            "timeMin": now.isoformat(), "timeMax": until.isoformat(),
            "orderBy": "startTime", "singleEvents": "true",
            "maxResults": 10})
        data = _api_get(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events?" + q)
        events = []
        for ev in data.get("items") or []:
            start = ((ev.get("start") or {}).get("dateTime")
                     or (ev.get("start") or {}).get("date") or "")
            events.append({"start": start,
                           "summary": str(ev.get("summary") or "(event)")})
        return {"ok": True, "connected": True, "events": events}
    except Exception as exc:
        return {"ok": False, "connected": True,
                "error": f"{type(exc).__name__}: {exc}"}


def connect_flow() -> dict:
    """Loopback installed-app OAuth flow. Blocks until the user signs in
    (or ~2 minutes pass). Returns {ok, error?}."""
    cfg = client_config()
    if not (cfg["client_id"] and cfg["client_secret"]):
        return {"ok": False,
                "error": "no Google client configured. Create an OAuth "
                         "'Desktop app' client in Google Cloud Console and "
                         f"save it to {_client_path()} as "
                         '{"installed":{"client_id":"...","client_secret":"..."}} '
                         "or set GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET."}
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import webbrowser as _wb

    code_holder: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code_holder["code"] = (qs.get("code") or [""])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"You can close this tab and return to Mitsu.")

        def log_message(self, *args):  # silence
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    redirect = f"http://127.0.0.1:{port}/oauth/callback"
    params = urllib.parse.urlencode({
        "client_id": cfg["client_id"], "redirect_uri": redirect,
        "response_type": "code", "scope": SCOPES,
        "access_type": "offline", "prompt": "consent"})
    _wb.open(f"{_AUTH_URL}?{params}")
    server.timeout = 180
    try:
        server.handle_request()
    except Exception:
        pass
    finally:
        server.server_close()
    code = code_holder.get("code") or ""
    if not code:
        return {"ok": False, "error": "sign-in was cancelled or timed out"}
    fresh = _http_json("POST", _TOKEN_URL, form={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": redirect, "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"]})
    token = {"access_token": str(fresh.get("access_token") or ""),
             "refresh_token": str(fresh.get("refresh_token") or ""),
             "expiry": time.time() + int(fresh.get("expires_in") or 3600)}
    if not token["access_token"]:
        return {"ok": False, "error": "token exchange returned no access token"}
    _save_token(token)
    return {"ok": True}


def disconnect() -> bool:
    try:
        _token_path().unlink()
        return True
    except OSError:
        return False


def import_ics(source_path: str) -> dict:
    """Copy a local .ics export (e.g. from Apple/Google Calendar) into
    the data dir as calendar.ics for briefings."""
    if str(source_path).startswith(("http://", "https://")):
        try:
            with urllib.request.urlopen(source_path, timeout=30) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as exc:
            return {"ok": False, "error": f"could not download {source_path}: {exc}"}
    else:
        src = Path(source_path).expanduser()
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "error": f"could not read {src}: {exc}"}
    if "BEGIN:VCALENDAR" not in text:
        return {"ok": False, "error": "that file is not an iCalendar file"}
    dest = data_dir() / "calendar.ics"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return {"ok": True, "path": str(dest)}
