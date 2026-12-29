"""Health snapshot for briefings: battery + optional wearable export.

Sources, in order: a JSON export the user drops at
data_dir()/health.json ({"steps": n, "sleep_hours": h, "resting_hr": n}
— e.g. exported from a phone/watch app), then nothing. Mitsu never
invents health numbers: missing data stays missing.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..core.paths import data_dir


def _export_path() -> Path:
    return data_dir() / "health.json"


def load_export() -> dict:
    try:
        data = json.loads(_export_path().read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def battery() -> dict:
    import subprocess
    try:
        listing = subprocess.run(["upower", "-e"], capture_output=True,
                                 text=True, timeout=3).stdout
        batt = [ln.strip() for ln in listing.splitlines()
                if "/battery_" in ln]
        if not batt:
            return {"ok": False}
        info = subprocess.run(["upower", "-i", batt[0]], capture_output=True,
                              text=True, timeout=3).stdout
        pct = state = ""
        for ln in info.splitlines():
            ls = ln.strip()
            if ls.startswith("percentage:"):
                pct = ls.split(":", 1)[1].strip()
            elif ls.startswith("state:"):
                state = ls.split(":", 1)[1].strip()
        return {"ok": bool(pct), "percentage": pct, "state": state}
    except Exception:
        return {"ok": False}


def snapshot() -> dict:
    exp = load_export()
    out: dict = {}
    batt = battery()
    if batt.get("ok"):
        out["battery"] = batt
    for key in ("steps", "sleep_hours", "resting_hr", "active_minutes"):
        if exp.get(key) is not None:
            out[key] = exp[key]
    out["source"] = "health.json export" if exp else "none"
    return out


def summary_line() -> str:
    snap = snapshot()
    parts = []
    if snap.get("battery"):
        b = snap["battery"]
        parts.append(f"Battery {b.get('percentage', '?')}"
                     + (f" ({b['state']})" if b.get("state") else ""))
    if "steps" in snap:
        parts.append(f"steps {snap['steps']}")
    if "sleep_hours" in snap:
        parts.append(f"sleep {snap['sleep_hours']}h")
    if "resting_hr" in snap:
        parts.append(f"resting HR {snap['resting_hr']}")
    return ", ".join(parts)
