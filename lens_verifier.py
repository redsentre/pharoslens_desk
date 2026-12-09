"""lens_verifier.py -- deterministic verifier for LLM claims.

Runs in pure Python after the LLM and before any UI rendering or portfolio
allocation. It accepts a claim only when all of these hold:
  1. The doc_id exists and is not quarantined.
  2. exact_quote is at least 12 characters long, so a short token such as
     "25" cannot match inside "250".
  3. exact_quote is a verbatim substring of the unwrapped clean text.
  4. Every number in the claim matches a number in the quote or in the live
     snapshot, within a 1% relative tolerance (strictly inside the band).

Failed claims are dropped and the exact reason is recorded in the audit trace.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

NUMERIC_TOLERANCE = 0.01  # 1%, strict: a 1.01% drift is rejected
MIN_QUOTE_CHARS = 12  # shorter quotes are too ambiguous to check

# Matches <doc_ab12 id="x"> and </doc_ab12>. Nonce is hex from beacon_guard.
SPOTLIGHT_TAG_RE = re.compile(r"</?doc_[A-Za-z0-9]+(?:\s+[^<>]*)?/?>")
# A number token, with an optional unit suffix that is consumed but not
# converted: '6.75%', '25 bps', '12.5 per cent'. The look-behind and the
# trailing digit guard stop matches inside words such as 'HDFC250'.
NUMBER_RE = re.compile(
    r"(?<![\w.])[-+]?(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?!\d)"
    r"(?:\s*(?P<unit>%|percent|per\s+cent|bps|bp|basis\s+points?))?",
    re.IGNORECASE,
)

BPS_UNITS = frozenset({"bps", "bp", "basis point", "basis points", "basis pts"})
PCT_UNITS = frozenset({"%", "percent", "per cent"})


def strip_spotlight_tags(text: str) -> str:
    """Remove spotlight delimiter tags, leaving the inner text."""
    return SPOTLIGHT_TAG_RE.sub("", text or "")


def unwrap_document(text: str) -> str:
    """Alias used by callers: unwrapped clean text for verbatim comparison."""
    return strip_spotlight_tags(text)


def _clean_unit(unit: str | None) -> str:
    return re.sub(r"\s+", " ", (unit or "").strip().lower())


def extract_numbers(text: str) -> list[float]:
    """Return every numeric token in the text as a float, plus unit forms.

    A basis-point value also yields its percent form (25 bps -> 0.25), and a
    percent value also yields its basis-point form (0.25% -> 25.0), so the
    same figure matches whichever unit the claim uses.
    """
    values: list[float] = []
    for match in NUMBER_RE.finditer(text or ""):
        try:
            value = float(match.group("num").replace(",", ""))
        except ValueError:
            continue
        values.append(value)
        unit = _clean_unit(match.group("unit"))
        if unit in BPS_UNITS:
            values.append(value / 100.0)
        elif unit in PCT_UNITS:
            values.append(value * 100.0)
    return values


def numbers_match(value: float, reference: float, tolerance: float = NUMERIC_TOLERANCE) -> bool:
    """True when value is inside the relative tolerance of reference."""
    if value == reference:
        return True
    if reference == 0:
        return abs(value) < tolerance
    return abs(value - reference) < tolerance * abs(reference)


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

    # Verify against unwrapped clean text, never the spotlight-wrapped form.
    clean_text = unwrap_document(str(doc.get("clean_text") or ""))
    exact_quote = str(claim.get("exact_quote") or "").strip()
    if not exact_quote:
        return False, "missing exact_quote"
    if len(exact_quote) < MIN_QUOTE_CHARS:
        return False, (
            f"exact_quote is shorter than {MIN_QUOTE_CHARS} characters; "
            "too ambiguous for a verbatim check"
        )
    if exact_quote not in clean_text:
        return False, "exact_quote is not a verbatim substring of clean_text"

    claim_text = str(claim.get("claim") or "")
    numbers = extract_numbers(claim_text)
    cited = claim.get("cited_number")
    if cited is not None:
        try:
            numbers.append(float(cited))
        except (TypeError, ValueError):
            return False, f"cited_number '{cited}' is not numeric"

    references = extract_numbers(exact_quote) + [float(v) for v in snapshot_numbers]
    for number in numbers:
        if not any(numbers_match(number, ref) for ref in references):
            return False, (
                f"number {number:g} in claim has no match within 1% "
                "in exact_quote or live snapshot"
            )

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
