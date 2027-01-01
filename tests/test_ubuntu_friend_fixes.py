"""Regression tests for the Ubuntu fresh-install errors a friend hit:
av 19 breaks faster-whisper, missing pip/ensurepip, missing ffmpeg,
missing PortAudio, and the Ayatana tray namespace crash."""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_av_pinned_below_18():
    text = (ROOT / "pyproject.toml").read_text()
    assert "av>=12,<18" in text


def test_deb_depends_include_runtime_libs():
    text = (ROOT / "packaging" / "build.py").read_text()
    for needle in ("ffmpeg", "libportaudio2",
                   "gir1.2-ayatana-appindicator3-0.1"):
        assert needle in text, needle


def test_installer_packages_and_pip_bootstrap():
    text = (ROOT / "scripts" / "install.py").read_text()
    assert "libportaudio2" in text
    assert "gir1.2-ayatana-appindicator3-0.1" in text
    assert "_ensure_pip" in text


def test_tray_fails_soft_without_namespace(monkeypatch):
    class FakeMenuItem:
        def __init__(self, *a, **kw):
            pass

    class FakeMenu:
        def __init__(self, *a, **kw):
            pass

    class FakeIcon:
        def __init__(self, *a, **kw):
            pass

        def run(self):
            raise RuntimeError(
                "Namespace AyatanaAppIndicator3 not available")

    fake = types.ModuleType("pystray")
    fake.MenuItem = FakeMenuItem
    fake.Menu = FakeMenu
    fake.Icon = FakeIcon
    monkeypatch.setitem(sys.modules, "pystray", fake)

    from mitsu.tray.app import run_tray
    # Must return quietly instead of propagating the namespace crash.
    assert run_tray(lambda: None, lambda: None) is None


def test_bundled_binary_resolution(monkeypatch, tmp_path):
    import sys as _sys
    from mitsu.core import binaries
    bundle = tmp_path / "ffmpeg"
    bundle.mkdir()
    exe = bundle / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(_sys, "_MEIPASS", str(tmp_path), raising=False)
    assert binaries.find_binary("ffmpeg") == str(exe)


def test_packaging_bundles_ffmpeg_and_webview2():
    build = (ROOT / "packaging" / "build.py").read_text()
    assert "_bundle_ffmpeg" in build
    assert "johnvansickle" in build
    assert "_bundle_webview2" in build
    iss = (ROOT / "packaging" / "mitsu.iss").read_text()
    assert "IsWebView2Missing" in iss
    assert "WebView2Setup.exe" in iss


def test_deb_ships_all_icon_sizes_and_postinst():
    text = (ROOT / "packaging" / "build.py").read_text()
    assert "gtk-update-icon-cache" in text
    assert "update-desktop-database" in text
    assert 'f"{size}x{size}"' in text
    assert "gir1.2-webkit2-4.1" in text
    assert "libgtk-3-0" in text


def test_webview2_guid_consistent_between_installer_and_runtime():
    native = (ROOT / "mitsu" / "native.py").read_text()
    iss = (ROOT / "packaging" / "mitsu.iss").read_text()
    assert "F3017226-FE2A-4295-8BDF-00C3A9A7E4C5" in native
    assert "F3017226-FE2A-4295-8BDF-00C3A9A7E4C5" in iss
    assert "48E5-8EEF" not in iss


def test_frozen_output_redirect_present():
    text = (ROOT / "mitsu" / "__main__.py").read_text()
    assert "_redirect_frozen_output" in text
    assert "mitsu.log" in text or "log_path" in text
