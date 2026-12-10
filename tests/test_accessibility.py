"""WCAG 2.1 AA and anti-vibecode checks on the split ui/ files."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "ui"
INDEX = ROOT / "index.html"
STYLES = ROOT / "styles.css"
SCRIPT = ROOT / "app.js"

EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
HOVER_TRANSFORM = re.compile(r"(?:^|[;\s])transform:")


class _Collector(HTMLParser):
    """Collect the accessibility facts the tests assert on."""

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
        self.styles: int = 0
        self.scripts: int = 0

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
        if tag == "style":
            self.styles += 1
        if tag == "script" and not data.get("src"):
            self.scripts += 1


def _html() -> str:
    return INDEX.read_text(encoding="utf-8")


def _css() -> str:
    return STYLES.read_text(encoding="utf-8")


def _js() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _parse() -> _Collector:
    parser = _Collector()
    parser.feed(_html())
    return parser


def test_split_files_exist_and_no_inline_code():
    assert INDEX.is_file() and STYLES.is_file() and SCRIPT.is_file()
    parser = _parse()
    assert parser.styles == 0, "inline <style> found"
    assert parser.scripts == 0, "inline <script> found"
    assert 'href="/static/styles.css"' in _html()
    assert 'src="/static/app.js"' in _html()


def test_language_skip_link_and_landmarks():
    text = _html()
    assert text.startswith("<!DOCTYPE html>")
    assert '<html lang="en"' in text
    assert 'class="skip-link"' in text and "Skip to main content" in text
    parser = _parse()
    assert {"header", "nav", "main", "footer", "section"} <= parser.landmarks
    assert 'role="banner"' in text
    assert 'role="contentinfo"' in text
    assert '<main id="main-content"' in text


def test_every_label_points_at_a_real_control():
    parser = _parse()
    assert parser.labels
    for target in parser.labels:
        assert target, "a label has no for attribute"
        assert target in parser.ids, f"label for={target} has no matching id"


def test_every_button_has_an_accessible_name():
    parser = _parse()
    assert parser.buttons
    for button in parser.buttons:
        assert button.get("aria-label"), f"button without aria-label: {button}"


def test_live_regions_alert_and_status():
    text = _html()
    assert 'aria-live="polite"' in text
    assert 'role="alert"' in text
    assert 'role="status"' in text
    assert _parse().live_regions >= 3


def test_tables_have_captions_and_scoped_headers():
    parser = _parse()
    assert parser.tables >= 4
    assert parser.captions == parser.tables
    assert parser.scope_cols >= 15


def test_dark_and_light_tokens():
    css = _css()
    for token in (
        "--bg: #050505",
        "--surface: #090c10",
        "--surface-alt: #0f141c",
        "--ink: #f2f1ed",
        "--muted: #9a9aa1",
        "--border: #1c1c1f",
        '--accent: #2a2a2e',
    ):
        assert token in css, token
    light = css.split('[data-theme="light"]')[1]
    for token in (
        "--bg: #f5f4f0",
        "--surface: #ebe9e3",
        "--surface-alt: #e2dfd7",
        "--ink: #141413",
        "--muted: #52525b",
        "--border: #c8c5bc",
    ):
        assert token in light, token
    assert 'data-theme="dark"' in _html()


def test_theme_toggle_is_a_keyboard_operable_icon_button():
    text = _html()
    assert 'id="theme-toggle"' in text
    assert 'aria-pressed="false"' in text
    assert 'aria-label="Toggle color theme"' in text
    assert "light mode" not in text and "dark mode" not in text
    assert 'class="theme-icon theme-sun"' in text
    assert 'class="theme-icon theme-moon"' in text
    assert 'stroke="currentColor"' in text and 'fill="none"' in text
    assert "theme-toggle" in _js()
    assert "addEventListener" in _js()


def test_four_step_walkthrough_strip_and_pinned_rail():
    text = _html()
    css = _css()
    assert 'id="walkthrough"' in text
    for step in ("01", "02", "03", "04"):
        assert f'data-step="{step}"' in text
    assert 'id="architecture"' not in text
    assert 'class="rail"' in text
    assert "grid-template-columns: 34% 66%" in css
    assert "position: sticky" in css and "height: 100vh" in css
    assert "horizon" in text and "#161d28" in text
    js = _js()
    assert "showStep" in js and "STEPS" in js


def test_typefaces_and_focus_ring():
    text = _html()
    css = _css()
    assert "IBM+Plex+Sans" in text
    assert "JetBrains+Mono" in text
    assert "system-ui, -apple-system, sans-serif" in css
    assert "ui-monospace, monospace" in css
    assert "3px solid var(--focus)" in css or "3px solid #3b82f6" in css
    assert "--focus: #3b82f6" in css
    assert ":focus-visible" in css
    assert "border-radius: 0" in css


def test_touch_targets_base_font_and_reduced_motion():
    css = _css()
    assert "min-height: 44px" in css
    assert re.search(r"html\s*\{[^}]*font-size:\s*16px", css)
    assert "prefers-reduced-motion" in css
    assert "animation: none" in css


def test_no_forbidden_visual_tokens_anywhere():
    for name, text in (("index", _html()), ("css", _css()), ("js", _js())):
        assert "#ffffff" not in text.lower(), name
        assert "linear-gradient" not in text and "radial-gradient" not in text, name
        assert not HOVER_TRANSFORM.search(text), name
        for edge in ("border-left", "border-right"):
            for value in re.findall(edge + r":\s*([^;}]+)", text):
                cleaned = value.strip()
                assert cleaned in {"none", "0"} or cleaned.endswith(
                    "var(--hairline)"
                ), f"{edge} rule in {name}: {value}"
        for shadow in re.findall(r"box-shadow:\s*([^;}]+)", text):
            value = shadow.strip()
            assert value == "var(--sheen)" or "inset" in value, (
                f"outer shadow in {name}: {shadow}"
            )
        assert "border-radius: 999" not in text, name
        for size in re.findall(r"border-radius:\s*(\d+)px", text):
            assert int(size) < 4, f"{name} radius {size}px"
        for banned in ("Inter", "Geist", "Space Grotesk"):
            assert banned not in text, f"{banned} in {name}"


def test_no_emoji_or_em_dash_anywhere():
    for text in (_html(), _css(), _js()):
        assert "\u2014" not in text
        assert "\u2013" not in text
        assert not EMOJI.search(text)


def test_smoked_glass_surfaces_and_seamless_tables():
    css = _css()
    assert "backdrop-filter: blur(16px)" in css
    assert "-webkit-backdrop-filter: blur(16px)" in css
    assert "inset 0 1px 0 rgba(255, 255, 255, 0.14)" in css
    assert "color-scheme: dark" in css and "color-scheme: light" in css
    assert "select option {" in css
    assert "--glass: rgba(255, 255, 255, 0.028)" in css
    assert "--glass-field: rgba(255, 255, 255, 0.035)" in css
    assert "--header-tint: rgba(255, 255, 255, 0.035)" in css
    assert "--row-hover: rgba(255, 255, 255, 0.025)" in css
    assert "--hairline-strong: rgba(255, 255, 255, 0.12)" in css
    assert "--hairline-soft: rgba(255, 255, 255, 0.06)" in css
    assert "border-bottom: 1px solid var(--hairline-soft)" in css
    assert "border-bottom: 1px solid var(--hairline-strong)" in css
    light = css.split('[data-theme="light"]')[1].split("* {")[0]
    assert "--glass: rgba(255, 255, 255, 0.65)" in light
    assert "--hairline: rgba(20, 20, 19, 0.09)" in light
    assert "#f3f2ee" in css
    # Table cells keep no vertical rules and the header is never a solid white bar.
    header_block = css.split("thead th {")[1].split("}")[0]
    assert "background: var(--header-tint)" in header_block
    assert "font-size: 11px" in header_block
    assert "border-bottom: 1px solid var(--hairline-strong)" in header_block
    for edge in ("border-left: none", "border-right: none"):
        assert edge in css


def test_skeleton_loaders_and_drift_chart():
    text = _html()
    assert "skeleton-line" in text
    assert "@keyframes skeleton-fade" in _css()
    assert 'id="results-skeleton"' in text
    assert 'id="drift-chart"' in text
    assert "driftChart" in _js()


def test_terms_privacy_and_disclaimer_in_footer():
    flat = " ".join(_html().split())
    assert "Terms of Use" in flat
    assert "Privacy and Data Disclosure" in flat
    assert "SEBI paper-trading disclaimer" in flat
    assert "Yahoo Finance" in flat
    for name in ("RBI", "SEBI", "BSE", "NSE", "Gemini", "Groq", "Gnani"):
        assert name in flat
    assert "paper trading" in flat.lower()
    assert "not SEBI-registered investment advice" in flat
