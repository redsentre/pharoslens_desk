"""ballast_risk.py -- paper portfolio with hard caps and stress tests.

Caps (never exceeded):
  * 25% maximum weight in one stock.
  * 40% maximum weight in one sector.
  * 10% maximum projected portfolio drawdown; the rest moves to cash.

Two one-click stress tests are computed in Python:
  * "-15% Nifty Crash" (beta-scaled equity shock)
  * "+200 bps RBI Rate Hike" (sector rate sensitivity)

This is a paper trading simulation. It is not investment advice.
"""

from __future__ import annotations

from typing import Any

import signal_wire

CAPS: dict[str, float] = {
    "single_stock_pct": 25.0,
    "sector_pct": 40.0,
    "max_drawdown_pct": 10.0,
}

# Sector sensitivity to a +200 bps policy rate shock.
RATE_HIKE_SHOCK: dict[str, float] = {
    "Banking": -0.075,
    "IT": -0.030,
    "Energy": -0.025,
}

DISCLAIMER = (
    "Paper portfolio only -- educational simulation, not SEBI-registered "
    "investment advice."
)


def _scores(snapshot: dict[str, Any]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for symbol in signal_wire.BASKET:
        data = (snapshot.get("tickers") or {}).get(symbol) or {}
        momentum = float(data.get("momentum_20d") or 0.0)
        beta = float(data.get("beta") or 1.0)
        volatility = float(data.get("volatility") or 0.2)
        score = 1.0 + 6.0 * momentum - 0.6 * (beta - 1.0) - 2.5 * (volatility - 0.18)
        scores[symbol] = max(score, 0.15)
    return scores


def _sector_of(symbol: str) -> str:
    return signal_wire.SECTORS.get(symbol, "Other")


def _sector_totals(weights: dict[str, float]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for symbol, weight in weights.items():
        sector = _sector_of(symbol)
        totals[sector] = round(totals.get(sector, 0.0) + weight, 6)
    return totals


def _clip_single(weights: dict[str, float], single: float) -> bool:
    """Clip every weight to the single-stock cap. True when anything moved."""
    changed = False
    for symbol, weight in list(weights.items()):
        if weight > single + 1e-12:
            weights[symbol] = single
            changed = True
    return changed


def _clip_sectors(weights: dict[str, float], sector_cap: float) -> bool:
    """Scale down any sector above its cap. True when anything moved."""
    changed = False
    for _sector, members in _members_by_sector(weights).items():
        sector_total = sum(weights[symbol] for symbol in members)
        if sector_total > sector_cap + 1e-12:
            scale = sector_cap / sector_total
            for symbol in members:
                weights[symbol] *= scale
            changed = True
    return changed


def _fill_room(weights: dict[str, float], single: float, sector_cap: float) -> bool:
    """Spread unused equity into symbols with stock and sector room."""
    room = 1.0 - sum(weights.values())
    if room <= 1e-9:
        return False
    sector_now = _sector_totals(weights)
    open_symbols = [
        symbol
        for symbol, weight in weights.items()
        if weight < single - 1e-9
        and sector_now[_sector_of(symbol)] < sector_cap - 1e-9
    ]
    share = room / len(open_symbols) if open_symbols else 0.0
    for symbol in open_symbols:
        sector = _sector_of(symbol)
        sector_room = max(sector_cap - sector_now[sector], 0.0)
        increment = min(share, single - weights[symbol], sector_room)
        if increment > 0:
            weights[symbol] += increment
            sector_now[sector] += increment
    return True


def _apply_caps(raw: dict[str, float]) -> dict[str, float]:
    """Iteratively clip single-stock and sector caps, then fill remaining room."""
    total = sum(raw.values()) or 1.0
    weights = {symbol: value / total for symbol, value in raw.items()}
    single = CAPS["single_stock_pct"] / 100.0
    sector_cap = CAPS["sector_pct"] / 100.0
    for _ in range(200):
        changed = _clip_single(weights, single)
        changed = _clip_sectors(weights, sector_cap) or changed
        changed = _fill_room(weights, single, sector_cap) or changed
        if not changed and abs(sum(weights.values()) - 1.0) < 1e-9:
            break
    return {symbol: round(weight, 6) for symbol, weight in weights.items()}


def _members_by_sector(weights: dict[str, float]) -> dict[str, list[str]]:
    members: dict[str, list[str]] = {}
    for symbol in weights:
        members.setdefault(_sector_of(symbol), []).append(symbol)
    return members


# 20 trading days is the 4-week forecast horizon; 1.65 sigma is a 5% tail.
HORIZON_SCALE = (20.0 / 252.0) ** 0.5
TAIL_SIGMA = 1.65


def projected_drawdown(weights: dict[str, float], snapshot: dict[str, Any]) -> float:
    """20-day, 1.65-sigma drawdown proxy as a fraction of equity."""
    total = 0.0
    for symbol, weight in weights.items():
        data = (snapshot.get("tickers") or {}).get(symbol) or {}
        volatility = float(data.get("volatility") or 0.2)
        beta = float(data.get("beta") or 1.0)
        total += weight * volatility * max(beta, 0.5) * HORIZON_SCALE * TAIL_SIGMA
    return round(total, 4)


SECTOR_RATE_SENSITIVITY: dict[str, float] = {
    "Banking": 1.0,
    "IT": 0.4,
    "Energy": 0.3,
}


def _tilted_raw(
    snapshot: dict[str, Any], adjustment_pp: float
) -> dict[str, float]:
    """Sector-tilted raw scores before the hard caps."""
    scores = _scores(snapshot)
    tilt = max(-0.2, min(0.2, float(adjustment_pp) / 50.0))
    return {
        symbol: score * (1.0 + tilt * SECTOR_RATE_SENSITIVITY.get(_sector_of(symbol), 0.5))
        for symbol, score in scores.items()
    }


def _scale_to_drawdown(
    weights: dict[str, float], snapshot: dict[str, Any]
) -> tuple[dict[str, float], float]:
    """Scale equity down to the drawdown cap. Returns (weights, drawdown)."""
    drawdown = projected_drawdown(weights, snapshot)
    if drawdown > CAPS["max_drawdown_pct"] / 100.0:
        scale = (CAPS["max_drawdown_pct"] / 100.0) / drawdown
        weights = {
            symbol: round(weight * scale, 6) for symbol, weight in weights.items()
        }
        drawdown = round(drawdown * scale, 4)
    return weights, drawdown


def allocate(snapshot: dict[str, Any], adjustment_pp: float = 0.0) -> dict[str, Any]:
    """Build the capped paper portfolio.

    ``adjustment_pp`` is the verified forecast move. Its sign tilts the weights
    away from rate-sensitive sectors on a hike and toward them on a cut, so a
    real shock changes both the forecast and the paper allocation.
    """
    weights = _apply_caps(_tilted_raw(snapshot, adjustment_pp))
    weights, drawdown = _scale_to_drawdown(weights, snapshot)
    cash = round(max(0.0, 1.0 - sum(weights.values())) * 100.0, 2)
    equity = round(sum(weights.values()) * 100.0, 2)
    return {
        "weights_pct": {symbol: round(weight * 100.0, 2) for symbol, weight in weights.items()},
        "cash_pct": cash,
        "equity_pct": equity,
        "sector_weights_pct": {
            sector: round(value * 100.0, 2)
            for sector, value in _sector_totals(weights).items()
        },
        "projected_drawdown_pct": round(drawdown * 100.0, 2),
        "caps_pct": dict(CAPS),
        "cap_check": {
            "single_stock_ok": all(
                value * 100.0 <= CAPS["single_stock_pct"] + 0.01
                for value in weights.values()
            ),
            "sector_ok": all(
                value * 100.0 <= CAPS["sector_pct"] + 0.01
                for value in _sector_totals(weights).values()
            ),
            "drawdown_ok": drawdown * 100.0 <= CAPS["max_drawdown_pct"] + 0.01,
        },
        "disclaimer": DISCLAIMER,
    }


def _post_sector_weights(
    weights: dict[str, float], returns: dict[str, float], cash: float
) -> dict[str, float]:
    """Sector weights after one shock, with cash held flat."""
    post: dict[str, float] = {}
    for symbol, weight in weights.items():
        sector = _sector_of(symbol)
        post[sector] = post.get(sector, 0.0) + weight * (1.0 + returns.get(symbol, 0.0))
    post["Cash"] = cash
    total = sum(post.values())
    if total <= 0:
        return {sector: 0.0 for sector in post}
    return {sector: round(value / total * 100.0, 2) for sector, value in post.items()}


def _stress_scenario(
    name: str,
    returns: dict[str, float],
    weights: dict[str, float],
    cash: float,
    portfolio: dict[str, Any],
) -> dict[str, Any]:
    """One shock result with drawdown, stop flag and sector shift."""
    portfolio_return = sum(
        weight * returns.get(symbol, 0.0) for symbol, weight in weights.items()
    )
    loss_pct = round(-portfolio_return * 100.0, 2)
    return {
        "name": name,
        "portfolio_return_pct": round(portfolio_return * 100.0, 2),
        "loss_pct": loss_pct,
        "drawdown_pct": loss_pct,
        "stop_loss_triggered": loss_pct > CAPS["max_drawdown_pct"],
        "stop_loss_note": (
            "10% max-drawdown stop would trigger"
            if loss_pct > CAPS["max_drawdown_pct"]
            else "inside the 10% max-drawdown cap"
        ),
        "sector_before_pct": dict(portfolio.get("sector_weights_pct") or {}),
        "sector_after_pct": _post_sector_weights(weights, returns, cash),
        "per_stock_return_pct": {
            symbol: round(value * 100.0, 2) for symbol, value in returns.items()
        },
    }


def stress_tests(
    snapshot: dict[str, Any], portfolio: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Run both one-click shocks against the current paper portfolio."""
    portfolio = portfolio or allocate(snapshot)
    weights = {
        symbol: value / 100.0
        for symbol, value in (portfolio.get("weights_pct") or {}).items()
    }
    cash = float(portfolio.get("cash_pct") or 0.0) / 100.0
    tickers = snapshot.get("tickers") or {}
    beta_returns = {
        symbol: -0.15 * float((tickers.get(symbol) or {}).get("beta") or 1.0)
        for symbol in weights
    }
    rate_returns = {
        symbol: RATE_HIKE_SHOCK.get(_sector_of(symbol), -0.02) for symbol in weights
    }
    scenarios = [
        _stress_scenario(name, returns, weights, cash, portfolio)
        for name, returns in (
            ("-15% Nifty Crash", beta_returns),
            ("+200 bps RBI Rate Hike", rate_returns),
        )
    ]
    return {"portfolio": portfolio, "scenarios": scenarios, "disclaimer": DISCLAIMER}


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Before -> after weight and drawdown diff with an exact zero check."""
    before_weights = before.get("weights_pct") or {}
    after_weights = after.get("weights_pct") or {}
    symbols = sorted(set(before_weights) | set(after_weights))
    weight_diff = {
        symbol: round(
            float(after_weights.get(symbol, 0.0)) - float(before_weights.get(symbol, 0.0)), 4
        )
        for symbol in symbols
    }
    drawdown_diff = round(
        float(after.get("projected_drawdown_pct") or 0.0)
        - float(before.get("projected_drawdown_pct") or 0.0),
        4,
    )
    all_zero = all(abs(value) < 1e-9 for value in weight_diff.values()) and abs(
        drawdown_diff
    ) < 1e-9
    return {
        "weights_pct": weight_diff,
        "projected_drawdown_pct": drawdown_diff,
        "exact_zero_diff": all_zero,
    }
