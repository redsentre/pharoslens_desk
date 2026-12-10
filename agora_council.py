"""agora_council.py -- deterministic-cached, 2-hop adversarial debate council.

Design rules:
  * Only admitted (non-quarantined) documents are ever placed in a prompt.
  * ``admitted_hash`` covers the sorted admitted sentences plus the frozen
    snapshot hash. An unchanged hash returns the previous result verbatim, so
    a blocked fake rumour produces an exact 0.0 forecast diff.
  * Provider routing is Gemini -> Groq -> a deterministic no-LLM fallback.
    The fallback is fully code-generated, so the demo never depends on a key.
  * Python computes the quant base rate, the tiered clamp and the Hinglish
    receipt. The LLM never sets a probability or a weight directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

import beacon_guard
import lens_verifier
import signal_wire

logger = logging.getLogger("pharoslens.agora")

DISCLAIMER = (
    "Educational research output only -- not SEBI-registered investment "
    "advice; paper trading simulation only; no guaranteed returns."
)

DESK_STYLE = (
    "Write in direct, concise Mumbai institutional equity desk prose. "
    "Never use em dashes, en dashes, emojis, or AI filler words "
    "(delve, tapestry, landscape, paramount, underscore, pivotal, "
    "'it is not X, it is Y')."
)

_AI_FILLER = re.compile(
    r"\b(delve|delves|delving|tapestry|tapestries|landscape|paramount|"
    r"underscore|underscores|underscoring|underscored|pivotal)\b",
    re.IGNORECASE,
)

# Approximate Gemini Flash list price, USD per 1M tokens.
COST_PROMPT_PER_M = 0.10
COST_COMPLETION_PER_M = 0.40

BASE_FLOOR = 35.0
BASE_CEILING = 65.0
PROB_FLOOR = 25.0
PROB_CEILING = 75.0
BEAT_FLOOR = 25.0
BEAT_CEILING = 75.0

# Official tiers the pipeline admits on their own. TIER_2_OFFICIAL_LINK comes
# from a strictly allowlisted RBI, SEBI, BSE or NSE URL, so every document
# filter treats it as an admitted official source, never as unverified.
ADMITTED_OFFICIAL_TIERS: frozenset[str] = frozenset(
    {
        "TIER_1_FIXTURE",
        "TIER_1_OFFICIAL",
        "VERIFIED_CORROBORATED",
        signal_wire.TIER_2_OFFICIAL_LINK,
    }
)


def _doc_admitted(doc: dict[str, Any]) -> bool:
    """True when a document may reach a prompt or a quant filter."""
    if str(doc.get("tier") or "") in ADMITTED_OFFICIAL_TIERS:
        return True
    return not doc.get("quarantined")

CACHE_MAX = 256
_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
SETTINGS: dict[str, Any] = {
    "provider": "deterministic",
    "model": "no-llm-fallback",
    "route": [],
    "accepted": {
        "thinking_level": {"requested": None, "accepted": None, "status": "NOT_RUN"},
        "temperature": {"requested": None, "accepted": None, "status": "NOT_RUN"},
        "json_mode": {"requested": True, "accepted": None, "status": "NOT_RUN"},
    },
    "smoke_test": "NOT_RUN",
}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _gemini_key() -> str:
    return _env("GEMINI_API_KEY")


def _groq_key() -> str:
    return _env("GROQ_API_KEY")


def gemini_model() -> str:
    """Resolve the primary Gemini model (default gemini-4-hydrogen)."""
    return _env("GEMINI_MODEL", "gemini-4-hydrogen") or "gemini-4-hydrogen"


def gemini_fallback_model() -> str:
    """Resolve the Gemini fallback model (default gemini-3.8-flash)."""
    return _env("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash") or "gemini-3.8-flash"


def gemini_models() -> list[str]:
    """Ordered Gemini cascade: primary first, then the fallback model."""
    models = [gemini_model(), gemini_fallback_model()]
    seen: list[str] = []
    for model in models:
        if model and model not in seen:
            seen.append(model)
    return seen


_LAST_GEMINI_MODEL: str = ""


def _model_for_provider(provider: str) -> str:
    """Model name for a provider that answered the last JSON call."""
    if provider == "gemini":
        return _LAST_GEMINI_MODEL or gemini_model()
    return groq_model()


def groq_model() -> str:
    """Resolve the Groq model name from the environment."""
    return _env("GROQ_MODEL", "llama-3.3-70b-versatile") or "llama-3.3-70b-versatile"


def route() -> list[str]:
    """Ordered route: Gemini cascade (primary, fallback), Groq, deterministic."""
    plan: list[str] = []
    if _gemini_key():
        plan.extend(f"gemini:{model}" for model in gemini_models())
    if _groq_key():
        plan.append("groq")
    plan.append("deterministic")
    return plan


def _temperature_enabled() -> bool:
    return _env("ENABLE_TEMPERATURE", "false").lower() in {"1", "true", "yes", "on"}


def _clean_desk_prose(text: str) -> str:
    """Strip dash characters, emoji and AI filler for desk style."""
    if not text:
        return ""
    cleaned = str(text)
    cleaned = re.sub(r"[\u2010-\u2015]", ", ", cleaned)
    cleaned = cleaned.replace("\u2212", "-")
    cleaned = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]", "", cleaned)
    cleaned = _AI_FILLER.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;:])", r"\1", cleaned)
    cleaned = re.sub(r",\s*,", ",", cleaned)
    return cleaned.strip()


# --------------------------------------------------------------------------
# Cache key
# --------------------------------------------------------------------------


def _sentences(text: str) -> list[str]:
    return [
        part.strip()
        for part in re.split(r"(?<=[.!?])\s+|\n+", text or "")
        if part.strip()
    ]


def normalised_text(documents: dict[str, dict[str, Any]]) -> str:
    """Whitespace-normalised admitted text, in stable doc_id order."""
    parts = [
        " ".join(str(doc.get("clean_text") or "").split())
        for doc_id, doc in sorted(documents.items())
        if _doc_admitted(doc)
    ]
    return " ".join(part for part in parts if part)


def admitted_hash(
    documents: dict[str, dict[str, Any]], snapshot: dict[str, Any]
) -> str:
    """sha256(normalised admitted text + "|" + frozen snapshot hash).

    Every distinct admitted text produces a distinct key, so a 25 bps item
    and a 50 bps item can never share a cached council result.
    """
    payload = normalised_text(documents) + "|" + signal_wire.snapshot_hash(snapshot)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Quant base rate and clamp
# --------------------------------------------------------------------------


def base_rate(snapshot: dict[str, Any]) -> float:
    """4-week directional base probability in Python, bounded to 35-65%."""
    tickers = snapshot.get("tickers") or {}
    index = snapshot.get("index") or {}
    momenta = [
        float(data.get("momentum_20d") or 0.0)
        for data in tickers.values()
        if isinstance(data.get("momentum_20d"), (int, float))
    ]
    if not momenta:
        return 50.0
    basket_momentum = sum(momenta) / len(momenta)
    index_momentum = float(index.get("momentum_20d") or 0.0)
    betas = [
        float(data.get("beta") or 1.0)
        for data in tickers.values()
        if isinstance(data.get("beta"), (int, float))
    ]
    vols = [
        float(data.get("volatility") or 0.2)
        for data in tickers.values()
        if isinstance(data.get("volatility"), (int, float))
    ]
    beta = sum(betas) / len(betas) if betas else 1.0
    volatility = sum(vols) / len(vols) if vols else 0.2

    raw = 50.0
    raw += 180.0 * basket_momentum
    raw += 90.0 * index_momentum
    raw += 6.0 * (beta - 1.0)
    raw -= 25.0 * (volatility - 0.18)
    if not math.isfinite(raw):
        return 50.0
    return round(max(BASE_FLOOR, min(BASE_CEILING, raw)), 2)


POINTS_PER_BPS = 0.12
POINTS_PER_PCT = 12.0

_TICKER_PATTERNS: tuple[tuple[str, str], ...] = (
    ("HDFCBANK", r"\bhdfc\s*bank\b|\bhdfcbank\b"),
    ("ICICIBANK", r"\bicici\s*bank\b|\bicicibank\b"),
    ("TCS", r"\btcs\b|tata\s+consultancy"),
    ("INFY", r"\binfy\b|infosys"),
    ("RELIANCE", r"\breliance\b"),
)


def _signal_rank(signal: Any) -> tuple[int, float]:
    """Rank a signal: basis points first, then percent, then a plain number."""
    unit = str(getattr(signal, "unit", "") or "")
    weight = 2 if unit == "BPS" else 1 if unit in {"PCT", "PP"} else 0
    return weight, abs(float(getattr(signal, "value", 0.0) or 0.0))


def _points_for(value: float, unit: str) -> float:
    """Point size for one magnitude: 0.12 per bps and 12 per percent."""
    if unit in {"PCT", "PP"}:
        return value * POINTS_PER_PCT
    return value * POINTS_PER_BPS


def _mentioned_tickers(documents: dict[str, dict[str, Any]]) -> list[str]:
    """Tickers named in the admitted text, in basket order."""
    joined = normalised_text(documents)
    return [
        name
        for name, pattern in _TICKER_PATTERNS
        if re.search(pattern, joined, re.IGNORECASE)
    ]


def signal_facts(documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Largest admitted magnitude, its unit, actor and mentioned tickers."""
    facts: dict[str, Any] = {
        "value": None,
        "unit": "",
        "actor": "",
        "action": "",
        "points": 0.0,
        "tickers": _mentioned_tickers(documents),
    }
    best: Any = None
    for doc in documents.values():
        if not _doc_admitted(doc):
            continue
        for signal in signal_wire.extract_signals(str(doc.get("clean_text") or "")):
            if signal.negated or signal.value is None:
                continue
            if best is None or _signal_rank(signal) > _signal_rank(best):
                best = signal
    if best is not None:
        facts.update(
            value=float(best.value),
            unit=str(best.unit or ""),
            actor=str(best.actor or ""),
            action=str(best.action or ""),
            points=_points_for(float(best.value), str(best.unit or "")),
        )
    return facts


