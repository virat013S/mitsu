from mitsu.brain.personality import system_prompt
from mitsu.permissions.sudo import plan_privilege
from mitsu.permissions import policy
from mitsu.brain.router import route


def test_personality_names_user():
    p = system_prompt("friendly", "Virat")
    assert "Virat" in p


def test_angry_personality_is_styled_but_never_abusive():
    p = system_prompt("angry", "")
    assert "irritable" in p
    assert "never insult" in p


def test_custom_personality_uses_the_users_instructions():
    p = system_prompt("custom", "", custom_instructions="Talk like a ship computer.")
    assert "ship computer" in p


def test_personality_menu_includes_angry_and_custom():
    import asyncio
    from mitsu.server.api import personalities
    ids = [item["id"] for item in asyncio.run(personalities())]
    assert "angry" in ids
    assert "custom" in ids


def test_sudo_prefers_unprivileged(tmp_path):
    plan = plan_privilege(["pip", "install", "requests"], target=str(tmp_path))
    assert plan.mode == "unprivileged"


def test_sudo_required_for_system_target():
    plan = plan_privilege(["rm", "-rf", "/etc/x"], target="/etc/x")
    assert plan.mode == "sudo-required"


def test_ordinary_command_needs_no_sudo():
    plan = plan_privilege(["echo", "hello"])
    assert plan.mode == "unprivileged"


def test_system_package_manager_needs_sudo():
    plan = plan_privilege(["pacman", "-S", "webkit2gtk"])
    assert plan.mode == "sudo-required"


def test_sudo_never_in_history_as_secret():
    policy.log("sudo", "ran: apt install foo", policy.SENSITIVE)
    assert policy.history()[-1]["action"] == "ran: apt install foo"


def test_router_local_for_short_chat():
    assert route("hi")["provider"] == "ollama"


def test_router_coding():
    assert route("build me a website with react")["provider"] == "openrouter"
