"""server.py -- PharosLens FastAPI entry point (Phase 1).

Endpoints:
  GET  /health          capability, feed and mode report
  POST /api/audit-item  guard + verify one pasted item
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, Field

import beacon_guard
import lens_verifier

DISCLAIMER = (
    "Educational research output only -- not SEBI-registered investment "
    "advice; paper trading simulation only; no guaranteed returns."
)

logger = logging.getLogger("pharoslens")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

FEEDS: tuple[str, ...] = ("https://rbi.org.in/pressreleases_rss.xml",)
PROBE_TIMEOUT = 5.0
PROBE_MAX_BYTES = 256 * 1024

STATE: dict[str, Any] = {
    "feed_status": "PROBING",
    "data_mode": "UNVERIFIED",
    "feeds_ok": [],
    "feeds_dead": [],
}


async def _probe_feeds() -> None:
    """Probe declared RSS feeds once at startup (5s timeout each)."""
    ok: list[str] = []
    dead: list[str] = []
    async with httpx.AsyncClient(
        timeout=PROBE_TIMEOUT, follow_redirects=False
    ) as client:
        for url in FEEDS:
            try:
                response = await client.get(url)
                body = response.text[:PROBE_MAX_BYTES]
                lowered = body.lower()
                if response.status_code == 200 and (
                    "<rss" in lowered or "<feed" in lowered
                ):
                    ok.append(url)
                else:
                    dead.append(f"{url} (HTTP {response.status_code})")
            except Exception as exc:  # network, TLS, DNS
                dead.append(f"{url} ({type(exc).__name__})")
    STATE["feeds_ok"] = ok
    STATE["feeds_dead"] = dead
    if ok:
        STATE["feed_status"] = f"LIVE ({len(ok)}/{len(FEEDS)} feeds verified)"
        STATE["data_mode"] = "LIVE"
    else:
        STATE["feed_status"] = "UNAVAILABLE (cached fallback)"
        STATE["data_mode"] = "CACHED"


def _env_key(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _active_provider() -> str:
    """Pick the provider from the API keys that are actually configured.

    A provider with no key cannot serve a request, so it must not be reported
    as active. When GROQ_API_KEY is unset or empty, the active provider is
    gemini, whatever PRIMARY_PROVIDER says, and PRIMARY_PROVIDER is only used
    to break the tie when both keys exist.
    """
    groq_ready = bool(_env_key("GROQ_API_KEY"))
    gemini_ready = bool(_env_key("GEMINI_API_KEY"))
    if not groq_ready:
        return "gemini"
    if not gemini_ready:
        return "groq"
    requested = _env_key("PRIMARY_PROVIDER").lower() or "groq"
    return requested if requested in {"groq", "gemini"} else "groq"


def _active_model(provider: str) -> str:
    if provider == "gemini":
        return os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
    return os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")


def _accepted_settings() -> dict[str, Any]:
    """Report whether provider settings are accepted.

    Phase 1 makes no LLM call, so acceptance is not yet proven. The Phase 2
    startup smoke test fills in the real provider response.
    """
    thinking = os.getenv("THINKING_LEVEL", "low").strip().lower() or "low"
    temperature_enabled = os.getenv("ENABLE_TEMPERATURE", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    return {
        "thinking_level": {
            "requested": thinking,
            "accepted": None,
            "status": "PENDING_PROVIDER_SMOKE_TEST",
        },
        "temperature": {
            "requested": temperature_enabled,
            "accepted": None,
            "status": "PENDING_PROVIDER_SMOKE_TEST",
        },
        "note": (
            "Phase 1 makes no LLM calls; provider acceptance is verified by "
            "the startup LLM smoke test in Phase 2."
        ),
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    await _probe_feeds()
    logger.info("feed_status=%s data_mode=%s", STATE["feed_status"], STATE["data_mode"])
    logger.info("accepted_settings=%s", json.dumps(_accepted_settings()))
    yield


app = FastAPI(title="PharosLens", version="0.1.0", lifespan=lifespan)


class ClaimInput(BaseModel):
    doc_id: str
    exact_quote: str = ""
    claim: str = ""
    cited_number: float | None = None


class AuditItemRequest(BaseModel):
    id: str | None = None
    text: str
    source_label: str | None = None
    claims: list[ClaimInput] = Field(default_factory=list)
    snapshot_numbers: list[float] = Field(default_factory=list)


@app.get("/health")
async def health() -> dict[str, Any]:
    provider = _active_provider()
    return {
        "status": "ok",
        "service": "pharoslens",
        "phase": 1,
        "active_provider": provider,
        "active_model": _active_model(provider),
        "feed_status": STATE["feed_status"],
        "feed_detail": {
            "verified": list(STATE["feeds_ok"]),
            "unavailable": list(STATE["feeds_dead"]),
        },
        "data_mode": STATE["data_mode"],
        "accepted_settings": _accepted_settings(),
        "disclaimer": DISCLAIMER,
        "capabilities": {
            "beacon_guard": {
                "unicode_bidi_scrub": True,
                "nfkc_normalize": True,
                "injection_regex": True,
                "nonce_spotlight": True,
                "delimiter_breakout_strip": True,
                "quarantine": True,
            },
            "lens_verifier": {
                "spotlight_unwrap": True,
                "verbatim_quote_check": True,
                "numeric_tolerance_pct": 1.0,
                "quarantine_check": True,
            },
        },
    }


@app.post("/api/audit-item")
async def audit_item(request: AuditItemRequest) -> dict[str, Any]:
    doc_id = (request.id or "").strip() or f"item-{secrets.token_hex(4)}"
    guard = beacon_guard.guard_item(doc_id, request.text)

    documents = {
        doc_id: {
            "clean_text": guard.clean_text,
            "quarantined": guard.quarantined,
        }
    }
    claims = [claim.model_dump() for claim in request.claims]
    verification = lens_verifier.verify_claims(
        claims, documents, request.snapshot_numbers
    )

    return {
        "doc_id": doc_id,
        "source_label": "TIER_3_SOCIAL",
        "client_label_received": request.source_label,
        "trust_note": (
            "Client labels are not trusted: every pasted item starts as "
            "TIER_3_SOCIAL until corroborated."
        ),
        "quarantined": guard.quarantined,
        "injection_flags": guard.injection_flags,
        "removed_invisible_chars": guard.removed_invisible,
        "clean_text": guard.clean_text,
        "spotlight_text": guard.spotlight_text,
        "blocked_message": guard.blocked_message,
        "verification": verification,
        "disclaimer": DISCLAIMER,
    }
