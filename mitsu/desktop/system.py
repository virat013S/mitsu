"""Real volume, media, brightness, lock, radio, and battery controls.

These are small, boring desktop actions that a local model should never be
allowed to fake. Each helper shells out to the normal system tool, reads the
new state back, and returns it. A missing tool or a refused command becomes a
clear error, never a success message.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time


def _run(argv: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return cp.returncode, (cp.stdout or "").strip(), (cp.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", f"{argv[0]} is not installed"
    except Exception as exc:
        return 1, "", str(exc)


def _first_int(text: str, patterns: tuple[str, ...]) -> int | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                continue
    return None


# ---------------------------------------------------------------------------
# audio
# ---------------------------------------------------------------------------

def volume_state() -> dict:
    wpctl = shutil.which("wpctl")
    if wpctl:
        rc, out, err = _run([wpctl, "get-volume", "@DEFAULT_AUDIO_SINK@"])
        if rc == 0:
            match = re.search(r"Volume:\s*([0-9.]+)", out)
            if match:
                return {"ok": True, "percent": round(float(match.group(1)) * 100),
                        "muted": "[MUTED]" in out.upper(), "backend": "wpctl"}
        elif "not found" not in err.lower() and "no such" not in err.lower():
            # fall through to pactl/amixer when wpctl exists but has no sink
            pass

    pactl = shutil.which("pactl")
    if pactl:
        rc, out, err = _run([pactl, "get-sink-volume", "@DEFAULT_SINK@"])
        if rc == 0:
            percent = _first_int(out, (r"(\d+)%",))
            if percent is not None:
                muted = False
                rc2, out2, _ = _run([pactl, "get-sink-mute", "@DEFAULT_SINK@"])
                if rc2 == 0:
                    muted = "yes" in out2.lower()
                return {"ok": True, "percent": percent, "muted": muted,
                        "backend": "pactl"}

    amixer = shutil.which("amixer")
    if amixer:
        rc, out, err = _run([amixer, "get", "Master"])
        if rc == 0:
            percent = _first_int(out, (r"\[(\d+)%\]",))
            if percent is not None:
                return {"ok": True, "percent": percent,
                        "muted": "[off]" in out.lower(), "backend": "amixer"}

    return {"ok": False, "error": "no volume backend (wpctl, pactl, or amixer)"}


def _volume_set(argv: list[str]) -> dict:
    rc, _, err = _run(argv)
    if rc != 0:
        return {"ok": False, "error": err or "the volume command failed"}
    state = volume_state()
    return state if state.get("ok") else {"ok": True, "percent": None,
                                          "muted": False}


def change_volume(delta: int) -> dict:
    """Raise or lower the volume by ``delta`` percent."""
    wpctl = shutil.which("wpctl")
    if wpctl:
        state = _volume_set([wpctl, "set-volume", "@DEFAULT_AUDIO_SINK@",
                             f"{abs(delta)}%+"] if delta > 0 else
                            [wpctl, "set-volume", "@DEFAULT_AUDIO_SINK@",
                             f"{abs(delta)}%-"])
        if state.get("ok"):
            return state
    pactl = shutil.which("pactl")
    if pactl:
        sign = "+" if delta > 0 else "-"
        state = _volume_set([pactl, "set-sink-volume", "@DEFAULT_SINK@",
                             f"{sign}{abs(delta)}%"])
        if state.get("ok"):
            return state
    amixer = shutil.which("amixer")
    if amixer:
        sign = "+" if delta > 0 else "-"
        return _volume_set([amixer, "set", "Master", f"{abs(delta)}%{sign}"])
    return {"ok": False, "error": "no volume backend (wpctl, pactl, or amixer)"}


def set_volume(percent: int) -> dict:
    percent = max(0, min(150, int(percent)))
    wpctl = shutil.which("wpctl")
    if wpctl:
        state = _volume_set([wpctl, "set-volume", "@DEFAULT_AUDIO_SINK@",
                             f"{percent}%"])
        if state.get("ok"):
            return state
    pactl = shutil.which("pactl")
    if pactl:
        state = _volume_set([pactl, "set-sink-volume", "@DEFAULT_SINK@",
                             f"{percent}%"])
        if state.get("ok"):
            return state
    amixer = shutil.which("amixer")
    if amixer:
        return _volume_set([amixer, "set", "Master", f"{percent}%"])
    return {"ok": False, "error": "no volume backend (wpctl, pactl, or amixer)"}


def set_mute(muted: bool | None = None) -> dict:
    """Mute (True), unmute (False), or toggle (None)."""
    value = "toggle" if muted is None else "1" if muted else "0"
    wpctl = shutil.which("wpctl")
    if wpctl:
        rc, _, err = _run([wpctl, "set-mute", "@DEFAULT_AUDIO_SINK@", value])
        if rc == 0:
            return volume_state()
        last = err or "the mute command failed"
    else:
        last = "wpctl is not installed"
    pactl = shutil.which("pactl")
    if pactl:
        rc, _, err = _run([pactl, "set-sink-mute", "@DEFAULT_SINK@", value])
        if rc == 0:
            return volume_state()
        last = err or last
    amixer = shutil.which("amixer")
    if amixer:
        rc, _, err = _run([amixer, "set", "Master", "toggle"])
        if rc == 0:
            return volume_state()
        last = err or last
    return {"ok": False, "error": last or "no mute backend"}


# ---------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------

def _playerctl():
    return shutil.which("playerctl")


def _players(playerctl: str) -> list[str]:
    rc, out, err = _run([playerctl, "-l"])
    if rc != 0 or "no players" in (out + " " + err).lower():
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _launch_music_player() -> dict:
    """Start the user's music app when nothing is playing yet."""
    from . import apps
    result = apps.launch("spotify")
    if result.get("ok"):
        return result
    # The launcher is installed on some distributions without a desktop
    # entry; try it directly before giving up.
    launcher = shutil.which("spotify-launcher") or shutil.which("spotify")
    if launcher:
        try:
            subprocess.Popen([launcher], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return {"ok": True, "name": "Spotify"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    return result


def media(action: str) -> dict:
    playerctl = _playerctl()
    if not playerctl:
        return {"ok": False, "error": "playerctl is not installed"}
    players = _players(playerctl)
    launched = False
    if not players and action == "play":
        started = _launch_music_player()
        if not started.get("ok"):
            return {
                "ok": False,
                "error": (started.get("error")
                          or "no music app is installed and no player is running"),
            }
        launched = True
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            players = _players(playerctl)
            if players:
                break
            time.sleep(0.5)
    if not players:
        return {"ok": False, "error": "no media player is running"}

    prefix = [playerctl, "-p", players[0]]
    if action:
        rc, _, err = _run(prefix + [action])
        if rc != 0:
            rc, _, err = _run([playerctl, action])
        if rc != 0:
            return {"ok": False, "error": err or f"playerctl {action} failed"}
        if action == "play":
            # A freshly launched Spotify can accept play while still paused.
            rc, out, _ = _run(prefix + ["status"])
            if rc == 0 and out.strip().lower() == "paused":
                _run(prefix + ["play-pause"])
    expected = {"play": "playing", "pause": "paused",
                "stop": "stopped"}.get(action)
    status = ""
    for _ in range(12):
        rc, out, err = _run(prefix + ["status"])
        if rc != 0:
            return {"ok": False,
                    "error": err or "could not read the player status"}
        status = out or "Unknown"
        if not expected or expected in status.lower():
            break
        # Spotify accepts the command before it updates MPRIS; read the
        # real state a moment later instead of reporting the old one.
        time.sleep(0.1)
    rc2, track, _ = _run(prefix + ["metadata", "--format",
                                   "{{artist}} — {{title}}"])
    track = (track or "").strip(" —-")
    return {
        "ok": True,
        "status": status,
        "player": players[0],
        "track": track,
        "launched": launched,
    }


def now_playing() -> dict:
    playerctl = _playerctl()
    if not playerctl:
        return {"ok": False, "error": "playerctl is not installed"}
    players = _players(playerctl)
    if not players:
        return {"ok": False, "error": "no media player is running"}
    prefix = [playerctl, "-p", players[0]]
    rc, status, err = _run(prefix + ["status"])
    if rc != 0:
        return {"ok": False, "error": err or "could not read the player status"}
    rc2, track, _ = _run(prefix + ["metadata", "--format",
                                   "{{artist}} — {{title}}"])
    return {
        "ok": True,
        "status": status or "Unknown",
        "player": players[0],
        "track": (track or "").strip(" —-"),
    }


# ---------------------------------------------------------------------------
# brightness
# ---------------------------------------------------------------------------

def brightness_state() -> dict:
    tool = shutil.which("brightnessctl")
    if not tool:
        return {"ok": False, "error": "brightnessctl is not installed"}
    rc, out, _ = _run([tool, "get"])
    if rc != 0:
        return {"ok": False, "error": "could not read the brightness"}
    rc2, maximum, _ = _run([tool, "max"])
    try:
        current = int(out)
        top = int(maximum)
        percent = round(current * 100 / top) if top else None
    except ValueError:
        percent = None
    return {"ok": True, "percent": percent}


def change_brightness(delta: int) -> dict:
    tool = shutil.which("brightnessctl")
    if not tool:
        return {"ok": False, "error": "brightnessctl is not installed"}
    arg = f"{abs(delta)}%+" if delta > 0 else f"{abs(delta)}%-"
    rc, _, err = _run([tool, "set", arg])
    if rc != 0:
        return {"ok": False,
                "error": err or "brightnessctl refused (check video-group permission)"}
    return brightness_state()


def set_brightness(percent: int) -> dict:
    tool = shutil.which("brightnessctl")
    if not tool:
        return {"ok": False, "error": "brightnessctl is not installed"}
    rc, _, err = _run([tool, "set", f"{max(1, min(100, int(percent)))}%"])
    if rc != 0:
        return {"ok": False,
                "error": err or "brightnessctl refused (check video-group permission)"}
    return brightness_state()


# ---------------------------------------------------------------------------
# session lock
# ---------------------------------------------------------------------------

def lock_screen() -> dict:
    loginctl = shutil.which("loginctl")
    if not loginctl:
        return {"ok": False, "error": "loginctl is not installed"}
    rc, _, err = _run([loginctl, "lock-session"])
    if rc != 0:
        return {"ok": False, "error": err or "logind refused to lock the session"}
    # Ask logind whether the session really locked. A lock request that no
    # locker handles returns 0 but leaves the screen usable.
    session = os.environ.get("XDG_SESSION_ID", "").strip()
    for who in ([session] if session else []) + ["auto"]:
        rc, out, _ = _run([loginctl, "show-session", who, "-p", "LockedHint"])
        if rc == 0 and "yes" in out.lower():
            return {"ok": True}
    return {"ok": False,
            "error": "the session did not report a locked screen "
                     "(install a locker such as swaylock, or lock it from "
                     "the desktop menu)"}


# ---------------------------------------------------------------------------
# radios and battery
# ---------------------------------------------------------------------------

def wifi_state() -> dict:
    nmcli = shutil.which("nmcli")
    if not nmcli:
        return {"ok": False, "error": "nmcli is not installed"}
    rc, out, err = _run([nmcli, "radio", "wifi"])
    if rc != 0:
        return {"ok": False, "error": err or "could not read Wi-Fi state"}
    return {"ok": True, "on": out.strip().lower() == "enabled"}


def bluetooth_state() -> dict:
    tool = shutil.which("bluetoothctl")
    if not tool:
        return {"ok": False, "error": "bluetoothctl is not installed"}
    rc, out, err = _run([tool, "show"])
    if rc != 0:
        return {"ok": False, "error": err or "could not read Bluetooth state"}
    match = re.search(r"Powered:\s*(yes|no)", out, re.I)
    if not match:
        return {"ok": False, "error": "could not read Bluetooth power state"}
    return {"ok": True, "on": match.group(1).lower() == "yes"}


def battery_state() -> dict:
    if sys.platform == "darwin":
        rc, out, err = _run(["pmset", "-g", "batt"])
        if rc != 0:
            return {"ok": False, "error": err or "pmset could not read the battery"}
        match = re.search(r"(\d+)%;\s*([^;]+)", out)
        if not match:
            return {"ok": False, "error": "could not parse the battery output"}
        return {"ok": True, "percent": int(match.group(1)),
                "status": match.group(2).strip()}

    if os.name == "nt":
        script = ("(Get-CimInstance Win32_Battery | "
                  "Select-Object -First 1 -Property "
                  "EstimatedChargeRemaining,BatteryStatus | ConvertTo-Json)")
        rc, out, err = _run(["powershell", "-NoProfile", "-NonInteractive",
                             "-Command", script])
        if rc != 0 or not out:
            return {"ok": False, "error": err or "could not read the battery"}
        import json
        try:
            data = json.loads(out)
        except ValueError:
            return {"ok": False, "error": "could not parse the battery output"}
        status = {1: "Discharging", 2: "On AC", 3: "Fully charged"}.get(
            int(data.get("BatteryStatus") or 0), "Unknown")
        return {"ok": True,
                "percent": int(data.get("EstimatedChargeRemaining") or 0),
                "status": status}

    try:
        from pathlib import Path
        supplies = sorted(Path("/sys/class/power_supply").glob("BAT*"))
        if not supplies:
            return {"ok": False, "error": "no battery found"}
        battery = supplies[0]
        percent = int((battery / "capacity").read_text().strip())
        status = (battery / "status").read_text().strip() or "Unknown"
        return {"ok": True, "percent": percent, "status": status}
    except Exception as exc:
        return {"ok": False, "error": f"could not read the battery: {exc}"}
