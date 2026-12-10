"""quant_charts.py -- deterministic SVG charts from verified numbers.

Every chart here is pure Python string markup. No LLM is involved, no clock
is read, and the same inputs always produce the same SVG. The browser only
inserts the markup, so the numbers on screen are the clamped pipeline
numbers, not a re-render by JavaScript.
"""

from __future__ import annotations

import html
from typing import Any, Sequence

WIDTH = 760
LEFT = 200
PLOT = 500

FILL_SOFT = 0.22
FILL_MID = 0.45
FILL_STRONG = 0.85


def _fmt(value: float, digits: int = 2) -> str:
    """Format a number without trailing zeros, normalising negative zero."""
    if abs(value) < 10 ** (-digits) / 2:
        value = 0.0
    text = f"{value:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _signed(value: float, digits: int = 2) -> str:
    """Format a number with an explicit plus sign for positive values."""
    return ("+" if value > 0 else "") + _fmt(value, digits)


def _x(pct: float, low: float = 0.0, high: float = 100.0) -> float:
    """Map a percentage into the plot pixel range."""
    if high <= low:
        return LEFT
    return round(LEFT + (pct - low) / (high - low) * PLOT, 2)


def _label(x: float, y: float, text: str, size: int = 13, anchor: str = "start") -> str:
    """One SVG text label."""
    return (
        f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}">'
        f"{html.escape(text)}</text>"
    )


def _bar(x1: float, x2: float, y: float, height: float, opacity: float) -> str:
    """One SVG bar between two pixel x positions."""
    left = min(x1, x2)
    width = max(abs(x2 - x1), 0.5)
    return (
        f'<rect x="{left}" y="{y}" width="{width}" height="{height}" '
        f'fill="currentColor" fill-opacity="{opacity}" />'
    )


def _grid(low: float, high: float, top: float, bottom: float, step: float) -> str:
    """Vertical grid lines with tick labels."""
    parts: list[str] = []
    tick = low
    while tick <= high + 1e-9:
        x = _x(tick, low, high)
        parts.append(
            f'<line x1="{x}" y1="{top}" x2="{x}" y2="{bottom}" '
            f'stroke="currentColor" stroke-opacity="0.16" stroke-width="1" />'
        )
        parts.append(_label(x, bottom + 16, _fmt(tick, 0), 11, "middle"))
        tick += step
    return "".join(parts)


def _forecast_rows(
    baseline: float, raw_delta: float, cap: float, final: float
) -> list[tuple[str, float, float, float, str]]:
    """Rows of (label, start pct, end pct, opacity, value text)."""
    return [
        ("Baseline probability", 0.0, baseline, FILL_SOFT, _fmt(baseline) + "%"),
        (
            "Raw signal delta",
            baseline,
            baseline + raw_delta,
            FILL_MID,
            _signed(raw_delta) + " pp",
        ),
        ("Tier clamp cap", baseline - cap, baseline + cap, 0.12, "+/-" + _fmt(cap) + " pp"),
        ("Final committed forecast", 0.0, final, FILL_STRONG, _fmt(final) + "%"),
    ]


def build_forecast_waterfall_svg(
    baseline_pct: float,
    raw_delta_pp: float,
    cap_pp: float,
    final_pct: float,
) -> str:
    """Horizontal precision waterfall for the clamped forecast."""
    rows = _forecast_rows(
        float(baseline_pct), float(raw_delta_pp), float(cap_pp), float(final_pct)
    )
    top = 44
    row_height = 36
    bottom = top + row_height * len(rows)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {bottom + 40}" '
        f'role="img" aria-labelledby="forecast-svg-title" class="chart-svg">',
        '<title id="forecast-svg-title">Forecast waterfall from baseline to the '
        "committed forecast after the tier clamp</title>",
        _grid(0, 100, top - 10, bottom, 25),
    ]
    for index, (label, start, end, opacity, value) in enumerate(rows):
        y = top + index * row_height
        parts.append(_label(0, y + 15, label, 13))
        parts.append(_bar(_x(start), _x(end), y, 18, opacity))
        parts.append(_label(WIDTH - 4, y + 15, value, 13, "end"))
    parts.append("</svg>")
    return "".join(parts)


