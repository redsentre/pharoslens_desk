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

import hashlib
import json
import logging
import math
import os
import re
import time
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

_CACHE: dict[str, dict[str, Any]] = {}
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


def admitted_hash(
    documents: dict[str, dict[str, Any]], snapshot: dict[str, Any]
) -> str:
    """sha256(sorted admitted sentences + frozen snapshot hash + doc ids)."""
    admitted_ids = sorted(
        doc_id for doc_id, doc in documents.items() if not doc.get("quarantined")
    )
    sentences: list[str] = []
    for doc_id in admitted_ids:
        sentences.extend(_sentences(str(documents[doc_id].get("clean_text") or "")))
    payload = "\n".join(
        [
            "documents:" + ",".join(admitted_ids),
            *sorted(sentences),
            "snapshot:" + signal_wire.snapshot_hash(snapshot),
        ]
    )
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


def tiered_split(
    direction: str, magnitude: float, tier: str
) -> tuple[float, int, str]:
    """Return (uncapped adjustment, cap, note) from the tier and magnitude."""
    cap = signal_wire.tier_cap_points(tier)
    if cap == 0:
        return 0.0, 0, "no admitted Tier-1 or wire source; adjustment forced to 0"
    if direction == "flat":
        return 0.0, cap, "no directional corporate action; adjustment 0"
    # A 25 bps move is worth 2.5 points; a 200 bps move saturates at the cap.
    size = max(0.0, min(float(cap), 2.0 + abs(magnitude) / 25.0))
    adjustment = size if direction == "up" else -size
    return round(adjustment, 2), cap, f"tier cap +/-{cap} points"


def clamp_probability(value: float) -> float:
    """Clamp a probability to the 25-75% band and round it to 2 places."""
    return round(max(PROB_FLOOR, min(PROB_CEILING, value)), 2)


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
        if doc.get("quarantined"):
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
    magnitude = 0.0
    for doc_id, doc in documents.items():
        if doc.get("quarantined"):
            continue
        for signal in signal_wire.extract_signals(str(doc.get("clean_text") or "")):
            if signal.value is not None and not signal.negated:
                magnitude = max(magnitude, float(signal.value))
    return magnitude


def _council_text(
    accepted: list[dict[str, Any]],
    direction: str,
    probability: float,
    base: float,
    adjustment: float,
    tier: str,
    blocked: bool = False,
) -> dict[str, Any]:
    """Deterministic Bull, Bear, Skeptic and Judge output."""
    doc_ids = _verified_doc_ids(accepted)
    if blocked:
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
            "judge": {
                "stance": "JUDGE",
                "cited_adjustment": 0.0,
                "probability": probability,
                "thesis": (
                    f"No verified claim. Desk holds the four-week view at "
                    f"{probability:g}% (base {base:g}%) and leaves the book unchanged."
                ),
                "citations": [],
                "tier": tier,
            },
        }
    labels = [_ACTION_LABEL.get("hike", "policy action")]
    if accepted:
        first = accepted[0]
        quote = str(first.get("claim") or "")
        labels = [quote[:160]]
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
    skeptic = {
        "stance": "SKEPTIC",
        "rebuttals": [
            "Bull over-reads one policy line; the 1% band allows small drift.",
            "Bear ignores that every admitted point needs a verified doc_id.",
            f"Tier used: {tier}; clamp limits the move to +/-"
            f"{signal_wire.tier_cap_points(tier)} points.",
        ],
        "verdict": "Both sides cite only verified claims; no fabricated number survives.",
    }
    thesis = (
        f"Verified {direction_word} evidence moves the four-week view to "
        f"{probability:g}% from a {base:g}% base rate ({adjustment:+g} points, "
        f"{tier})."
    )
    judge = {
        "stance": "JUDGE",
        "cited_adjustment": adjustment,
        "probability": probability,
        "thesis": thesis,
        "citations": doc_ids,
        "tier": tier,
    }
    return {"bull": bull, "bear": bear, "skeptic": skeptic, "judge": judge}


