"""WCAG 2.1 AA checks on ui/console.html plus the visual and copy rules."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

CONSOLE = Path(__file__).resolve().parent.parent / "ui" / "console.html"

FORBIDDEN_TEXT = (
    "\u2014",  # em dash
    "\u2013",  # en dash
    "Inter",
    "Geist",
    "Space Grotesk",
    "backdrop-filter",
    "box-shadow",
    "linear-gradient",
    "radial-gradient",
    "border-left",
    "transform:",
    "\U0001f600",  # emoji sample below
)


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.labels: list[str] = []
        self.buttons: list[dict[str, str]] = []
        self.landmarks: set[str] = set()
        self.tables: int = 0
        self.captions: int = 0
        self.scope_cols: int = 0
        self.live_regions: int = 0
        self.headings: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        data = {key: (value or "") for key, value in attrs}
        if "id" in data:
            self.ids.add(data["id"])
        if tag == "label":
            self.labels.append(data.get("for", ""))
        if tag == "button":
            self.buttons.append(data)
        if tag in {"header", "nav", "main", "footer", "section"}:
            self.landmarks.add(tag)
        if tag == "table":
            self.tables += 1
        if tag == "caption":
            self.captions += 1
        if tag == "th" and data.get("scope") == "col":
            self.scope_cols += 1
        if data.get("aria-live") == "polite":
            self.live_regions += 1


def _text() -> str:
    return CONSOLE.read_text(encoding="utf-8")


def _flatten() -> str:
    return " ".join(_text().split())


def test_console_exists_and_declares_language():
    text = _text()
    assert text.startswith("<!DOCTYPE html>")
    assert '<html lang="en">' in text


def test_skip_link_and_landmarks():
    text = _text()
    assert '<a href="#main-content" class="skip-link">Skip to main content</a>' in text
    assert '<header role="banner">' in text
    assert '<main id="main-content"' in text
    assert '<footer role="contentinfo">' in text
    assert 'aria-label="Shock scenario presets"' in text
    assert "aria-labelledby=" in text


def test_every_label_points_at_a_real_control():
    parser = _Collector()
    parser.feed(_text())
    assert parser.labels, "no <label> elements found"
    for target in parser.labels:
        assert target, "a <label> has no for attribute"
        assert target in parser.ids, f"label for={target} has no matching id"


def test_every_button_has_an_accessible_name():
    parser = _Collector()
    parser.feed(_text())
    assert parser.buttons
    for button in parser.buttons:
        name = button.get("aria-label", "") or button.get("title", "")
        assert name, f"button without aria-label: {button}"


def test_aria_live_alert_and_status_regions():
    text = _text()
    assert 'aria-live="polite"' in text
    assert 'role="alert"' in text
    assert 'role="status"' in text


def test_tables_have_captions_and_scoped_headers():
    parser = _Collector()
    parser.feed(_text())
    assert parser.tables >= 4
    assert parser.captions == parser.tables
    assert parser.scope_cols >= 15


def test_institutional_palette_and_focus_ring():
    text = _text()
    assert "--paper: #f5f4f0" in text
    assert "--panel: #ebe9e3" in text
    assert "--ink: #141413" in text
    assert "--rule: #c8c5bc" in text
    assert "3px solid var(--focus)" in text or "3px solid #1d4ed8" in text
    assert "--focus: #1d4ed8" in text
    assert ":focus-visible" in text
    assert "border-radius: 0" in text


def test_typefaces_and_no_ai_default_fonts():
    text = _text()
    assert "IBM+Plex+Sans" in text
    assert "JetBrains+Mono" in text
    assert "system-ui, -apple-system, sans-serif" in text
    assert "ui-monospace, monospace" in text
    for banned in ("Inter", "Geist", "Space Grotesk"):
        assert banned not in text


def test_touch_targets_base_font_and_reduced_motion():
    text = _text()
    assert "min-height: 44px" in text
    assert re.search(r"html\s*\{[^}]*font-size:\s*16px", text)
    assert "prefers-reduced-motion" in text
    assert "animation: none" in text


def test_no_visual_ai_tells():
    text = _text()
    assert "background: #ffffff" not in text
    assert "box-shadow" not in text
    assert "backdrop-filter" not in text
    assert "border-left" not in text
    assert "background: linear-gradient" not in text
    assert not re.search(r"(?:^|[;\s])transform:", text), "hover transform found"
    assert "border-radius: 999px" not in text


def test_no_emoji_or_em_dash_in_copy():
    text = _text()
    assert "\u2014" not in text
    assert "\u2013" not in text
    emoji = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
    assert not emoji.search(text), "emoji found in console"


def test_skeleton_loaders_exist():
    text = _text()
    assert "skeleton-line" in text
    assert "@keyframes skeleton-fade" in text
    assert 'id="results-skeleton"' in text


def test_terms_and_privacy_in_footer():
    flat = _flatten()
    assert "Terms of Use" in flat
    assert "Privacy and Data Disclosure" in flat
    assert "Yahoo Finance" in flat
    assert "RBI" in flat and "SEBI" in flat and "BSE" in flat and "NSE" in flat
    assert "Gemini" in flat and "Groq" in flat
    assert "paper trading" in flat.lower()


def test_disclaimer_is_persistent():
    flat = _flatten()
    assert "not SEBI-registered investment advice" in flat
    assert "Paper trading" in flat
    assert "simulation" in flat
