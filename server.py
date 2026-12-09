"""server.py -- PharosLens FastAPI entry point (Phase 2 / Phase 3).

Endpoints:
  GET  /                accessible Attack Lab console (ui/console.html)
  GET  /health          provider, feed, market and capability report
  POST /api/audit-item  guard + verify one pasted item
  POST /api/analyze     full pipeline: guard -> tier -> council -> risk

The app is a single container that runs on Google Cloud Run:
``uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

import agora_council
import ballast_risk
import beacon_guard
import lens_verifier
import signal_wire

DISCLAIMER = (
    "Educational research output only -- not SEBI-registered investment "
    "advice; paper trading simulation only; no guaranteed returns."
)

UI_PATH = Path("ui") / "console.html"

logger = logging.getLogger("pharoslens")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

PROBE_TIMEOUT = 5.0
PROBE_MAX_BYTES = 256 * 1024

STATE: dict[str, Any] = {
    "feed_status": "PROBING",
    "data_mode": "UNVERIFIED",
    "feeds_ok": [],
    "feeds_dead": [],
    "startup": "STARTING",
}


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    except ImportError:  # pragma: no cover - optional dependency
        pass


async def _probe_feeds() -> None:
    """Probe declared RSS feeds once at startup (5s timeout each)."""
    ok: list[str] = []
    dead: list[str] = []
    async with httpx.AsyncClient(
        timeout=PROBE_TIMEOUT, follow_redirects=False
    ) as client:
        for url in signal_wire.FEEDS:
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
        STATE["feed_status"] = f"LIVE ({len(ok)}/{len(signal_wire.FEEDS)} feeds verified)"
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
        return agora_council.gemini_model()
    return agora_council.groq_model()


def _accepted_settings() -> dict[str, Any]:
    """Report the startup provider smoke-test result."""
    snapshot = agora_council.settings_snapshot()
    accepted = snapshot["accepted_settings"]
    return {
        **{key: accepted[key] for key in accepted},
        "provider": snapshot["provider"],
        "model": snapshot["model"],
        "route": snapshot["route"],
        "smoke_test": snapshot["smoke_test"],
        "note": (
            "Provider acceptance is measured by the startup LLM JSON smoke test. "
            "With no API key the council uses its deterministic fallback."
        ),
    }


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Probe feeds, load a snapshot, prewarm the cache, run the LLM smoke test."""
    _load_dotenv()
    try:
        await _probe_feeds()
    except Exception as exc:  # startup must never crash the container
        logger.warning("feed probe failed: %s", type(exc).__name__)
        STATE["feed_status"] = "UNAVAILABLE (cached fallback)"
        STATE["data_mode"] = "CACHED"

    try:
        STATE["snapshot"] = await asyncio.wait_for(
            asyncio.to_thread(signal_wire.get_snapshot), timeout=25
        )
        STATE["data_mode"] = STATE["snapshot"].get("data_mode", STATE["data_mode"])
    except Exception as exc:
        logger.warning("market snapshot failed: %s", type(exc).__name__)
        STATE["snapshot"] = signal_wire.fixture_snapshot()

    try:
        STATE["prewarm"] = agora_council.prewarm()
    except Exception as exc:
        logger.warning("council prewarm failed: %s", type(exc).__name__)
        STATE["prewarm"] = {"error": type(exc).__name__}

    try:
        STATE["llm_smoke"] = await asyncio.wait_for(
            asyncio.to_thread(agora_council.smoke_test), timeout=30
        )
    except Exception as exc:
        logger.warning("LLM smoke test failed: %s", type(exc).__name__)

    STATE["startup"] = "READY"
    logger.info("feed_status=%s data_mode=%s", STATE["feed_status"], STATE["data_mode"])
    logger.info("accepted_settings=%s", json.dumps(_accepted_settings()))
    yield


app = FastAPI(title="PharosLens", version="1.0.0", lifespan=lifespan)


