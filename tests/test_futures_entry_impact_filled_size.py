"""Regression tests for futures entry impact after margin-based sizing."""

import numpy as np
import pandas as pd
import pytest

from helpers import portfolio_simulations as ps


@pytest.fixture
def settings(monkeypatch):
    values = {
        "execution_time": "close",
        "entry_trigger": "edge",
        "position_sizing_method": "fixed_contracts",
        "fixed_contracts_per_trade": 100,
        "max_portfolio_heat": 100.0,
        "max_pct_adv": 0.0,
        "volume_impact_coeff": 0.1,
        "htb_rate_annual": 0.0,
        "exclude_open_positions": False,
        "include_delisted": False,
        "entry_priority": "alphabetical",
        "entry_bar_stop_check": False,
        "instruments": {
            "default_asset_class": "equity",
            "overrides": {},
            "futures_initial_margin_pct": 0.10,
            "futures_commission_per_contract": 0.0,
            "futures_slippage_ticks": 0.0,
        },
    }

    for key, value in values.items():
        monkeypatch.setitem(ps.CONFIG, key, value)


@pytest.mark.parametrize(
    "side, expected_contracts, direction",
    [
        (1, 3.0, 1.0),
        (-2, 4.0, -1.0),
    ],
    ids=["long", "short"],
)
def test_futures_entry_impact_uses_margin_filled_contracts(
    settings, side, expected_contracts, direction
):
    idx = pd.bdate_range("2024-01-02", periods=30)

    df = pd.DataFrame({
        "Open": 5000.0,
        "High": 5001.0,
        "Low": 4999.0,
        "Close": 5000.0,
        "ATR_14": 1.0,
        "Volume": 10000.0,
    }, index=idx)

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = side
    sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {"ESM6": df},
        {"ESM6": sig},
        100_000.0,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    trade, = result["trade_log"]

    expected_impact = 0.1 * np.sqrt(expected_contracts / 10000.0)
    expected_entry = 5000.0 * (1.0 + direction * expected_impact)

    assert trade["Shares"] == expected_contracts
    assert trade["EntryPrice"] == pytest.approx(expected_entry)

def _run(side, symbols, capital):
    idx = pd.bdate_range("2024-01-02", periods=30)
    df = pd.DataFrame({
        "Open": 5000.0, "High": 5001.0, "Low": 4999.0,
        "Close": 5000.0, "Volume": 10000.0,
    }, index=idx)
    sig = pd.Series(0, index=idx)
    sig.iloc[21], sig.iloc[26] = side, -1
    return ps.run_portfolio_simulation(
        {s: df for s in symbols}, {s: sig for s in symbols},
        capital, 1.0, None, None, None, {"type": "none"}
    )


def test_impact_that_costs_a_contract_is_reported(settings, monkeypatch):
    monkeypatch.setitem(ps.CONFIG, "fixed_contracts_per_trade", 4)
    result = _run(1, ["ESM6"], 100_000.0)
    assert result["trade_log"][0]["Shares"] == 3.0
    assert result["sizing_diagnostics"] == {"clamped_by_cash": 1}


@pytest.mark.parametrize(
    "side, capital, expected",
    [(1, 31_000.0, 1.0), (-2, 31_500.0, 3.0)],
)
def test_next_entry_sees_the_margin_of_the_impacted_fill(
    settings, monkeypatch, side, capital, expected
):
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", 5.0)
    result = _run(side, ["ESM6", "MESM6"], capital)
    assert {t["Symbol"]: t["Shares"] for t in result["trade_log"]} == {
        "ESM6": 1.0, "MESM6": expected
    }
