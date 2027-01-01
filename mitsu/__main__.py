"""Mitsu CLI.

  mitsu              → native desktop window (fallback: browser + URL print)
  mitsu serve        → serve UI (browser mode), print URL
  mitsu native       → force native window
  mitsu chat "..."   → one-shot terminal chat (no UI)
  mitsu tui          → full-screen terminal UI (needs `mitsu serve` running)
  mitsu say "..."    → speak text aloud (server voice)
  mitsu listen [N]   → record mic N sec, transcribe, chat
  mitsu --help       → this help
"""
from __future__ import annotations

import argparse
import shutil
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mitsu", description="Mitsu — desktop AI companion")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--no-tray", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="serve UI for browser")
    s.add_argument("--open", action="store_true", help="open browser automatically")
    s.add_argument("--no-tray", action="store_true")
    sub.add_parser("native", help="open native desktop window")
    c = sub.add_parser("chat", help="one-shot terminal chat")
    c.add_argument("text", nargs="+")
    c.add_argument("--provider", default=None)
    c.add_argument("--model", default=None)
    s = sub.add_parser("say", help="speak text aloud")
    s.add_argument("text", nargs="+")
    s.add_argument("--voice", default=None)
    li = sub.add_parser("listen", help="mic -> transcribe -> chat")
    li.add_argument("seconds", nargs="?", type=int, default=30)
    li.add_argument("--voice", default=None)
    _as = sub.add_parser("autostart", help="install login autostart (.desktop / shortcut)")
    _as.add_argument("--remove", action="store_true",
                     help="remove login autostart (Mitsu stops starting at login)")
    _sk = sub.add_parser("skills", help="manage skills: list | install <folder|git-url>")
    _sk.add_argument("action", choices=["list", "install", "stats"])
    _sk.add_argument("source", nargs="?", default="")
    _op = sub.add_parser("operative",
                         help="persistent scheduled read-only agents: add|list|enable|disable|remove|run")
    _op.add_argument("action", choices=["add", "list", "enable", "disable", "remove", "run"])
    _op.add_argument("name", nargs="?", default="")
    _op.add_argument("goal", nargs="*", default=[])
    _op.add_argument("--every", type=int, default=3600,
                     help="tick interval in seconds (add only)")
    _ph = sub.add_parser("phone", help="phone link pairing (Tailscale-ready)")
    _ph.add_argument("action", choices=["pair", "unpair", "status"])
    _sb = sub.add_parser("sandbox", help="run python code in a docker sandbox (no network)")
    _sb.add_argument("code", nargs="+")
    _cn = sub.add_parser("connect", help="connect external accounts (google)")
    _cn.add_argument("action", choices=["google", "status", "disconnect"])
    _cal = sub.add_parser("calendar", help="manage the local calendar.ics used in briefings")
    _cal.add_argument("action", choices=["import"])
    _cal.add_argument("source", nargs="?", default="")
    _ev = sub.add_parser("eval", help="run offline routing evals")
    _opt = sub.add_parser("optimize", help="trace-driven tuning: review + apply safe automatic tweaks")
    _opt.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    _bn = sub.add_parser("bench", help="routing evals with latency/token/cost estimates")
    _init = sub.add_parser("init", help="apply a starter preset to the profile")
    _init.add_argument("--preset", default="", help="preset name (see --help choices)")
    _init.add_argument("--list", action="store_true", help="list presets")
    _vp = sub.add_parser("voiceprint", help="verify the enrolled speaker voice")
    _vp.add_argument("action", choices=["verify"])
    su = sub.add_parser("su", help="super user: setup <pass> | unlock <pass> | disable | status")
    su.add_argument("action", choices=["setup", "unlock", "disable", "status"])
    su.add_argument("passphrase", nargs="?", default="")
    pp = sub.add_parser("pet", help="detached companion window")
    pp.add_argument("--windowed", action="store_true",
                    help="normal desktop window instead of overlay")
    sub.add_parser("doctor", help="self-diagnosis: paths, voice, mic, providers")
    u = sub.add_parser("usb-link", help="forward a connected phone's localhost to this PC's Mitsu server (adb reverse)")
    u.add_argument("--port", type=int, default=None, help="PC Mitsu server port (default: --port)")
    u.add_argument("--serial", default=None, help="adb device serial (default: the only connected device)")
    t = sub.add_parser("tui", help="full-screen terminal UI (talks to a running `mitsu serve`)")
    t.add_argument("--url", default=None,
                   help="server URL (default: $MITSU_URL or http://127.0.0.1:8765)")
    t.add_argument("--provider", default=None, help="provider for chat (default: server/profile)")
    t.add_argument("--model", default=None, help="model for chat (default: server/profile)")
    return p
    return p


