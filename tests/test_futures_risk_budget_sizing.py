"""Futures vol_parity / risk_parity must honour target_risk_per_trade.

Both methods return a risk-budgeted unit count at point_value 1: the number of
shares for which one ATR (vol_parity) or the stop distance (risk_parity) costs
``target_risk_per_trade * equity``. For a margined future the engine used to
treat that count as a dollar margin allocation (``shares * price /
margin_required(1)``), the conversion #238 introduced for ``fixed``. That
multiplies the contract count by ``1 / initial_margin_pct``: at the default
10% margin every vol_parity / risk_parity futures position carried 10x the
configured risk. The correct conversion is by point_value, exactly as the
CASH_FULL ``point_value != 1`` branch already does.

Setup: MESM6 (point_value 5, 10% margin), $1,000,000 equity, flat price 5000,
ATR 50, target_risk_per_trade 2%, zero costs.

* risk_parity, 5% stop = 250 pts -> 0.02 * 1e6 / (250 * 5) = 16 contracts
* vol_parity, ATR 50 pts         -> 0.02 * 1e6 / ( 50 * 5) = 80 contracts
"""
import numpy as np
import pandas as pd
import pytest

from helpers import portfolio_simulations as ps

EQUITY = 1_000_000.0
PRICE = 5000.0
ATR = 50.0
PV = 5.0
TARGET_RISK = 0.02


@pytest.fixture
def settings(monkeypatch):
    values = {
        "execution_time": "close", "slippage_pct": 0.0, "commission_per_share": 0.0,
        "target_risk_per_trade": TARGET_RISK, "max_portfolio_heat": 1.0,
        "max_pct_adv": 0.0, "volume_impact_coeff": 0.0, "htb_rate_annual": 0.0,
        "include_delisted": False, "entry_priority": "alphabetical",
        "exclude_open_positions": False, "maintenance_margin_pct": 0.0,
        "instruments": {"default_asset_class": "equity", "overrides": {},
                        "futures_initial_margin_pct": 0.10,
                        "futures_commission_per_contract": 0.0,
                        "futures_slippage_ticks": 0.0},
    }
    for key, value in values.items():
        monkeypatch.setitem(ps.CONFIG, key, value)


def _frame():
    idx = pd.bdate_range("2024-01-02", periods=6)
    return pd.DataFrame({"Open": PRICE, "High": PRICE, "Low": PRICE, "Close": PRICE,
                         "Volume": 1e9, "ATR_14": ATR}, index=idx)


def _run(symbol, method, stop, side, monkeypatch):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", method)
    df = _frame()
    entry = 1 if side == "long" else -2
    sig = pd.Series([0, entry, 0, -1, 0, 0], index=df.index)
    result = ps.run_portfolio_simulation(
        {symbol: df}, {symbol: sig}, EQUITY, 0.10, None, None, None, stop)
    assert result is not None, "expected one trade"
    trade, = result["trade_log"]
    return trade


PCT_STOP = {"type": "percentage", "value": 0.05}
NO_STOP = {"type": "none"}


@pytest.mark.parametrize("side", ["long", "short"])
def test_futures_risk_parity_risks_target_at_the_stop(settings, monkeypatch, side):
    trade = _run("MESM6", "risk_parity", PCT_STOP, side, monkeypatch)
    stop_points = PRICE * 0.05
    expected = np.floor(TARGET_RISK * EQUITY / (stop_points * PV))
    assert trade["Shares"] == expected == 16.0
    # Dollar loss if the stop is hit is the configured 2%, not 20%.
    assert trade["Shares"] * stop_points * PV <= TARGET_RISK * EQUITY


@pytest.mark.parametrize("side", ["long", "short"])
def test_futures_vol_parity_risks_target_per_atr(settings, monkeypatch, side):
    trade = _run("MESM6", "vol_parity", NO_STOP, side, monkeypatch)
    expected = np.floor(TARGET_RISK * EQUITY / (ATR * PV))
    assert trade["Shares"] == expected == 80.0


def test_equity_risk_parity_unchanged(settings, monkeypatch):
    """CASH_FULL equities with point_value 1 keep their pre-fix share count."""
    trade = _run("AAPL", "risk_parity", PCT_STOP, "long", monkeypatch)
    assert trade["Shares"] == pytest.approx(TARGET_RISK * EQUITY / (PRICE * 0.05))


def test_futures_fixed_still_sizes_off_margin(settings, monkeypatch):
    """#238: ``fixed`` is a dollar allocation and keeps margin-based sizing:
    10% of $1M committed as margin / ($5000 * 5 * 10%) = 40 contracts."""
    trade = _run("MESM6", "fixed", NO_STOP, "long", monkeypatch)
    assert trade["Shares"] == 40.0


@pytest.mark.parametrize("method", ["vol_parity", "risk_parity"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_futures_fallback_to_fixed_sizes_like_fixed(settings, monkeypatch, method, side):
    """With no usable ATR (and, for risk_parity, no stop) both methods fall
    back to fixed allocation, a DOLLAR amount. That fallback must keep the
    margin conversion ``fixed`` gets, not the risk-budget one: 40 contracts,
    the same as ``fixed`` itself."""
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", method)
    df = _frame()
    df["ATR_14"] = np.nan
    entry = 1 if side == "long" else -2
    sig = pd.Series([0, entry, 0, -1, 0, 0], index=df.index)
    result = ps.run_portfolio_simulation(
        {"MESM6": df}, {"MESM6": sig}, EQUITY, 0.10, None, None, None, NO_STOP)
    trade, = result["trade_log"]
    assert trade["Shares"] == 40.0