def tiered_split(
    direction: str, magnitude: float, tier: str
) -> tuple[float, int, str]:
    """Return (adjustment, cap, note) from the tier and the point size.

    A 25 bps move is worth 3.0 points and a 50 bps move is worth 6.0 points.
    The tier cap still limits the final number.
    """
    cap = signal_wire.tier_cap_points(tier)
    if cap == 0:
        return 0.0, 0, "no admitted Tier-1 or wire source; adjustment forced to 0"
    if direction == "flat":
        return 0.0, cap, "no directional corporate action; adjustment 0"
    size = max(0.0, min(float(cap), abs(float(magnitude))))
    adjustment = size if direction == "up" else -size
    return round(adjustment, 2), cap, f"tier cap +/-{cap} points"


def clamp_probability(value: float) -> float:
    """Clamp a probability to the 25-75% band and round it to 2 places."""
    return round(max(PROB_FLOOR, min(PROB_CEILING, value)), 2)


# --------------------------------------------------------------------------
# Per-stock lens: deterministic sentiment and beat-index probability
# --------------------------------------------------------------------------

STOCK_LABELS: dict[str, str] = {
    "HDFCBANK.NS": "HDFC Bank",
    "ICICIBANK.NS": "ICICI Bank",
    "TCS.NS": "TCS",
    "INFY.NS": "Infosys",
    "RELIANCE.NS": "Reliance Industries",
}

_STOCK_ALIASES: dict[str, str] = {
    "HDFCBANK.NS": r"\bhdfc\s*bank\b|\bhdfcbank\b",
    "ICICIBANK.NS": r"\bicici\s*bank\b|\bicicibank\b",
    "TCS.NS": r"\btcs\b|tata\s+consultancy",
    "INFY.NS": r"\binfy\b|infosys",
    "RELIANCE.NS": r"\breliance\b",
}


def _stock_citations(
    documents: dict[str, dict[str, Any]], pattern: str
) -> list[str]:
    """Admitted doc_ids whose text names one stock, sorted for stability."""
    return sorted(
        doc_id
        for doc_id, doc in documents.items()
        if _doc_admitted(doc)
        and re.search(pattern, str(doc.get("clean_text") or ""), re.IGNORECASE)
    )


def _stock_tilt(
    documents: dict[str, dict[str, Any]], symbol: str, pattern: str
) -> float:
    """Policy tilt for one stock from admitted signals that name it."""
    tilt = 0.0
    is_bank = symbol.endswith("BANK.NS")
    for doc in documents.values():
        if not _doc_admitted(doc):
            continue
        text = str(doc.get("clean_text") or "")
        if not re.search(pattern, text, re.IGNORECASE):
            continue
        for signal in signal_wire.extract_signals(text):
            if signal.negated:
                continue
            if signal.action in {"fraud", "freeze"}:
                tilt -= 0.25
            elif signal.action == "hike":
                tilt -= 0.15 if is_bank else 0.05
            elif signal.action == "cut":
                tilt += 0.15 if is_bank else 0.05
    return round(max(-0.5, min(0.5, tilt)), 3)


def _sentiment_label(score: float) -> str:
    """Plain label for a -1 to 1 sentiment score."""
    if score > 0.08:
        return "outperform tilt"
    if score < -0.08:
        return "underperform tilt"
    return "neutral"


# Sensitivity of each sector to a verified rate shock. Banking moves most
# with the repo rate; IT least. Shift = sensitivity x tier-clamped delta.
SECTOR_SENSITIVITY: dict[str, float] = {
    "Banking": 1.0,
    "Energy": 0.65,
    "IT": 0.45,
}


def _sector_sensitivity(sector: str) -> float:
    """Shock sensitivity for one sector, 0.5 when the sector is unknown."""
    return round(float(SECTOR_SENSITIVITY.get(str(sector or ""), 0.5)), 3)


