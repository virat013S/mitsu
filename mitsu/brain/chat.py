"""Chat orchestration: profile + personality + memory + router + provider."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from . import agent as agent_layer
from . import fabrication
from .memory.extract import contains_secret
from .memory.store import MemoryStore
from .personality import system_prompt
from ..core.profile import UserProfile
from ..providers.base import ChatMessage, ProviderError
from ..providers.registry import get_provider
from .router import route

# Weak local models sometimes emit these instead of an answer. They are
# placeholders, not replies; retry once with a direct instruction.
_PLACEHOLDERS = {"auto-ok", "auto ok", "auto_ok"}

# A cloud provider answered "no such model" — a stale/foreign model id, not a
# dead key. Try the provider's real catalog instead of failing the whole turn.
_MODEL_FAILURE_SIGNS = ("404", "not found", "does not exist", "invalid model",
                        "unknown model", "model_not_found", "no such model",
                        "unsupported model")


def _model_failure(exc: Exception) -> bool:
    if isinstance(exc, ProviderError) and exc.kind == "model":
        return True
    s = str(exc).lower()
    return any(sign in s for sign in _MODEL_FAILURE_SIGNS)


def _degenerate(text: str) -> bool:
    return (text or "").strip().lower().strip(".! ") in _PLACEHOLDERS


# Action/approval proposals are UI state, not conversation. Feeding them back
# into a small model makes it parrot "I'll build that..." on unrelated chat.
_ACTION_ECHO = re.compile(
    r"(?:no OpenCode window|Waiting for your approval|Approve it and I'll|"
    r"I'll build that here with my own coding agents|"
    r"Watch Activity for each step|I started building that)", re.I)


def _history(mem: MemoryStore, local: bool) -> list[ChatMessage]:
    short = mem.short or []
    window = short[-4 if local else -10:]
    # A compaction summary leads the history even when the local last-4
    # window would otherwise crowd it out — otherwise /compact would drop
    # the older gist instead of summarising it.
    summary = None
    for m in short:
        if isinstance(m, dict) and m.get("compacted") and m.get("content"):
            summary = m
    turns = []
    for m in window:
        if m is summary:
            continue
        if m.get("role") == "assistant":
            content = m.get("content", "")
            if (_ACTION_ECHO.search(content)
                    or fabrication.inspect(content) is not None):
                continue
        turns.append(ChatMessage(role=m["role"], content=m["content"]))
    if summary is not None:
        content = summary.get("content", "")
        if not (_ACTION_ECHO.search(content)
                or fabrication.inspect(content) is not None):
            turns.insert(0, ChatMessage(role="assistant", content=content))
    return turns


def _with_skill(sys: str, text: str, local: bool) -> tuple[str, list[str]]:
    """Load only the skill(s) this message needs, never all 255."""
    from ..skills import loader as skills
    block = skills.prompt_block(text, max_chars=2600 if local else 5000)
    if not block:
        return sys, []
    names = re.findall(r"\[skill: ([^\]]+)\]", block)
    return sys + "\n\n" + block, names


def _memory_block(mem: MemoryStore, limit: int) -> str:
    facts = [item.get("fact", "").strip() for item in mem.long_term
             if item.get("fact")]
    if not facts:
        return ""
    facts = facts[-limit:]
    return ("What you know about the user. Use it naturally; do not recite it:\n"
            + "\n".join(f"- {fact}" for fact in facts))


def _update_name(profile: UserProfile, facts: list[str]) -> None:
    for fact in facts:
        match = re.match(r"^User's name is (.+)$", fact)
        if not match:
            continue
        name = match.group(1).strip()
        if name and profile.display_name != name:
            profile.display_name = name
            try:
                profile.save()
            except OSError:
                pass
        break


async def _direct_retry(provider, model: str, sys: str, user_text: str,
                        local_kw: dict) -> str | None:
    """One clean retry when the model answers with a placeholder."""
    try:
        messages = [
            ChatMessage(role="system", content=(
                sys + " Answer the user's message directly in one or two sentences. "
                "Do not reply with 'auto-ok' or any placeholder."
            )),
            ChatMessage(role="user", content=user_text),
        ]
        result = await provider.chat(messages, model, **local_kw)
        text = (result.text or "").strip()
        if text and not _degenerate(text):
            return text
    except Exception:
        pass
    return None


def _launch_target(user_text: str) -> str | None:
    """Conservative "open X" parser. A single word, a quoted name, or a path
    counts; "run the tests" stays a normal chat turn."""
    import re
    m = re.match(r"^(?:please\s+)?(?:open|launch|start|run)\s+(.+)$",
                 user_text.strip(), re.I)
    if not m or len(user_text.strip().split()) > 6:
        return None
    raw = m.group(1).strip()
    quoted = raw[:1] in "\"'"
    target = raw.strip("\"'").strip()
    if not target or target.lower() in {"the", "a", "an", "it", "this", "that",
                                        "my", "me", "up", "over"}:
        return None
    is_path = target.startswith(("/", "~", "./", "../"))
    if " " in target and not (quoted or is_path):
        return None
    return target


def _fallback_candidates(failed: str) -> list[tuple[str, str]]:
    """Other cloud brains worth trying, never the local Ollama model.

    A user who picked a cloud provider should not silently land on a slow
    local model. A user who picked the local Ollama brain must not have their
    prompt sent to a cloud provider behind their back either: local stays
    local, and a local failure is reported as the local error it was.
    """
    from ..providers.registry import list_configured
    rows = list_configured()
    if failed == "ollama":
        return []
    for row in rows:
        if row.get("name") == failed and (row.get("local")
                                          or row.get("kind") == "ollama"):
            return []
    preferred = ("pollinations", "gemini", "openai", "openrouter",
                 "anthropic", "custom", "zen", "go")
    out: list[tuple[str, str]] = []
    for row in rows:
        name = row.get("name", "")
        kind = row.get("kind", name)
        if name == failed or kind == "ollama" or not row.get("usable", True):
            continue
        if kind == "custom" and not row.get("base_url"):
            continue
        if kind not in ("pollinations",) and not row.get("has_key"):
            continue
        model = (row.get("default_model") or "").strip()
        if name and model:
            out.append((name, model))
    out.sort(key=lambda pair: preferred.index(pair[0])
             if pair[0] in preferred else len(preferred))
    return out[:2]


async def _fallback_chat(messages, failed: str, route_reason: str, why: str = "",
                         err: Exception | None = None):
    """Last resort when the chosen brain is unusable (locked/auth/dead):
    hand the turn to another configured cloud brain, and say who took over.

    Local Ollama is deliberately excluded both ways: choosing a cloud provider
    must not turn into a slow local answer, and choosing local Ollama must not
    send the prompt to a cloud provider. A rate limit or local outage is
    reported, not hidden.
    """
    kind = getattr(err, "kind", "") if isinstance(err, ProviderError) else ""
    retry = getattr(err, "retry_after", None) if isinstance(err, ProviderError) else None
    # A fallback is a rescue, not a second full-length wait. Cap the first
    # alternate at 9 s and the whole rescue at 12 s, so one overloaded
    # endpoint cannot turn a clear rate-limit message into a 20 s freeze.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 12
    for name, model in _fallback_candidates(failed):
        left = deadline - loop.time()
        if left <= 0:
            break
        try:
            p = get_provider(name)
            r = await asyncio.wait_for(p.chat(messages, model),
                                       timeout=min(9.0, left))
        except Exception:
            continue
        t = (r.text or "").strip()
        if not t:
            continue
        low = (why or "").lower()
        if kind in ("rate_limit", "quota") or "429" in low or "rate" in low \
                or "quota" in low or "limit" in low:
            wait = f" Retry in about {retry}s if you want it." if retry else ""
            hint = ("It was rate-limited or out of quota; wait and retry, "
                    "or pick another model." + wait)
        elif kind == "auth" or any(s in low for s in (
                "401", "403", "unauthorized", "forbidden", "api key", "balance")):
            hint = "Its key or balance was rejected; update it or pick another provider."
        elif kind == "model" or "404" in low or "not found" in low:
            hint = "Its model id was rejected; the provider picker now corrects that."
        else:
            hint = "Check its key, balance, or model."
        t += ("\n\n(_{0} didn't answer — this came from {1}/{2}. {3})"
              .format(failed, name, model, hint))
        return ChatReply(text=t, provider=name, model=model,
                         route_reason=route_reason
                         + f" (fallback → {name}/{model})")
    return None


@dataclass
class ChatReply:
    text: str
    provider: str
    model: str
    route_reason: str
    approval: dict | None = None
    image: str | None = None
    question: dict | None = None


def _message_event(r: ChatReply) -> dict:
    event = {"type": "message", "text": r.text, "provider": r.provider,
             "model": r.model, "route": r.route_reason}
    if r.approval:
        event["approval"] = r.approval
    if r.image:
        event["image"] = r.image
    if r.question:
        event["question"] = r.question
    return event


def _guarded_reply(text: str, user_text: str, profile: UserProfile,
                   mem: MemoryStore, provider_name: str, model: str,
                   route_reason: str) -> ChatReply:
    """Store and return a plain-chat reply, unless it fabricates work.

    Prompt rules were not enough: a cloud model still wrote fake stage
    directions, bash blocks and invented command output. A fabricated reply
    is replaced by the action layer's honest response — an approval request
    for the real command, or a plain admission that nothing ran.
    """
    hit = fabrication.inspect(text)
    if hit is not None:
        agent_reply = agent_layer.fabricated_reply(hit, profile)
        mem.remember_turn("user", user_text)
        mem.remember_turn("assistant", agent_reply.text)
        reasons = "; ".join(hit.get("reasons") or [hit.get("kind") or "fabrication"])
        return ChatReply(
            text=agent_reply.text, provider=provider_name, model=model,
            route_reason=f"blocked fabricated chat reply ({reasons})",
            approval=agent_reply.approval)
    mem.remember_turn("user", user_text)
    mem.remember_turn("assistant", text)
    return ChatReply(text=text, provider=provider_name, model=model,
                     route_reason=route_reason)


def _compact_command(text: str) -> int | None:
    """Keep-count for a bare ``/compact`` command, else None.

    ``/compact`` keeps the last 4 turns; ``/compact 2`` keeps 2. Anything
    else (prose mentioning compact, ``/compact`` with junk args) is chat.
    """
    parts = (text or "").strip().lower().split()
    if not parts or parts[0] != "/compact":
        return None
    if len(parts) == 1:
        return 4
    if len(parts) == 2:
        try:
            return int(parts[1])
        except ValueError:
            return None
    return None


async def reply(user_text: str, profile: UserProfile, mem: MemoryStore,
                provider_name: str | None = None, model: str | None = None,
                auto_route: bool = True, emotion: str | None = None) -> ChatReply:
    keep = _compact_command(user_text)
    if keep is not None:
        # No model call: compaction is a local extract, so it works with any
        # brain (or none) and can never invent summarised details.
        from .context import compact_memory, usage as _ctx_usage
        prov = provider_name or profile.default_provider or "auto"
        mod = model or profile.default_model or "auto"
        before = _ctx_usage(profile, mem, prov, mod)
        result = compact_memory(mem, keep=keep)
        after = _ctx_usage(profile, mem, prov, mod)
        if result["compacted"]:
            ack = (f"Compacted {result['compacted']} older turn(s) into a "
                   f"one-turn summary (context {before['used']} → "
                   f"{after['used']} tokens est.). The last "
                   f"{result['kept']} turn(s) are kept verbatim, and "
                   "remembered facts were not changed.")
        else:
            ack = (f"Nothing to compact yet — only {result['kept']} turn(s) "
                   "in this conversation.")
        mem.remember_turn("user", user_text.strip())
        mem.remember_turn("assistant", ack)
        return ChatReply(text=ack, provider=after["provider"],
                         model=after["model"], route_reason="context compact")
    if auto_route and (not provider_name or provider_name == "auto"):
        r = route(user_text)
        provider_name = profile.default_provider
        # router suggests ollama for cheap/local; honor cloud default only for heavy tasks
        if r["provider"] == "openrouter" and profile.default_provider == "ollama":
            pass  # keep local unless user configured cloud
        route_reason = r["reason"]
    else:
        route_reason = "manual selection"
    auto_model = model in (None, "", "auto")  # did the caller leave the model open?
    provider_name = provider_name or profile.default_provider
    model = model or profile.default_model
    if provider_name == "auto" or model == "auto":
        # public default: local brain when present, keyless cloud otherwise.
        # "auto" must not inherit a model from another provider (the old
        # ollama/openai-fast 404) — pair the resolved brain with ITS model.
        from ..providers.registry import smart_default as _sd
        d = _sd()
        if provider_name == "auto":
            provider_name = d["provider"]
            if auto_model:
                model = d["model"]
        if model == "auto":
            if provider_name == "ollama":
                from ..providers.registry import _ollama_models, _pick_installed_model
                model = _pick_installed_model(_ollama_models()) or d["model"]
            else:
                model = d["model"]
        route_reason += f" (auto default → {provider_name}/{model})"
    # A saved model can belong to another provider (the old Gemini profile
    # held "lfm3-omni:latest"). Normalize before the request, not after a 404.
    from ..providers.registry import resolve_model
    resolved = resolve_model(provider_name, model)
    if resolved and resolved != model:
        route_reason += f" (model {model or 'empty'} → {resolved})"
        model = resolved
    strong = any(x in model.lower() for x in (
        "qwen3.5", "qwen35", "qwen3", "llama3.3", "llama3.1", "mistral",
        "gemma3:4", "gemma3:12", "phi4", "deepseek"))
    local_kw = {}
    if provider_name == "ollama":
        local_kw = {
            "max_tokens": 512 if strong else 256,
            "num_ctx": 8192 if strong else 4096,
            "keep_alive": "10m" if strong else "30m",
        }

    low = user_text.strip().lower()
    if low.startswith("remember ") and len(user_text.strip()) > 9:
        added = mem.auto_remember(user_text)
        if not added:
            inner = user_text.strip()[9:].strip()
            if contains_secret(inner):
                mem.remember_turn("user", user_text)
                mem.remember_turn("assistant", "Refused to store a secret.")
                return ChatReply(
                    text="I won't store passwords, API keys, or recovery codes.",
                    provider=provider_name, model=model,
                    route_reason="memory store: secret refused")
            if len(inner) >= 3 and mem.remember_fact(inner):
                added = [inner]
        _update_name(profile, added)
        mem.remember_turn("user", user_text)
        mem.remember_turn("assistant", "Remembered." if added else "Nothing durable to remember.")
        if not added:
            return ChatReply(
                text="There wasn't a durable fact in that. Tell me something like "
                     "“my name is …”, “I use …”, or “I'm working on …”.",
                provider=provider_name, model=model, route_reason="memory store: empty")
        name = profile.display_name or "friend"
        return ChatReply(text=f"Got it, {name} — I'll remember that.",
                         provider=provider_name, model=model, route_reason="memory store")
    if low.startswith("forget ") and len(user_text.strip()) > 7:
        target = user_text.strip()[7:].strip().lower()
        before = len(mem.long_term)
        mem.long_term = [f for f in mem.long_term
                         if target not in f.get("fact", "").lower()]
        mem.save()
        n = before - len(mem.long_term)
        mem.remember_turn("user", user_text)
        mem.remember_turn("assistant", "Forgot.")
        return ChatReply(text=f"Forgot {n} memor{'y' if n == 1 else 'ies'}." if n else "Nothing matched that.",
                         provider=provider_name, model=model, route_reason="memory store")

    # Automatic memory, then real desktop work. Both happen before the
    # model so "find X in my disk" cannot turn into a vague chat reply.
    added = mem.auto_remember(user_text)
    _update_name(profile, added)
    agent_reply = await agent_layer.handle(user_text, profile, mem,
                                           provider_name, model)
    if agent_reply is not None:
        mem.remember_turn("user", user_text)
        mem.remember_turn("assistant", agent_reply.text)
        return ChatReply(text=agent_reply.text, provider=agent_reply.provider,
                         model=agent_reply.model, route_reason=agent_reply.route,
                         approval=agent_reply.approval, image=agent_reply.image,
                         question=agent_reply.question)

    # Voice-OS eyes: "what is this?" → look at the screen, answer from it.
    # The question itself is the approval; nothing is stored.
    from ..desktop import see as _see
    if _see.is_visual_question(user_text):
        try:
            seen = await _see.describe(user_text, provider_name, model)
            mem.remember_turn("user", user_text)
            mem.remember_turn("assistant", seen["text"])
            return ChatReply(text=seen["text"], provider=provider_name,
                             model=model, route_reason=f"saw your screen ({seen['via']})")
        except Exception as e:
            return ChatReply(text=str(e), provider=provider_name, model=model,
                             route_reason="screen look failed — clear error")

    low_e = user_text.strip().lower()
    _angry = any(w in low_e for w in ("angry", "furious", "hate", "stupid", "idiot", "damn", "shut up", "useless"))
    _sad = any(w in low_e for w in ("sad", "depressed", "crying", "lonely", "upset", "tired", "exhausted", "hurt"))
    _happy = any(w in low_e for w in ("happy", "great", "awesome", "love", "thanks", "thank you", "yay"))
    _talk = "normal"
    if _angry or _sad:
        _talk = "quiet"
    sys = system_prompt(profile.personality, profile.display_name, _talk,
                        profile.custom_instructions)
    if emotion in ("angry",) or _angry:
        sys += " The user sounds frustrated or angry: be calm, validating, and supportive. Do not argue."
    elif emotion in ("sad",) or _sad:
        sys += " The user sounds sad or tired: be warm, gentle, and encouraging. Do not argue."
    elif emotion in ("happy",) or _happy:
        sys += " The user sounds happy: be warm and upbeat."
    elif emotion:
        sys += f" Detected vocal tone: {emotion}."
    if _angry:
        sys += " The user sounds frustrated or angry: be calm, validating, and supportive. Do not argue."
    elif _sad:
        sys += " The user sounds sad or tired: be warm, gentle, and encouraging. Do not argue."
    elif _happy:
        sys += " The user sounds happy: be warm and upbeat."
    local = provider_name == "ollama"
    sys, skill_names = _with_skill(sys, user_text, local)
    if skill_names:
        route_reason += f" (skill: {', '.join(skill_names)})"
    hist = _history(mem, local)
    memory_text = _memory_block(mem, 8 if local else 20)
    longterm = [ChatMessage(role="system", content=memory_text)] if memory_text else []
    messages = [ChatMessage(role="system", content=sys), *longterm,
                *hist, ChatMessage(role="user", content=user_text)]
    slim = [ChatMessage(role="system", content=sys),
            ChatMessage(role="user", content=user_text)]
    try:
        provider = get_provider(provider_name)
        try:
            res = await provider.chat(messages, model, **local_kw)
        except Exception as e:
            res = None
            if _model_failure(e):
                # Retired/foreign model id: try what the provider really has.
                from ..providers.registry import alternate_models
                for alt in alternate_models(provider_name, model):
                    try:
                        res = await provider.chat(messages, alt, no_retry=True,
                                                  **local_kw)
                        model = alt
                        route_reason += f" (model failover → {alt})"
                        break
                    except Exception:
                        continue
                if res is None:
                    raise
            # free-tier throttle: walk the other free models before giving up
            elif "rate-limited" in str(e) and model.endswith(":free"):
                from ..providers.builtin import catalog as _cat
                for alt in [m.id for m in _cat(provider_name)
                            if m.free and m.id != model][:3]:
                    try:
                        res = await provider.chat(messages, alt, no_retry=True)
                        model = alt
                        route_reason += f" (failover → {alt})"
                        break
                    except Exception:
                        continue
                if res is None:
                    raise
            else:
                raise
        if not res.text.strip():
            # small/local models sometimes blank on long context — retry slim
            try:
                res = await provider.chat(slim, model, **local_kw)
            except Exception:
                res = None
        raw_text = res.text.strip() if res is not None else ""
        text = raw_text
        if _degenerate(text):
            retry = await _direct_retry(provider, model, sys, user_text, local_kw)
            if retry:
                text = retry
            else:
                text = ""
        if not text:
            alt = await _fallback_chat(slim, provider_name, route_reason,
                                       "empty reply")
            if alt is not None and not _degenerate(alt.text):
                return _guarded_reply(alt.text, user_text, profile, mem,
                                      alt.provider, alt.model,
                                      alt.route_reason)
            if raw_text:
                text = (f"{provider_name}/{model} replied with a placeholder "
                        f"({raw_text!r}) instead of an answer. Try rephrasing, "
                        "or pick a different model.")
            else:
                text = (f"{provider_name}/{model} returned an empty reply. "
                        "Try a shorter prompt or a larger model.")
    except Exception as e:
        # Never leave the user unanswered — but never silently swap a cloud
        # brain for the slow local one either. Another cloud may answer.
        res = await _fallback_chat(slim or messages, provider_name, route_reason,
                                   str(e), err=e)
        if res is not None and not _degenerate(res.text):
            return _guarded_reply(res.text, user_text, profile, mem,
                                  res.provider, res.model, res.route_reason)
        if isinstance(e, ProviderError) and e.kind in ("rate_limit", "quota"):
            wait = (f" Retry in about {e.retry_after}s" if e.retry_after
                    else " Wait a minute")
            text = (f"{provider_name}/{model} is rate-limited"
                    f"{f' ({e.message})' if e.message else ''}.{wait}, "
                    "or pick another provider in Settings.")
        elif provider_name == "ollama":
            text = (f"Hmm — ollama/{model} didn't answer ({e}). Check that "
                    "Ollama is running and that model is installed "
                    "(`ollama list`), or pick another model in Settings. "
                    "Your message stayed local; it wasn't sent to a cloud "
                    "provider.")
        else:
            text = (f"Hmm — {provider_name}/{model} isn't reachable ({e}). "
                    "Check the provider key, balance, or model.")
        return ChatReply(text=text, provider=provider_name, model=model, route_reason=route_reason)
    return _guarded_reply(text, user_text, profile, mem, provider_name, model,
                          route_reason)


async def reply_stream(user_text: str, profile: UserProfile, mem: MemoryStore,
                       provider_name: str | None = None, model: str | None = None,
                       auto_route: bool = True, emotion: str | None = None):
    """Yield delta events for local Ollama, then one final message event.

    Special commands and vision use the normal reply path; everything else
    local streams so a CPU-bound model feels alive instead of frozen.
    """
    low = user_text.strip().lower()
    from ..desktop import see as _see
    _is_voice_cmd = _launch_target(user_text) is not None
    if (low.startswith("remember ") and len(user_text.strip()) > 9) \
            or (low.startswith("forget ") and len(user_text.strip()) > 7) \
            or _compact_command(user_text) is not None \
            or _is_voice_cmd \
            or _see.is_visual_question(user_text):
        r = await reply(user_text, profile, mem, provider_name, model, auto_route,
                        emotion=emotion)
        yield _message_event(r)
        return

    if auto_route and (not provider_name or provider_name == "auto"):
        r = route(user_text)
        provider_name = profile.default_provider
        route_reason = r["reason"]
    else:
        route_reason = "manual selection"
    auto_model = model in (None, "", "auto")
    provider_name = provider_name or profile.default_provider
    model = model or profile.default_model
    if provider_name == "auto" or model == "auto":
        from ..providers.registry import smart_default as _sd
        d = _sd()
        if provider_name == "auto":
            provider_name = d["provider"]
            if auto_model:
                model = d["model"]
        if model == "auto":
            if provider_name == "ollama":
                from ..providers.registry import _ollama_models, _pick_installed_model
                model = _pick_installed_model(_ollama_models()) or d["model"]
            else:
                model = d["model"]
        route_reason += f" (auto default → {provider_name}/{model})"

    requested_model = model
    from ..providers.registry import resolve_model
    resolved = resolve_model(provider_name, model)
    if resolved and resolved != model:
        route_reason += f" (model {model or 'empty'} → {resolved})"
        model = resolved

    # Real work before the model. This is the path the desktop uses, so a
    # disk search or an "open ..." cannot be swallowed by the local model.
    added = mem.auto_remember(user_text)
    _update_name(profile, added)
    # Stream the agent's own activity while it works, not after. Browser
    # actions take a few seconds; "Opening Chromium…" has to appear then,
    # otherwise the UI looks frozen and the user assumes nothing happened.
    activity_queue: asyncio.Queue[str] = asyncio.Queue()
    emitted: list[str] = []

    async def emit(line: str) -> None:
        emitted.append(line)
        await activity_queue.put(line)

    agent_task = asyncio.create_task(
        agent_layer.handle(user_text, profile, mem, provider_name, model,
                           emit=emit))
    while True:
        if agent_task.done() and activity_queue.empty():
            break
        try:
            line = await asyncio.wait_for(activity_queue.get(), timeout=0.1)
        except asyncio.TimeoutError:
            continue
        yield {"type": "activity", "text": line}
    agent_reply = await agent_task
    if agent_reply is not None:
        for line in agent_reply.activity:
            if line not in emitted:
                yield {"type": "activity", "text": line}
        mem.remember_turn("user", user_text)
        mem.remember_turn("assistant", agent_reply.text)
        event = {"type": "message", "text": agent_reply.text,
                 "provider": agent_reply.provider, "model": agent_reply.model,
                 "route": agent_reply.route}
        if agent_reply.approval:
            event["approval"] = agent_reply.approval
        if agent_reply.image:
            event["image"] = agent_reply.image
        if agent_reply.question:
            event["question"] = agent_reply.question
        yield event
        return

    if provider_name != "ollama":
        r = await reply(user_text, profile, mem, provider_name, model, auto_route,
                        emotion=emotion)
        if r.model and requested_model and r.model != requested_model \
                and "→" not in r.route_reason:
            r.route_reason += f" (model {requested_model} → {r.model})"
        yield _message_event(r)
        return

    _low = user_text.strip().lower()
    _talk = "normal"
    if any(w in _low for w in ("angry","furious","hate","stupid","idiot","damn","shut up","useless","sad","depressed","crying","lonely","upset","tired","exhausted","hurt")):
        _talk = "quiet"
    sys = system_prompt(profile.personality, profile.display_name, _talk,
                        profile.custom_instructions)
    if any(w in _low for w in ("angry","furious","hate","stupid","idiot","damn","shut up","useless")):
        sys += " The user sounds frustrated: be calm and supportive, do not argue."
    elif any(w in _low for w in ("sad","depressed","crying","lonely","upset","tired","exhausted","hurt")):
        sys += " The user sounds sad: be warm and gentle, do not argue."
    sys, skill_names = _with_skill(sys, user_text, True)
    if skill_names:
        route_reason += f" (skill: {', '.join(skill_names)})"
    hist = _history(mem, True)
    memory_text = _memory_block(mem, 8)
    longterm = [ChatMessage(role="system", content=memory_text)] if memory_text else []
    messages = [ChatMessage(role="system", content=sys), *longterm,
                *hist, ChatMessage(role="user", content=user_text)]
    strong = any(x in model.lower() for x in (
        "qwen3.5", "qwen35", "qwen3", "llama3.3", "llama3.1", "mistral",
        "gemma3:4", "gemma3:12", "phi4", "deepseek"))
    local_kw = {
        "max_tokens": 512 if strong else 256,
        "num_ctx": 8192 if strong else 4096,
        "keep_alive": "10m" if strong else "30m",
    }
    provider = get_provider("ollama")
    full: list[str] = []
    try:
        async for chunk in provider.stream(messages, model, **local_kw):
            if chunk:
                full.append(chunk)
                yield {"type": "delta", "text": chunk}
    except Exception as e:
        if not full:
            r = await reply(user_text, profile, mem, provider_name, model, auto_route)
            yield _message_event(r)
            return
        partial = "".join(full).strip()
        if _degenerate(partial):
            text = (f"The local model replied with a placeholder ({partial!r}) "
                    "before stopping. Try rephrasing, or pick a different model.")
        else:
            text = partial + f"\n\n(stream stopped: {e})"
        r = _guarded_reply(text, user_text, profile, mem, "ollama", model,
                           route_reason)
        yield _message_event(r)
        return

    text = "".join(full).strip()
    if _degenerate(text):
        retry = await _direct_retry(provider, model, sys, user_text, local_kw)
        if retry:
            text = retry
        else:
            text = (f"I didn't get a usable answer from ollama/{model} "
                    f"(it replied with a placeholder, {text!r}). Try rephrasing, "
                    "or pick a different model.")
    if not text:
        r = await reply(user_text, profile, mem, provider_name, model, auto_route)
        yield _message_event(r)
        return
    r = _guarded_reply(text, user_text, profile, mem, "ollama", model,
                       route_reason)
    yield _message_event(r)
