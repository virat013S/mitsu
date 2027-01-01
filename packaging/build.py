#!/usr/bin/env python3
"""Build a portable Mitsu folder and pack it for the current platform.

Run from the repo root:
    python packaging/build.py

Output:
    dist/mitsu-linux-x64.tar.gz
    dist/mitsu-windows-x64.zip
    dist/mitsu-macos-arm64.zip

The build is intentionally one-folder. A one-file executable would unpack
hundreds of megabytes to a temp directory on every launch, which makes the
first-run voice setup feel broken.
"""
from __future__ import annotations

import http.client
import json
import os
import platform
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"


def machine() -> str:
    m = platform.machine().lower()
    if m in ("amd64", "x86_64", "x64"):
        return "x64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m or "unknown"


def run(cmd: list[str], **kw) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def archive_name() -> str:
    if sys.platform == "win32":
        osname = "windows"
    elif sys.platform == "darwin":
        osname = "macos"
    else:
        osname = "linux"
    return f"mitsu-{osname}-{machine()}"


def executable() -> Path:
    if sys.platform == "darwin":
        return DIST / "Mitsu.app" / "Contents" / "MacOS" / "mitsu"
    if sys.platform == "win32":
        return DIST / "mitsu" / "mitsu.exe"
    return DIST / "mitsu" / "mitsu"


