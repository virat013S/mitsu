"""Phone link: let a paired phone reach desktop Mitsu from anywhere.

Modelled on local-first assistant phone pairing: the PC generates a
pairing key (data_dir/phone.key, 0600). A phone presents it as
``X-Mitsu-Phone`` to reach chat routes when the request host is not
loopback (e.g. through Tailscale Serve). Loopback needs no key.
Unpairing deletes the key and locks every phone out at once.
"""
from __future__ import annotations

import secrets
from pathlib import Path

from ..core.paths import data_dir

HEADER = "x-mitsu-phone"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


def _key_path() -> Path:
    return data_dir() / "phone.key"


def paired() -> bool:
    return _key_path().exists()


def pair() -> str:
    """Create (or return) the pairing key."""
    path = _key_path()
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(24)
    path.write_text(key)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return key


def unpair() -> bool:
    try:
        _key_path().unlink()
        return True
    except OSError:
        return False


def check(host: str | None, presented: str | None) -> bool:
    """Loopback always passes; anything else needs the pairing key."""
    if (host or "").strip().lower() in LOCAL_HOSTS:
        return True
    if not paired() or not presented:
        return False
    try:
        expected = _key_path().read_text().strip()
    except OSError:
        return False
    return secrets.compare_digest(presented.strip(), expected)


def tailscale_hint() -> str:
    return ("Expose Mitsu safely: install Tailscale on PC and phone, "
            "then on the PC run:  tailscale serve --bg http://127.0.0.1:8765"
            "  Pair in Mitsu (Settings -> Phone link or "
            "`mitsu phone pair`), scan/enter the key on the phone, and "
            "point the phone app/attach URL at the https://<machine>.<tailnet>.ts.net address.")
