"""lens_verifier.py -- deterministic verifier for LLM claims.

Runs in pure Python after the LLM and before any UI rendering or portfolio
allocation. It accepts a claim only when all of these hold:
  1. The doc_id exists and is not quarantined.
  2. exact_quote is at least 12 characters long, so a short token such as
     "25" cannot match inside "250".
  3. exact_quote is a verbatim substring of the unwrapped clean text after
     whitespace and curly-quote normalization, with digit-boundary checks.
  4. Every number in the claim matches a number in the quote or in the live
     snapshot, within a 1% relative tolerance (strictly inside the band),
     and the units are compatible (bps vs % is cross-normalized, not ignored).
  5. The direction is consistent: hike/raise vs cut/reduce cannot be swapped.

Failed claims are dropped and the exact reason is recorded in the audit trace.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable, Sequence

NUMERIC_TOLERANCE = 0.01  # 1%, strict: a 1.01% drift is rejected
MIN_QUOTE_CHARS = 12  # shorter quotes are too ambiguous to check

# Matches <doc_ab12 id="x"> and </doc_ab12>. Nonce is hex from beacon_guard.
SPOTLIGHT_TAG_RE = re.compile(r"</?doc_[A-Za-z0-9]+(?:\s+[^<>]*)?/?>")

# Indian Lakh/Crore grouping is tried before Western grouping, so
# "1,25,000" is one number and the inner "25,000" is not a second match.
NUMBER_RE = re.compile(
    r"(?<![\w.,])[-+]?"
    r"(?P<num>\d{1,2}(?:,\d{2})+,\d{3}|\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
    r"(?![\d,])"
    r"(?:\s*(?P<unit>%|percent(?:age)?\s*points?|percentage\s*points?|per\s+cent"
    r"|bps|bp|basis\s+points?|pp|lakh|lakhs?|crores?|million|billion))?",
    re.IGNORECASE,
)

BPS_UNITS = frozenset({"bps", "bp", "basis point", "basis points", "basis pts"})
PCT_UNITS = frozenset({"%"})
PP_UNITS = frozenset(
    {"pp", "percentage point", "percentage points", "percent point", "percent points"}
)

# Amount scaling words normalize to a canonical scaled_amount kind.
SCALE_FACTORS: dict[str, float] = {
    "lakh": 1e5,
    "lakhs": 1e5,
    "crore": 1e7,
    "crores": 1e7,
    "million": 1e6,
    "billion": 1e9,
}

UP_WORDS = re.compile(
    r"\b(hike[ds]?|hiking|raise[ds]?|raising|increase[ds]?|increasing|"
    r"tighten(?:ed|s|ing)?|higher|up|upward)\b",
    re.IGNORECASE,
)
DOWN_WORDS = re.compile(
    r"\b(cut[s]?|cutting|reduce[ds]?|reducing|slash(?:ed|es|ing)?|"
    r"decrease[ds]?|decreasing|lower(?:ed|s|ing)?|ease[ds]?|easing|"
    r"loosen(?:ed|s|ing)?|down|downward)\b",
    re.IGNORECASE,
)

_CURLY = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
    }
)


def strip_spotlight_tags(text: str) -> str:
    """Remove spotlight delimiter tags, leaving the inner text."""
    return SPOTLIGHT_TAG_RE.sub("", text or "")


def unwrap_document(text: str) -> str:
    """Alias used by callers: unwrapped clean text for verbatim comparison."""
    return strip_spotlight_tags(text)


def normalize_text(text: str) -> str:
    """NFKC, straight quotes, collapsed whitespace."""
    normalized = unicodedata.normalize("NFKC", (text or "").translate(_CURLY))
    return re.sub(r"\s+", " ", normalized).strip()


def _clean_unit(unit: str | None) -> str:
    return re.sub(r"\s+", " ", (unit or "").strip().lower())


def _unit_family(unit: str | None) -> str:
    cleaned = _clean_unit(unit)
    if cleaned in BPS_UNITS:
        return "BPS"
    if cleaned in PCT_UNITS:
        return "PCT"
    if cleaned in PP_UNITS:
        return "PP"
    if cleaned in SCALE_FACTORS:
        return "SCALED"
    return "NONE"


def scale_factor(unit: str | None) -> float:
    """Amount scale for a unit word (1.0 when the unit has no scale)."""
    return float(SCALE_FACTORS.get(_clean_unit(unit), 1.0))


def number_tokens(text: str) -> list[tuple[float, str]]:
    """Return (value, unit family) for each numeric token in the text."""
    tokens: list[tuple[float, str]] = []
    for match in NUMBER_RE.finditer(text or ""):
        try:
            value = float(match.group("num").replace(",", ""))
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        family = _unit_family(match.group("unit"))
        if family == "SCALED":
            value = value * scale_factor(match.group("unit"))
        tokens.append((value, family))
    return tokens


def extract_numbers(text: str) -> list[float]:
    """Return every numeric token in the text as a float, plus unit forms.

    A basis-point value also yields its percent form (25 bps -> 0.25), and a
    percent value also yields its basis-point form (0.25% -> 25.0), so the
    same figure matches whichever unit the claim uses.
    """
    values: list[float] = []
    for value, family in number_tokens(text):
        values.append(value)
        if family == "BPS":
            values.append(value / 100.0)
        elif family in {"PCT", "PP"}:
            values.append(value * 100.0)
        elif family == "SCALED":
            values.append(value)
            for factor in (1e5, 1e6, 1e7, 1e9):
                values.append(value / factor)
    return values


def numbers_match(
    value: float, reference: float, tolerance: float = NUMERIC_TOLERANCE
) -> bool:
    """True when value is inside the relative tolerance of reference."""
    if not (math.isfinite(value) and math.isfinite(reference)):
        return False
    if value == reference:
        return True
    if reference == 0:
        return abs(value) < tolerance
    return abs(value - reference) < tolerance * abs(reference)


def _values_match(claim_value: float, claim_unit: str, ref_value: float, ref_unit: str) -> bool:
    """Compare two figures only when their units are compatible."""
    if claim_unit == "BPS" and ref_unit == "PCT":
        return numbers_match(claim_value / 100.0, ref_value)
    if claim_unit == "PCT" and ref_unit == "BPS":
        return numbers_match(claim_value * 100.0, ref_value)
    if claim_unit == ref_unit:
        return numbers_match(claim_value, ref_value)
    if claim_unit == "NONE" and ref_unit == "SCALED":
        return any(
            numbers_match(claim_value, ref_value / factor)
            for factor in (1.0, 1e5, 1e6, 1e7, 1e9)
        )
    if claim_unit == "SCALED" and ref_unit == "NONE":
        return numbers_match(claim_value, ref_value)
    if claim_unit == "SCALED" or ref_unit == "SCALED":
        return claim_unit == ref_unit and numbers_match(claim_value, ref_value)
    if "NONE" in (claim_unit, ref_unit):
        return (
            numbers_match(claim_value, ref_value)
            or numbers_match(claim_value / 100.0, ref_value)
            or numbers_match(claim_value, ref_value / 100.0)
        )
    # PP against PCT is one-for-one; anything else is a unit mismatch.
    return claim_unit == "PP" and ref_unit == "PCT" and numbers_match(claim_value, ref_value)


def direction_of(text: str) -> set[str]:
    """Return the set of direction words present: {'up'}, {'down'}, both or {}."""
    found: set[str] = set()
    if UP_WORDS.search(text or ""):
        found.add("up")
    if DOWN_WORDS.search(text or ""):
        found.add("down")
    return found


def _digit_boundary_ok(quote: str, haystack: str) -> bool:
    """Reject a quote that starts or ends inside a longer number."""
    index = haystack.find(quote)
    if index < 0:
        return True
    if quote[:1].isdigit() and index > 0 and haystack[index - 1].isdigit():
        return False
    end = index + len(quote)
    if quote[-1:].isdigit() and end < len(haystack) and haystack[end].isdigit():
        return False
    return True


def _check_quote(
    claim: dict[str, Any], doc: dict[str, Any]
) -> tuple[str | None, str | None, str | None]:
    """Return (clean_text, exact_quote, rejection_reason)."""
    clean_text = normalize_text(unwrap_document(str(doc.get("clean_text") or "")))
    exact_quote = normalize_text(str(claim.get("exact_quote") or ""))
    if not exact_quote:
        return None, None, "missing exact_quote"
    if len(exact_quote) < MIN_QUOTE_CHARS:
        return None, None, (
            f"exact_quote is shorter than {MIN_QUOTE_CHARS} characters; "
            "too ambiguous for a verbatim check"
        )
    if exact_quote not in clean_text:
        return None, None, "exact_quote is not a verbatim substring of clean_text"
    if not _digit_boundary_ok(exact_quote, clean_text):
        return None, None, "exact_quote starts or ends inside a longer number"
    return clean_text, exact_quote, None


def _check_direction(claim_text: str, exact_quote: str) -> str | None:
    """Reject a claim that swaps hike and cut. Returns a reason or None."""
    claim_direction = direction_of(claim_text)
    quote_direction = direction_of(exact_quote)
    if claim_direction and quote_direction and not (claim_direction & quote_direction):
        return (
            "direction mismatch: claim says "
            f"{'/'.join(sorted(claim_direction))} but quote says "
            f"{'/'.join(sorted(quote_direction))}"
        )
    return None


def _check_numbers(
    claim: dict[str, Any],
    claim_text: str,
    exact_quote: str,
    snapshot_numbers: Sequence[float],
) -> str | None:
    """Reject a claim with an unmatched number. Returns a reason or None."""
    claim_tokens = number_tokens(claim_text)
    cited = claim.get("cited_number")
    if cited is not None:
        try:
            cited_value = float(cited)
        except (TypeError, ValueError):
            return f"cited_number '{cited}' is not numeric"
        if not math.isfinite(cited_value):
            return "cited_number is not a finite number"
        claim_tokens.append((cited_value, "NONE"))
    ref_tokens = number_tokens(exact_quote) + [
        (float(v), "NONE") for v in snapshot_numbers
    ]
    for value, unit in claim_tokens:
        if not any(_values_match(value, unit, ref, ref_unit) for ref, ref_unit in ref_tokens):
            return (
                f"number {value:g} in claim has no match within 1% "
                "in exact_quote or live snapshot"
            )
    return None


def verify_claim(
    claim: dict[str, Any],
    documents: dict[str, dict[str, Any]],
    snapshot_numbers: Sequence[float] = (),
) -> tuple[bool, str | None]:
    """Check one claim. Returns (accepted, rejection_reason)."""
    doc_id = str(claim.get("doc_id") or "").strip()
    if not doc_id:
        return False, "missing doc_id"
    doc = documents.get(doc_id)
    if doc is None:
        return False, f"unknown doc_id '{doc_id}'"
    if doc.get("quarantined"):
        return False, f"doc_id '{doc_id}' is quarantined; claim not admitted"
    _clean, exact_quote, reason = _check_quote(claim, doc)
    if reason:
        return False, reason
    claim_text = str(claim.get("claim") or "")
    reason = _check_direction(claim_text, exact_quote or "")
    if reason:
        return False, reason
    reason = _check_numbers(claim, claim_text, exact_quote or "", snapshot_numbers)
    if reason:
        return False, reason
    return True, None


def verify_claims(
    claims: Iterable[dict[str, Any]],
    documents: dict[str, dict[str, Any]],
    snapshot_numbers: Sequence[float] = (),
) -> dict[str, list[dict[str, Any]]]:
    """Verify a list of claims and return accepted and rejected buckets."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, claim in enumerate(claims):
        ok, reason = verify_claim(claim, documents, snapshot_numbers)
        entry = {
            "index": index,
            "doc_id": claim.get("doc_id"),
            "claim": claim.get("claim"),
            "cited_number": claim.get("cited_number"),
        }
        if ok:
            accepted.append(entry)
        else:
            entry["reason"] = reason
            rejected.append(entry)
    return {
        "accepted": accepted,
        "rejected": rejected,
        "accepted_count": len(accepted),  # type: ignore[dict-item]
        "rejected_count": len(rejected),  # type: ignore[dict-item]
    }