def _http_get(port: int, path: str, timeout: float = 2.0) -> tuple[int, bytes]:
    # http.client connects directly, so a CI proxy environment cannot turn a
    # loopback check into a proxy request.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def smoke_server(exe: Path, env: dict[str, str]) -> None:
    """Start the packaged server and prove the API and UI are reachable."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen(
        [str(exe), "--port", str(port), "--no-tray", "serve"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    healthy = False
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited early (code {proc.returncode})")
            try:
                status, body = _http_get(port, "/api/health", timeout=10)
                if status == 200:
                    payload = json.loads(body.decode("utf-8"))
                    if payload.get("ok"):
                        break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("server did not become healthy within 60s")

        status, body = _http_get(port, "/ui/app.js", timeout=5)
        if status != 200 or len(body) < 1000:
            raise RuntimeError("packaged UI did not serve app.js")
        healthy = True
        print("server smoke: health and UI ok", flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if not healthy:
            try:
                output = proc.communicate(timeout=5)[0]
            except Exception:
                output = ""
            if output:
                print("server output:\n" + output[-4000:], flush=True)


def smoke() -> None:
    exe = executable()
    if not exe.exists():
        raise SystemExit(f"build did not produce {exe}")
    run([str(exe), "--help"], timeout=30)
    with tempfile.TemporaryDirectory(prefix="mitsu-smoke-") as td:
        env = dict(os.environ)
        env["MITSU_DATA_DIR"] = td
        # Doctor imports the voice, provider, and keyring paths without
        # opening a window. It catches missing audio hardware on its own.
        run([str(exe), "doctor"], timeout=90, env=env)
        smoke_server(exe, env)


def _version() -> str:
    try:
        import tomllib
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        return str(data["project"]["version"])
    except Exception:
        return "0.0.0"


def _icon_png(dest: Path) -> bool:
    """Rasterize the app icon to PNG (from the .ico's largest frame)."""
    try:
        from PIL import Image
        ico = ROOT / "mitsu" / "assets" / "mitsu.ico"
        with Image.open(ico) as im:
            im.size = max(im.ico.sizes(), key=lambda s: s[0] * s[1]) \
                if hasattr(im, "ico") and im.ico.sizes() else im.size
            im.convert("RGBA").save(dest, "PNG")
        return dest.exists()
    except Exception as exc:
        print(f"icon rasterize skipped ({exc})", flush=True)
        return False


def _appimagetool() -> list[str] | None:
    """Locate (or download+extract) appimagetool as a command prefix."""
    import shutil
    import urllib.request
    tool_cache = ROOT / "build" / "appimagetool"
    extracted = tool_cache / "squashfs-root" / "AppRun"
    if extracted.exists():
        return [str(extracted)]
    found = os.environ.get("APPIMAGETOOL") or shutil.which("appimagetool")
    candidates = [Path(found)] if found else []
    arch = "aarch64" if machine() == "arm64" else "x86_64"
    cached = tool_cache / f"appimagetool-{arch}.AppImage"
    candidates.append(cached)
    tool = next((c for c in candidates if c.is_file()), None)
    if tool is None:
        url = ("https://github.com/AppImage/appimagetool/releases/download/"
               f"continuous/appimagetool-{arch}.AppImage")
        try:
            tool_cache.mkdir(parents=True, exist_ok=True)
            print(f"downloading appimagetool from {url}", flush=True)
            urllib.request.urlretrieve(url, cached)  # noqa: S310 - fixed URL
            cached.chmod(0o755)
            tool = cached
        except Exception as exc:
            print(f"appimagetool download failed ({exc}); skipping AppImage",
                  flush=True)
            return None
    try:
        subprocess.run([str(tool), "--appimage-extract"], cwd=str(tool_cache),
                       check=True, capture_output=True, timeout=300)
    except Exception as exc:
        print(f"appimagetool extract failed ({exc}); skipping AppImage",
              flush=True)
        return None
    return [str(extracted)] if extracted.exists() else [str(tool)]


def pack_appimage(name: str) -> Path | None:
    tool = _appimagetool()
    if tool is None:
        return None
    import shutil
    appdir = DIST / "AppDir"
    if appdir.exists():
        shutil.rmtree(appdir)
    (appdir / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps").mkdir(
        parents=True, exist_ok=True)
    shutil.copytree(DIST / "mitsu", appdir / "mitsu")
    apprun = appdir / "AppRun"
    apprun.write_text('#!/bin/sh\nexec "$APPDIR/mitsu/mitsu" "$@"\n')
    apprun.chmod(0o755)
    shutil.copyfile(ROOT / "packaging" / "mitsu.desktop",
                    appdir / "mitsu.desktop")
    # .DirIcon at AppDir root is what file managers/AppImage launchers
    # show for the AppImage itself; without it the icon is generic.
    _diricon = appdir / ".DirIcon"
    _src_icon = appdir / "mitsu.png"
    if _src_icon.exists():
        shutil.copyfile(_src_icon, _diricon)
    else:
        _svg = appdir / "mitsu.svg"
        if _svg.exists():
            shutil.copyfile(_svg, _diricon)
    icon = appdir / "mitsu.png"
    if not _icon_png(icon):
        shutil.copyfile(ROOT / "mitsu" / "assets" / "mitsu.svg",
                        appdir / "mitsu.svg")
        icon = appdir / "mitsu.svg"
    shutil.copyfile(icon, appdir / "usr" / "share" / "icons" / "hicolor"
                    / "256x256" / "apps" / icon.name)
    out = DIST / f"{name}.AppImage"
    if out.exists():
        out.unlink()
    env = dict(os.environ)
    env["ARCH"] = "aarch64" if machine() == "arm64" else "x86_64"
    run([*tool, str(appdir), str(out)], env=env)
    return out


def _ar_member(name: str, data: bytes) -> bytes:
    header = f"{name:<16}{0:<12}{0:<6}{0:<6}{0o100644:<8}{len(data):<10}`\n"
    out = header.encode() + data
    if len(data) % 2:
        out += b"\n"
    return out


def _tar_gz_bytes(stage: Path, arc_prefix: str = "./") -> bytes:
    import io
    buf = io.BytesIO()

    def _norm(ti: tarfile.TarInfo) -> tarfile.TarInfo:
        ti.mtime = 0
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = "root"
        return ti

    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6,
                      format=tarfile.GNU_FORMAT) as t:
        t.add(stage, arcname=".", filter=_norm)
    return buf.getvalue()


