"""server.py -- PharosLens FastAPI entry point (Phase 2 / Phase 3).

Endpoints:
  GET  /                editorial desk (ui/index.html)
  GET  /static/*        UI assets (ui/styles.css, ui/app.js)
  GET  /health          provider, feed, market and capability report
  POST /api/audit-item  guard + verify one pasted item
  POST /api/analyze     full pipeline: guard -> tier -> council -> risk -> charts
  POST /api/refresh-market  force a fresh yfinance benchmark snapshot
  POST /api/tts         Hinglish voice, Gnani audio or browser fallback

The app is a single container that runs on Google Cloud Run:
``uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agora_council
import ballast_risk
import beacon_guard
import gnani_client
import lens_verifier
import quant_charts
import signal_wire

DISCLAIMER = (
    "Educational research output only -- not SEBI-registered investment "
    "advice; paper trading simulation only; no guaranteed returns."
)

UI_DIR = Path(__file__).resolve().parent / "ui"
UI_PATH = UI_DIR / "index.html"

logger = logging.getLogger("pharoslens")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

PROBE_TIMEOUT = 5.0
PROBE_MAX_BYTES = 256 * 1024
TTS_GUARD_SECONDS = 6.0

# Lightweight per-IP limit on /api/analyze. In-process and reset on restart.
RATE_MAX_REQUESTS = 120
RATE_WINDOW_SECONDS = 60.0
RATE_MAX_CLIENTS = 2048
_RATE_STATE: dict[str, deque[float]] = {}
_RATE_LOCK = Lock()

STATE: dict[str, Any] = {
    "feed_status": "PROBING",
    "data_mode": "UNVERIFIED",
    "feeds_ok": [],
    "feeds_dead": [],
    "startup": "STARTING",
}


def _load_dotenv() -> None:
    """Load .env without overriding real environment values."""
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


def _client_ip(request: Request) -> str:
    """Client address, using the first forwarded hop when a proxy adds one."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> float:
    """Record one call. Return seconds to wait when over budget, else 0."""
    now = time.monotonic()
    with _RATE_LOCK:
        if ip not in _RATE_STATE and len(_RATE_STATE) >= RATE_MAX_CLIENTS:
            _RATE_STATE.pop(next(iter(_RATE_STATE)))
        hits = _RATE_STATE.setdefault(ip, deque())
        while hits and now - hits[0] > RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_MAX_REQUESTS:
            return round(RATE_WINDOW_SECONDS - (now - hits[0]), 1)
        hits.append(now)
    return 0.0


def _env_key(name: str) -> str:
    """Return a stripped environment value or an empty string."""
    return (os.getenv(name) or "").strip()


def _active_provider() -> str:
    """Pick the provider from the API keys that are actually configured.

    A provider with no key cannot serve a request, so it must not be reported
    as active. When GROQ_API_KEY is unset or empty, the active provider is
    gemini, whatever PRIMARY_PROVIDER says. PRIMARY_PROVIDER only breaks the
    tie when both keys exist.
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
    """Report the model that belongs to the active provider."""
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


async def _load_startup_state() -> None:
    """Probe feeds, load a snapshot, prewarm the cache and run the smoke test."""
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


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Load startup state, then serve until shutdown."""
    await _load_startup_state()
    STATE["startup"] = "READY"
    logger.info("feed_status=%s data_mode=%s", STATE["feed_status"], STATE["data_mode"])
    logger.info("accepted_settings=%s", json.dumps(_accepted_settings()))
    yield


