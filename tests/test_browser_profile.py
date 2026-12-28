"""Mitsu uses its OWN browser profile by default (real profile only on opt-in)."""
import os

from mitsu.browser import profile


def test_profile_dir_finds_brave_under_xdg_config(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MITSU_BROWSER_REAL_PROFILE", "1")
    monkeypatch.delenv("MITSU_BROWSER_PROFILE", raising=False)
    real = tmp_path / "BraveSoftware/Brave-Browser"
    real.mkdir(parents=True)
    assert profile.profile_dir("Brave", "/opt/brave-bin/brave") == real


def test_profile_dir_honors_an_explicit_override(monkeypatch, tmp_path):
    monkeypatch.setenv("MITSU_BROWSER_PROFILE", str(tmp_path / "custom"))
    path = profile.profile_dir("Brave", "/opt/brave-bin/brave")
    assert path == tmp_path / "custom"
    assert path.is_dir()


def test_live_lock_points_at_a_running_browser(monkeypatch, tmp_path):
    lock = tmp_path / "SingletonLock"
    os.symlink(f"arch-x8664-{os.getpid()}", lock)
    assert profile.lock_pid(tmp_path) == os.getpid()


def test_stale_lock_is_removed(monkeypatch, tmp_path):
    lock = tmp_path / "SingletonLock"
    os.symlink("arch-x8664-999999", lock)
    assert profile.lock_pid(tmp_path) is None
    assert not lock.exists()


def test_stop_waits_for_the_process_to_go_away():
    import subprocess
    proc = subprocess.Popen(["sleep", "30"])
    try:
        assert profile.stop(proc.pid, timeout=5) is True
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()


def test_profile_dir_defaults_to_mitsu_own_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MITSU_BROWSER_PROFILE", raising=False)
    monkeypatch.delenv("MITSU_BROWSER_REAL_PROFILE", raising=False)
    path = profile.profile_dir("Brave", "/opt/brave-bin/brave")
    assert path == tmp_path / "browser-profile"
    assert path.is_dir()
