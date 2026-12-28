"""Voice-OS style screen awareness: 'what is this?' answered from a screenshot.

Flow: explicit user question → capture screen → vision-capable model reads
it → spoken + shown answer. The question itself is the approval (same rule
as automations); the capture is logged like any CONFIRM-level desktop action.
No screenshots are stored — base64 lives only for the single request.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

# explicit visual questions — nothing fires without the user asking
VISUAL_PATTERNS = [
    r"what(?:'s| is) this(?=\?|$| on| here| open| behind| showing)",
    r"what(?:'s| is) (?:on my screen|that)\b",
    r"what am i looking at\b",
    r"(?:describe|read)(?: my)? screen\b",
    r"what(?:'s| is) (?:in|open)(?: on)?(?: my)? screen\b",
    r"which (?:window|app).*?(?:open|focused)\b",
]
_VISUAL_RE = re.compile("|".join(f"(?:{p})" for p in VISUAL_PATTERNS), re.I)

VISION_MODEL_KEYWORDS = [
    "llava", "moondream", "qwen2-vl", "qwen2.5-vl", "qwen2.5vl",
    "qwen3-vl", "qwen3-vl", "gemma3", "minicpm-v", "lfm3",
    "gpt-4o", "gpt-4-vision", "gpt-4-turbo",
    "claude-3", "claude-3.5", "claude-sonnet",
    "gemini", "pixtral", "internvl", "cogvlm",
]


def model_supports_vision(provider: str | None, model: str | None) -> bool:
    """Best-effort check: does this model/provider support image input?"""
    if not model:
        return False
    model_lower = model.lower()
    # Local Ollama models need an explicit vision keyword in the name.
    if provider == "ollama":
        return any(kw in model_lower for kw in VISION_MODEL_KEYWORDS)
    # Cloud providers: some models are vision-capable by name.
    if any(kw in model_lower for kw in VISION_MODEL_KEYWORDS):
        return True
    # OpenAI-compatible endpoints: assume chat models may not see images.
    return False


def is_visual_question(text: str) -> bool:
    return bool(_VISUAL_RE.search((text or "").strip()))


def capture_b64(max_side: int | None = None) -> str:
    """Whole desktop → base64 PNG at native resolution.

    The old version shrank every capture to 1280px, which threw away text on
    a 4K panel and anything on a second monitor. Nothing is resized unless a
    caller explicitly asks for ``max_side``. A very large PNG is re-encoded
    as JPEG at the same dimensions so the request stays sendable without
    losing any pixels.
    """
    from . import control as _c
    from ..permissions import policy as _pol
    res = _c._screenshot()
    if not res.get("ok"):
        raise RuntimeError(res.get("error", "screenshot failed"))
    b64 = res["data_url"].split(",", 1)[-1]
    _pol.log("desktop", "screenshot (visual question — asked, answered, discarded)",
             "confirm", granted=True)
    try:
        import io
        from PIL import Image
        raw = base64.b64decode(b64)
        im = Image.open(io.BytesIO(raw))
        if max_side:
            im.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode()
        if len(raw) > 12_000_000:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=95)
            return base64.b64encode(buf.getvalue()).decode()
        return b64
    except Exception:
        return b64


def pick_vision_model(provider: str, model: str) -> tuple[str, str, str]:
    """(provider, model, note). Prefers an installed local vision model."""
    if provider == "ollama":
        try:
            import json as _j
            import urllib.request as _u
            from ..providers.registry import _ollama_url
            with _u.urlopen(_ollama_url("/api/tags"), timeout=5) as r:
                installed = [m.get("name", "") for m in _j.load(r).get("models", [])]
            for cand in VISION_MODELS:
                hit = next((m for m in installed if m.startswith(cand)), None)
                if hit:
                    note = "" if hit == model else f"(seeing via {hit})"
                    return "ollama", hit, note
        except Exception:
            pass
        # gemma3 is natively multimodal — current model may already see
        return "ollama", model, ""
    return provider, model, ""


SCREEN_SYSTEM = (
    "You are looking at the user's screen. Answer briefly and concretely: "
    "name the app/windows visible and answer their question. If you cannot "
    "see well enough, say what you CAN see, not what you guess.")

FACE_SYSTEM = (
    "You are on a video call with the user. Look at the frame and describe "
    "what you can actually see: their face, expression, posture, and what is "
    "around them. Be warm and brief. Never guess an identity or a sensitive "
    "trait. If the frame is empty or too dark, say that.")


async def describe_images(images: list[str], question: str, provider: str,
                          model: str, system: str = "",
                          max_tokens: int = 320, timeout: float = 120.0) -> dict:
    """Answer a question about one or more base64 images.

    Small local vision models can take a long time on a large frame, and a
    cloud call occasionally stalls. A hard timeout turns that into a clear
    answer instead of leaving the caller waiting forever.
    """
    import asyncio as _aio
    from ..providers.registry import get_provider, resolve_auto
    provider, model = resolve_auto(provider, model, question)
    prov_name, use_model, note = pick_vision_model(provider, model)
    # Fast fail: don't round-trip to a text-only model just to hear
    # "I cannot process images." Give a clear, actionable error instead.
    if not model_supports_vision(prov_name, use_model):
        raise RuntimeError(
            f"{use_model} can't read images — it's a text-only model. "
            f"Pick a vision-capable model in Settings (for Ollama: "
            f"llava, moondream, qwen2-vl, gemma3; or any cloud vision "
            f"model like gemini-2.5, gpt-4o, claude-3.5-sonnet), "
            f"then attach your image again.")
    from ..providers.base import ChatMessage
    msgs = [ChatMessage(role="system", content=system or SCREEN_SYSTEM),
            ChatMessage(role="user", content=question)]
    try:
        res = await _aio.wait_for(
            get_provider(prov_name).chat(msgs, use_model, images=images,
                                         max_tokens=max_tokens),
            timeout=timeout)
    except _aio.TimeoutError:
        raise RuntimeError(
            f"the vision model ({use_model}) took longer than "
            f"{int(timeout)}s. Local vision can be slow on a big frame; the "
            f"camera now sends smaller frames, so try again or pick Gemini in "
            f"Settings.")
    except Exception as e:
        msg = str(e)
        if "does not support" in msg or "400" in msg or "invalid" in msg.lower():
            raise RuntimeError(
                f"{use_model} can't read images. Pick a vision-capable model in "
                f"Settings (or pull one with `ollama pull <model>`), or use a "
                f"cloud provider.")
        raise RuntimeError(f"vision request failed: {msg[:160]}")
    text = (res.text or "").strip()
    if not text:
        raise RuntimeError("the model looked but said nothing — pick a "
                           "vision-capable model or rephrase.")
    return {"text": f"{text} {note}".strip(), "via": f"{prov_name}/{use_model}"}


async def describe(question: str, provider: str, model: str) -> dict:
    """See the screen and answer. Returns {text, via} or raises clearly."""
    return await describe_images([capture_b64()], question, provider, model,
                                 SCREEN_SYSTEM)


def image_b64_from_file(path: str | Path) -> str:
    """Read any image Pillow understands and return a normalised PNG/JPEG."""
    import io
    from PIL import Image
    im = Image.open(path)
    im.load()
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    buf = io.BytesIO()
    if len(im.tobytes()) > 12_000_000:
        im.save(buf, format="JPEG", quality=95)
    else:
        im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def video_frames(path: str | Path, count: int = 4) -> list[str]:
    """Pull evenly spaced JPEG frames out of a video with ffmpeg."""
    import json
    import subprocess
    import tempfile
    from ..core.binaries import find_binary as _find_binary
    _ffprobe = _find_binary("ffprobe") or "ffprobe"
    _ffmpeg = _find_binary("ffmpeg") or "ffmpeg"
    src = str(path)
    try:
        probe = subprocess.run(
            [_ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "json", src], capture_output=True, timeout=20, check=True)
        duration = float(json.loads(probe.stdout or b"{}")["format"]["duration"])
    except Exception:
        duration = float(count * 2)
    duration = max(duration, 0.5)
    frames: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mitsu-video-") as tmp:
        for i in range(count):
            at = duration * (i + 0.5) / count
            out = Path(tmp) / f"f{i}.jpg"
            cp = subprocess.run(
                [_ffmpeg, "-v", "error", "-ss", f"{at:.2f}", "-i", src,
                 "-frames:v", "1", "-q:v", "3", str(out)],
                capture_output=True, timeout=30)
            if cp.returncode == 0 and out.exists() and out.stat().st_size:
                frames.append(base64.b64encode(out.read_bytes()).decode())
    if not frames:
        raise RuntimeError("I couldn't read any frames from that video "
                           "(is ffmpeg installed and the file intact?)")
    return frames


async def describe_video(path: str | Path, question: str, provider: str,
                         model: str) -> dict:
    frames = video_frames(path)
    prompt = (f"{question}\n\nThese are {len(frames)} frames from the video. "
              "Describe what happens and answer the question.")
    return await describe_images(frames, prompt, provider, model,
                                 "You are watching frames from the user's video.")