def _stress_rows(stress: Sequence[dict[str, Any]]) -> list[tuple[str, float]]:
    """Pull (name, drawdown) pairs from stress scenarios."""
    rows: list[tuple[str, float]] = []
    for item in stress:
        try:
            rows.append((str(item.get("name") or "Shock"), float(item.get("drawdown_pct") or 0.0)))
        except (TypeError, ValueError):
            continue
    return rows


def _symbol_rows(
    before: dict[str, Any], after: dict[str, Any]
) -> list[tuple[str, float, float]]:
    """Sorted (symbol, before weight, after weight) rows."""
    symbols = sorted({str(key) for key in after} | {str(key) for key in before})
    rows: list[tuple[str, float, float]] = []
    for symbol in symbols:
        try:
            rows.append(
                (
                    symbol.split(".")[0],
                    float(before.get(symbol) or 0.0),
                    float(after.get(symbol) or 0.0),
                )
            )
        except (TypeError, ValueError):
            continue
    return rows


def _weight_panel(
    rows: list[tuple[str, float, float]], high: float, cap_pct: float
) -> list[str]:
    """Rows of before and after weight bars with the stock cap line."""
    top = 46
    block = 34
    bottom = top + block * max(len(rows), 1)
    parts = [_grid(0, high, top - 10, bottom, max(round(high / 5), 5))]
    for index, (symbol, before, after) in enumerate(rows):
        y = top + index * block
        parts.append(_label(0, y + 13, symbol, 13))
        parts.append(_bar(_x(0, 0, high), _x(before, 0, high), y, 11, FILL_SOFT))
        parts.append(_bar(_x(0, 0, high), _x(after, 0, high), y + 13, 11, FILL_STRONG))
        parts.append(_label(WIDTH - 4, y + 18, _fmt(after) + "%", 12, "end"))
    cap_x = _x(cap_pct, 0, high)
    parts.append(
        f'<line x1="{cap_x}" y1="{top - 10}" x2="{cap_x}" y2="{bottom}" '
        f'stroke="currentColor" stroke-width="2" stroke-dasharray="6 4" />'
    )
    parts.append(_label(cap_x + 6, top - 14, _fmt(cap_pct) + "% cap", 11))
    return parts


def _stress_panel(
    shocks: list[tuple[str, float]], high: float, top: int
) -> tuple[list[str], int]:
    """Stress drawdown bars with the 10 percent stop line and panel height."""
    block = 34
    bottom = top + block * max(len(shocks), 1)
    parts = [_label(0, top - 12, "Stress drawdown", 12)]
    stop_x = _x(10.0, 0, high)
    for index, (name, drawdown) in enumerate(shocks):
        y = top + index * block
        parts.append(_label(0, y + 15, name, 12))
        parts.append(_bar(_x(0, 0, high), _x(drawdown, 0, high), y, 18, FILL_MID))
        parts.append(_label(WIDTH - 4, y + 15, _fmt(drawdown) + "%", 12, "end"))
    parts.append(
        f'<line x1="{stop_x}" y1="{top - 6}" x2="{stop_x}" y2="{bottom}" '
        f'stroke="currentColor" stroke-width="2" stroke-dasharray="2 4" />'
    )
    parts.append(_label(stop_x + 6, bottom + 14, "10% stop", 11))
    return parts, bottom


def build_portfolio_risk_svg(
    before_weights: dict[str, Any],
    after_weights: dict[str, Any],
    stress: Sequence[dict[str, Any]],
    cap_pct: float = 25.0,
) -> str:
    """Grouped bar chart of weights plus two stress bars with the stop line."""
    rows = _symbol_rows(before_weights, after_weights)
    shocks = _stress_rows(stress)
    high = max([cap_pct] + [value for _, value in shocks]) * 1.25 or 30.0
    split = 46 + 34 * max(len(rows), 1) + 34
    head = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {{height}}" '
        f'role="img" aria-labelledby="portfolio-svg-title" class="chart-svg">',
        '<title id="portfolio-svg-title">Paper weights before and after the shock, '
        "the 25 percent stock cap, the two stress shocks and the 10 percent stop "
        "line</title>",
    ]
    weight_parts = _weight_panel(rows, high, cap_pct)
    stress_parts, bottom = _stress_panel(shocks, high, split)
    head[0] = head[0].format(height=bottom + 40)
    return "".join(head + weight_parts + stress_parts + ["</svg>"])
