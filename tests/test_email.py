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


def test_gmail_marketing_page_counts_as_signed_out():
    from mitsu.browser import email
    assert email._looks_signed_out(
        "https://workspace.google.com/intl/en-US/gmail/",
        "Gmail | For work | Sign in | Create an account") is True
    assert email._looks_signed_out(
        "https://mail.google.com/mail/u/0/#inbox", "Inbox") is False


def test_busy_real_profile_asks_before_reading_gmail(monkeypatch):
    async def busy(action, **kwargs):
        return {"ok": False, "blocked": "profile_busy", "pid": 4242,
                "browser": "Brave", "error": "Brave is already open."}

    monkeypatch.setattr(control, "run", busy)
    reply = asyncio.run(agent._email_action(
        "what are my unread emails", None, []))
    assert reply is not None
    assert reply.approval is not None
    assert reply.approval["action"] == "browser_takeover"


def test_gmail_compose_url_prefills_draft():
    url = control.gmail_compose_url(
        to="boss@example.com", subject="Leave request",
        body="Dear Sir,\nPlease approve my holiday.")
    assert url.startswith("https://mail.google.com/mail/u/0/#compose?")
    assert "to=boss%40example.com" in url or "to=boss@example.com" in url
    assert "su=Leave%20request" in url
    assert "body=Dear%20Sir%2C%0APlease" in url


def test_email_draft_opens_compose_and_never_sends(monkeypatch):
    seen = {}

    async def fake_run(action, **kwargs):
        seen["action"] = action
        seen.update(kwargs)
        return {"ok": True, "compose": True}

    monkeypatch.setattr(control, "run", fake_run)
    reply = asyncio.run(agent._email_draft_action(
        "write an email to my boss for holiday",
        draft={"to": "", "subject": "Leave request",
               "body": "Dear Sir,\nI request holiday leave."}))
    assert reply is not None
    assert seen["action"] == "gmail_compose"
    assert seen["subject"] == "Leave request"
    assert "haven't sent anything" in reply.text
    assert "Dear Sir" in reply.text


def test_email_draft_does_not_hijack_reading_or_chat():
    assert asyncio.run(agent._email_draft_action(
        "what are my unread emails", None, None, None, None, [])) is None
    assert asyncio.run(agent._email_draft_action(
        "the weather is nice today", None, None, None, None, [])) is None


def test_email_draft_fallback_template_without_model():
    draft = asyncio.run(agent._draft_email(
        "write an email to my boss for holiday next week",
        None, "no-such-provider-xyz", "no-model"))
    assert draft["subject"] == "Leave request"
    assert "leave" in draft["body"].lower()
    assert draft["to"] == ""


def test_wake_pref_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("MITSU_DATA_DIR", str(tmp_path))
    from mitsu.voice import wake
    assert wake.enabled_pref() is False
    wake.set_enabled_pref(True)
    assert wake.enabled_pref() is True
    wake.set_enabled_pref(False)
    assert wake.enabled_pref() is False
