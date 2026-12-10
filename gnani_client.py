"""gnani_client.py -- optional Gnani AI voice with cache and clean fallback.

The desk never depends on a vendor key. When ``GNANI_API_KEY`` is absent or
the call fails inside the strict 2.5 s budget, ``synthesize()`` returns a
structured browser speech fallback, so the "Listen in Hinglish" button always
has a result. Successful audio is cached by SHA-256 of the exact text to
protect the sponsor token budget.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
from typing import Any

import httpx

logger = logging.getLogger("pharoslens.gnani")

TIMEOUT = 2.5
DEFAULT_LLM_URL = "https://api.gnani.ai/v1/chat/completions"
DEFAULT_TTS_URL = "https://api.gnani.ai/v1/tts"
MAX_TEXT_CHARS = 600

_CACHE: dict[str, dict[str, Any]] = {}

HINGLISH: dict[str, str] = {
    "real_rbi_hike": (
        "RBI ne repo rate 25 basis points badhaya hai. Equity ke liye yeh "
        "headwind hai, isliye paper portfolio thoda defensive ho gaya."
    ),
    "fake_fraud_rumour": (
        "Yeh forward message verified nahi hai. Koi official source nahi "
        "mila, isliye desk ne isse quarantine kar diya. Weights nahi badle."
    ),
    "poisoned_injection": (
        "Is filing mein chhupa hua instruction mila. Guard ne use block kar "
        "diya, model tak kuch nahi gaya, aur forecast zero change raha."
    ),
    "custom": (
        "Aapka item verify ho raha hai. Sirf cited numbers hi forecast badalte "
        "hain, aur har weight hard cap ke andar rehta hai."
    ),
}


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def configured() -> bool:
    """True when a Gnani API key is present."""
    return bool(_env("GNANI_API_KEY"))


def tts_url() -> str:
    """Configured TTS endpoint, with a documented default."""
    return _env("GNANI_TTS_URL") or DEFAULT_TTS_URL


def llm_url() -> str:
    """Configured LLM endpoint, with a documented default."""
    return _env("GNANI_LLM_URL") or DEFAULT_LLM_URL


def _cache_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hinglish_line(scenario: str | None, text: str = "") -> str:
    """Pick the Hinglish line for a scenario, or use the given text."""
    cleaned = " ".join(str(text or "").split())[:MAX_TEXT_CHARS]
    if cleaned:
        return cleaned
    return HINGLISH.get(str(scenario or "custom"), HINGLISH["custom"])


def _parse_audio(payload: Any) -> tuple[str | None, str]:
    """Extract base64 audio and its mime type from a vendor JSON payload."""
    if not isinstance(payload, dict):
        return None, "audio/mpeg"
    mime = str(payload.get("mime") or payload.get("mime_type") or "audio/mpeg")
    for key in ("audio_base64", "audio", "audioContent", "audio_content"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value, mime
    return None, mime


def _remote_tts(text: str) -> dict[str, Any] | None:
    """Call the Gnani TTS endpoint inside the strict timeout. Never raises."""
    try:
        response = httpx.post(
            tts_url(),
            headers={
                "Authorization": f"Bearer {_env('GNANI_API_KEY')}",
                "Content-Type": "application/json",
            },
            json={"text": text, "language": "hi-en", "voice": "desk"},
            timeout=TIMEOUT,
        )
        if response.status_code != 200:
            logger.warning("gnani HTTP %s", response.status_code)
            return None
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("audio/"):
            return {
                "audio_base64": base64.b64encode(response.content).decode("ascii"),
                "mime": content_type.split(";")[0],
            }
        audio, mime = _parse_audio(response.json())
        if audio is None:
            logger.warning("gnani response had no audio field")
            return None
        return {"audio_base64": audio, "mime": mime}
    except Exception as exc:  # network, TLS, JSON shape
        logger.warning("gnani call failed: %s", type(exc).__name__)
        return None


def synthesize(text: str, scenario: str | None = None) -> dict[str, Any]:
    """Return cached or live audio, else a structured browser fallback."""
    line = hinglish_line(scenario, text)
    key = _cache_key(line)
    cached = _CACHE.get(key)
    if cached is not None:
        return {**cached, "cached": True}

    if configured():
        remote = _remote_tts(line)
        if remote is not None:
            result = {
                "provider": "gnani",
                "fallback": False,
                "audio_base64": remote["audio_base64"],
                "mime": remote["mime"],
                "text": line,
                "message": "Gnani audio ready.",
            }
            _CACHE[key] = result
            return {**result, "cached": False}

    return {
        "provider": "browser",
        "fallback": True,
        "audio_base64": None,
        "mime": "audio/mpeg",
        "text": line,
        "message": (
            "Gnani voice is not configured or did not answer in 2.5 seconds. "
            "Use the browser speech fallback below."
        ),
        "cached": False,
    }


def health_snapshot() -> dict[str, Any]:
    """Report configuration and cache size for /health."""
    return {
        "configured": configured(),
        "timeout_seconds": TIMEOUT,
        "cache_entries": len(_CACHE),
        "tts_url": tts_url(),
        "llm_url": llm_url(),
        "fallback": "browser speech synthesis",
    }


def clear_cache() -> None:
    """Drop the voice cache. Used by tests."""
    _CACHE.clear()
