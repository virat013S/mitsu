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
