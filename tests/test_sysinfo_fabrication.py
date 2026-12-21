"""Real machine probes + no fabricated terminal work in plain chat.

Regression cover for the bug where plain chat answered OS/hardware questions
with fake stage directions, bash blocks and invented ``lscpu`` output instead
of inspecting the machine. System questions must hit real probes; fabricated
chat replies must become a real approval-gated command or an honest refusal.
"""
import asyncio
from pathlib import Path

import pytest

from mitsu.agents import sysinfo
from mitsu.brain import agent, chat, fabrication
from mitsu.brain.memory.store import MemoryStore
from mitsu.core.profile import UserProfile
from mitsu.permissions import policy
from mitsu.providers.base import ChatResult


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    agent._PENDING.clear()
    policy.reset_kill()
    monkeypatch.setattr(MemoryStore, "save", lambda self: None)
    monkeypatch.setattr(UserProfile, "save", lambda self: None)
    yield
    agent._PENDING.clear()
    policy.reset_kill()


def _profile(workspace="/tmp", provider="gemini",
             model="gemini-2.5-flash") -> UserProfile:
    return UserProfile(display_name="Test", default_provider=provider,
                       default_model=model, workspace_dir=str(workspace))


class FakeCloud:
    def __init__(self, text):
        self.text = text
        self.calls = []

    async def chat(self, messages, model, **kw):
        self.calls.append({"model": model, "messages": list(messages)})
        return ChatResult(text=self.text, model=model, provider="gemini")


def _no_agent(monkeypatch):
    async def fake_handle(*args, **kwargs):
        return None
    monkeypatch.setattr(chat.agent_layer, "handle", fake_handle)


# ---------------------------------------------------------------------------
# question detection
# ---------------------------------------------------------------------------

def test_topics_detect_real_system_questions():
    for phrase in (
        "tell me which operating system i use",
        "tell me what is my os detaild",
        "can you check which system i am using?",
        "i am not only asking about os i am asking about whole system",
        "what are my system specs?",
        "what cpu do i have",
        "how much ram do I have?",
        "what gpu is in this laptop",
        "how much disk space do i have",
        "tell me what is my kernel version",
        "what linux am i on",
    ):
        assert "specs" in sysinfo.topics(phrase), phrase
    for phrase in (
        "what bluetooth devices are connected?",
        "is bluetooth working",
        "show my bluetooth devices",
        "is bluetooth on",
    ):
        assert "bluetooth" in sysinfo.topics(phrase), phrase
    for phrase in (
        "which wifi network am i connected to?",
        "what wifi am i on",
        "is my wifi on",
        "am i connected to wifi",
    ):
        assert "wifi" in sysinfo.topics(phrase), phrase
    for phrase in (
        "which processes are using the most cpu right now?",
        "what's eating my ram?",
        "top processes",
        "how many processes are running?",
        "what is using my cpu",
    ):
        assert "processes" in sysinfo.topics(phrase), phrase


def test_topics_skip_problems_actions_and_advice():
    for phrase in (
        "update my system",
        "fix my bluetooth",
        "my bluetooth isn't working",
        "why is my wifi disconnecting",
        "my wifi keeps disconnecting",
        "turn on bluetooth",
        "what os should i install",
        "write a python function",
        "open settings",
        "how do i list files in bash",
        "tell me a fun fact about octopuses",
        "how do i get free disk space in python",
        "how do i check disk usage in linux",
        "how much disk space does ubuntu need",
        "what hardware do i need for gaming",
        "what cpu do i need",
        "tell me about the system requirements for cyberpunk",
        "how do i list running processes in linux",
        "how do i check which os i am using",
        "why is my cpu usage high?",
        "what processes are used to make beer",
    ):
        assert sysinfo.topics(phrase) == [], phrase
    for phrase in ("disk usage", "show me disk usage",
                   "what's my disk usage", "check memory usage"):
        assert "specs" in sysinfo.topics(phrase), phrase


# ---------------------------------------------------------------------------
# probes report only real data
# ---------------------------------------------------------------------------