def pack_deb() -> Path:
    """Pure-Python .deb (ar + control.tar.gz + data.tar.gz) — no dpkg needed."""
    import shutil
    arch = {"x64": "amd64", "arm64": "arm64"}.get(machine(), machine())
    version = _version()
    out = DIST / f"mitsu_{version}_{arch}.deb"
    stage = DIST / "deb-stage"
    if stage.exists():
        shutil.rmtree(stage)
    app_root = stage / "usr" / "lib" / "mitsu" / "app"
    shutil.copytree(DIST / "mitsu", app_root)
    wrapper = stage / "usr" / "bin" / "mitsu"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text('#!/bin/sh\nexec /usr/lib/mitsu/app/mitsu "$@"\n')
    wrapper.chmod(0o755)
    apps = stage / "usr" / "share" / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "packaging" / "mitsu.desktop", apps / "mitsu.desktop")
    # Ship every pre-rasterized size in icons/ (256-only broke launchers
    # that look for 48/128 first, leaving a blank/generic entry). Plus
    # the SVG fallback and a postinst icon-cache refresh.
    icon_src = ROOT / "mitsu" / "assets" / "icons"
    for png in sorted(icon_src.glob("mitsu-*.png")):
        size = png.stem.rsplit("-", 1)[-1]
        d = stage / "usr" / "share" / "icons" / "hicolor" / f"{size}x{size}" / "apps"
        d.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(png, d / "mitsu.png")
    icons = stage / "usr" / "share" / "icons" / "hicolor" / "256x256" / "apps"
    if not (icons / "mitsu.png").exists() and not _icon_png(icons / "mitsu.png"):
        shutil.copyfile(ROOT / "mitsu" / "assets" / "mitsu.svg",
                        stage / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "mitsu.svg")
    doc = stage / "usr" / "share" / "doc" / "mitsu"
    doc.mkdir(parents=True, exist_ok=True)
    lic = ROOT / "LICENSE"
    if lic.exists():
        shutil.copyfile(lic, doc / "copyright")
    installed_kb = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file()) // 1024
    control = (
        "Package: mitsu\n"
        f"Version: {version}\n"
        f"Architecture: {arch}\n"
        "Maintainer: Mitsu contributors\n"
        f"Installed-Size: {installed_kb}\n"
        "Section: utils\n"
        "Priority: optional\n"
        "Depends: ffmpeg, libportaudio2, libglib2.0-0, "
        "libgtk-3-0, libwebkit2gtk-4.1-0, gir1.2-webkit2-4.1, "
        "gir1.2-ayatana-appindicator3-0.1 | gir1.2-appindicator3-0.1\n"
        "Description: Mitsu, your local AI companion\n"
        " A local-first desktop AI assistant with voice, sessions, git\n"
        " workflows, code intelligence and approval-gated tools.\n"
    )
    ctl_dir = DIST / "deb-control"
    if ctl_dir.exists():
        shutil.rmtree(ctl_dir)
    ctl_dir.mkdir(parents=True)
    (ctl_dir / "control").write_text(control)
    postinst = ctl_dir / "postinst"
    postinst.write_text(
        "#!/bin/sh\nset -e\n"
        "if command -v gtk-update-icon-cache >/dev/null 2>&1; then\n"
        "  gtk-update-icon-cache -q -t /usr/share/icons/hicolor || true\nfi\n"
        "if command -v update-desktop-database >/dev/null 2>&1; then\n"
        "  update-desktop-database -q /usr/share/applications || true\nfi\n"
        "exit 0\n")
    postinst.chmod(0o755)
    data_tgz = _tar_gz_bytes(stage)
    control_tgz = _tar_gz_bytes(ctl_dir)
    with open(out, "wb") as fh:
        fh.write(b"!<arch>\n")
        fh.write(_ar_member("debian-binary", b"2.0\n"))
        fh.write(_ar_member("control.tar.gz", control_tgz))
        fh.write(_ar_member("data.tar.gz", data_tgz))
    shutil.rmtree(stage, ignore_errors=True)
    shutil.rmtree(ctl_dir, ignore_errors=True)
    return out


def _iscc() -> str | None:
    import shutil
    found = shutil.which("iscc") or shutil.which("ISCC.exe")
    if found:
        return found
    for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not root:
            continue
        for ver in ("Inno Setup 6", "Inno Setup 5"):
            cand = Path(root) / ver / "ISCC.exe"
            if cand.exists():
                return str(cand)
    return None


def pack_windows_installer(name: str) -> Path | None:
    iscc = _iscc()
    if iscc is None:
        print("Inno Setup (ISCC) not found; skipping installer .exe "
              "(zip still built)", flush=True)
        return None
    out_name = f"{name}-setup"
    run([iscc, f"/DAppVersion={_version()}",
         f"/DSourceDir={DIST / 'mitsu'}", f"/DOutputDir={DIST}",
         f"/DOutputName={out_name}", str(ROOT / "packaging" / "mitsu.iss")])
    out = DIST / f"{out_name}.exe"
    return out if out.exists() else None