def _frozen_multiprocessing() -> None:
    """Let a frozen build act as Python's multiprocessing helpers.

    PyInstaller replaces sys.executable with mitsu, so libraries that spawn a
    resource tracker call ``mitsu -c "from multiprocessing.resource_tracker
    import main;main(fd)"``. Without this branch the CLI parser rejects the
    -c argument and the tracker dies. spawn-based children are handled by
    freeze_support().
    """
    import sys as _sys
    if len(_sys.argv) >= 3 and _sys.argv[1] == "-c":
        code = _sys.argv[2]
        prefix = "from multiprocessing.resource_tracker import main;main("
        if code.startswith(prefix):
            try:
                fd = int(code[len(prefix):].split(")", 1)[0])
                from multiprocessing.resource_tracker import main as _tracker_main
                _tracker_main(fd)
            except Exception:
                pass
            raise SystemExit(0)
    try:
        import multiprocessing as _mp
        _mp.freeze_support()
    except Exception:
        pass


def _install_icon(home=None) -> str:
    """Copy the Mitsu icon into the user's hicolor theme.

    A .desktop entry without Icon= falls back to a generic blue diamond in
    app launchers. The icon ships with the package, so installs and upgrades
    repair the entry without a separate theme package.
    """
    import pathlib
    import subprocess
    base = ((pathlib.Path(home) if home else pathlib.Path.home())
            / ".local" / "share" / "icons" / "hicolor")
    assets = pathlib.Path(__file__).resolve().parent / "assets"
    try:
        for png in (assets / "icons").glob("mitsu-*.png"):
            size = png.stem.rsplit("-", 1)[-1]
            target = base / f"{size}x{size}" / "apps" / "mitsu.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png.read_bytes())
        svg = assets / "mitsu.svg"
        if svg.exists():
            target = base / "scalable" / "apps" / "mitsu.svg"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(svg.read_bytes())
        subprocess.run(["gtk-update-icon-cache", "-f", "-t", str(base)],
                       capture_output=True, timeout=10)
    except Exception:
        pass
    return "mitsu"


