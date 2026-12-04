"""The app-menu entry must carry an icon, not fall back to a generic diamond."""
from pathlib import Path


def test_install_icon_copies_svg_and_png_sizes(tmp_path, monkeypatch):
    import mitsu.__main__ as M

    monkeypatch.setattr("subprocess.run", lambda *a, **k: None)
    assert M._install_icon(tmp_path) == "mitsu"

    icons = tmp_path / ".local" / "share" / "icons" / "hicolor"
    assert (icons / "scalable" / "apps" / "mitsu.svg").is_file()
    assert (icons / "256x256" / "apps" / "mitsu.png").is_file()
    assert (icons / "32x32" / "apps" / "mitsu.png").is_file()


def test_autostart_entry_points_at_the_installed_icon(tmp_path, monkeypatch):
    import mitsu.__main__ as M

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(M.sys, "platform", "linux")
    monkeypatch.setattr(M.shutil, "which", lambda name: "/usr/bin/mitsu")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: None)

    M.main(["autostart"])

    apps = Path(tmp_path) / ".local" / "share" / "applications" / "mitsu.desktop"
    auto = Path(tmp_path) / ".config" / "autostart" / "mitsu.desktop"
    assert "Icon=mitsu" in apps.read_text()
    assert "Icon=mitsu" in auto.read_text()
    assert (Path(tmp_path) / ".local" / "share" / "icons" / "hicolor"
            / "scalable" / "apps" / "mitsu.svg").is_file()