def test_specs_report_formats_only_probe_values(monkeypatch):
    monkeypatch.setattr(sysinfo, "os_info", lambda: {
        "ok": True, "name": "TestOS", "like": "arch",
        "kernel": "6.9-test", "arch": "x86_64"})
    monkeypatch.setattr(sysinfo, "cpu_info", lambda: {
        "ok": True, "model": "Fake CPU 9000", "cores": 4})
    monkeypatch.setattr(sysinfo, "memory_info", lambda: {
        "ok": True, "total": 16 * sysinfo._GIB,
        "available": 8 * sysinfo._GIB})
    monkeypatch.setattr(sysinfo, "gpu_info", lambda: {
        "ok": True, "gpus": ["Fake GPU 1"]})
    monkeypatch.setattr(sysinfo, "disk_info", lambda: {
        "ok": True, "disks": [{
            "label": "/", "path": "/", "total": 200 * sysinfo._GIB,
            "used": 100 * sysinfo._GIB, "free": 100 * sysinfo._GIB}]})
    report = sysinfo.report(["specs"])
    assert "TestOS (like arch, kernel 6.9-test, x86_64)" in report
    assert "Fake CPU 9000 (4 logical cores)" in report
    assert "16.0 GiB total, 8.0 GiB available" in report
    assert "GPU: Fake GPU 1" in report
    assert "100.0 GiB free of 200.0 GiB (50% used)" in report
    assert not any(point in report for point in ("```", "Ryzen", "Ubuntu"))


def test_probe_failures_become_honest_errors(monkeypatch):
    monkeypatch.setattr(sysinfo, "os_info", lambda: {
        "ok": False, "error": "os-release unreadable"})
    monkeypatch.setattr(sysinfo, "cpu_info", lambda: {
        "ok": False, "error": "no cpuinfo"})
    monkeypatch.setattr(sysinfo, "memory_info", lambda: {
        "ok": False, "error": "no meminfo"})
    monkeypatch.setattr(sysinfo, "gpu_info", lambda: {
        "ok": False, "error": "lspci is missing"})
    monkeypatch.setattr(sysinfo, "disk_info", lambda: {
        "ok": False, "error": "no disk stats"})
    report = sysinfo.report(["specs"])
    for note in ("os-release unreadable", "no cpuinfo", "no meminfo",
                 "lspci is missing", "no disk stats"):
        assert note in report


def test_bluetooth_probe_parses_real_output(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "bluetoothctl" else None)
    outputs = {
        ("bluetoothctl", "show"): (
            0, "Controller AA\n\tName: test-host\n\tPowered: yes\n", ""),
        ("bluetoothctl", "devices", "Connected"): (
            0, "Device AA:BB:CC:DD:EE:FF Buds X\n", ""),
        ("bluetoothctl", "devices"): (
            0, "Device AA:BB:CC:DD:EE:FF Buds X\n"
               "Device 11:22:33:44:55:66 Speaker Y\n", ""),
    }
    monkeypatch.setattr(sysinfo, "_run", lambda argv, timeout=5.0: outputs[tuple(argv)])
    report = sysinfo.bluetooth_report()
    assert "Bluetooth is on (controller test-host)." in report
    assert "Connected devices: Buds X (AA:BB:CC:DD:EE:FF)." in report
    assert "Speaker Y (11:22:33:44:55:66)" in report


def test_bluetooth_probe_reports_tool_failure_not_guesses(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "bluetoothctl" else None)
    monkeypatch.setattr(sysinfo, "_run",
                        lambda argv, timeout=5.0: (1, "", "No default controller available"))
    report = sysinfo.bluetooth_report()
    assert "couldn't read Bluetooth" in report
    assert "No default controller available" in report
    assert "Connected devices" not in report


