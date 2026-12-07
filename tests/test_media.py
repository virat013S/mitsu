"""Media and setup actions actually match natural phrasing."""
from mitsu.brain import agent
from mitsu.desktop import system


def test_play_music_for_me_matches(monkeypatch):
    calls = []
    monkeypatch.setattr(system, "media", lambda action: calls.append(action) or {
        "ok": True, "status": "Playing", "track": "Artist — Song",
        "player": "spotify", "launched": False})
    reply = agent._system_action("Can you play some music for me?")
    assert reply is not None
    assert calls == ["play"]
    assert "Playing" in reply.text and "Artist — Song" in reply.text


def test_pause_music_matches(monkeypatch):
    monkeypatch.setattr(system, "media", lambda action: {
        "ok": True, "status": "Paused", "track": "Artist — Song",
        "player": "spotify", "launched": False})
    reply = agent._system_action("can you pause the music?")
    assert reply is not None
    assert "Paused" in reply.text


def test_now_playing_reads_the_track(monkeypatch):
    monkeypatch.setattr(system, "now_playing", lambda: {
        "ok": True, "status": "Playing", "track": "Artist — Song",
        "player": "spotify"})
    reply = agent._system_action("what's playing?")
    assert reply is not None
    assert "Artist — Song" in reply.text
    assert "Playing" in reply.text


def test_no_player_is_reported_not_invented(monkeypatch):
    monkeypatch.setattr(system, "media", lambda action: {
        "ok": False, "error": "no media player is running"})
    reply = agent._system_action("next song")
    assert reply is not None
    assert "no media player is running" in reply.text.lower()