app = FastAPI(title="PharosLens", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")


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


class TTSRequest(BaseModel):
    """Body of POST /api/tts: a preset scene or explicit text."""

    text: str = ""
    scenario: str | None = None


@app.get("/", response_class=HTMLResponse)
async def console() -> Any:
    """Serve the editorial desk shell from ui/index.html."""
    if UI_PATH.is_file():
        return FileResponse(UI_PATH, media_type="text/html")
    return HTMLResponse(
        "<!DOCTYPE html><html lang=\"en\"><head><title>PharosLens</title></head>"
        "<body><main><h1>PharosLens</h1><p>The UI file ui/index.html "
        "is missing.</p></main></body></html>",
        status_code=200,
    )


def _guard_caps() -> dict[str, Any]:
    """beacon_guard capability report."""
    return {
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
    }


def _verifier_caps() -> dict[str, Any]:
    """lens_verifier capability report."""
    return {
        "spotlight_unwrap": True,
        "verbatim_quote_check": True,
        "numeric_tolerance_pct": 1.0,
        "quarantine_check": True,
        "indian_lakh_crore_grouping": True,
        "unit_compatibility": True,
        "direction_consistency": True,
        "digit_boundary_check": True,
    }


def _wire_caps() -> dict[str, Any]:
    """signal_wire capability report."""
    return {
        "ssrf_allowlist": list(signal_wire.OFFICIAL_DOMAINS),
        "dns_private_ip_block": True,
        "max_redirects": 1,
        "max_bytes": signal_wire.MAX_BYTES,
        "market_ttl_minutes": 15,
    }


def _council_caps() -> dict[str, Any]:
    """agora_council capability report."""
    return {
        "admitted_hash_cache": True,
        "tiered_clamp_points": {"TIER_1": 20, "CORROBORATED": 10},
        "parallel_bull_bear": True,
        "skeptic_and_judge": True,
        "hinglish_receipt": True,
        "per_call_timeout_seconds": agora_council.LLM_CALL_TIMEOUT,
    }


def _platform_caps(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Chart, voice and UI capability report."""
    return {
        "quant_charts": {
            "forecast_waterfall": True,
            "portfolio_risk": True,
            "server_rendered_svg": True,
            "llm_involved": False,
        },
        "gnani": gnani_client.health_snapshot(),
        "ui": {
            "theme_default": "dark",
            "theme_toggle": True,
            "walkthrough_steps": 4,
            "architecture_items": 8,
        },
        "snapshot_mode": snapshot.get("data_mode"),
    }


def _capabilities(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Capability report for /health. Values are measured or declared facts."""
    return {
        "beacon_guard": _guard_caps(),
        "lens_verifier": _verifier_caps(),
        "signal_wire": _wire_caps(),
        "agora_council": _council_caps(),
        "ballast_risk": {
            "caps_pct": ballast_risk.CAPS,
            "stress_tests": ["-15% Nifty Crash", "+200 bps RBI Rate Hike"],
        },
        **_platform_caps(snapshot),
    }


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
        "market": _market_block(snapshot),
        "accepted_settings": _accepted_settings(),
        "council": {
            "cache_entries": agora_council.cache_size(),
            "cache_limit": agora_council.cache_limit(),
            "rate_limit_per_minute": RATE_MAX_REQUESTS,
            "prewarm": STATE.get("prewarm"),
        },
        "scenarios": [
            {"id": key, "label": value["label"], "expected": value["expected"]}
            for key, value in signal_wire.SCENARIOS.items()
        ],
        "disclaimer": DISCLAIMER,
        "capabilities": _capabilities(snapshot),
    }


@app.post("/api/refresh-market")
async def refresh_market() -> dict[str, Any]:
    """Force a fresh yfinance snapshot and return the updated market block."""
    try:
        snapshot = await asyncio.wait_for(
            asyncio.to_thread(signal_wire.get_snapshot, True), timeout=30
        )
    except Exception as exc:
        logger.warning("market refresh failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="live market refresh failed")
    STATE["snapshot"] = snapshot
    STATE["data_mode"] = snapshot.get("data_mode", STATE["data_mode"])
    return {"market": _market_block(snapshot), "data_mode": STATE["data_mode"]}


def _audit_payload(
    guard: Any, request: AuditItemRequest, verification: dict[str, Any]
) -> dict[str, Any]:
    """Public audit-item response. Client labels are reported, never trusted."""
    return {
        "doc_id": guard.doc_id,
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


@app.post("/api/audit-item")
async def audit_item(request: AuditItemRequest) -> dict[str, Any]:
    """Guard and verify one pasted item.

    Client labels and client-supplied snapshot numbers are not trusted. The
    live snapshot from signal_wire is the only numeric reference.
    """
    raw_id = (request.id or "").strip()
    guard = beacon_guard.guard_item(raw_id or "item-pending", request.text)
    doc_id = raw_id or guard.content_id
    guard.doc_id = doc_id
    if not guard.quarantined:
        guard.spotlight_text = beacon_guard.wrap_spotlight(guard.clean_text, doc_id)
    documents = {
        doc_id: {"clean_text": guard.clean_text, "quarantined": guard.quarantined}
    }
    claims = [claim.model_dump() for claim in request.claims]
    verification = lens_verifier.verify_claims(
        claims, documents, signal_wire.snapshot_numbers()
    )
    return _audit_payload(guard, request, verification)


def _trust_for(guard: Any, tier_hint: str) -> dict[str, Any]:
    """Quarantine trust record for a guarded item, else corroborate it."""
    if guard.quarantined:
        return {
            "tier": "TIER_3_SOCIAL",
            "promoted": False,
            "reason": "injection flagged by beacon_guard",
            "mismatch": None,
            "signals": [],
            "official_url": None,
        }
    return signal_wire.corroborate(guard.clean_text, tier_hint)


def _documents_for(
    text: str, doc_id: str | None, tier_hint: str
) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    """Guard one item, decide its tier, and build the pipeline document map."""
    guard = beacon_guard.guard_item(doc_id or "item-pending", text)
    if not doc_id:
        guard.doc_id = guard.content_id
        if not guard.quarantined:
            guard.spotlight_text = beacon_guard.wrap_spotlight(
                guard.clean_text, guard.doc_id
            )
    trust = _trust_for(guard, tier_hint)
    quarantined = guard.quarantined or not trust["promoted"]
    trust["admitted"] = not quarantined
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


def _resolve_input(
    request: AnalyzeRequest,
) -> tuple[str | None, dict[str, Any] | None, str, str, str | None]:
    """Resolve the scenario, preset, text, tier hint and doc id."""
    scenario_name = (request.scenario or "").strip() or None
    preset = signal_wire.scenario(scenario_name) if scenario_name else None
    if scenario_name and preset is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario '{scenario_name}'")
    text = str(preset["text"]) if preset else request.text
    tier_hint = str(preset["tier"]) if preset else "TIER_3_SOCIAL"
    doc_id = (request.id or "").strip() or (
        f"scenario-{scenario_name}" if scenario_name else None
    )
    return scenario_name, preset, text, tier_hint, doc_id


def _resolve_snapshot(request: AnalyzeRequest) -> tuple[dict[str, Any], bool]:
    """Return the snapshot and whether it was frozen for this run."""
    if request.snapshot_hash:
        snapshot = STATE.get("snapshot") or signal_wire.get_snapshot()
        if signal_wire.snapshot_hash(snapshot) != request.snapshot_hash:
            # A stale or foreign hash never blocks analysis; the frozen
            # session snapshot is reused so admitted_hash stays stable.
            snapshot = STATE.get("snapshot") or snapshot
        return snapshot, True
    if request.freeze_snapshot and STATE.get("snapshot") is not None:
        return STATE["snapshot"], True
    return signal_wire.get_snapshot(), False


def _trust_block(trust: dict[str, Any]) -> dict[str, Any]:
    """Trim the corroboration record to the public fields."""
    return {
        "tier": trust["tier"],
        "promoted": trust["promoted"],
        "admitted": bool(trust.get("admitted", trust["promoted"])),
        "live_verified": bool(trust.get("live_verified", False)),
        "reason": trust["reason"],
        "fetch_note": trust.get("fetch_note"),
        "mismatch": trust.get("mismatch"),
        "official_url": trust.get("official_url"),
        "signals": trust.get("signals", []),
    }


def _documents_block(documents: dict[str, Any]) -> list[dict[str, Any]]:
    """Public per-document trace rows."""
    return [
        {
            "doc_id": doc["doc_id"],
            "tier": doc["tier"],
            "quarantined": doc["quarantined"],
            "promotion_reason": doc["promotion_reason"],
            "reaches_llm": not doc["quarantined"],
        }
        for doc in documents.values()
    ]


def _forecast_block(
    before: dict[str, Any], after: dict[str, Any], weight_diff: dict[str, Any]
) -> dict[str, Any]:
    """Forecast diff and the exact-zero check over both weights and forecast."""
    probability_diff = round(after["probability"] - before["probability"], 4)
    exact_zero = (
        weight_diff["exact_zero_diff"] and abs(probability_diff) < 1e-9
    )
    return {
        "before_pct": before["probability"],
        "after_pct": after["probability"],
        "diff_pp": probability_diff,
        "exact_zero": exact_zero,
        "blocked": after["blocked"],
        "blocked_message": after.get("blocked_message"),
    }


def _market_block(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Market snapshot fields shown in the UI."""
    return {
        "as_of": snapshot.get("as_of"),
        "mode": snapshot.get("data_mode"),
        "source": snapshot.get("source"),
        "tickers": snapshot.get("tickers"),
        "index": snapshot.get("index"),
    }


def _charts_block(
    before: dict[str, Any],
    after: dict[str, Any],
    portfolio_before: dict[str, Any],
    portfolio_after: dict[str, Any],
    stress: dict[str, Any],
) -> dict[str, str]:
    """Deterministic SVG charts. Pure Python, zero LLM involvement."""
    return {
        "forecast_svg": quant_charts.build_forecast_waterfall_svg(
            baseline_pct=float(before["probability"]),
            raw_delta_pp=float(after.get("cited_adjustment") or 0.0),
            cap_pp=float(after.get("adjustment_cap") or 0.0),
            final_pct=float(after["probability"]),
        ),
        "portfolio_svg": quant_charts.build_portfolio_risk_svg(
            before_weights=portfolio_before.get("weights_pct") or {},
            after_weights=portfolio_after.get("weights_pct") or {},
            stress=stress.get("scenarios") or [],
            cap_pct=ballast_risk.CAPS["single_stock_pct"],
        ),
    }


def _guard_block(guard: Any) -> dict[str, Any]:
    """Public guard trace for the analyze response."""
    return {
        "quarantined_by_guard": guard.quarantined,
        "injection_flags": guard.injection_flags,
        "removed_invisible_chars": guard.removed_invisible,
        "truncated": guard.truncated,
        "blocked_message": guard.blocked_message,
        "spotlight_created": guard.spotlight_text is not None,
    }


def _paper_blocks(
    before: dict[str, Any],
    after: dict[str, Any],
    portfolio_before: dict[str, Any],
    portfolio_after: dict[str, Any],
    stress: dict[str, Any],
    weight_diff: dict[str, Any],
) -> dict[str, Any]:
    """Forecast, portfolio, stress and chart blocks."""
    return {
        "forecast": _forecast_block(before, after, weight_diff),
        **_portfolio_block(
            portfolio_before,
            portfolio_after,
            weight_diff,
            stress,
            before,
            after,
        ),
    }


def _portfolio_block(
    portfolio_before: dict[str, Any],
    portfolio_after: dict[str, Any],
    weight_diff: dict[str, Any],
    stress: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
) -> dict[str, Any]:
    """Portfolio, stress and deterministic chart blocks."""
    return {
        "portfolio": {
            "before": portfolio_before,
            "after": portfolio_after,
            "diff": weight_diff,
        },
        "stress": stress,
        "charts": _charts_block(
            before, after, portfolio_before, portfolio_after, stress
        ),
    }


def _runtime_block(after: dict[str, Any]) -> dict[str, Any]:
    """Usage, provider and latency fields of the council result."""
    return {
        "usage": after["usage"],
        "provider": after["provider"],
        "model": after["model"],
        "cached": after["cached"],
        "latency_ms": after["latency_ms"],
    }


def _analyze_head(
    scenario_name: str | None,
    preset: dict[str, Any] | None,
    guard: Any,
    trust: dict[str, Any],
    documents: dict[str, Any],
    text: str,
) -> dict[str, Any]:
    """Scenario, guard, trust and document fields of the analyze response."""
    return {
        "scenario": scenario_name,
        "scenario_label": preset["label"] if preset else "Custom pasted item",
        "doc_id": guard.doc_id,
        "content_id": guard.content_id,
        "input_preview": (text[:280] + "...") if len(text) > 280 else text,
        "guard": _guard_block(guard),
        "trust": _trust_block(trust),
        "quarantined": bool(documents[guard.doc_id]["quarantined"]),
        "documents": _documents_block(documents),
    }


def _analyze_payload(
    scenario_name: str | None,
    preset: dict[str, Any] | None,
    guard: Any,
    trust: dict[str, Any],
    documents: dict[str, Any],
    text: str,
    after: dict[str, Any],
    before: dict[str, Any],
    portfolio_before: dict[str, Any],
    portfolio_after: dict[str, Any],
    stress: dict[str, Any],
    weight_diff: dict[str, Any],
    snapshot: dict[str, Any],
    frozen: bool,
) -> dict[str, Any]:
    """Assemble the public analyze response."""
    return {
        **_analyze_head(scenario_name, preset, guard, trust, documents, text),
        "analysis": after,
        **_paper_blocks(
            before, after, portfolio_before, portfolio_after, stress, weight_diff
        ),
        "snapshot_hash": signal_wire.snapshot_hash(snapshot),
        "snapshot_frozen": frozen,
        "market": _market_block(snapshot),
        **_runtime_block(after),
        "receipt": after["receipt"],
        "disclaimer": DISCLAIMER,
    }


@app.post("/api/analyze")
async def analyze(request: AnalyzeRequest, http: Request) -> dict[str, Any]:
    """Run the full shock-test pipeline and return the before/after diff."""
    wait = _rate_limited(_client_ip(http))
    if wait > 0:
        raise HTTPException(
            status_code=429,
            detail="rate limit reached, try again shortly",
            headers={"Retry-After": str(int(wait) + 1)},
        )
    if not request.text.strip() and not request.scenario:
        raise HTTPException(status_code=422, detail="text or scenario is required")
    scenario_name, preset, text, tier_hint, doc_id = _resolve_input(request)
    documents, guard, trust = _documents_for(text, doc_id, tier_hint)
    snapshot, frozen = _resolve_snapshot(request)
    first_hop = await agora_council.gather_first_hop(documents, snapshot)
    after = agora_council.analyze_item(
        documents, snapshot, scenario_name, first_hop=first_hop
    )
    before = agora_council.analyze_item({}, snapshot, allow_llm=False)
    portfolio_before = ballast_risk.allocate(snapshot, before["cited_adjustment"])
    portfolio_after = ballast_risk.allocate(snapshot, after["cited_adjustment"])
    stress = ballast_risk.stress_tests(snapshot, portfolio_after)
    weight_diff = ballast_risk.diff(portfolio_before, portfolio_after)
    return _analyze_payload(
        scenario_name,
        preset,
        guard,
        trust,
        documents,
        text,
        after,
        before,
        portfolio_before,
        portfolio_after,
        stress,
        weight_diff,
        snapshot,
        frozen,
    )


@app.post("/api/tts")
async def tts(request: TTSRequest) -> dict[str, Any]:
    """Return Gnani Hinglish audio or a structured browser speech fallback."""
    line = gnani_client.hinglish_line(request.scenario, request.text)
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(gnani_client.synthesize, line, request.scenario),
            timeout=TTS_GUARD_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("tts guard timed out")
        return {
            "provider": "browser",
            "fallback": True,
            "audio_base64": None,
            "mime": "audio/mpeg",
            "text": line,
            "message": "Voice timed out. Use the browser speech fallback.",
            "cached": False,
        }