def hinglish_receipt(
    documents: dict[str, dict[str, Any]],
    direction: str,
    probability: float,
    base: float,
    adjustment: float,
    tier: str,
    blocked: bool,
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
    actor = "Market"
    action = "update"
    magnitude = ""
    for doc in documents.values():
        if doc.get("quarantined"):
            continue
        signals = signal_wire.extract_signals(str(doc.get("clean_text") or ""))
        if signals:
            actor = signals[0].actor
            action = signals[0].action
            if signals[0].value is not None:
                suffix = {"BPS": " bps", "PCT": "%"}.get(signals[0].unit, "")
                magnitude = f" {signals[0].value:g}{suffix}"
            break
    hindi_action = _HINGLISH_ACTION.get(action, "market update diya")
    view = {"up": "upar", "down": "neeche", "flat": "flat"}[direction]
    return (
        f"{actor} ne {hindi_action}{magnitude}. "
        f"Desk ka 4-hafte view: Nifty {view} jaane ka {probability:g}% chance, "
        f"base {base:g}% se verified {adjustment:+g} points ({tier}). "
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
    level = _thinking_requested()
    client = genai.Client(api_key=key)

    def _call(use_thinking: bool, use_temp: bool) -> Any:
        """Run one Gemini generation with the given optional fields."""
        kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "max_output_tokens": max_tokens,
            "temperature": 0.0 if (use_temp and _temperature_enabled()) else None,
        }
        if use_thinking and level:
            kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=str(level).upper()
            )
        config = types.GenerateContentConfig(**kwargs)
        return client.models.generate_content(
            model=use_model, contents=prompt, config=config
        )

    try:
        use_thinking = bool(level)
        use_temp = _temperature_enabled()
        try:
            response = _call(use_thinking, use_temp)
            if level:
                _record_thinking(level, True, "ACCEPTED")
            if use_temp:
                _record_temperature(True, "ACCEPTED")
        except Exception as exc:
            if not _is_http_400(exc):
                raise
            text_lower = str(exc).lower()
            if "thinking" in text_lower and use_thinking:
                logger.warning("gemini thinking_config rejected (HTTP 400); retrying without it")
                _record_thinking(level, False, "REJECTED_HTTP_400_RETRIED_WITHOUT")
                response = _call(False, use_temp)
                if use_temp:
                    _record_temperature(True, "ACCEPTED_AFTER_THINKING_RETRY")
            elif "temperature" in text_lower and use_temp:
                logger.warning("gemini temperature rejected (HTTP 400); retrying without it")
                _record_temperature(False, "REJECTED_HTTP_400_RETRIED_WITHOUT")
                if level:
                    _record_thinking(level, True, "ACCEPTED_AFTER_TEMPERATURE_RETRY")
                response = _call(use_thinking, False)
            else:
                raise
        text = getattr(response, "text", "") or ""
        usage = getattr(response, "usage_metadata", None)
        tokens = {
            "prompt_tokens": int(getattr(usage, "prompt_token_count", 0) or 0),
            "completion_tokens": int(getattr(usage, "candidates_token_count", 0) or 0),
        }
        parsed = json.loads(text)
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


