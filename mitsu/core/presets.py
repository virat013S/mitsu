"""Starter presets (`mitsu init --preset <name>`), OpenJarvis-style."""
from __future__ import annotations

PRESETS: dict[str, dict] = {
    "chat-simple": {
        "label": "Chat simple — light conversation, no tool noise",
        "changes": {"personality": "minimal", "voice_replies": False,
                    "speak_up": False, "talkativeness": "quiet"},
    },
    "code-assistant": {
        "label": "Code assistant — professional, build-focused defaults",
        "changes": {"personality": "professional", "isolation": "standard",
                    "talkativeness": "normal"},
    },
    "morning-digest": {
        "label": "Morning digest — spoken briefings, notices on",
        "changes": {"personality": "friendly", "speak_up": True,
                    "notifications": True, "voice_replies": True},
    },
    "deep-research": {
        "label": "Deep research — thorough answers, chatty detail",
        "changes": {"personality": "professional",
                    "talkativeness": "chatty"},
    },
}


def apply_preset(profile, name: str) -> list[str]:
    preset = PRESETS.get(name)
    if not preset:
        return []
    applied = []
    for field, value in preset["changes"].items():
        if hasattr(profile, field):
            setattr(profile, field, value)
            applied.append(f"{field}={value}")
    profile.completed_onboarding = True
    return applied