def _bundle_ffmpeg() -> None:
    """Ship ffmpeg/ffprobe inside the portable app so end users never
    install system packages for audio/video. Best-effort: failures warn
    and the build falls back to a system ffmpeg."""
    import urllib.request
    dest = DIST / "mitsu" / "ffmpeg"
    exe = ".exe" if sys.platform == "win32" else ""
    if (dest / f"ffmpeg{exe}").exists() and (dest / f"ffprobe{exe}").exists():
        return
    dest.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            url = ("https://www.gyan.dev/ffmpeg/builds/"
                   "ffmpeg-release-essentials.zip")
            archive = DIST / ".ffmpeg.zip"
            print(f"downloading ffmpeg from {url}", flush=True)
            urllib.request.urlretrieve(url, archive)  # noqa: S310 - fixed URL
            with zipfile.ZipFile(archive) as z:
                for member in z.namelist():
                    if member.endswith("/bin/ffmpeg.exe") or \
                            member.endswith("/bin/ffprobe.exe"):
                        data = z.read(member)
                        (dest / Path(member).name).write_bytes(data)
            attribution = ("FFmpeg essentials build from gyan.dev "
                           "(GPLv3 components; source: https://ffmpeg.org/)")
        elif sys.platform.startswith("linux"):
            arch = {"x64": "amd64", "arm64": "arm64"}.get(machine(), "amd64")
            url = ("https://johnvansickle.com/ffmpeg/releases/"
                   f"ffmpeg-release-{arch}-static.tar.xz")
            archive = DIST / ".ffmpeg.tar.xz"
            print(f"downloading ffmpeg from {url}", flush=True)
            urllib.request.urlretrieve(url, archive)  # noqa: S310 - fixed URL
            with tarfile.open(archive, "r:xz") as t:
                for member in t.getmembers():
                    if member.name.endswith("/ffmpeg") or \
                            member.name.endswith("/ffprobe"):
                        src = t.extractfile(member)
                        if src is not None:
                            (dest / Path(member.name).name).write_bytes(src.read())
            attribution = ("FFmpeg static build from johnvansickle.com "
                           "(GPLv3 components; source: https://ffmpeg.org/)")
        else:
            return
        for name in ("ffmpeg", "ffprobe"):
            f = dest / f"{name}{exe}"
            if f.exists():
                f.chmod(0o755)
                strip = shutil.which("strip")
                if strip and sys.platform.startswith("linux"):
                    try:
                        subprocess.run([strip, str(f)], timeout=60,
                                       capture_output=True)
                    except Exception:
                        pass
        (dest / "ATTRIBUTION.txt").write_text(attribution + "\n")
        print(f"bundled ffmpeg into {dest}", flush=True)
    except Exception as exc:
        print(f"WARNING: ffmpeg bundling failed ({exc}); "
              "the build will rely on a system ffmpeg", flush=True)


def _bundle_webview2() -> None:
    """Windows: ship Microsoft's WebView2 bootstrapper so the Inno
    installer can install the runtime when it's missing."""
    import urllib.request
    dest = DIST / "mitsu" / "WebView2Setup.exe"
    if dest.exists():
        return
    try:
        url = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
        print(f"downloading WebView2 bootstrapper from {url}", flush=True)
        urllib.request.urlretrieve(url, dest)  # noqa: S310 - fixed URL
    except Exception as exc:
        print(f"WARNING: WebView2 bootstrapper download failed ({exc}); "
              "installer will skip that step", flush=True)


def pack() -> list[Path]:
    name = archive_name()
    DIST.mkdir(parents=True, exist_ok=True)
    outs: list[Path] = []
    if sys.platform == "darwin":
        src = DIST / "Mitsu.app"
        out = DIST / f"{name}.zip"
        if out.exists():
            out.unlink()
        run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(src), str(out)])
        outs.append(out)
        return outs
    if sys.platform == "win32":
        _bundle_ffmpeg()
        _bundle_webview2()
        src = DIST / "mitsu"
        out = DIST / f"{name}.zip"
        if out.exists():
            out.unlink()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in sorted(src.rglob("*")):
                z.write(p, Path("mitsu") / p.relative_to(src))
        outs.append(out)
        inst = pack_windows_installer(name)
        if inst is not None:
            outs.append(inst)
        return outs
    _bundle_ffmpeg()
    src = DIST / "mitsu"
    out = DIST / f"{name}.tar.gz"
    if out.exists():
        out.unlink()
    with tarfile.open(out, "w:gz", compresslevel=6) as t:
        t.add(src, arcname="mitsu")
    outs.append(out)
    appimage = pack_appimage(name)
    if appimage is not None:
        outs.append(appimage)
    outs.append(pack_deb())
    return outs


def main() -> None:
    run([
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--distpath", str(DIST),
        "--workpath", str(ROOT / "build"),
        str(ROOT / "packaging" / "mitsu.spec"),
    ])
    smoke()
    for out in pack():
        size = out.stat().st_size / (1024 * 1024)
        print(f"built {out} ({size:.1f} MiB)", flush=True)


if __name__ == "__main__":
    main()
