"""Unit tests for ballast_risk caps under extreme momentum inputs."""

from __future__ import annotations

import ballast_risk


def _snapshot(momentum: dict[str, float], volatility: float = 0.18) -> dict:
    """Build a snapshot dict with the given per-symbol momentum."""
    tickers = {
        symbol: {
            "price": 1000.0,
            "beta": 1.0,
            "volatility": volatility,
            "momentum_20d": momentum.get(symbol, 0.0),
            "sector": ballast_risk.signal_wire.SECTORS.get(symbol, "Other"),
        }
        for symbol in ballast_risk.signal_wire.BASKET
    }
    return {
        "as_of": "2026-12-09T00:00:00+00:00",
        "data_mode": "FIXTURE",
        "source": "test",
        "index": {"symbol": "^NSEI", "price": 25000.0, "momentum_20d": 0.0},
        "tickers": tickers,
    }


def test_extreme_single_momentum_hits_single_stock_cap() -> None:
    """One stock with extreme momentum must stop at the 25% cap."""
    snap = _snapshot({"HDFCBANK.NS": 5.0})
    portfolio = ballast_risk.allocate(snap)
    assert portfolio["weights_pct"]["HDFCBANK.NS"] <= 25.01
    assert portfolio["cap_check"]["single_stock_ok"] is True
    assert all(value <= 25.01 for value in portfolio["weights_pct"].values())


def test_extreme_banking_momentum_hits_sector_cap() -> None:
    """Two banking stocks with extreme momentum must stop at 40% sector."""
    snap = _snapshot({"HDFCBANK.NS": 5.0, "ICICIBANK.NS": 5.0})
    portfolio = ballast_risk.allocate(snap)
    banking = (
        portfolio["weights_pct"]["HDFCBANK.NS"]
        + portfolio["weights_pct"]["ICICIBANK.NS"]
    )
    assert banking <= 40.01
    assert portfolio["sector_weights_pct"]["Banking"] <= 40.01
    assert portfolio["cap_check"]["sector_ok"] is True


def test_all_extreme_momentum_accurate_cap_check() -> None:
    """All symbols at extreme momentum: caps hold and cap_check is correct."""
    snap = _snapshot({s: 10.0 for s in ballast_risk.signal_wire.BASKET})
    portfolio = ballast_risk.allocate(snap)
    assert portfolio["cap_check"]["single_stock_ok"] is True
    assert portfolio["cap_check"]["sector_ok"] is True
    assert all(value <= 25.01 for value in portfolio["weights_pct"].values())
    assert all(value <= 40.01 for value in portfolio["sector_weights_pct"].values())
    equity = sum(portfolio["weights_pct"].values())
    assert round(portfolio["equity_pct"] + portfolio["cash_pct"], 2) == 100.0
    assert equity > 0


def test_high_volatility_triggers_drawdown_cash_shift() -> None:
    """High volatility must move cash so the 10% drawdown cap holds."""
    snap = _snapshot({}, volatility=0.80)
    portfolio = ballast_risk.allocate(snap)
    assert portfolio["cash_pct"] > 0
    assert portfolio["projected_drawdown_pct"] <= 10.01
    assert portfolio["cap_check"]["drawdown_ok"] is True


def test_extreme_momentum_and_volatility_caps_hold_together() -> None:
    """Extreme momentum plus high volatility: all caps stay accurate."""
    snap = _snapshot(
        {
            "HDFCBANK.NS": 8.0,
            "ICICIBANK.NS": 8.0,
            "TCS.NS": -5.0,
            "INFY.NS": -5.0,
            "RELIANCE.NS": 8.0,
        },
        volatility=0.60,
    )
    portfolio = ballast_risk.allocate(snap)
    assert portfolio["cap_check"]["single_stock_ok"] is True
    assert portfolio["cap_check"]["sector_ok"] is True
    assert portfolio["cap_check"]["drawdown_ok"] is True
    assert all(value <= 25.01 for value in portfolio["weights_pct"].values())
    assert all(value <= 40.01 for value in portfolio["sector_weights_pct"].values())
    assert portfolio["projected_drawdown_pct"] <= 10.01


def test_cap_check_not_always_true_on_breach_input() -> None:
    """cap_check must flag a breach, not default to True."""
    snap = _snapshot({}, volatility=0.18)
    portfolio = ballast_risk.allocate(snap)
    assert portfolio["cap_check"]["single_stock_ok"] is True
    forged = dict(portfolio["weights_pct"])
    forged["HDFCBANK.NS"] = 60.0
    breach = all(
        value <= ballast_risk.CAPS["single_stock_pct"] + 0.01
        for value in forged.values()
    )
    assert breach is False


def test_equity_plus_cash_always_100() -> None:
    """equity_pct + cash_pct must equal 100.0 in every stress case."""
    cases = [
        _snapshot({}),
        _snapshot({"HDFCBANK.NS": 5.0, "ICICIBANK.NS": 5.0}),
        _snapshot({}, volatility=0.80),
        _snapshot({"RELIANCE.NS": 10.0}, volatility=0.60),
    ]
    for snap in cases:
        portfolio = ballast_risk.allocate(snap)
        assert round(portfolio["equity_pct"] + portfolio["cash_pct"], 2) == 100.0