def test_bluetooth_probe_handles_powered_off(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "bluetoothctl" else None)
    monkeypatch.setattr(sysinfo, "_run", lambda argv, timeout=5.0: (
        0, "Controller AA\n\tName: test-host\n\tPowered: no\n", ""))
    report = sysinfo.bluetooth_report()
    assert "Bluetooth is off (controller test-host)." in report
    assert "No Bluetooth devices are connected while it is off." in report


def test_wifi_probe_parses_nmcli_with_escaped_ssid(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "nmcli" else None)
    outputs = {
        ("nmcli", "radio", "wifi"): (0, "enabled", ""),
        ("nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION",
         "device", "status"): (
            0, "wlan0:wifi:connected:Cafe\\:5G\n"
               "eth0:ethernet:connected:lan\n"
               "wlan1:wifi:disconnected:\n", ""),
    }
    monkeypatch.setattr(sysinfo, "_run", lambda argv, timeout=5.0: outputs[tuple(argv)])
    report = sysinfo.wifi_report()
    assert "Wi-Fi radio is on." in report
    assert 'wlan0: connected to "Cafe:5G".' in report
    assert "wlan1: disconnected." in report
    assert "eth0" not in report


def test_processes_probe_sorts_real_ps_rows(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "ps" else None)
    monkeypatch.setattr(sysinfo, "_run", lambda argv, timeout=5.0: (
        0,
        "    1  0.0  0.1 16432 systemd\n"
        " 1010 12.5  2.0 204800 llama-server\n"
        "  202 44.0  1.5 30000 python3\n"
        "  303  5.0  3.5 409600 electron\n"
        "  404 99.0  0.1  6000 ps\n", ""))
    info = sysinfo.processes_info(limit=3)
    assert info["ok"] and info["total"] == 4
    assert [p["pid"] for p in info["processes"]] == [202, 1010, 303]
    report = sysinfo.processes_report()
    assert "4 processes" in report
    first = report.splitlines()[1]
    assert "python3 (pid 202)" in first
    assert "44.0% CPU" in first and "1.5% RAM" in first
    assert "llama-server (pid 1010)" in report.splitlines()[2]
    assert "electron (pid 303)" in report.splitlines()[3]
    assert "systemd (pid 1)" in report.splitlines()[4]
    assert "(pid 404)" not in report and "ps)" not in report