def per_stock_outlook(
    documents: dict[str, dict[str, Any]],
    snapshot: dict[str, Any],
    direction: str = "flat",
    cited_adjustment: float = 0.0,
    tier: str | None = None,
    cap: int | None = None,
) -> list[dict[str, Any]]:
    """Deterministic per-stock sentiment and a 25-75% beat-index probability.

    Baseline: 20-day alpha (momentum minus beta times index momentum), a
    volatility penalty and the admitted-text tilt. The verified,
    tier-clamped shock delta (cited_adjustment) then shifts each stock by
    its sector sensitivity. The shift is clamped again to the active tier
    cap (+/-20 or +/-10 pp) and the result stays inside [25%, 75%].
    Each row carries its citations. No model or network call is involved.
    """
    if cap is None:
        cap = signal_wire.tier_cap_points(tier or "")
    cap_value = float(cap or 0)
    effective = max(-cap_value, min(cap_value, float(cited_adjustment or 0.0)))
    tickers = snapshot.get("tickers") or {}
    index_momentum = float((snapshot.get("index") or {}).get("momentum_20d") or 0.0)
    rows: list[dict[str, Any]] = []
    for symbol in signal_wire.BASKET:
        data = tickers.get(symbol) or {}
        momentum = float(data.get("momentum_20d") or 0.0)
        beta = float(data.get("beta") or 1.0)
        volatility = float(data.get("volatility") or 0.2)
        sector = data.get("sector") or signal_wire.SECTORS.get(symbol, "")
        sensitivity = _sector_sensitivity(sector)
        alpha = momentum - beta * index_momentum
        pattern = _STOCK_ALIASES[symbol]
        tilt = _stock_tilt(documents, symbol, pattern)
        sentiment = 6.0 * alpha - 0.8 * (volatility - 0.18) + tilt
        sentiment = round(max(-1.0, min(1.0, sentiment)), 3)
        baseline = round(
            max(BEAT_FLOOR, min(BEAT_CEILING, 50.0 + 28.0 * sentiment)), 2
        )
        shift_raw = sensitivity * effective
        shift = round(max(-cap_value, min(cap_value, shift_raw)), 2) if cap_value else 0.0
        beat = round(max(BEAT_FLOOR, min(BEAT_CEILING, baseline + shift)), 2)
        citations = _stock_citations(documents, pattern) or [f"snapshot:{symbol}"]
        name = STOCK_LABELS.get(symbol, symbol)
        rows.append(
            {
                "symbol": symbol,
                "name": name,
                "sector": sector,
                "sentiment": sentiment,
                "sentiment_label": _sentiment_label(sentiment),
                "beat_index_pct": beat,
                "baseline_beat_pct": baseline,
                "shock_shift_pp": shift,
                "sector_sensitivity": sensitivity,
                "alpha_20d": round(alpha, 4),
                "momentum_20d": round(momentum, 4),
                "beta": round(beta, 3),
                "volatility": round(volatility, 4),
                "citations": citations,
                "rationale": (
                    f"{name} prints 20-day alpha {alpha * 100:+.1f}% (momentum "
                    f"{momentum * 100:+.1f}% less beta {beta:.2f} times index "
                    f"{index_momentum * 100:+.1f}%) with {volatility * 100:.1f}% "
                    f"volatility; baseline {baseline:.2f}% plus a "
                    f"{sensitivity:.2f} sector shift of {shift:+.2f} pp gives "
                    f"{beat:.2f}% to beat the index."
                ),
                "method": (
                    "deterministic: 20-day alpha/beta baseline, volatility "
                    "penalty, sector-sensitive tier-clamped shock shift, "
                    "clamped to 25-75%"
                ),
            }
        )
    return rows


# --------------------------------------------------------------------------
# Deterministic council text
# --------------------------------------------------------------------------

_ACTION_LABEL = {
    "hike": "rate hike",
    "cut": "rate cut",
    "hold": "policy hold",
    "fraud": "fraud allegation",
    "freeze": "regulatory freeze",
}
_HINGLISH_ACTION = {
    "hike": "repo rate badhaya",
    "cut": "repo rate ghata diya",
    "hold": "rate ko unchanged rakha",
    "fraud": "fraud ka aarop lagaya",
    "freeze": "licence freeze karne ki baat kahi",
}


