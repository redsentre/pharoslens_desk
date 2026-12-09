"""lens_verifier.py -- deterministic verifier for LLM claims.

Runs in pure Python after the LLM and before any UI rendering or portfolio
allocation. It accepts a claim only when all of these hold:
  1. The doc_id exists and is not quarantined.
  2. exact_quote is a verbatim substring of the unwrapped clean text.
  3. Every number in the claim matches a number in the quote or in the live
     snapshot, within a 1% relative tolerance.

Failed claims are dropped and the exact reason is recorded in the audit trace.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Sequence

NUMERIC_TOLERANCE = 0.01  # 1%

# Matches <doc_ab12 id="x"> and </doc_ab12>. Nonce is hex from beacon_guard.
SPOTLIGHT_TAG_RE = re.compile(r"</?doc_[A-Za-z0-9]+(?:\s+[^<>]*)?/?>")
NUMBER_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def strip_spotlight_tags(text: str) -> str:
    """Remove spotlight delimiter tags, leaving the inner text."""
    return SPOTLIGHT_TAG_RE.sub("", text or "")


def unwrap_document(text: str) -> str:
    """Alias used by callers: unwrapped clean text for verbatim comparison."""
    return strip_spotlight_tags(text)


def extract_numbers(text: str) -> list[float]:
    """Return every numeric token in the text as a float."""
    values: list[float] = []
    for token in NUMBER_RE.findall(text or ""):
        try:
            values.append(float(token.replace(",", "")))
        except ValueError:
            continue
    return values


def numbers_match(value: float, reference: float, tolerance: float = NUMERIC_TOLERANCE) -> bool:
    """True when value is inside the relative tolerance of reference."""
    if value == reference:
        return True
    if reference == 0:
        return abs(value) <= tolerance
    return abs(value - reference) <= tolerance * abs(reference)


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