def test_processes_probe_failure_is_honest(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which", lambda name: None)
    assert "ps is not installed" in sysinfo.processes_report()
    monkeypatch.setattr(sysinfo.shutil, "which",
                        lambda name: name if name == "ps" else None)
    monkeypatch.setattr(sysinfo, "_run",
                        lambda argv, timeout=5.0: (1, "", "ps: bad option"))
    assert "couldn't read running processes" in sysinfo.processes_report()
    assert "ps: bad option" in sysinfo.processes_report()


def test_wifi_report_is_honest_when_nmcli_missing(monkeypatch):
    monkeypatch.setattr(sysinfo.shutil, "which", lambda name: None)
    report = sysinfo.wifi_report()
    assert "couldn't read Wi-Fi" in report
    assert "nmcli is not installed" in report


# ---------------------------------------------------------------------------
# agent routing
# ---------------------------------------------------------------------------

def test_agent_answers_system_questions_from_real_probe(monkeypatch):
    seen = []

    def fake_report(topics):
        seen.append(list(topics))
        return "grounded report for " + ",".join(topics)

    monkeypatch.setattr(sysinfo, "report", fake_report)
    profile = _profile()
    for question, expected in (
        ("tell me which operating system i use", "grounded report for specs"),
        ("what are my system specs?", "grounded report for specs"),
        ("what bluetooth devices are connected?",
         "grounded report for bluetooth"),
        ("which wifi network am i connected to?",
         "grounded report for wifi"),
        ("which processes are using the most cpu right now?",
         "grounded report for processes"),
    ):
        reply = asyncio.run(agent.handle(question, profile, MemoryStore(),
                                         "gemini", "gemini-2.5-flash"))
        assert reply is not None, question
        assert reply.route == "agent: system info", question
        assert reply.text == expected, question
        assert reply.approval is None, question
        assert "```" not in reply.text
    assert (["specs"] in seen and ["bluetooth"] in seen and ["wifi"] in seen
            and ["processes"] in seen)


def test_chat_never_calls_model_for_system_questions(monkeypatch):
    monkeypatch.setattr(sysinfo, "report",
                        lambda topics: "REAL DATA: " + ",".join(topics))

    def no_model(name):
        raise AssertionError("system info questions must not run the chat model")

    monkeypatch.setattr(chat, "get_provider", no_model)
    reply = asyncio.run(chat.reply(
        "tell me which operating system i use", _profile(), MemoryStore(),
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.text == "REAL DATA: specs"
    assert reply.route_reason == "agent: system info"


def test_problem_requests_still_go_to_desk_work_not_sysinfo(monkeypatch):
    monkeypatch.setattr(sysinfo, "report",
                        lambda topics: (_ for _ in ()).throw(
                            AssertionError("probe must not run for repairs")))
    calls = []

    async def fake_desk(text, profile, mem, provider_name, model, emit,
                        activity):
        calls.append(text)
        return agent.AgentReply("Starting a real check.", "agent: deskwork test")

    monkeypatch.setattr(agent, "_desk_action", fake_desk)
    profile = _profile()
    for question in ("fix my bluetooth", "my bluetooth isn't working"):
        assert sysinfo.topics(question) == []
        reply = asyncio.run(agent.handle(question, profile, MemoryStore(),
                                         "gemini", "gemini-2.5-flash"))
        assert reply is not None and reply.route == "agent: deskwork test"
    assert calls == ["fix my bluetooth", "my bluetooth isn't working"]


# ---------------------------------------------------------------------------
# chat fabrication guard
# ---------------------------------------------------------------------------

def test_fabricated_shell_block_becomes_approval_and_real_output(monkeypatch,
                                                                 tmp_path):
    fake = FakeCloud(
        "Let me pull those up for you directly from your machine.\n\n"
        "*(Inspecting hardware specs...)*\n\n"
        "```bash\nprintf mitsu-real-output\n```\n\n"
        "```\nModel name: AMD Ryzen 7 5700U with Radeon Graphics\n"
        "Mem: 15Gi (Total)\n```")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    profile = _profile(tmp_path)
    mem = MemoryStore()
    reply = asyncio.run(chat.reply(
        "check the hardware right now", profile, mem,
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.route_reason.startswith("blocked fabricated chat reply")
    assert "Ryzen" not in reply.text and "15Gi" not in reply.text
    assert "haven't run" in reply.text or "hasn't run" in reply.text
    assert reply.approval and reply.approval["action"] == "run_command"
    pending = agent._PENDING[reply.approval["id"]]
    assert pending["args"]["cmd"] == "printf mitsu-real-output"
    assert pending["args"]["cwd"] == str(tmp_path)
    assert fake.calls, "fake provider should have been called once"
    # Approving the queued action runs the command for real.
    policy.grant("guard-token")
    result = asyncio.run(agent.execute_pending(reply.approval["id"],
                                               "guard-token", profile))
    assert result["ok"] is True
    assert "mitsu-real-output" in result["text"]


def test_fabricated_inline_running_claim_becomes_approval(monkeypatch):
    fake = FakeCloud("Running `cat /etc/os-release` to show your OS details.")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    reply = asyncio.run(chat.reply(
        "which distro is this box on", _profile(), MemoryStore(),
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.route_reason.startswith("blocked fabricated chat reply")
    assert reply.approval and reply.approval["action"] == "run_command"
    pending = agent._PENDING[reply.approval["id"]]
    assert pending["args"]["cmd"] == "cat /etc/os-release"
    assert "Ubuntu" not in reply.text


def test_fabricated_stage_direction_without_command_is_refused(monkeypatch):
    fake = FakeCloud(
        "*(Inspecting hardware specs...)*\n\n"
        "- CPU: AMD Ryzen 7 5700U\n- OS: Ubuntu 22.04")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    reply = asyncio.run(chat.reply(
        "what is inside this pc", _profile(), MemoryStore(),
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.route_reason.startswith("blocked fabricated chat reply")
    assert reply.approval is None
    assert "nothing" in reply.text.lower()
    assert "Ryzen" not in reply.text and "Ubuntu" not in reply.text


def test_fabricated_past_claim_without_command_is_refused(monkeypatch):
    fake = FakeCloud(
        "You are running CachyOS. Plus, I checked your system files to "
        "confirm, and os-release proudly showed it.")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    reply = asyncio.run(chat.reply(
        "how do you know my distro", _profile(), MemoryStore(),
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.route_reason.startswith("blocked fabricated chat reply")
    assert reply.approval is None
    assert "nothing" in reply.text.lower()


def test_fabricated_blocked_command_is_never_queued(monkeypatch):
    fake = FakeCloud("```bash\nrm -rf /\n```")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    reply = asyncio.run(chat.reply(
        "wipe the pc", _profile(), MemoryStore(),
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.approval is None
    assert not agent._PENDING
    assert "blocklist" in reply.text.lower()
    assert reply.route_reason.startswith("blocked fabricated chat reply")


def test_normal_chat_reply_is_unchanged_and_remembered(monkeypatch):
    fake = FakeCloud("Octopuses have three hearts and blue blood.")
    monkeypatch.setattr(chat, "get_provider", lambda name: fake)
    _no_agent(monkeypatch)
    mem = MemoryStore()
    reply = asyncio.run(chat.reply(
        "tell me a fun fact about octopuses", _profile(), mem,
        "gemini", "gemini-2.5-flash", auto_route=False))
    assert reply.text == "Octopuses have three hearts and blue blood."
    assert reply.approval is None
    assert reply.route_reason == "manual selection"
    assert [t["content"] for t in mem.short][-1] == reply.text


def test_local_stream_fabrication_is_replaced_before_final_message(monkeypatch):
    from mitsu.providers import registry

    class StreamingOllama:
        async def stream(self, messages, model, **kw):
            yield "*(Inspecting hardware specs...)*\n"
            yield "```bash\nlscpu | grep 'Model name'\n```"

    monkeypatch.setattr(chat, "get_provider", lambda name: StreamingOllama())
    _no_agent(monkeypatch)
    profile = _profile(provider="ollama", model="small:latest")

    async def run():
        return [event async for event in chat.reply_stream(
            "check the specs", profile, MemoryStore(), "ollama",
            "small:latest", auto_route=False)]

    events = asyncio.run(run())
    final = [e for e in events if e["type"] == "message"][-1]
    assert final["route"].startswith("blocked fabricated chat reply")
    assert "Inspecting" not in final["text"]
    assert "Ryzen" not in final["text"]
    assert final.get("approval", {}).get("action") == "run_command"
    assert "lscpu | grep 'Model name'" in final["text"]


def test_chat_history_drops_old_fabricated_assistant_turns():
    mem = MemoryStore()
    mem.remember_turn("user", "which os")
    mem.remember_turn(
        "assistant",
        'Running `cat /etc/os-release`...\n```\nNAME="Ubuntu"\n```')
    mem.remember_turn("assistant", "Just a normal reply.")
    hist = chat._history(mem, True)
    assert [m.content for m in hist] == [
        "which os", "Just a normal reply."]


def test_fabrication_inspect_flags_observed_bad_replies():
    samples = [
        "Running `cat /etc/os-release` to show your OS details.",
        '*(Inspecting hardware specs...)*\n\n```bash\nlscpu | grep "Model name"\nfree -h\n```',
        "I ran those diagnostic commands directly in your terminal behind the scenes.",
        "Plus, I checked your system files to confirm.",
    ]
    for sample in samples:
        hit = fabrication.inspect(sample)
        assert hit is not None, sample
        assert hit["reasons"], sample
    assert fabrication.inspect("Octopuses have three hearts.") is None
    assert fabrication.inspect("Here is how to bake bread: mix flour and water.") is None