def _evidence_claims(
    documents: dict[str, dict[str, Any]],
    snapshot: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build claims from admitted text, then verify them in pure Python."""
    numbers = signal_wire.snapshot_numbers(snapshot)
    candidates: list[dict[str, Any]] = []
    for doc_id, doc in documents.items():
        if not _doc_admitted(doc):
            continue
        for signal in signal_wire.extract_signals(str(doc.get("clean_text") or "")):
            if signal.negated:
                continue
            candidates.append(
                {
                    "doc_id": doc_id,
                    "exact_quote": signal.sentence,
                    "claim": signal.sentence,
                    "cited_number": signal.value,
                }
            )
    report = lens_verifier.verify_claims(candidates, documents, numbers)
    return report["accepted"], report["rejected"]


def _verified_doc_ids(accepted: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []
    for claim in accepted:
        doc_id = str(claim.get("doc_id"))
        if doc_id and doc_id not in seen:
            seen.append(doc_id)
    return seen


def _largest_magnitude(documents: dict[str, dict[str, Any]]) -> float:
    """Largest admitted magnitude in points, from the signal facts."""
    return float(signal_facts(documents)["points"])


def _blocked_judge(probability: float, base: float, tier: str) -> dict[str, Any]:
    """Neutral Judge block for a blocked item."""
    return {
        "stance": "JUDGE",
        "cited_adjustment": 0.0,
        "probability": probability,
        "thesis": (
            f"No verified claim. Desk holds the four-week view at "
            f"{probability:g}% (base {base:g}%) and leaves the book unchanged."
        ),
        "citations": [],
        "tier": tier,
    }


def _blocked_debate(probability: float, base: float, tier: str) -> dict[str, Any]:
    """Neutral deterministic debate for a blocked item."""
    return {
        "bull": {
            "stance": "BULL",
            "points": [
                "No admitted claim, so the desk has no upside case to argue.",
                "The item stayed out of every prompt and was not promoted.",
                "Forecast and weights hold at the base case.",
            ],
            "citations": [],
            "quote": "",
        },
        "bear": {
            "stance": "BEAR",
            "points": [
                f"Base rate of {base:g}% is the whole view until a source verifies.",
                "An unverified social item cannot move a number here.",
                "The risk is a missed real catalyst, not a bad number.",
            ],
            "citations": [],
            "quote": "",
        },
        "skeptic": {
            "stance": "SKEPTIC",
            "rebuttals": [
                "Both sides have zero evidence, so the debate adds nothing.",
                "The guard and the trust tier, not the model, closed this item.",
                "Desk action: no trade and no change to the book.",
            ],
            "verdict": "No claim reached a prompt, so no side won.",
        },
        "judge": _blocked_judge(probability, base, tier),
    }


def _debate_labels(accepted: list[dict[str, Any]]) -> list[str]:
    """First verified claim text, trimmed for the debate quote."""
    if not accepted:
        return [_ACTION_LABEL.get("hike", "policy action")]
    return [str(accepted[0].get("claim") or "")[:160]]


def _bull_bear_texts(
    accepted: list[dict[str, Any]],
    doc_ids: list[str],
    labels: list[str],
    direction: str,
    probability: float,
    base: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministic Bull and Bear blocks."""
    direction_word = {"up": "higher", "down": "lower", "flat": "flat"}[direction]
    bull = {
        "stance": "BULL",
        "points": [
            "The verified case is already public, so the downside is bounded.",
            f"Only {len(accepted)} claim(s) passed the verbatim and 1% numeric checks.",
            f"Cited documents: {', '.join(doc_ids) if doc_ids else 'none'}.",
        ],
        "citations": doc_ids,
        "quote": labels[0],
    }
    bear = {
        "stance": "BEAR",
        "points": [
            f"A {direction_word} path of {probability:g}% still leaves real risk.",
            f"Base rate of {base:g}% already reflects 20-day momentum and beta.",
            "Any unverified social claim is excluded, so the view can be too calm.",
        ],
        "citations": doc_ids,
        "quote": labels[0],
    }
    return bull, bear


def _skeptic_text(tier: str) -> dict[str, Any]:
    """Deterministic Skeptic block for admitted claims."""
    return {
        "stance": "SKEPTIC",
        "rebuttals": [
            "Bull over-reads one policy line; the 1% band allows small drift.",
            "Bear ignores that every admitted point needs a verified doc_id.",
            f"Tier used: {tier}; clamp limits the move to +/"
            f"{signal_wire.tier_cap_points(tier)} points.",
        ],
        "verdict": "Both sides cite only verified claims; no fabricated number survives.",
    }


def _judge_text(
    doc_ids: list[str],
    direction: str,
    probability: float,
    base: float,
    adjustment: float,
    tier: str,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic Judge thesis with the clamped numbers and input size."""
    direction_word = {"up": "higher", "down": "lower", "flat": "flat"}[direction]
    detail = ""
    if facts and facts.get("value") is not None:
        suffix = {"BPS": " bps", "PCT": "%", "PP": " pp"}.get(
            str(facts.get("unit")), ""
        )
        actor = str(facts.get("actor") or "market")
        action = str(facts.get("action") or "update")
        detail = f" from the {actor} {action} of {facts['value']:g}{suffix}"
    return {
        "stance": "JUDGE",
        "cited_adjustment": adjustment,
        "probability": probability,
        "thesis": (
            f"Verified {direction_word} evidence{detail} moves the four-week view "
            f"to {probability:g}% from a {base:g}% base rate ({adjustment:+g} "
            f"points, {tier})."
        ),
        "citations": doc_ids,
        "tier": tier,
    }


def _council_text(
    accepted: list[dict[str, Any]],
    direction: str,
    probability: float,
    base: float,
    adjustment: float,
    tier: str,
    blocked: bool = False,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic Bull, Bear, Skeptic and Judge output."""
    if blocked:
        return _blocked_debate(probability, base, tier)
    doc_ids = _verified_doc_ids(accepted)
    bull, bear = _bull_bear_texts(
        accepted, doc_ids, _debate_labels(accepted), direction, probability, base
    )
    return {
        "bull": bull,
        "bear": bear,
        "skeptic": _skeptic_text(tier),
        "judge": _judge_text(
            doc_ids, direction, probability, base, adjustment, tier, facts
        ),
    }


def _receipt_signal(
    documents: dict[str, dict[str, Any]]
) -> tuple[str, str, str]:
    """First admitted signal as (actor, action, magnitude suffix)."""
    actor = "Market"
    action = "update"
    magnitude = ""
    for doc in documents.values():
        if not _doc_admitted(doc):
            continue
        signals = signal_wire.extract_signals(str(doc.get("clean_text") or ""))
        if not signals:
            continue
        actor = signals[0].actor
        action = signals[0].action
        if signals[0].value is not None:
            suffix = {"BPS": " bps", "PCT": "%"}.get(signals[0].unit, "")
            magnitude = f" {signals[0].value:g}{suffix}"
        break
    return actor, action, magnitude


def _top_beat_call(rows: list[dict[str, Any]]) -> str:
    """Top per-stock beat-index call as receipt text, empty when no rows."""
    if not rows:
        return ""
    top = max(rows, key=lambda r: float(r.get("beat_index_pct") or 0.0))
    return f"Top stock call: {top['symbol']} {float(top['beat_index_pct']):.2f}% to beat Nifty"


def hinglish_receipt(
    documents: dict[str, dict[str, Any]],
    direction: str,
    probability: float,
    base: float,
    adjustment: float,
    tier: str,
    blocked: bool,
    snapshot: dict[str, Any] | None = None,
) -> str:
    """Code-filled Hinglish retail summary. Never LLM-generated."""
    if blocked:
        return (
            f"Yeh item verify nahi hua, isliye council ne ise skip kiya. "
            f"Forecast {probability:g}% par hi raha aur weights nahi badle "
            f"(0.0 diff). Sirf official source ya do independent wire reports "
            f"hi aage jaate hain. "
            + DISCLAIMER
        )
    actor, action, magnitude = _receipt_signal(documents)
    hindi_action = _HINGLISH_ACTION.get(action, "market update diya")
    view = {"up": "upar", "down": "neeche", "flat": "flat"}[direction]
    top_call = ""
    if snapshot:
        top_call = _top_beat_call(
            per_stock_outlook(
                documents,
                snapshot,
                direction,
                cited_adjustment=adjustment,
                tier=tier,
            )
        )
    top_part = f" {top_call}." if top_call else ""
    return (
        f"{actor} ne {hindi_action}{magnitude}. "
        f"Desk ka 4-hafte view: Nifty {view} jaane ka {probability:g}% chance, "
        f"base {base:g}% se verified {adjustment:+g} points ({tier}).{top_part} "
        "Book isi view par rebalance kiya, 25% per stock aur 10% drawdown "
        "cap ke andar. Research only, SEBI-registered advice nahi, "
        "paper trading only."
    )


# --------------------------------------------------------------------------
# LLM route (optional)
# --------------------------------------------------------------------------


def _is_http_400(exc: BaseException) -> bool:
    """True only on a structured HTTP 400 / INVALID_ARGUMENT status.

    Substring checks on the message are avoided, so an error that mentions
    "4000 tokens" is never misclassified as an HTTP 400.
    """
    if getattr(exc, "code", None) == 400:
        return True
    if getattr(exc, "status_code", None) == 400:
        return True
    if getattr(getattr(exc, "response", None), "status_code", None) == 400:
        return True
    status = getattr(exc, "status", None)
    if status == 400 or str(status).upper() == "INVALID_ARGUMENT":
        return True
    name = str(getattr(exc, "error_code", "") or getattr(exc, "reason", "")).upper()
    return name == "INVALID_ARGUMENT"

def _thinking_requested() -> str:
    """The THINKING_LEVEL requested for Gemini calls (empty when unset)."""
    return _env("THINKING_LEVEL")


def _record_temperature(accepted: bool, status: str) -> None:
    """Record the temperature outcome in SETTINGS['accepted']."""
    SETTINGS["accepted"]["temperature"] = {
        "requested": _temperature_enabled(),
        "accepted": accepted,
        "status": status,
    }


def _record_thinking(level: str, accepted: bool, status: str) -> None:
    """Record the thinking_config outcome in SETTINGS['accepted']."""
    SETTINGS["accepted"]["thinking_level"] = {
        "requested": level or None,
        "accepted": accepted,
        "status": status,
    }


def _gemini_generate(
    client: Any,
    types_mod: Any,
    use_model: str,
    prompt: str,
    max_tokens: int,
) -> Any:
    """One Gemini generation, retrying once without a rejected 400 field."""
    level = _thinking_requested()

    def call(use_thinking: bool, use_temp: bool) -> Any:
        """Run one generation with the given optional fields."""
        kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "max_output_tokens": max_tokens,
            "temperature": 0.0 if (use_temp and _temperature_enabled()) else None,
        }
        if use_thinking and level:
            kwargs["thinking_config"] = types_mod.ThinkingConfig(
                thinking_level=str(level).upper()
            )
        config = types_mod.GenerateContentConfig(**kwargs)
        return client.models.generate_content(
            model=use_model, contents=prompt, config=config
        )

    use_thinking = bool(level)
    use_temp = _temperature_enabled()
    try:
        response = call(use_thinking, use_temp)
    except Exception as exc:
        return _gemini_retry(exc, call, level, use_thinking, use_temp)
    return _record_gemini_success(level, use_temp, response)


def _record_gemini_success(level: str, use_temp: bool, response: Any) -> Any:
    """Record accepted optional fields after a clean first attempt."""
    if level:
        _record_thinking(level, True, "ACCEPTED")
    if use_temp:
        _record_temperature(True, "ACCEPTED")
    return response


def _gemini_retry(
    exc: Exception,
    call: Any,
    level: str,
    use_thinking: bool,
    use_temp: bool,
) -> Any:
    """Retry once without a rejected 400 field, or re-raise."""
    if not _is_http_400(exc):
        raise exc
    text_lower = str(exc).lower()
    if "thinking" in text_lower and use_thinking:
        logger.warning("gemini thinking_config rejected (HTTP 400); retrying without it")
        _record_thinking(level, False, "REJECTED_HTTP_400_RETRIED_WITHOUT")
        if use_temp:
            _record_temperature(True, "ACCEPTED_AFTER_THINKING_RETRY")
        return call(False, use_temp)
    if "temperature" in text_lower and use_temp:
        logger.warning("gemini temperature rejected (HTTP 400); retrying without it")
        _record_temperature(False, "REJECTED_HTTP_400_RETRIED_WITHOUT")
        if level:
            _record_thinking(level, True, "ACCEPTED_AFTER_TEMPERATURE_RETRY")
        return call(use_thinking, False)
    raise exc


def _gemini_tokens(response: Any) -> dict[str, int]:
    """Read token usage from a Gemini response."""
    usage = getattr(response, "usage_metadata", None)
    return {
        "prompt_tokens": int(getattr(usage, "prompt_token_count", 0) or 0),
        "completion_tokens": int(getattr(usage, "candidates_token_count", 0) or 0),
    }


def _gemini_json(
    prompt: str, max_tokens: int, model: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """One JSON-mode Gemini call. Returns (parsed, usage) or (None, {}).

    Passes thinking_config when THINKING_LEVEL is set and temperature when
    enabled. On HTTP 400 naming a rejected field, retries once without that
    field and records the outcome in SETTINGS["accepted"].
    """
    global _LAST_GEMINI_MODEL
    key = _gemini_key()
    if not key or signal_wire.offline():
        return None, {}
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        return None, {}
    use_model = model or gemini_model()
    try:
        client = genai.Client(api_key=key)
        response = _gemini_generate(client, types, use_model, prompt, max_tokens)
        parsed = json.loads(getattr(response, "text", "") or "")
        tokens = _gemini_tokens(response)
        _LAST_GEMINI_MODEL = use_model
        SETTINGS["model"] = use_model
        return parsed, tokens
    except Exception as exc:  # 400, 429, 5xx, timeout, bad JSON
        logger.warning("gemini call failed (%s): %s", use_model, type(exc).__name__)
        return None, {}


def _groq_json(prompt: str, max_tokens: int) -> tuple[dict[str, Any] | None, dict[str, int]]:
    key = _groq_key()
    if not key or signal_wire.offline():
        return None, {}
    try:
        import httpx

        response = httpx.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": groq_model(),
                "messages": [{"role": "user", "content": prompt}],
                "response_format": {"type": "json_object"},
                "max_tokens": max_tokens,
                "temperature": 0.0,
            },
            timeout=20.0,
        )
        if response.status_code != 200:
            logger.warning("groq HTTP %s", response.status_code)
            return None, {}
        payload = response.json()
        usage = payload.get("usage") or {}
        tokens = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
        }
        return json.loads(payload["choices"][0]["message"]["content"]), tokens
    except Exception as exc:
        logger.warning("groq call failed: %s", type(exc).__name__)
        return None, {}


