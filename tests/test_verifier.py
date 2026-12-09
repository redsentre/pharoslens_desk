"""lens_verifier: verbatim, Indian grouping, units, direction, boundaries."""

from __future__ import annotations

import lens_verifier

QUOTE = "The RBI raised the repo rate by 25 bps to 6.75% on 9 December 2026."
DOCS = {"d1": {"clean_text": QUOTE, "quarantined": False}}


def check(quote: str, claim: str, cited=None, docs=None, snapshot=()):
    return lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": quote,
            "claim": claim,
            "cited_number": cited,
        },
        docs if docs is not None else DOCS,
        snapshot,
    )


def test_accepts_verbatim_claim():
    ok, reason = check(QUOTE, QUOTE, 25)
    assert ok is True
    assert reason is None


def test_rejects_fabricated_quote():
    ok, reason = check(
        "The RBI slashed the repo rate by 100 bps.", "The RBI slashed the repo rate."
    )
    assert ok is False
    assert "verbatim" in reason


def test_rejects_unknown_and_quarantined_docs():
    ok, reason = check(QUOTE, QUOTE, 25, docs={})
    assert ok is False and "unknown doc_id" in reason
    ok, reason = check(QUOTE, QUOTE, 25, docs={"d1": {"clean_text": QUOTE, "quarantined": True}})
    assert ok is False and "quarantined" in reason


def test_short_quote_is_rejected():
    ok, reason = check("25", "The RBI raised the repo rate by 250 bps.", 250)
    assert ok is False and "shorter than 12" in reason


def test_one_percent_band_is_strict():
    assert check(QUOTE, "The RBI raised the repo rate to 6.75%", 6.75)[0] is True
    assert check(QUOTE, "The RBI raised the repo rate to 6.8175%", 6.8175)[0] is True
    ok, reason = check(QUOTE, "The RBI raised the repo rate to 6.8182%", 6.8182)
    assert ok is False and "no match within 1%" in reason


def test_bps_and_percent_are_cross_normalized():
    assert check(QUOTE, "The RBI raised the repo rate by 0.25%.", 0.25)[0] is True
    ok, reason = check(QUOTE, "The RBI raised the repo rate by 0.50%.", 0.5)
    assert ok is False and "no match within 1%" in reason


def test_indian_lakh_grouping_is_one_token():
    text = "HDFC Bank reported a fraud of Rs 1,25,000 crore."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, _reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": text,
            "claim": text,
            "cited_number": 125000,
        },
        docs,
    )
    assert ok is True
    assert 125000.0 in lens_verifier.extract_numbers(text)
    assert 25000.0 not in lens_verifier.extract_numbers(text)


def test_western_grouping_and_crore_words():
    text = "SEBI fined the broker Rs 40,000 crore on 9 December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    assert lens_verifier.verify_claim(
        {"doc_id": "d1", "exact_quote": text, "claim": text, "cited_number": 40000},
        docs,
    )[0] is True


def test_direction_mismatch_is_rejected():
    ok, reason = check(QUOTE, "The RBI cut the repo rate by 25 bps.", 25)
    assert ok is False
    assert "direction mismatch" in reason


def test_curly_quotes_and_extra_whitespace_are_normalized():
    text = "The RBI said \u201cthe repo rate is 6.75%\u201d on 9 December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": 'The RBI said "the repo rate is 6.75%" on 9 December 2026.',
            "claim": 'The RBI said "the repo rate is 6.75%".',
            "cited_number": 6.75,
        },
        docs,
    )
    assert ok is True, reason


def test_digit_boundary_blocks_quote_inside_longer_number():
    text = "The RBI raised the repo rate by 1250 bps in December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": "250 bps in December 2026",
            "claim": "The RBI raised the repo rate by 250 bps.",
            "cited_number": 250,
        },
        docs,
    )
    assert ok is False
    assert "verbatim" in reason or "longer number" in reason


def test_spotlight_tags_are_unwrapped():
    wrapped = f'<doc_ab12 id="d1">\n{QUOTE}\n</doc_ab12>'
    docs = {"d1": {"clean_text": wrapped, "quarantined": False}}
    assert check(QUOTE, QUOTE, 25, docs=docs)[0] is True


def test_leading_and_trailing_digit_quotes_are_safe():
    text = "The RBI moved the repo rate to 6.75% from 6.50% in December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, _reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": "6.75% from 6.50%",
            "claim": "The repo rate moved to 6.75% from 6.50%.",
            "cited_number": 6.75,
        },
        docs,
    )
    assert ok is True


def test_non_finite_snapshot_value_does_not_match():
    assert lens_verifier.numbers_match(float("nan"), 25.0) is False
    assert lens_verifier.numbers_match(float("inf"), 25.0) is False


def test_lakh_crore_million_billion_scaling() -> None:
    """Scaled amounts normalize so 5 crore matches 50 million within 1%."""
    assert 5e7 in lens_verifier.extract_numbers("Rs 5 crore")
    assert 50e6 in lens_verifier.extract_numbers("50 million")
    assert lens_verifier.numbers_match(5e7, 50e6) is True
    text = "SEBI fined the broker Rs 5 crore in December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": text,
            "claim": "SEBI fined the broker Rs 50 million in December 2026.",
            "cited_number": 50e6,
        },
        docs,
    )
    assert ok is True, reason


def test_scaled_amount_mismatch_rejected() -> None:
    """A mismatched magnitude in crore must be rejected."""
    text = "SEBI fined the broker Rs 5 crore in December 2026."
    docs = {"d1": {"clean_text": text, "quarantined": False}}
    ok, reason = lens_verifier.verify_claim(
        {
            "doc_id": "d1",
            "exact_quote": text,
            "claim": "SEBI fined the broker Rs 6 crore in December 2026.",
            "cited_number": 6e7,
        },
        docs,
    )
    assert ok is False
    assert "no match within 1%" in reason


def test_lakh_and_billion_scaling() -> None:
    """Lakh and billion words scale by 1e5 and 1e9."""
    assert 200000.0 in lens_verifier.extract_numbers("Rs 2 lakh")
    assert 1e9 in lens_verifier.extract_numbers("Rs 1 billion")