class ClaimInput(BaseModel):
    """One client claim to check against a document and the snapshot."""

    doc_id: str
    exact_quote: str = ""
    claim: str = ""
    cited_number: float | None = None


class AuditItemRequest(BaseModel):
    """Body of POST /api/audit-item."""

    id: str | None = None
    text: str
    source_label: str | None = None
    claims: list[ClaimInput] = Field(default_factory=list)


class AnalyzeRequest(BaseModel):
    """Body of POST /api/analyze: free text, a preset id or both."""

    text: str = ""
    scenario: str | None = None
    id: str | None = None
    snapshot_hash: str | None = None
    freeze_snapshot: bool = True


@app.get("/", response_class=HTMLResponse)
async def console() -> Any:
    """Serve the single-file Attack Lab console."""
    if UI_PATH.is_file():
        return FileResponse(UI_PATH, media_type="text/html")
    return HTMLResponse(
        "<!DOCTYPE html><html lang=\"en\"><head><title>PharosLens</title></head>"
        "<body><main><h1>PharosLens</h1><p>The console file ui/console.html "
        "is missing.</p></main></body></html>",
        status_code=200,
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    """Report provider, feed, market and capability status as JSON."""
    provider = _active_provider()
    snapshot = STATE.get("snapshot") or signal_wire.fixture_snapshot()
    return {
        "status": "ok",
        "service": "pharoslens",
        "phase": 3,
        "startup": STATE["startup"],
        "active_provider": provider,
        "active_model": _active_model(provider),
        "feed_status": STATE["feed_status"],
        "feed_detail": {
            "verified": list(STATE["feeds_ok"]),
            "unavailable": list(STATE["feeds_dead"]),
        },
        "data_mode": STATE["data_mode"],
        "market": {
            "as_of": snapshot.get("as_of"),
            "mode": snapshot.get("data_mode"),
            "source": snapshot.get("source"),
            "tickers": sorted((snapshot.get("tickers") or {}).keys()),
        },
        "accepted_settings": _accepted_settings(),
        "council": {
            "cache_entries": agora_council.cache_size(),
            "prewarm": STATE.get("prewarm"),
        },
        "scenarios": [
            {"id": key, "label": value["label"], "expected": value["expected"]}
            for key, value in signal_wire.SCENARIOS.items()
        ],
        "disclaimer": DISCLAIMER,
        "capabilities": {
            "beacon_guard": {
                "unicode_bidi_scrub": True,
                "nfkc_normalize": True,
                "injection_regex": True,
                "nonce_spotlight": True,
                "delimiter_breakout_strip": True,
                "quarantine": True,
                "max_raw_chars": beacon_guard.MAX_RAW_CHARS,
                "variation_selector_strip": True,
                "tag_char_strip": True,
                "paraphrase_and_hinglish_override": True,
            },
            "lens_verifier": {
                "spotlight_unwrap": True,
                "verbatim_quote_check": True,
                "numeric_tolerance_pct": 1.0,
                "quarantine_check": True,
                "indian_lakh_crore_grouping": True,
                "unit_compatibility": True,
                "direction_consistency": True,
                "digit_boundary_check": True,
            },
            "signal_wire": {
                "ssrf_allowlist": list(signal_wire.OFFICIAL_DOMAINS),
                "dns_private_ip_block": True,
                "max_redirects": 1,
                "max_bytes": signal_wire.MAX_BYTES,
                "market_ttl_minutes": 15,
            },
            "agora_council": {
                "admitted_hash_cache": True,
                "tiered_clamp_points": {"TIER_1": 20, "CORROBORATED": 10},
                "parallel_bull_bear": True,
                "skeptic_and_judge": True,
                "hinglish_receipt": True,
            },
            "ballast_risk": {
                "caps_pct": ballast_risk.CAPS,
                "stress_tests": ["-15% Nifty Crash", "+200 bps RBI Rate Hike"],
            },
        },
    }


@app.post("/api/audit-item")
async def audit_item(request: AuditItemRequest) -> dict[str, Any]:
    """Guard and verify one pasted item.

    Client labels and client-supplied snapshot numbers are not trusted. The
    live snapshot from signal_wire is the only numeric reference.
    """
    raw_id = (request.id or "").strip()
    guard = beacon_guard.guard_item(raw_id or "item-pending", request.text)
    # No client id: use the deterministic sha256(clean_text)[:12] document id.
    doc_id = raw_id or guard.content_id
    guard.doc_id = doc_id
    if not guard.quarantined:
        guard.spotlight_text = beacon_guard.wrap_spotlight(guard.clean_text, doc_id)

    documents = {
        doc_id: {
            "clean_text": guard.clean_text,
            "quarantined": guard.quarantined,
        }
    }
    claims = [claim.model_dump() for claim in request.claims]
    verification = lens_verifier.verify_claims(
        claims, documents, signal_wire.snapshot_numbers()
    )

    return {
        "doc_id": doc_id,
        "content_id": guard.content_id,
        "source_label": "TIER_3_SOCIAL",
        "client_label_received": request.source_label,
        "trust_note": (
            "Client labels are not trusted: every pasted item starts as "
            "TIER_3_SOCIAL until corroborated."
        ),
        "admission": {
            "tier": "TIER_3_SOCIAL",
            "admitted": False,
            "reason": (
                "uncorroborated social item; quarantined in the /api/analyze "
                "pipeline until a Tier-1 or two-wire match exists"
            ),
        },
        "quarantined": guard.quarantined,
        "injection_flags": guard.injection_flags,
        "removed_invisible_chars": guard.removed_invisible,
        "truncated": guard.truncated,
        "clean_text": guard.clean_text,
        "spotlight_text": guard.spotlight_text,
        "blocked_message": guard.blocked_message,
        "verification": verification,
        "disclaimer": DISCLAIMER,
    }


def _documents_for(
    text: str, doc_id: str | None, tier_hint: str
) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    """Guard one item, decide its tier, and build the pipeline document map.

    Without an explicit client id the document id is the deterministic
    sha256(clean_text)[:12], never a random value.
    """
    guard = beacon_guard.guard_item(doc_id or "item-pending", text)
    if not doc_id:
        guard.doc_id = guard.content_id
        if not guard.quarantined:
            guard.spotlight_text = beacon_guard.wrap_spotlight(
                guard.clean_text, guard.doc_id
            )
    if guard.quarantined:
        trust = {
            "tier": "TIER_3_SOCIAL",
            "promoted": False,
            "reason": "injection flagged by beacon_guard",
            "mismatch": None,
            "signals": [],
            "official_url": None,
        }
    else:
        trust = signal_wire.corroborate(guard.clean_text, tier_hint)
    quarantined = guard.quarantined or not trust["promoted"]
    documents = {
        guard.doc_id: {
            "doc_id": guard.doc_id,
            "clean_text": guard.clean_text,
            "quarantined": quarantined,
            "tier": trust["tier"],
            "source_label": trust["tier"],
            "promotion_reason": trust["reason"],
            "mismatch": trust.get("mismatch"),
            "injection_flags": guard.injection_flags,
            "blocked_message": guard.blocked_message,
        }
    }
    return documents, guard, trust


@app.post("/api/analyze")
async def analyze(request: AnalyzeRequest) -> dict[str, Any]:
    """Run the full shock-test pipeline and return the before/after diff."""
    if not request.text.strip() and not request.scenario:
        raise HTTPException(status_code=422, detail="text or scenario is required")

    scenario_name = (request.scenario or "").strip() or None
    preset = signal_wire.scenario(scenario_name) if scenario_name else None
    if scenario_name and preset is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario '{scenario_name}'")

    text = str(preset["text"]) if preset else request.text
    tier_hint = str(preset["tier"]) if preset else "TIER_3_SOCIAL"
    doc_id = (request.id or "").strip() or (
        f"scenario-{scenario_name}" if scenario_name else None
    )

    documents, guard, trust = _documents_for(text, doc_id, tier_hint)
    if request.snapshot_hash:
        snapshot = STATE.get("snapshot") or signal_wire.get_snapshot()
        if signal_wire.snapshot_hash(snapshot) != request.snapshot_hash:
            # A stale or foreign hash never blocks analysis; the frozen
            # session snapshot is reused so admitted_hash stays stable.
            snapshot = STATE.get("snapshot") or snapshot
        frozen = True
    elif request.freeze_snapshot and STATE.get("snapshot") is not None:
        snapshot = STATE["snapshot"]
        frozen = True
    else:
        snapshot = signal_wire.get_snapshot()
        frozen = False
    first_hop = await agora_council.gather_first_hop(documents, snapshot)

    after = agora_council.analyze_item(
        documents, snapshot, scenario_name, first_hop=first_hop
    )
    before = agora_council.analyze_item({}, snapshot, allow_llm=False)

    portfolio_before = ballast_risk.allocate(snapshot, before["cited_adjustment"])
    portfolio_after = ballast_risk.allocate(snapshot, after["cited_adjustment"])
    stress = ballast_risk.stress_tests(snapshot, portfolio_after)
    weight_diff = ballast_risk.diff(portfolio_before, portfolio_after)
    probability_diff = round(after["probability"] - before["probability"], 4)
    exact_zero = (
        weight_diff["exact_zero_diff"] and abs(probability_diff) < 1e-9
    )

    return {
        "scenario": scenario_name,
        "scenario_label": preset["label"] if preset else "Custom pasted item",
        "doc_id": guard.doc_id,
        "content_id": guard.content_id,
        "input_preview": (text[:280] + "...") if len(text) > 280 else text,
        "guard": {
            "quarantined_by_guard": guard.quarantined,
            "injection_flags": guard.injection_flags,
            "removed_invisible_chars": guard.removed_invisible,
            "truncated": guard.truncated,
            "blocked_message": guard.blocked_message,
            "spotlight_created": guard.spotlight_text is not None,
        },
        "trust": {
            "tier": trust["tier"],
            "promoted": trust["promoted"],
            "reason": trust["reason"],
            "mismatch": trust.get("mismatch"),
            "official_url": trust.get("official_url"),
            "signals": trust.get("signals", []),
        },
        "quarantined": bool(documents[guard.doc_id]["quarantined"]),
        "documents": [
            {
                "doc_id": doc["doc_id"],
                "tier": doc["tier"],
                "quarantined": doc["quarantined"],
                "promotion_reason": doc["promotion_reason"],
                "reaches_llm": not doc["quarantined"],
            }
            for doc in documents.values()
        ],
        "analysis": after,
        "forecast": {
            "before_pct": before["probability"],
            "after_pct": after["probability"],
            "diff_pp": probability_diff,
            "exact_zero": exact_zero,
            "blocked": after["blocked"],
            "blocked_message": after.get("blocked_message"),
        },
        "portfolio": {
            "before": portfolio_before,
            "after": portfolio_after,
            "diff": weight_diff,
        },
        "stress": stress,
        "snapshot_hash": signal_wire.snapshot_hash(snapshot),
        "snapshot_frozen": frozen,
        "market": {
            "as_of": snapshot.get("as_of"),
            "mode": snapshot.get("data_mode"),
            "source": snapshot.get("source"),
            "tickers": snapshot.get("tickers"),
            "index": snapshot.get("index"),
        },
        "usage": after["usage"],
        "provider": after["provider"],
        "model": after["model"],
        "cached": after["cached"],
        "latency_ms": after["latency_ms"],
        "receipt": after["receipt"],
        "disclaimer": DISCLAIMER,
    }
