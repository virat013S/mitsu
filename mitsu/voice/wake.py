"""Wake word: offline 'mitsu' voiceprint detection, mic thread, cooldown.

Mitsu only answers to its own name. Enrollment stores a few local MFCC
templates of *your* voice saying "mitsu" (see enroll.py); the wake loop matches
short rolling 80 ms frames against those templates with DTW. There is no
built-in named-assistant model and no cloud call: audio frames are scored and
discarded, nothing is saved or sent anywhere.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time

MODEL_NAME = "mitsu"
THRESHOLD = 0.55
COOLDOWN = 5.0

_running = False
_last_fire = 0.0
_on_wake = None


def _recorder() -> str | None:
    return shutil.which("parecord") or shutil.which("arecord")


def _pref_path():
    from ..core import paths as _cfg
    return _cfg.data_dir() / "wake_pref.json"


def enabled_pref() -> bool:
    """Persisted wake toggle: so a headless autostart server resumes
    listening after reboot without anyone opening the UI first."""
    try:
        return bool(json.loads(_pref_path().read_text()).get("enabled"))
    except Exception:
        return False


def set_enabled_pref(enabled: bool) -> None:
    try:
        _pref_path().parent.mkdir(parents=True, exist_ok=True)
        _pref_path().write_text(json.dumps({"enabled": bool(enabled)}))
    except Exception:
        pass


def status() -> dict:
    from .enroll import enrolled as _enr
    try:
        mitsu = _enr()
    except Exception:
        mitsu = False
    from .server_stt import _SOURCE as _SRC
    rec = _recorder()
    return {
        "available": bool(rec),
        "model": MODEL_NAME,
        "word": "mitsu",
        "mitsu_word": mitsu,
        "enrolled": mitsu,
        "listening": bool(_running),
        "enabled_pref": enabled_pref(),
        "recorder": rec,
        "source": _SRC.get("name") or "",
    }


def _emit(tag: str) -> None:
    if _on_wake:
        try:
            _on_wake(tag)
        except Exception:
            pass


def _loop():
    import numpy as np
    global _running, _last_fire
    rec = _recorder()
    if not rec:
        _running = False
        return
    dev = ""
    if rec.endswith("parecord"):
        from .server_stt import mic_source
        dev = mic_source()
    cmd = ([rec] + ([f"--device={dev}"] if dev else [])
           + ["--rate=16000", "--channels=1", "--format=s16le",
              "--file-format=raw", "/dev/stdout"] if rec.endswith("parecord")
           else [rec, "-r", "16000", "-c", "1", "-f", "S16_LE", "-t", "raw", "-"])
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception:
        _running = False
        return
    try:
        from collections import deque as _dq
        from .enroll import confidence as _conf, enrolled as _enr
        buf = _dq(maxlen=19200)  # 1.2 s rolling window for "mitsu"
        tick = 0
        while _running and proc.stdout is not None:
            raw = proc.stdout.read(2560)  # 80 ms @ 16 kHz mono s16le
            if not raw:
                break
            frame = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            buf.extend(frame)
            tick += 1
            if tick % 6 == 0 and len(buf) == buf.maxlen and _enr():
                win = np.array(buf)
                if float(np.sqrt((win ** 2).mean())) > 0.02:
                    try:
                        c = _conf(win)
                    except Exception:
                        c = 0.0
                    now = time.time()
                    if c >= THRESHOLD and now - _last_fire >= COOLDOWN:
                        _last_fire = now
                        _emit(f"mitsu:{c:.2f}")
    finally:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        _running = False


def start(on_wake=None) -> None:
    """Begin background listening. Idempotent. Raises a clear error if unavailable."""
    global _thread, _running, _on_wake
    from .enroll import enrolled as _enr
    if not _recorder():
        raise RuntimeError("wake word unavailable: no mic recorder (install parecord/arecord)")
    if not _enr():
        raise RuntimeError(
            "wake word needs your Mitsu voiceprint first: say \"mitsu\" three "
            "times in the voiceprint card (Activity rail) to enroll.")
    if _running:
        return
    _on_wake = on_wake
    _running = True
    _thread = threading.Thread(target=_loop, daemon=True)
    _thread.start()


def stop() -> None:
    global _running
    _running = False