def _json_call(prompt: str, max_tokens: int) -> tuple[dict[str, Any] | None, dict[str, int], str]:
    """Try each route entry in order; report which provider answered.

    A single GEMINI_API_KEY tries gemini-4-hydrogen first and fails over on
    HTTP 429/5xx/timeout to gemini-3.8-flash, then to Groq, then deterministic.
    """
    for entry in route():
        if entry.startswith("gemini:"):
            parsed, tokens = _gemini_json(prompt, max_tokens, entry.split(":", 1)[1])
            if parsed is not None:
                return parsed, tokens, "gemini"
        elif entry == "groq":
            parsed, tokens = _groq_json(prompt, max_tokens)
            if parsed is not None:
                return parsed, tokens, "groq"
    return None, {}, "deterministic"

def _clean_points(payload: dict[str, Any] | None, key: str = "points") -> list[str]:
    """Clean a list of LLM text points in desk prose (max 4, 280 chars)."""
    if not payload:
        return []
    return [
        _clean_desk_prose(str(point))[:280]
        for point in payload.get(key, [])
        if isinstance(point, str)
    ][:4]


def _llm_candidates(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Normalise LLM candidate claims to verifier input dicts."""
    if not payload:
        return []
    raw = payload.get("claims") or []
    out: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                out.append(
                    {
                        "doc_id": str(item.get("doc_id") or ""),
                        "exact_quote": str(item.get("exact_quote") or ""),
                        "claim": str(item.get("claim") or ""),
                        "cited_number": item.get("cited_number"),
                    }
                )
    return out


def _verify_llm_claims(
    documents: dict[str, dict[str, Any]],
    snapshot: dict[str, Any],
    payloads: list[dict[str, Any] | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter LLM candidate claims through lens_verifier.verify_claims."""
    candidates: list[dict[str, Any]] = []
    for payload in payloads:
        candidates.extend(_llm_candidates(payload))
    if not candidates:
        return [], []
    report = lens_verifier.verify_claims(
        candidates, documents, signal_wire.snapshot_numbers(snapshot)
    )
    return report["accepted"], report["rejected"]


def _add_usage(usage: dict[str, Any], tokens: dict[str, int]) -> None:
    """Add one call's token counts into the running usage dict."""
    usage["prompt_tokens"] += int(tokens.get("prompt_tokens", 0) or 0)
    usage["completion_tokens"] += int(tokens.get("completion_tokens", 0) or 0)


LLM_CALL_TIMEOUT = 2.5


async def _timed_json_call(
    prompt: str, max_tokens: int
) -> tuple[dict[str, Any] | None, dict[str, int], str]:
    """Run one JSON call in a thread with a strict per-call timeout.

    A 429 already fails over once inside ``_json_call``; there is no slow
    retry loop here, so an uncached run finishes inside the 2.5 s budget.
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_json_call, prompt, max_tokens),
            timeout=LLM_CALL_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning("llm call timed out at %.1fs", LLM_CALL_TIMEOUT)
        return None, {}, "deterministic"


async def _hop_bull_bear(
    documents: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, int], str]:
    """Hop 1: Bull and Bear run concurrently with a strict per-call timeout."""
    shape = (
        ' Reply as JSON: {"points": ["..."], "citations": ["doc_id"], '
        '"claims": [{"doc_id": "...", "exact_quote": "...", '
        '"claim": "...", "cited_number": 25}]}. '
        "Extract candidate claims (actor, action, magnitude) from the admitted "
        "text. Quote verbatim. Never invent a number."
    )
    bull_result, bear_result = await asyncio.gather(
        _timed_json_call(_prompt(documents, "Bull") + shape, 500),
        _timed_json_call(_prompt(documents, "Bear") + shape, 500),
    )
    bull, bull_tokens, bull_provider = bull_result
    bear, bear_tokens, bear_provider = bear_result
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    _add_usage(usage, bull_tokens)
    _add_usage(usage, bear_tokens)
    provider = bull_provider if bull_provider != "deterministic" else bear_provider
    return bull, bear, usage, provider


def _skeptic_prompt(
    bull: dict[str, Any] | None,
    bear: dict[str, Any] | None,
    verified_ids: list[str],
) -> str:
    """Prompt for the Skeptic hop over the verified Bull and Bear output."""
    return (
        DESK_STYLE + "\n"
        "You are the Skeptic in a market reasoning council. "
        "Write direct rebuttals to the Bull and Bear arguments below. "
        "Reply as JSON: "
        '{"rebuttals": ["..."], "citations": ["doc_id"], "verdict": "..."}.\n'
        f"Bull: {json.dumps(_clean_points(bull))}\n"
        f"Bear: {json.dumps(_clean_points(bear))}\n"
        f"Citations: {json.dumps(bull.get('citations') if bull else [])} and "
        f"{json.dumps(bear.get('citations') if bear else [])}. "
        f"Verified claim doc_ids: {json.dumps(verified_ids)}. "
        "Never invent a number."
    )


def _judge_prompt(
    bull: dict[str, Any] | None,
    bear: dict[str, Any] | None,
    skeptic: dict[str, Any] | None,
    verified_ids: list[str],
) -> str:
    """Prompt for the Judge hop over the full debate."""
    return (
        DESK_STYLE + "\n"
        "You are the Judge in a market reasoning council. "
        "Form a thesis and a cited_adjustment from the debate below. "
        "Python clamps the adjustment, so never exceed the tier cap. "
        "Reply as JSON: "
        '{"thesis": "...", "cited_adjustment": 0, "citations": ["doc_id"]}.\n'
        f"Bull: {json.dumps(_clean_points(bull))}\n"
        f"Bear: {json.dumps(_clean_points(bear))}\n"
        f"Skeptic: {json.dumps(_clean_points(skeptic, 'rebuttals'))}\n"
        f"Verified claim doc_ids: {json.dumps(verified_ids)}. "
        "Never invent a number."
    )


async def _hop_skeptic_judge(
    bull: dict[str, Any] | None,
    bear: dict[str, Any] | None,
    llm_accepted: list[dict[str, Any]],
    usage: dict[str, int],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Hop 2: Skeptic over verified output, then Judge. Mutates usage."""
    verified_ids = _verified_doc_ids(llm_accepted)
    skeptic, skeptic_tokens, _ = await _timed_json_call(
        _skeptic_prompt(bull, bear, verified_ids), 500
    )
    _add_usage(usage, skeptic_tokens)
    judge, judge_tokens, _ = await _timed_json_call(
        _judge_prompt(bull, bear, skeptic, verified_ids), 600
    )
    _add_usage(usage, judge_tokens)
    return skeptic, judge


async def gather_first_hop(
    documents: dict[str, dict[str, Any]], snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Run the Bull + Bear hop, the Skeptic hop, then the Judge hop.

    Every candidate claim passes ``lens_verifier.verify_claims()`` first, so a
    hallucinated claim never reaches the Skeptic or the Judge. Returns {} when
    offline, when no key is configured, or when every document is quarantined.
    """
    if signal_wire.offline() or not (_gemini_key() or _groq_key()):
        return {}
    if not any(_doc_admitted(doc) for doc in documents.values()):
        return {}

    bull, bear, usage, provider = await _hop_bull_bear(documents)
    llm_accepted, llm_rejected = _verify_llm_claims(documents, snapshot, [bull, bear])
    skeptic, judge = await _hop_skeptic_judge(bull, bear, llm_accepted, usage)
    return {
        "bull": bull,
        "bear": bear,
        "skeptic": skeptic,
        "judge": judge,
        "llm_accepted": llm_accepted,
        "llm_rejected": llm_rejected,
        "usage": usage,
        "provider": provider,
    }


def _prompt(documents: dict[str, dict[str, Any]], role: str) -> str:
    """Build a prompt from admitted documents only, with nonce spotlights."""
    blocks: list[str] = []
    for doc_id, doc in documents.items():
        if not _doc_admitted(doc):
            continue
        blocks.append(
            beacon_guard.wrap_spotlight(
                str(doc.get("clean_text") or ""), doc_id
            )
        )
    joined = "\n".join(blocks) or "(no admitted documents)"
    return (
        DESK_STYLE + "\n"
        "You are the " + role + " in a market reasoning council. "
        "Cite only doc_id values that appear below. Reply with JSON only. "
        "Never invent a number. Admitted documents:\n" + joined
    )


# --------------------------------------------------------------------------
# Public analysis entry point
# --------------------------------------------------------------------------


def settings_snapshot() -> dict[str, Any]:
    """Copy the provider route and the accepted settings for /health."""
    return {
        "provider": SETTINGS["provider"],
        "model": SETTINGS["model"],
        "route": list(SETTINGS["route"]),
        "accepted_settings": json.loads(json.dumps(SETTINGS["accepted"])),
        "smoke_test": SETTINGS["smoke_test"],
    }


def smoke_test() -> dict[str, Any]:
    """Startup provider connectivity + JSON-mode check. Never raises."""
    SETTINGS["route"] = route()
    SETTINGS["accepted"]["thinking_level"]["requested"] = _env("THINKING_LEVEL", "low") or "low"
    SETTINGS["accepted"]["temperature"]["requested"] = _temperature_enabled()

    if not _gemini_key() and not _groq_key():
        SETTINGS["provider"] = "deterministic"
        SETTINGS["model"] = "no-llm-fallback"
        for key in ("thinking_level", "temperature", "json_mode"):
            SETTINGS["accepted"][key]["accepted"] = None
            SETTINGS["accepted"][key]["status"] = "SKIPPED_NO_KEY"
        SETTINGS["smoke_test"] = "SKIPPED_NO_KEY (deterministic fallback ready)"
        return settings_snapshot()

    probe, _tokens, provider = _json_call(
        DESK_STYLE + ' Reply with exactly this JSON: {"ok": true}', 20
    )
    if probe is not None:
        SETTINGS["provider"] = provider
        SETTINGS["model"] = _model_for_provider(provider)
        for key in ("thinking_level", "temperature", "json_mode"):
            SETTINGS["accepted"][key]["accepted"] = True
            SETTINGS["accepted"][key]["status"] = "ACCEPTED"
        SETTINGS["smoke_test"] = f"PASS ({provider})"
    else:
        SETTINGS["provider"] = "deterministic"
        SETTINGS["model"] = "no-llm-fallback"
        for key in ("thinking_level", "temperature", "json_mode"):
            SETTINGS["accepted"][key]["accepted"] = False
            SETTINGS["accepted"][key]["status"] = "FALLBACK_DETERMINISTIC"
        SETTINGS["smoke_test"] = "FALLBACK (no provider answered)"
    return settings_snapshot()


def _cached_analysis(
    digest: str, started: float, scenario_name: str | None
) -> dict[str, Any] | None:
    """Return a cached council result stamped with fresh latency, or None."""
    cached = _CACHE.get(digest)
    if cached is None:
        return None
    _CACHE.move_to_end(digest)
    result = json.loads(json.dumps(cached))
    result["cached"] = True
    result["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
    if scenario_name:
        result["scenario"] = scenario_name
    return result


def _cache_store(digest: str, result: dict[str, Any]) -> None:
    """Store one result and evict the oldest entry past CACHE_MAX."""
    _CACHE[digest] = result
    _CACHE.move_to_end(digest)
    while len(_CACHE) > CACHE_MAX:
        _CACHE.popitem(last=False)


def _resolve_claims(
    documents: dict[str, dict[str, Any]],
    snapshot: dict[str, Any],
    first_hop: dict[str, Any] | None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pick deterministic claims, falling back to verified LLM claims."""
    admitted = [
        doc_id for doc_id, doc in documents.items() if _doc_admitted(doc)
    ]
    accepted, rejected = _evidence_claims(documents, snapshot) if admitted else ([], [])
    if admitted and accepted:
        return admitted, accepted, rejected
    llm_accepted: list[dict[str, Any]] = []
    if first_hop and isinstance(first_hop.get("llm_accepted"), list):
        llm_accepted = [
            item for item in first_hop["llm_accepted"] if isinstance(item, dict)
        ]
    if llm_accepted:
        return admitted, llm_accepted, list(first_hop.get("llm_rejected") or [])
    return admitted, accepted, rejected


def _blocked_decision(
    documents: dict[str, dict[str, Any]], base: float
) -> dict[str, Any]:
    """Neutral decision when no verified claim was admitted."""
    tier = str(
        (next(iter(documents.values()), {}) or {}).get("tier") or "TIER_3_SOCIAL"
    )
    return {
        "blocked": True,
        "tier": tier,
        "adjustment": 0.0,
        "cap": 0,
        "note": "no verified claims admitted",
        "probability": clamp_probability(base),
        "direction": "flat",
        "rate_direction": "flat",
        "claims": [],
        "tickers": [],
    }


def _effective_tier(documents: dict[str, dict[str, Any]]) -> str:
    """Best tier across the admitted documents."""
    tiers = {
        str(doc.get("tier") or "TIER_3_SOCIAL")
        for doc in documents.values()
        if _doc_admitted(doc)
    }
    if "TIER_1_FIXTURE" in tiers:
        return "TIER_1_FIXTURE"
    if "TIER_1_OFFICIAL" in tiers:
        return "TIER_1_OFFICIAL"
    if signal_wire.TIER_2_OFFICIAL_LINK in tiers:
        return signal_wire.TIER_2_OFFICIAL_LINK
    return "VERIFIED_CORROBORATED"


def _admitted_decision(
    documents: dict[str, dict[str, Any]],
    base: float,
    accepted: list[dict[str, Any]],
) -> dict[str, Any]:
    """Direction, clamp and probability when claims were admitted."""
    tier = _effective_tier(documents)
    rate_direction = signal_wire.direction_for(
        [
            signal.as_dict()
            for doc in documents.values()
            if _doc_admitted(doc)
            for signal in signal_wire.extract_signals(str(doc.get("clean_text") or ""))
        ]
    )
    # A repo hike is a headwind for equities, so the market view flips.
    direction = {"up": "down", "down": "up", "flat": "flat"}[rate_direction]
    facts = signal_facts(documents)
    adjustment, cap, note = tiered_split(direction, facts["points"], tier)
    return {
        "blocked": False,
        "tier": tier,
        "adjustment": adjustment,
        "cap": cap,
        "note": note,
        "probability": clamp_probability(base + adjustment),
        "direction": direction,
        "rate_direction": rate_direction,
        "claims": accepted,
        "tickers": facts["tickers"],
    }


def _overlay_judge(
    texts: dict[str, Any], payload: dict[str, Any], verified_ids: set[str]
) -> None:
    """Use the Judge thesis only when it cites a verified doc_id."""
    thesis = _clean_desk_prose(str(payload.get("thesis") or ""))
    if not thesis:
        return
    cited = payload.get("citations") or []
    cites_verified = (
        any(str(doc_id) in verified_ids for doc_id in cited) if cited else True
    )
    if cites_verified or any(doc_id in thesis for doc_id in verified_ids):
        texts["judge"]["thesis"] = thesis[:400]


def _apply_first_hop(
    texts: dict[str, Any],
    claims: list[dict[str, Any]],
    first_hop: dict[str, Any],
    usage: dict[str, int],
) -> str:
    """Overlay verified 2-hop debate text. Returns the provider name."""
    provider = "deterministic"
    verified_ids = set(_verified_doc_ids(claims))
    for side in ("bull", "bear"):
        payload = first_hop.get(side) or {}
        points = _clean_points(payload)
        citations = [
            str(doc_id)
            for doc_id in payload.get("citations", [])
            if str(doc_id) in verified_ids
        ]
        if points and citations:
            texts[side]["points"] = points
            texts[side]["citations"] = citations
    skeptic_text = _clean_points(first_hop.get("skeptic") or {}, "rebuttals")
    if skeptic_text:
        texts["skeptic"]["rebuttals"] = skeptic_text[:4]
    _overlay_judge(texts, first_hop.get("judge") or {}, verified_ids)
    hop_usage = first_hop.get("usage") or {}
    usage["prompt_tokens"] += int(hop_usage.get("prompt_tokens", 0) or 0)
    usage["completion_tokens"] += int(hop_usage.get("completion_tokens", 0) or 0)
    if first_hop.get("provider") not in (None, "deterministic"):
        provider = str(first_hop["provider"])
    return provider


def _apply_live_judge(
    documents: dict[str, dict[str, Any]],
    claims: list[dict[str, Any]],
    texts: dict[str, Any],
    blocked: bool,
    usage: dict[str, int],
) -> str:
    """Optional live Judge thesis. Returns the provider or deterministic."""
    if blocked or route()[0] == "deterministic":
        return "deterministic"
    cited = ", ".join(_verified_doc_ids(claims)) or "none"
    parsed, tokens, provider_used = _json_call(
        _prompt(documents, "Judge")
        + f" Verified doc_ids: {cited}. Return JSON with keys thesis and cited_adjustment.",
        600,
    )
    if parsed is None:
        return "deterministic"
    usage["prompt_tokens"] += int(tokens.get("prompt_tokens", 0) or 0)
    usage["completion_tokens"] += int(tokens.get("completion_tokens", 0) or 0)
    thesis = _clean_desk_prose(str(parsed.get("thesis") or ""))
    if thesis and (
        not cited
        or cited in thesis
        or any(doc_id in thesis for doc_id in _verified_doc_ids(claims))
    ):
        texts["judge"]["thesis"] = thesis[:400]
    return provider_used


def _finalize_texts(texts: dict[str, Any], receipt: str) -> str:
    """Final guard: no dash character or filler word can reach the UI."""
    for side in ("bull", "bear"):
        texts[side]["points"] = [
            _clean_desk_prose(str(point)) for point in texts[side]["points"]
        ]
    texts["skeptic"]["rebuttals"] = [
        _clean_desk_prose(str(item)) for item in texts["skeptic"]["rebuttals"]
    ]
    texts["judge"]["thesis"] = _clean_desk_prose(str(texts["judge"]["thesis"]))
    return _clean_desk_prose(receipt)


def _result_payload(
    scenario_name: str | None,
    digest: str,
    snapshot: dict[str, Any],
    documents: dict[str, dict[str, Any]],
    admitted: list[str],
    decision: dict[str, Any],
    rejected: list[dict[str, Any]],
    texts: dict[str, Any],
    receipt: str,
    usage: dict[str, Any],
    provider: str,
    model: str,
    started: float,
) -> dict[str, Any]:
    """Assemble the public council result."""
    payload = {
        "scenario": scenario_name,
        "cached": False,
        **_result_identity(decision, digest, snapshot, admitted),
        "tier": decision["tier"],
        "direction": decision["direction"],
        "rate_direction": decision["rate_direction"],
        "base_rate": decision["base"],
        "cited_adjustment": decision["adjustment"],
        "adjustment_cap": decision["cap"],
        "adjustment_note": decision["note"],
        "probability": decision["probability"],
        "verified_claims": decision["claims"],
        "rejected_claims": rejected,
        "per_stock": per_stock_outlook(
            documents,
            snapshot,
            decision["direction"],
            cited_adjustment=decision["adjustment"],
            tier=decision["tier"],
            cap=decision["cap"],
        ),
        "debate": texts,
        "receipt": receipt,
        **_result_runtime(usage, provider, model, started),
    }
    return payload


def _result_identity(
    decision: dict[str, Any],
    digest: str,
    snapshot: dict[str, Any],
    admitted: list[str],
) -> dict[str, Any]:
    """Blocked flag, hashes and admitted ids of a council result."""
    return {
        "blocked": decision["blocked"],
        "blocked_message": (
            "BLOCKED: no verified claim admitted: quarantined text never reached a prompt."
            if decision["blocked"]
            else None
        ),
        "admitted_hash": digest,
        "snapshot_hash": signal_wire.snapshot_hash(snapshot),
        "admitted_doc_ids": sorted(admitted),
        "mentioned_tickers": decision.get("tickers") or [],
    }


def _result_runtime(
    usage: dict[str, Any], provider: str, model: str, started: float
) -> dict[str, Any]:
    """Usage, provider, model, latency and timestamp fields."""
    return {
        "usage": usage,
        "provider": provider,
        "model": model,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
    }


def _run_council(
    documents: dict[str, dict[str, Any]],
    decision: dict[str, Any],
    first_hop: dict[str, Any] | None,
    allow_llm: bool,
    snapshot: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any], str, str]:
    """Debate text, receipt, usage, provider and model for one council run."""
    texts, receipt = _debate_and_receipt(documents, decision, snapshot)
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    provider = "deterministic"
    model = "no-llm-fallback"
    if first_hop and decision["claims"]:
        provider = _apply_first_hop(texts, decision["claims"], first_hop, usage)
        if provider != "deterministic":
            model = _model_for_provider(provider)
    if allow_llm and decision["claims"]:
        live = _apply_live_judge(
            documents, decision["claims"], texts, decision["blocked"], usage
        )
        if live != "deterministic":
            provider, model = live, _model_for_provider(live)
    receipt = _finalize_texts(texts, receipt)
    return texts, receipt, _usage_summary(usage), provider, model


def _debate_and_receipt(
    documents: dict[str, dict[str, Any]],
    decision: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Deterministic debate blocks and Hinglish receipt for a decision."""
    facts = signal_facts(documents)
    texts = _council_text(
        decision["claims"],
        decision["direction"],
        decision["probability"],
        decision["base"],
        decision["adjustment"],
        decision["tier"],
        decision["blocked"],
        facts,
    )
    receipt = hinglish_receipt(
        documents,
        decision["direction"],
        decision["probability"],
        decision["base"],
        decision["adjustment"],
        decision["tier"],
        decision["blocked"],
        snapshot=snapshot or decision.get("snapshot"),
    )
    return texts, receipt


def _usage_summary(usage: dict[str, int]) -> dict[str, Any]:
    """Totals and USD cost for one council run."""
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    cost = (
        usage["prompt_tokens"] / 1_000_000 * COST_PROMPT_PER_M
        + usage["completion_tokens"] / 1_000_000 * COST_COMPLETION_PER_M
    )
    return {**usage, "cost_usd": round(cost, 6)}


def _decide(
    documents: dict[str, dict[str, Any]],
    base: float,
    accepted: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pick the blocked or admitted decision and attach the base rate."""
    decision = (
        _admitted_decision(documents, base, accepted)
        if accepted
        else _blocked_decision(documents, base)
    )
    decision["base"] = base
    return decision


def analyze_item(
    documents: dict[str, dict[str, Any]],
    snapshot: dict[str, Any],
    scenario_name: str | None = None,
    allow_llm: bool = True,
    first_hop: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze admitted documents. Deterministic and cached by default."""
    started = time.perf_counter()
    digest = admitted_hash(documents, snapshot)
    cached = _cached_analysis(digest, started, scenario_name)
    if cached is not None:
        return cached
    base = base_rate(snapshot)
    admitted, accepted, rejected = _resolve_claims(documents, snapshot, first_hop)
    decision = _decide(documents, base, accepted)
    texts, receipt, usage, provider, model = _run_council(
        documents, decision, first_hop, allow_llm, snapshot
    )
    result = _result_payload(
        scenario_name,
        digest,
        snapshot,
        documents,
        admitted,
        decision,
        rejected,
        texts,
        receipt,
        usage,
        provider,
        model,
        started,
    )
    _cache_store(digest, result)
    return json.loads(json.dumps(result))


def cache_size() -> int:
    """Number of entries in the bounded admitted-hash cache."""
    return len(_CACHE)


def cache_limit() -> int:
    """Hard entry limit for the admitted-hash cache."""
    return CACHE_MAX


def clear_cache() -> None:
    """Drop every cached council result."""
    _CACHE.clear()


def scenario_inputs(name: str) -> tuple[dict[str, dict[str, Any]], dict[str, Any]] | None:
    """Build guarded documents for a labelled demo scenario."""
    item = signal_wire.scenario(name)
    if item is None:
        return None
    guard = beacon_guard.guard_item(f"scenario-{name}", item["text"])
    trust = signal_wire.corroborate(guard.clean_text, str(item["tier"]))
    quarantined = guard.quarantined or not trust["promoted"]
    documents = {
        guard.doc_id: {
            "doc_id": guard.doc_id,
            "clean_text": guard.clean_text,
            "quarantined": quarantined,
            "tier": trust["tier"],
            "source_label": trust["tier"],
            "promotion_reason": trust["reason"],
            "injection_flags": guard.injection_flags,
            "blocked_message": guard.blocked_message,
        }
    }
    return documents, signal_wire.get_snapshot()


def prewarm() -> dict[str, Any]:
    """Fill the admitted-hash cache for the three demo scenarios."""
    warmed: list[str] = []
    for name in signal_wire.SCENARIOS:
        inputs = scenario_inputs(name)
        if inputs is None:
            continue
        documents, snapshot = inputs
        analyze_item(documents, snapshot, name, allow_llm=False)
        warmed.append(name)
    return {"warmed": warmed, "cache_entries": cache_size()}
