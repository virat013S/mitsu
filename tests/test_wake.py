from pathlib import Path

import numpy as np

from mitsu.voice import enroll as E
from mitsu.voice import wake as W


def test_wake_status_shape():
    s = W.status()
    assert {"available", "model", "listening", "recorder"} <= set(s)
    assert s["model"] == "mitsu"
    assert s["word"] == "mitsu"


def test_wake_requires_mitsu_voiceprint(monkeypatch):
    monkeypatch.setattr(W, "_recorder", lambda: "/usr/bin/arecord")
    monkeypatch.setattr(E, "enrolled", lambda: False)
    try:
        W.start()
    except RuntimeError as exc:
        assert "mitsu" in str(exc).lower()
        assert "voiceprint" in str(exc).lower()
    else:
        raise AssertionError("wake started without a Mitsu voiceprint")


def test_wake_confidence_is_zero_without_enrollment():
    silence = np.zeros(16000, dtype=np.float32)
    assert E.confidence(silence) == 0.0


def test_no_any_other_assistant_branding_in_product():
    root = Path(__file__).resolve().parents[1]
    checked = [root / "README.md"]
    for pattern in ("mitsu/**/*.py", "ui/*.js", "ui/*.html", "ui/*.css"):
        checked.extend(root.glob(pattern))
    for path in checked:
        text = path.read_text(encoding="utf-8", errors="replace").lower()
        assert ("jar" + "vis") not in text, f"foreign assistant branding in {path}"