def _redirect_frozen_output() -> None:
    """Frozen GUI builds (console=False) swallow stdout/stderr, so a
    startup crash looks like 'nothing happens'. Mirror both streams
    to data_dir()/mitsu.log (and keep the console when one exists)."""
    try:
        import sys as _sys
        if not getattr(_sys, "frozen", False):
            return
        from pathlib import Path as _Path
        from .core.paths import log_path as _log_path
        log = _log_path()
        log.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log, "a", buffering=1)
        old_out, old_err = _sys.stdout, _sys.stderr

        class _Tee:
            def __init__(self, *streams):
                self._streams = [s for s in streams if s is not None]
            def write(self, data):
                for st in self._streams:
                    try:
                        st.write(data)
                    except Exception:
                        pass
            def flush(self):
                for st in self._streams:
                    try:
                        st.flush()
                    except Exception:
                        pass
            def isatty(self):
                return False

        _sys.stdout = _Tee(old_out, fh)
        _sys.stderr = _Tee(old_err, fh)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> None:
    import os
    _redirect_frozen_output()
    _frozen_multiprocessing()
    args = build_parser().parse_args(argv)
    os.environ.setdefault("MITSU_PORT", str(args.port))
    os.environ.setdefault("MITSU_HOST", args.host)

    if args.cmd == "usb-link":
        import shutil as _sh
        import subprocess as _sp
        adb = _sh.which("adb")
        if not adb:
            print("adb not found on PATH. Install Android platform-tools "
                  "(e.g. `sudo pacman -S android-tools` on Arch, or the "
                  "Android SDK platform-tools), connect the phone by USB "
                  "with USB debugging on, then retry.")
            raise SystemExit(2)
        port = args.port or args.port or 8765
        serial = getattr(args, "serial", None)
        def _adb(*a):
            cmd = [adb] + (["-s", serial] if serial else []) + list(a)
            return _sp.run(cmd, capture_output=True, text=True, timeout=30)
        devices = _adb("devices")
        connected = [ln.split()[0] for ln in (devices.stdout or "").splitlines()
                     if ln.strip().endswith("\tdevice")]
        if serial and serial not in connected:
            print(f"Device {serial} is not connected. Connected: {connected or 'none'}")
            raise SystemExit(2)
        if not connected:
            print("No Android device connected. Plug the phone in by USB, "
                  "enable USB debugging, and accept the prompt on the phone.")
            raise SystemExit(2)
        if not serial and len(connected) > 1:
            print(f"Multiple devices connected ({connected}); pass --serial <id>.")
            raise SystemExit(2)
        r = _adb("reverse", f"tcp:{port}", f"tcp:{port}")
        if r.returncode != 0:
            print(f"adb reverse failed: {(r.stderr or r.stdout or '').strip()}")
            raise SystemExit(2)
        print(f"USB link ready: phone http://127.0.0.1:{port} -> this PC (adb reverse).")
        print("Start the server if it is not running:  mitsu serve")
        print("Then on the phone open Mitsu -> Home -> 'Desktop Mitsu via USB' "
              "(or any browser on the phone at that address).")
        return

    if args.cmd == "tui":
        from mitsu.tui.app import run_tui
        raise SystemExit(run_tui(getattr(args, "url", None),
                                 provider=getattr(args, "provider", None),
                                 model=getattr(args, "model", None)))
        return

    if args.cmd == "chat":
        import asyncio
        from mitsu.brain.chat import reply
        from mitsu.brain.memory.store import MemoryStore
        from mitsu.core.profile import UserProfile
        text = " ".join(args.text)
        async def go():
            r = await reply(text, UserProfile.load(), MemoryStore.load(),
                            args.provider, args.model)
            print(f"[Mitsu · {r.provider}/{r.model}]\n{r.text}")
        asyncio.run(go())
        return

    if args.cmd == "say":
        import asyncio as _a
        from mitsu.core.profile import UserProfile as _UP
        from mitsu.voice import server_tts as _ST
        text = " ".join(args.text)
        async def say():
            wav = await _ST.synthesize(text, _UP.load().speech_rate,
                                       args.voice or _UP.load().server_voice)
            import tempfile as _t, subprocess as _sp, shutil as _sh
            with _t.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                f.write(wav)
                p = f.name
            player = _sh.which("paplay") or _sh.which("aplay") or _sh.which("ffplay")
            if not player:
                print("(no audio player found; text was: " + text + ")")
                return
            _sp.run([player, p] + (["-nodisp", "-autoexit"] if player.endswith("ffplay") else []),
                    capture_output=True)
        _a.run(say())
        return

    if args.cmd == "listen":
        import asyncio as _a
        from mitsu.brain.chat import reply as _reply
        from mitsu.brain.memory.store import MemoryStore as _MS
        from mitsu.core.profile import UserProfile as _UP2
        from mitsu.voice import server_stt as _SST
        print(f"listening (auto-stops on silence, max {args.seconds}s) — speak now…")
        cap = _SST.record_vad(args.seconds)
        if not cap["heard_speech"]:
            print("(heard nothing — mic may be muted or missing)")
            return
        res = _SST.transcribe_file(cap["path"])
        print(f"heard: {res['text'] or '(nothing)'} [snr {res.get('snr_after', 0)}dB, {res.get('speech_sec', 0)}s speech]")
        if res["text"]:
            async def go():
                r = await _reply(res["text"], _UP2.load(), _MS.load())
                print(f"[Mitsu · {r.provider}/{r.model}]\n{r.text}")
            _a.run(go())
        return

    if args.cmd == "pet":
        from mitsu.pet.window import open_pet
        open_pet(args.host, args.port, windowed=getattr(args, "windowed", False))
        return

    if args.cmd == "init":
        from mitsu.core.presets import PRESETS, apply_preset
        from mitsu.core.profile import UserProfile as _UP2
        if args.list or not args.preset:
            for key, val in PRESETS.items():
                print(f"{key:<18} {val['label']}")
            return
        if args.preset not in PRESETS:
            print(f"unknown preset {args.preset!r}; choices: {', '.join(PRESETS)}")
            return
        prof = _UP2.load()
        applied = apply_preset(prof, args.preset)
        prof.save()
        print(f"preset {args.preset!r} applied: " + ", ".join(applied))
        return

    if args.cmd == "bench":
        from mitsu.evals.runner import bench as _bench
        res = _bench()
        print(f"bench: {res['passed']}/{res['total']} passed · "
              f"latency {res['total_latency_ms']} ms · "
              f"tokens~{res['total_tokens_est']} · "
              f"cost~${res['total_cost_usd_est']:.6f}")
        print(f"note: {res['note']}")
        return

    if args.cmd == "phone":
        from mitsu.server.phonelink import pair as _ppair, unpair as _punpair, paired as _ppaired, tailscale_hint as _phint
        if args.action == "pair":
            print("pairing key:", _ppair())
            print(_phint())
        elif args.action == "unpair":
            print("unpaired" if _punpair() else "was not paired")
        else:
            print("paired" if _ppaired() else "not paired")
        return

    if args.cmd == "sandbox":
        from mitsu.agents.sandbox import run_code
        res = run_code(" ".join(args.code))
        if res.get("stdout"):
            print(res["stdout"], end="" if res["stdout"].endswith("\n") else "\n")
        if res.get("stderr"):
            print(res["stderr"], end="" if res["stderr"].endswith("\n") else "\n")
        if res.get("error") and not res.get("ok"):
            print(f"[{res.get('engine')}] {res['error']}")
        return

    if args.cmd == "calendar":
        from mitsu.connectors.google import import_ics
        if not args.source:
            print("usage: mitsu calendar import <file.ics>")
            return
        res = import_ics(args.source)
        print(f"imported to {res['path']}" if res.get("ok")
              else f"import failed: {res.get('error')}")
        return

    if args.cmd == "connect":
        from mitsu.connectors import google as _google
        if args.action == "google":
            res = _google.connect_flow()
            print("connected" if res.get("ok") else f"failed: {res.get('error')}")
        elif args.action == "disconnect":
            print("disconnected" if _google.disconnect() else "no token stored")
        else:
            st = _google.status()
            print(f"google connected={st['connected']} "
                  f"client_configured={st['client_configured']}")
            print(f"client file: {st['client_file']}")
        return

    if args.cmd == "optimize":
        from mitsu.agents.traces import apply_optimizations
        from mitsu.agents.optimizer import fit as _fit_tuning
        _fit_tuning()
        rec = apply_optimizations(dry_run=bool(getattr(args, "dry_run", False)))
        for a in rec.get("actions") or []:
            print(a)
        for r in rec.get("recommendations") or []:
            print(f"tip: {r}")
        if not rec.get("actions") and not rec.get("recommendations"):
            print("nothing to optimize yet")
        return

    if args.cmd == "eval":
        from mitsu.evals.runner import run_evals
        res = run_evals()
        print(f"evals: {res['passed']}/{res['total']} passed")
        for f in res["failures"]:
            print(f"  FAIL {f['case']}: got={f['got']!r} want={f['want']!r}")
        return

    if args.cmd == "voiceprint":
        from mitsu.voice import enroll as _enroll, server_stt as _stt
        if not _enroll.enrolled():
            print("not enrolled — enroll the wake-word voiceprint in the app first")
            return
        print("listening 3 seconds — say 'mitsu' now…")
        path = _stt.record(3)
        audio = _stt.decode(path)
        res = _enroll.verify_speaker(audio)
        print(f"speaker score={res['score']} verified={res['verified']}")
        return

    if args.cmd == "skills":
        from mitsu.skills.loader import discover, install_from
        if args.action == "stats":
            from mitsu.agents.traces import summary as _trace_summary
            data = _trace_summary()
            dw = data.get("deskwork") or {}
            print(f"deskwork runs: {dw.get('runs', 0)} "
                  f"(failure signals: {dw.get('failed_signals', 0)})")
            print(f"by subject: {dw.get('by_subject', {})}")
            print(f"top tools: {dw.get('top_tools', [])}")
            usage = data.get("skills") or {}
            print("skill usage:", dict(sorted(
                usage.items(), key=lambda kv: -int(kv[1]))[:10]))
        elif args.action == "list":
            items = discover()
            for it in items:
                print(f"{it['name']:<28} {it['source']:<10} "
                      f"{'on' if it['enabled'] else 'off'}  {it['summary'][:70]}")
            print(f"{len(items)} skills")
        else:
            if not args.source:
                print("usage: mitsu skills install <folder|git-url>")
                return
            res = install_from(args.source)
            if res.get("ok"):
                print(f"installed skill {res['name']!r} at {res['path']}")
            else:
                print(f"install failed: {res.get('error')}")
        return

    if args.cmd == "operative":
        import asyncio as _aio
        from mitsu.agents import operative as _opmod
        from mitsu.core.profile import UserProfile as _UP
        if args.action == "list":
            ops = _opmod.list_operatives()
            if not ops:
                print("no operatives yet — add one: "
                      "mitsu operative add <name> <goal...> [--every SECONDS]")
            for op in ops:
                st = op.get("state") or {}
                print(f"{op.get('name'):<24} every {op.get('every_sec')}s "
                      f"{'on' if op.get('enabled') else 'off'} "
                      f"runs={st.get('runs', 0)}  {op.get('goal', '')}")
        elif args.action == "add":
            goal = " ".join(args.goal).strip()
            if not args.name or not goal:
                print("usage: mitsu operative add <name> <goal...> [--every SECONDS]")
                return
            op = _opmod.add(args.name, goal, every_sec=args.every)
            print(f"operative {op['name']!r} created "
                  f"(every {args.every}s, read-only)")
        elif args.action in ("enable", "disable", "remove"):
            if not args.name:
                print(f"usage: mitsu operative {args.action} <name>")
                return
            if args.action == "remove":
                print("removed" if _opmod.remove(args.name)
                      else f"no operative named {args.name!r}")
            else:
                op = _opmod.set_enabled(args.name, args.action == "enable")
                print(f"{args.name}: {'enabled' if op else 'not found'}")
        elif args.action == "run":
            op = _opmod.get(args.name or "")
            if not op:
                print(f"no operative named {args.name!r}")
                return
            res = _aio.run(_opmod.run_tick(op, _UP.load()))
            print(res.get("summary") or res)
            for note in res.get("notes") or []:
                print(f"note: {note}")
        return

    if args.cmd == "autostart":
        import pathlib
        if getattr(args, "remove", False):
            removed = []
            if sys.platform == "win32":
                try:
                    import winreg
                    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                         r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                                         winreg.KEY_SET_VALUE)
                    winreg.DeleteValue(key, "Mitsu")
                    removed.append("HKCU Run\\Mitsu")
                except Exception:
                    pass
            elif sys.platform == "darwin":
                f = pathlib.Path("~/Library/LaunchAgents/com.mitsu.app.plist").expanduser()
                if f.exists():
                    f.unlink()
                    removed.append(str(f))
            else:
                f = pathlib.Path("~/.config/autostart/mitsu.desktop").expanduser()
                if f.exists():
                    f.unlink()
                    removed.append(str(f))
            print("autostart removed:", ", ".join(removed) if removed else "nothing installed")
            return
        if sys.platform == "win32":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                                 winreg.KEY_SET_VALUE)
            if getattr(sys, "frozen", False):
                target = sys.argv[0]
                launch = pathlib.Path(target).with_name("mitsu.bat")
                launch.write_text(f'@echo off\r\nstart "" "{target}"\r\n')
                local = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps"
                try:
                    local.mkdir(parents=True, exist_ok=True)
                    shutil.copy(launch, local / "mitsu.bat")
                except OSError:
                    pass
                # Start Menu shortcut
                smenu = (pathlib.Path(os.environ.get("APPDATA", "")) / "Microsoft"
                         / "Windows" / "Start Menu" / "Programs" / "Mitsu.lnk")
                icon = pathlib.Path(__file__).resolve().parent / "assets" / "mitsu.ico"
                icon_line = f"$l.IconLocation='{icon}';" if icon.exists() else ""
                try:
                    from subprocess import run as _run
                    _run(["powershell", "-NoProfile", "-Command",
                          "$s=(New-Object -ComObject WScript.Shell);"
                          f"$l=$s.CreateShortcut('{smenu}');"
                          f"$l.TargetPath='{target}';"
                          f"{icon_line}"
                          "$l.Save()"],
                         capture_output=True, timeout=20)
                except Exception:
                    pass
                cmd = f'"{target}" serve'
            else:
                cmd = f'"{sys.executable}" "{pathlib.Path(__file__).resolve()}" serve'
            winreg.SetValueEx(key, "Mitsu", 0, winreg.REG_SZ, cmd)
            print("autostart + Start Menu + `mitsu` command installed")
            return
        if sys.platform == "darwin":
            # macOS uses a LaunchAgent. A .desktop file does nothing here,
            # which is what the Linux branch below used to write.
            import pathlib
            import plistlib
            agents = pathlib.Path("~/Library/LaunchAgents").expanduser()
            agents.mkdir(parents=True, exist_ok=True)
            if getattr(sys, "frozen", False):
                inner = pathlib.Path(sys.argv[0]).resolve()
                bundle = next((p for p in inner.parents if p.suffix == ".app"), None)
                argv = (["/usr/bin/open", "-a", str(bundle), "--args", "serve"] if bundle
                        else [str(inner), "serve"])
            else:
                argv = [sys.executable, str(pathlib.Path(__file__).resolve()), "serve"]
            target = agents / "com.mitsu.app.plist"
            target.write_bytes(plistlib.dumps({
                "Label": "com.mitsu.app",
                "ProgramArguments": argv,
                "RunAtLoad": True,
                "KeepAlive": False,
            }))
            print("login item installed:", target)
            return
        try:
            exe = shutil.which("mitsu") or "mitsu"
        except Exception:
            exe = "mitsu"
        icon = _install_icon()
        desk = pathlib.Path("~/.config/autostart/mitsu.desktop").expanduser()
        desk.parent.mkdir(parents=True, exist_ok=True)
        desk.write_text(
            "[Desktop Entry]\nType=Application\nName=Mitsu\n"
            f"Icon={icon}\n"
            f"Exec={exe} serve\n"
            "Comment=Run Mitsu in the background at login (say “mitsu” to open it)\n"
            "Terminal=false\nX-GNOME-Autostart-enabled=true\n")
        apps = pathlib.Path("~/.local/share/applications/mitsu.desktop").expanduser()
        apps.parent.mkdir(parents=True, exist_ok=True)
        apps.write_text(
            "[Desktop Entry]\nType=Application\nName=Mitsu\n"
            f"Icon={icon}\n"
            "Comment=Desktop AI companion\n"
            "Categories=Utility;Development;Network;\n"
            f"Exec={exe}\n"
            "Terminal=false\nStartupNotify=true\n")
        print("menu shortcut + autostart installed:", apps, desk)
        return

    if args.cmd == "su":
        from mitsu.security import su
        if args.action == "setup":
            import getpass
            if not args.passphrase:
                print("(pass-phase: 4+ words/chars; never stored, only a digest)")
            r = su.setup(args.passphrase or getpass.getpass("pass-phase: "))
        elif args.action == "unlock":
            import getpass
            r = su.unlock(args.passphrase or getpass.getpass("pass-phase: "))
        elif args.action == "disable":
            r = su.disable()
        else:
            r = su.status()
            print(r)
            return
        print(r)
        return

    if args.cmd == "doctor":
        import json as _j
        from mitsu.core import paths as _cfg
        from mitsu.core.profile import UserProfile as _UP
        from mitsu.providers.registry import list_configured
        from mitsu.voice import server_tts as _ST
        print(f"data dir : {_cfg.data_dir()}")
        p = _UP.load()
        print(f"profile  : {p.display_name or '(no name)'} · voice={p.server_voice} · {p.default_provider}/{p.default_model}")
        st = _ST.status()
        print(f"tts      : piper={st['piper']} espeak={st['espeak']} dir={st['voices_dir']} models={st['models_found']}")
        try:
            from mitsu.voice import server_stt as _SST
            d = _SST.doctor()
            print(f"mic      : recorder={d['recorder']} sources={len(d['sources'])}")
            for h in d["hints"]:
                print(f"           ! {h}")
        except Exception as e:
            print(f"mic      : STT unavailable ({e})")
        try:
            from mitsu.voice import wake as _W
            w = _W.status()
            print(f"wake     : available={w['available']} mitsu_word={w.get('mitsu_word')}")
        except Exception as e:
            print(f"wake     : unavailable ({e})")
        for pr in list_configured():
            print(f"provider : {pr['name']} [{pr['kind']}] key={'yes' if pr['has_key'] else 'NO'}")
        return

    if args.cmd == "serve":
        if args.open:
            import threading, webbrowser
            from mitsu.core.paths import APP_HOST, APP_PORT
            threading.Timer(1.2, lambda: webbrowser.open(f"http://{APP_HOST}:{APP_PORT}")).start()
        from mitsu.server.api import run
        run()
        return

    # default + `native`: desktop window, graceful fallback to serve+open browser.
    # GTK rule (Linux): ONE GLib main context per process. The pywebview window
    # must own the main thread ALONE — a tray GLib loop started earlier steals
    # the default context and kills the window (g_application_run critical).
    # So: window first; tray only in the fallback server mode (or on Windows,
    # where the tray is WinForms-based and harmless).
    no_tray = getattr(args, "no_tray", False)
    if sys.platform == "win32" and not no_tray:
        _start_tray()
    try:
        from mitsu.native import open_window
        open_window()
        return
    except Exception as e:
        print(f"app window unavailable ({e})")
        if not no_tray and sys.platform != "win32":
            _start_tray()
        from mitsu.core.paths import APP_HOST as _H, APP_PORT as _P
        print(f"serving for browser instead:  ==>  http://{_H}:{_P}  <==")
        import webbrowser
        from mitsu.core.paths import APP_HOST, APP_PORT
        import threading
        threading.Timer(1.2, lambda: webbrowser.open(f"http://{APP_HOST}:{APP_PORT}")).start()
        from mitsu.server.api import run
        run()


def _start_tray() -> None:
    try:
        import threading
        import urllib.request
        from mitsu.core import paths as _cfg
        from mitsu.tray import app as tray

        def _open():
            try:
                from mitsu.native import show_window
                show_window()
            except Exception:
                print(f"Mitsu is running at http://{_cfg.APP_HOST}:{_cfg.APP_PORT}")

        def _stop():
            try:
                req = urllib.request.Request(
                    f"http://{_cfg.APP_HOST}:{_cfg.APP_PORT}/api/stop", method="POST")
                urllib.request.urlopen(req, timeout=5)
                print("stopped everything")
            except Exception as e:
                print(f"stop failed ({e})")

        def _quit():
            from mitsu.native import quit_app
            quit_app()

        threading.Thread(
            target=tray.run_tray,
            kwargs={"on_open": _open, "on_quit": _quit, "on_stop": _stop},
            daemon=True).start()
    except Exception as e:
        print(f"tray unavailable ({e}); continuing without it")


if __name__ == "__main__":
    main()
