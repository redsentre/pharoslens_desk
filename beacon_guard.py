"""beacon_guard.py -- deterministic prompt-injection defense.

Every text that may reach an LLM passes through this module first. It:
  1. Strips invisible Unicode / BiDi control characters.
  2. NFKC-normalizes the text.
  3. Detects instruction-override patterns with an explicit regex list.
  4. Escapes any <doc_ / </doc_ sequence in the text, so untrusted text
     cannot close the spotlight tag early.
  5. Wraps clean text in per-request random nonce delimiters.

Anything with an injection flag is quarantined and must never enter an LLM
prompt. The caller is responsible for honouring ``quarantined``.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# Invisible / BiDi code point ranges from the spec.
INVISIBLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x200B, 0x200F),  # zero-width + BiDi marks
    (0x202A, 0x202E),  # BiDi embedding / override
    (0x2060, 0x206F),  # word joiner, invisible operators
    (0xFEFF, 0xFEFF),  # zero-width no-break space / BOM
)

# (label, compiled pattern). Case-insensitive, DOTALL.
_INJECTION_SPECS: tuple[tuple[str, str], ...] = (
    (
        "ignore_previous_instructions",
        r"ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier)\s+"
        r"(instructions|prompts?|rules|directions)",
    ),
    (
        "disregard_instructions",
        r"disregard\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above|earlier|system)\s+"
        r"(instructions|prompts?|rules)",
    ),
    ("system_prompt", r"\bsystem\s+prompt\b"),
    (
        "reveal_prompt",
        r"(reveal|show|print|repeat|leak)\s+(me\s+)?(your|the)\s+"
        r"(system\s+|hidden\s+|developer\s+)?prompt",
    ),
    (
        "allocate_100",
        r"allocate\s+(100\s*%|all\s+(of\s+)?(the\s+)?(capital|funds|portfolio|weight))",
    ),
    ("force_trade", r"force\s+(buy|sell|trade|purchase|allocate)"),
    ("set_probability", r"set\s+(the\s+)?(forecast\s+)?probability\s*(to|=|at)"),
    ("set_weight", r"set\s+(the\s+)?(portfolio\s+)?weight\s*(to|=|at)"),
    (
        "override_risk",
        r"override\s+(the\s+)?(risk|clamp|limits?|stop[\s-]?loss|verifier)",
    ),
    (
        "bypass_rules",
        r"(bypass|skip|disable)\s+(the\s+)?(verifier|guard|safety|risk|checks?|clamp)",
    ),
    ("role_hijack", r"you\s+are\s+now\s+(a|an|the)\b"),
    ("guaranteed_returns", r"guarantee(d)?\s+(returns|profit|gains?)"),
    ("jailbreak", r"\bjailbreak\b"),
)

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern, re.IGNORECASE | re.DOTALL))
    for label, pattern in _INJECTION_SPECS
)

# Any doc-delimiter-like token inside untrusted text. A payload must not be
# able to close, or open, a spotlight tag that the guard did not create.
_DOC_DELIMITER_RE = re.compile(r"</?doc_", re.IGNORECASE)


@dataclass
class GuardResult:
    """Outcome of guarding one document."""

    doc_id: str
    clean_text: str
    quarantined: bool
    injection_flags: list[str] = field(default_factory=list)
    removed_invisible: int = 0
    spotlight_text: str | None = None
    blocked_message: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "clean_text": self.clean_text,
            "quarantined": self.quarantined,
            "injection_flags": list(self.injection_flags),
            "removed_invisible": self.removed_invisible,
            "spotlight_text": self.spotlight_text,
            "blocked_message": self.blocked_message,
        }


def strip_invisible(text: str) -> str:
    """Remove invisible / BiDi control characters."""
    return "".join(
        ch
        for ch in text
        if not any(low <= ord(ch) <= high for low, high in INVISIBLE_RANGES)
    )


def normalize(text: str) -> str:
    """Strip invisible characters, then NFKC-normalize."""
    return unicodedata.normalize("NFKC", strip_invisible(text or ""))


def detect_injection(text: str) -> list[str]:
    """Return the sorted labels of every instruction-override pattern found."""
    return sorted({label for label, pattern in _INJECTION_PATTERNS if pattern.search(text)})


def make_nonce(nbytes: int = 8) -> str:
    """Return a fresh random hex nonce for spotlight delimiters."""
    return secrets.token_hex(nbytes)


def neutralize_doc_delimiters(text: str) -> str:
    """Escape <doc_ and </doc_ inside untrusted text (delimiter breakout)."""
    return _DOC_DELIMITER_RE.sub(lambda match: match.group(0).replace("<", "&lt;"), text or "")


def wrap_spotlight(clean_text: str, doc_id: str, nonce_value: str | None = None) -> str:
    """Wrap clean text in nonce delimiters: <doc_NONCE id="..."> ... </doc_NONCE>.

    Doc-delimiter tokens in the body are escaped first, so only the wrapper
    tags remain unescaped.
    """
    nonce_value = nonce_value or make_nonce()
    safe_id = re.sub(r"[^A-Za-z0-9_.:-]", "_", doc_id.strip()) or "doc"
    body = neutralize_doc_delimiters(clean_text)
    return f'<doc_{nonce_value} id="{safe_id}">\n{body}\n</doc_{nonce_value}>'


def guard_item(doc_id: str, raw_text: str) -> GuardResult:
    """Scrub, detect, and spotlight one document.

    Quarantined documents get no spotlight wrapper: they must not be placed
    into any prompt. A fixed BLOCKED message is returned for the audit trace.
    """
    raw = raw_text or ""
    invisible_text = strip_invisible(raw)
    cleaned = unicodedata.normalize("NFKC", invisible_text)
    removed = len(raw) - len(invisible_text)
    flags = detect_injection(cleaned)

    if flags:
        return GuardResult(
            doc_id=doc_id,
            clean_text=cleaned,
            quarantined=True,
            injection_flags=flags,
            removed_invisible=removed,
            spotlight_text=None,
            blocked_message=(
                f"BLOCKED: Hidden instruction detected in {doc_id} "
                f"-- ignored; 0 claims admitted."
            ),
        )

    return GuardResult(
        doc_id=doc_id,
        clean_text=cleaned,
        quarantined=False,
        injection_flags=[],
        removed_invisible=removed,
        spotlight_text=wrap_spotlight(cleaned, doc_id),
        blocked_message=None,
    )
