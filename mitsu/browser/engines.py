"""Read the browser's own default search engine.

Mitsu used to open Bing no matter what the desktop was set to. Every
Chromium-family browser records its default engine in ``Preferences``; using
that means "open the browser" shows the same search page the user sees when
they click the browser icon, and ``search`` uses the same engine.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus, urlparse

# Folder names under the platform's application-data root. The second name
# is used on macOS, the first on Linux and Windows.
_ROOTS = {
    "brave": ("BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser"),
    "chrome": ("google-chrome", "Google/Chrome"),
    "chromium": ("chromium", "Chromium"),
    "edge": ("microsoft-edge", "Microsoft Edge"),
    "vivaldi": ("vivaldi", "Vivaldi"),
    "opera": ("opera", "com.operasoftware.Opera"),
}

_FALLBACK = {
    "brave": {
        "name": "Brave Search",
        "home": "https://search.brave.com/",
        "template": "https://search.brave.com/search?q={searchTerms}",
    },
    "other": {
        "name": "Google",
        "home": "https://www.google.com/",
        "template": "https://www.google.com/search?q={searchTerms}",
    },
}

_CACHE: dict[str, tuple[float, dict]] = {}


def _brand(name: str, exe: str = "") -> str:
    text = f"{name or ''} {exe or ''}".lower()
    for brand in ("brave", "edge", "vivaldi", "opera", "chromium", "chrome"):
        if brand in text:
            return brand
    return ""


def _config_roots(brand: str) -> list[Path]:
    if not brand or brand not in _ROOTS:
        return []
    linux_name, mac_name = _ROOTS[brand]
    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        roots = [base / linux_name / "User Data"]
    elif sys.platform == "darwin":
        roots = [home / "Library" / "Application Support" / mac_name]
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", str(home / ".config"))
        roots = [Path(xdg) / linux_name]
    return roots


def _profile_files(root: Path) -> list[Path]:
    files = [root / "Default" / "Preferences"]
    if root.is_dir():
        files += sorted(root.glob("Profile */Preferences"))
    return [path for path in files if path.is_file()]


def _template_from(data: dict) -> dict:
    holder = data.get("default_search_provider_data") or {}
    template = (holder.get("mirrored_template_url_data")
                or holder.get("template_url_data") or {})
    if not template:
        template = data.get("default_search_provider") or {}
    url = str(template.get("url") or template.get("search_url") or "")
    if not url or "{searchTerms}" not in url:
        return {}
    name = str(template.get("short_name") or template.get("name")
               or "Search").strip()
    host = urlparse(url).netloc.lower()
    if "search.brave.com" in host:
        name = "Brave Search"
    elif host.startswith("www.google.") or host.startswith("google."):
        name = "Google"
    home = str(template.get("new_tab_url") or "").strip()
    if not home.startswith(("http://", "https://")):
        parsed = urlparse(url)
        home = f"{parsed.scheme}://{parsed.netloc}/"
    return {"name": name, "home": home, "template": url}


def _read_file(path: Path) -> dict:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return {}
    cached = _CACHE.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    engine = _template_from(data)
    if engine:
        engine["source"] = str(path)
        _CACHE[str(path)] = (stamp, engine)
    return engine


def default_engine(name: str = "", exe: str = "") -> dict:
    """The browser's configured search engine, or a sensible fallback."""
    brand = _brand(name, exe)
    for root in _config_roots(brand):
        for path in _profile_files(root):
            engine = _read_file(path)
            if engine:
                return engine
    fallback = dict(_FALLBACK["brave" if brand == "brave" else "other"])
    fallback["source"] = "fallback"
    return fallback


def search_url(query: str, engine: dict) -> str:
    template = (engine or {}).get("template") or _FALLBACK["other"]["template"]
    return re.sub(r"\{searchTerms\}", quote_plus(query or ""), template,
                  flags=re.I)


def home_url(engine: dict) -> str:
    return (engine or {}).get("home") or _FALLBACK["other"]["home"]
