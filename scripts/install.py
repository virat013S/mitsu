#!/usr/bin/env python3
"""Mitsu installer — works from ANY shell (bash/zsh/fish/POSIX sh/Windows cmd).

Why python and not a shell script? Because Mitsu itself needs python3 anyway;
requiring a specific shell installs nothing and annoys everyone else.
Run:  python3 scripts/install.py   (or ./install — same thing)
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PIPER_RELEASE = "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/"
PIPER_DELTA = {
    ("linux", "x86_64"): ("piper_linux_x86_64.tar.gz", "tar"),
    ("linux", "aarch64"): ("piper_linux_aarch64.tar.gz", "tar"),
    ("windows", "amd64"): ("piper_windows_amd64.zip", "zip"),
}


def piper_shim(target: Path) -> None:
    """macOS has no prebuilt piper release — wrap `python3 -m piper`
    (pip piper-tts) in a tiny POSIX shim so the server detects an engine
    exactly like on Linux/Windows, same CLI args, zero code forks."""
    shim = target / "piper"
    target.mkdir(parents=True, exist_ok=True)
    shim.write_text("#!/bin/sh\nexec python3 -m piper \"$@\"\n")
    import stat as _s
    shim.chmod(shim.stat().st_mode | _s.S_IEXEC)
    print("  engine: pip piper-tts shim written (" + str(shim) + ")")


def say(*a) -> None:
    print("\n== " + " ".join(a) + " ==", flush=True)


def run(cmd: list[str], **kw) -> bool:
    try:
        r = subprocess.run(cmd, **kw)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  ! {e}")
        return False


def ask_sudo() -> None:
    if os.name != "posix":
        return
    r = subprocess.run(["sudo", "-v"])  # never captured, never stored
    if r.returncode != 0:
        print("  (no sudo — system packages will be skipped; you can apt/dnf them later)")


def data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg).expanduser() if xdg else Path.home() / ".local/share") / "mitsu"


def install_system_tools() -> None:
    say("1/6 system tools")
    if os.name == "posix":
        pm = shutil.which("pacman") or shutil.which("apt") or shutil.which("dnf")
        if not pm:
            print("  (no pacman/apt/dnf found — install python3, ffmpeg, pipewire-audio manually)")
            return
        name = os.path.basename(pm)
        ask_sudo()
        base = ([pm, "-S", "--needed", "--noconfirm"] if name == "pacman"
                else [pm, "install", "-y"])
        pkgs = {"pacman": ["python", "python-pip", "ffmpeg", "portaudio",
                           "curl", "git", "pipewire-audio"],
                "apt": ["python3-pip", "python3-venv", "ffmpeg",
                        "libportaudio2", "libglib2.0-0", "curl", "git",
                        "gir1.2-ayatana-appindicator3-0.1"],
                "dnf": ["python3-pip", "ffmpeg", "portaudio", "curl", "git"]}[name]
        run(base + pkgs)
        if name == "pacman":
            run(base + ["ydotool"])  # optional desktop-click helper
    else:
        print("  (Windows: python/msys/scoop handle these; WebView2 ships with the exe)")


def _ensure_pip() -> bool:
    """Make `python -m pip` work even when ensurepip is missing
    (fresh Ubuntu venvs hit "No module named 'ensurepip'")."""
    chk = subprocess.run([sys.executable, "-m", "pip", "--version"],
                         capture_output=True, text=True)
    if chk.returncode == 0:
        return True
    r = subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        return True
    try:
        import tempfile
        import urllib.request
        fd, path = tempfile.mkstemp(suffix="-get-pip.py")
        with os.fdopen(fd, "wb") as fh:
            with urllib.request.urlopen(
                    "https://bootstrap.pypa.io/get-pip.py", timeout=60) as resp:
                fh.write(resp.read())
        r = subprocess.run([sys.executable, path, "--user"],
                           capture_output=True, text=True, timeout=300)
        return r.returncode == 0
    except Exception:
        return False


def install_python_deps() -> None:
    say("2/6 python deps (everything)")
    if not _ensure_pip():
        print("  ! pip is unavailable even after bootstrap attempts; "
              "install python3-pip (apt) / python-pip (pacman) and rerun")
        return
    pip = [sys.executable, "-m", "pip", "install", "-e"]
    ok = run(pip + [f"{ROOT}[voice,native,tray,dev,browser]"])
    if not ok:
        print("  ! pip failed — see the message above.")
        print("    (newer distros may need a venv: python3 -m venv ~/.venvs/mitsu"
              " && source ~/.venvs/mitsu/bin/activate, then rerun)")


def install_browser() -> None:
    say("3/6 browser engine (visible Chromium control)")
    try:
        from mitsu.browser.control import find_browser
        system = find_browser()
    except Exception:
        system = ""
    if system:
        print(f"  system Chromium found ({system}) — Mitsu will drive that window")
        return
    check = subprocess.run([sys.executable, "-c", "import playwright"],
                           capture_output=True)
    if check.returncode != 0:
        print("  ! Playwright is not installed — browser control will explain this "
              "instead of pretending. Install it with: pip install playwright")
        return
    ok = run([sys.executable, "-m", "playwright", "install", "chromium"])
    print("  browser engine ready" if ok else
          "  ! browser download skipped — install chromium or run "
          "`python -m playwright install chromium`")


def install_voice() -> None:
    say("4/6 Piper voice + engine (offline TTS)")
    try:
        sys.path.insert(0, str(ROOT))
        t = tempfile.mkdtemp()
        seg = Path(t, "en_US-lessac-medium.onnx")
        print("  downloading lessac voice…")
        urllib.request.urlretrieve(
            "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/"
            "en/en_US/lessac/medium/en_US-lessac-medium.onnx?download=true", seg)
        vdir = data_dir() / "voices"
        vdir.mkdir(parents=True, exist_ok=True)
        shutil.copy(seg, vdir / "en_US-lessac-medium.onnx")
        txt = urllib.request.urlopen(
            "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/"
            "en/en_US/lessac/medium/en_US-lessac-medium.onnx.json?download=true").read()
        (vdir / "en_US-lessac-medium.onnx.json").write_bytes(txt)
        print(f"  voice installed: {vdir}")
    except Exception as e:
        print(f"  ! voice download skipped ({e}) — rerun this step later")
        return
    install_piper_engine()


def install_piper_engine() -> None:
    """The .onnx file is the voice; piper is the ENGINE that speaks it.
    Downloaded into voices/piper/ so status()/synthesize() find it forever,
    inside the app's own data dir (survives pip wipes, no system paths)."""
    vdir = data_dir() / "voices"
    sysname = platform.system().lower()
    win = sysname.startswith("win")
    mac = sysname == "darwin"
    machine = platform.machine().lower()
    arch = ("x86_64" if machine in ("amd64", "x86_64", "")
            else "aarch64" if machine in ("arm64", "aarch64") else machine)
    if mac:
        say_mac_brew_hint = ("  macOS needs: brew install sox ffmpeg && pip install piper-tts")
        ok = run([sys.executable, "-m", "pip", "install", "piper-tts"])
        if ok:
            piper_shim(vdir / "piper")
            print("  then install sox + ffmpeg for the mic: " + "brew install sox ffmpeg")
        else:
            print(f"  ! pip piper-tts failed — run manually: {say_mac_brew_hint}")
        return
    key = ("windows" if win else "linux", arch)
    entry = PIPER_DELTA.get(key)
    if not entry:
        print(f"  ! no prebuilt piper for {key} — voices will fall back to espeak; report your arch")
        return
    fname, kind = entry
    target = vdir / "piper"
    binp = target / ("piper.exe" if win else "piper")
    if binp.exists():
        print(f"  engine present (skipped): {binp}")
        return
    url = PIPER_RELEASE + fname
    t = tempfile.mkdtemp()
    arch_path = Path(t, fname)
    try:
        print(f"  downloading engine ({fname}, ~20 MB)…")
        urllib.request.urlretrieve(url, arch_path)
        if kind == "zip":
            with zipfile.ZipFile(arch_path) as z:
                z.extractall(target.parent)
        else:
            run(["tar", "-xzf", str(arch_path), "-C", str(vdir)])
        if not binp.exists():  # some archives extract as piper/piper_piper? find it
            for p in vdir.rglob("piper.exe" if win else "piper"):
                if p.is_file() and p.name != fname:
                    target.mkdir(parents=True, exist_ok=True)
                    for item in p.parent.iterdir():
                        if item.is_dir():
                            shutil.move(item, target / item.name)
                        else:
                            shutil.copy2(item, target / item.name)
                    break
        if not win and binp.exists():
            import stat as _s
            binp.chmod(binp.stat().st_mode | _s.S_IEXEC)
        print(f"  engine installed: {binp}" if binp.exists()
              else "  ! engine placed but binary not found — see output above;"
                   " hint: any `piper` binary on PATH also works")
    except Exception as e:
        print(f"  ! engine download skipped ({e}) — rerun this step later;"
              " hint: any `piper` binary on PATH also works")


def warm_whisper() -> None:
    say("5/6 whisper model (offline STT, downloads once)")
    r = subprocess.run(
        [sys.executable, "-c",
         "from faster_whisper import WhisperModel;"
         "WhisperModel('tiny', device='cpu', compute_type='int8'); print('  whisper tiny ready')"],
        capture_output=True, text=True, timeout=600)
    print("  " + (r.stdout.strip().splitlines()[-1] if r.returncode == 0
                  else "! skipped (faster-whisper not installed — step 2 incomplete)"))


def wire_up() -> None:
    say("6/6 autostart + menu shortcuts + doctor")
    subprocess.run([sys.executable, str(ROOT / "mitsu" / "__main__.py"), "autostart"])
    subprocess.run([sys.executable, "-m", "mitsu", "doctor"])


if __name__ == "__main__":
    say(f"Mitsu installer ({platform.system()}) — run from any shell, it is just python")
    install_system_tools()
    install_python_deps()
    install_browser()
    install_voice()
    warm_whisper()
    wire_up()
    say("DONE — run:  mitsu")
