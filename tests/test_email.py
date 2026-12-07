"""Unread Gmail is read from the signed-in browser and described honestly."""
import asyncio

from mitsu.brain import agent
from mitsu.browser import control


def test_email_action_describes_unread_mail(monkeypatch):
    async def fake_run(action, **kwargs):
        assert action == "email_unread"
        return {
            "ok": True,
            "emails": [
                {"sender": "Ada", "subject": "Launch plan",
                 "snippet": "The final copy is ready.", "time": "10:12"},
                {"sender": "Linus", "subject": "Kernel patch",
                 "snippet": "Please review v2.", "time": "09:40"},
            ],
            "count": 2,
            "total": 2,
        }

    monkeypatch.setattr(control, "run", fake_run)
    reply = asyncio.run(agent._email_action(
        "what are my unread emails describe them", None, []))
    assert reply is not None
    assert "2 unread emails" in reply.text
    assert "Ada" in reply.text and "Launch plan" in reply.text
    assert "The final copy is ready." in reply.text
    assert reply.route == "agent: email unread"


def test_email_action_reports_empty_inbox(monkeypatch):
    async def fake_run(action, **kwargs):
        return {"ok": True, "emails": [], "count": 0, "total": 0}

    monkeypatch.setattr(control, "run", fake_run)
    reply = asyncio.run(agent._email_action("check my email", None, []))
    assert reply is not None
    assert "no unread emails" in reply.text.lower()


def test_email_action_asks_for_one_sign_in(monkeypatch):
    async def fake_run(action, **kwargs):
        return {"ok": False, "needs_login": True,
                "error": "Gmail is not signed in."}

    monkeypatch.setattr(control, "run", fake_run)
    reply = asyncio.run(agent._email_action(
        "read my gmail", None, []))
    assert reply is not None
    assert "sign in" in reply.text.lower()
    assert reply.route == "agent: email sign-in"


def test_sending_mail_is_not_treated_as_reading(monkeypatch):
    async def fake_run(action, **kwargs):
        raise AssertionError("must not read when the user asked to send")

    monkeypatch.setattr(control, "run", fake_run)
    reply = asyncio.run(agent._email_action(
        "send an email to Ada about the launch", None, []))
    assert reply is None


def test_email_action_does_not_hijack_normal_chat():
    assert asyncio.run(agent._email_action(
        "email is a good way to reach people", None, [])) is None