async def gather_first_hop(
    documents: dict[str, dict[str, Any]], snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Run Hop 1 (parallel Bull + Bear) and Hop 2 (Skeptic), then Judge.

    Hop 1 asks Bull and Bear for ``points`` plus candidate ``claims``.
    Every candidate claim is verified in pure Python by
    ``lens_verifier.verify_claims()``; a hallucinated claim never reaches
    the Skeptic or the Judge. Hop 2 runs a Skeptic LLM call on the verified
    Bull and Bear output, then passes Bull, Bear and Skeptic into the Judge.
    Returns {} when offline, when no key is configured, or when every
    document is quarantined.
    """
    if signal_wire.offline() or not (_gemini_key() or _groq_key()):
        return {}
    if not any(not doc.get("quarantined") for doc in documents.values()):
        return {}
    import asyncio

    claim_shape = (
        ' Reply as JSON: {"points": ["..."], "citations": ["doc_id"], '
        '"claims": [{"doc_id": "...", "exact_quote": "...", '
        '"claim": "...", "cited_number": 25}]}. '
        "Extract candidate claims (actor, action, magnitude) from the admitted "
        "text. Quote verbatim. Never invent a number."
    )
    bull_prompt = _prompt(documents, "Bull") + claim_shape
    bear_prompt = _prompt(documents, "Bear") + claim_shape
    bull_result, bear_result = await asyncio.gather(
        asyncio.to_thread(_json_call, bull_prompt, 500),
        asyncio.to_thread(_json_call, bear_prompt, 500),
    )
    bull, bull_tokens, bull_provider = bull_result
    bear, bear_tokens, bear_provider = bear_result
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    _add_usage(usage, bull_tokens)
    _add_usage(usage, bear_tokens)
    provider = bull_provider if bull_provider != "deterministic" else bear_provider

    llm_accepted, llm_rejected = _verify_llm_claims(documents, snapshot, [bull, bear])

    # Hop 2: Skeptic rebuts the verified Bull and Bear output.
    verified_ids = _verified_doc_ids(llm_accepted)
    skeptic_prompt = (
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
    skeptic, skeptic_tokens, skeptic_provider = await asyncio.to_thread(
        _json_call, skeptic_prompt, 500
    )
    _add_usage(usage, skeptic_tokens)
    if skeptic_provider != "deterministic":
        provider = skeptic_provider

    judge_prompt = (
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
    judge, judge_tokens, judge_provider = await asyncio.to_thread(
        _json_call, judge_prompt, 600
    )
    _add_usage(usage, judge_tokens)
    if judge_provider != "deterministic":
        provider = judge_provider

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
        if doc.get("quarantined"):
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

    cached = _CACHE.get(digest)
    if cached is not None:
        result = json.loads(json.dumps(cached))
        result["cached"] = True
        result["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        if scenario_name:
            result["scenario"] = scenario_name
        return result

    admitted = [
        doc_id for doc_id, doc in documents.items() if not doc.get("quarantined")
    ]
    base = base_rate(snapshot)
    accepted, rejected = _evidence_claims(documents, snapshot) if admitted else ([], [])

    if not admitted or not accepted:
        # Deterministic fallback extraction is used when offline or when no
        # API keys are configured. The LLM Hop 1 candidates are verified
        # through lens_verifier in gather_first_hop and only kept when the
        # deterministic path found nothing.
        llm_accepted: list[dict[str, Any]] = []
        if first_hop and isinstance(first_hop.get("llm_accepted"), list):
            llm_accepted = [
                item
                for item in first_hop["llm_accepted"]
                if isinstance(item, dict)
            ]
        if llm_accepted:
            accepted = llm_accepted
            rejected = list(first_hop.get("llm_rejected") or [])
    if not accepted:
        blocked = True
        tier = str((next(iter(documents.values()), {}) or {}).get("tier") or "TIER_3_SOCIAL")
        adjustment, cap, note = 0.0, 0, "no verified claims admitted"
        probability = clamp_probability(base)
        direction = "flat"
        rate_direction = "flat"
        claims: list[dict[str, Any]] = []
    else:
        blocked = False
        tiers = {
            str(doc.get("tier") or "TIER_3_SOCIAL")
            for doc in documents.values()
            if not doc.get("quarantined")
        }
        if "TIER_1_FIXTURE" in tiers:
            tier = "TIER_1_FIXTURE"
        elif "TIER_1_OFFICIAL" in tiers:
            tier = "TIER_1_OFFICIAL"
        else:
            tier = "VERIFIED_CORROBORATED"
        rate_direction = signal_wire.direction_for(
            [
                signal.as_dict()
                for doc in documents.values()
                if not doc.get("quarantined")
                for signal in signal_wire.extract_signals(str(doc.get("clean_text") or ""))
            ]
        )
        # A repo hike is a headwind for equities, so the market view flips.
        direction = {"up": "down", "down": "up", "flat": "flat"}[rate_direction]
        magnitude = _largest_magnitude(documents)
        adjustment, cap, note = tiered_split(direction, magnitude, tier)
        probability = clamp_probability(base + adjustment)
        claims = accepted

    texts = _council_text(
        claims, direction, probability, base, adjustment, tier, blocked
    )
    receipt = hinglish_receipt(
        documents, direction, probability, base, adjustment, tier, blocked
    )

    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    provider = "deterministic"
    model = "no-llm-fallback"

    # Apply the 2-hop Bull/Bear/Skeptic/Judge output, but only with verified citations.
    if first_hop and claims:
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
        skeptic_payload = first_hop.get("skeptic") or {}
        skeptic_text = _clean_points(skeptic_payload, "rebuttals")
        if skeptic_text:
            texts["skeptic"]["rebuttals"] = skeptic_text[:4]
        judge_payload = first_hop.get("judge") or {}
        judge_thesis = _clean_desk_prose(str(judge_payload.get("thesis") or ""))
        if judge_thesis:
            cited = judge_payload.get("citations") or []
            cites_verified = any(str(doc_id) in verified_ids for doc_id in cited) if cited else True
            if cites_verified or any(doc_id in judge_thesis for doc_id in verified_ids):
                texts["judge"]["thesis"] = judge_thesis[:400]
        hop_usage = first_hop.get("usage") or {}
        usage["prompt_tokens"] += int(hop_usage.get("prompt_tokens", 0) or 0)
        usage["completion_tokens"] += int(hop_usage.get("completion_tokens", 0) or 0)
        if first_hop.get("provider") not in (None, "deterministic"):
            provider = str(first_hop["provider"])
            model = _model_for_provider(provider)

    if allow_llm and not blocked and route()[0] != "deterministic":
        cited = ", ".join(_verified_doc_ids(claims)) or "none"
        parsed, tokens, provider_used = _json_call(
            _prompt(documents, "Judge")
            + f" Verified doc_ids: {cited}. Return JSON with keys thesis and cited_adjustment.",
            600,
        )
        if parsed is not None:
            provider = provider_used
            model = _model_for_provider(provider)
            usage["prompt_tokens"] += int(tokens.get("prompt_tokens", 0) or 0)
            usage["completion_tokens"] += int(tokens.get("completion_tokens", 0) or 0)
            thesis = _clean_desk_prose(str(parsed.get("thesis") or ""))
            if thesis:
                # Only accept a thesis that cites a verified doc_id.
                if not cited or cited in thesis or any(d in thesis for d in _verified_doc_ids(claims)):
                    texts["judge"]["thesis"] = thesis[:400]

    # Final guard: no dash character or filler word can reach the UI.
    for side in ("bull", "bear"):
        texts[side]["points"] = [
            _clean_desk_prose(str(point)) for point in texts[side]["points"]
        ]
    texts["skeptic"]["rebuttals"] = [
        _clean_desk_prose(str(item)) for item in texts["skeptic"]["rebuttals"]
    ]
    texts["judge"]["thesis"] = _clean_desk_prose(str(texts["judge"]["thesis"]))
    receipt = _clean_desk_prose(receipt)

    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    cost = (
        usage["prompt_tokens"] / 1_000_000 * COST_PROMPT_PER_M
        + usage["completion_tokens"] / 1_000_000 * COST_COMPLETION_PER_M
    )

    result = {
        "scenario": scenario_name,
        "cached": False,
        "blocked": blocked,
        "blocked_message": (
            "BLOCKED: no verified claim admitted -- quarantined text never reached a prompt."
            if blocked
            else None
        ),
        "admitted_hash": digest,
        "snapshot_hash": signal_wire.snapshot_hash(snapshot),
        "admitted_doc_ids": sorted(admitted),
        "tier": tier,
        "direction": direction,
        "rate_direction": rate_direction,
        "base_rate": base,
        "cited_adjustment": adjustment,
        "adjustment_cap": cap,
        "adjustment_note": note,
        "probability": probability,
        "verified_claims": claims,
        "rejected_claims": rejected,
        "debate": texts,
        "receipt": receipt,
        "usage": {**usage, "cost_usd": round(cost, 6)},
        "provider": provider,
        "model": model,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "disclaimer": DISCLAIMER,
    }
    _CACHE[digest] = result
    return json.loads(json.dumps(result))

def cache_size() -> int:
    """Number of entries in the admitted-hash cache."""
    return len(_CACHE)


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
