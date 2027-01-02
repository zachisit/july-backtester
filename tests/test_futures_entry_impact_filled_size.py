
"""Regression tests for entry market impact and affordable position sizing."""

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


def _make_frame(volume=10000.0):
    idx = pd.bdate_range("2024-01-02", periods=30)

    data = {
        "Open": 5000.0,
        "High": 5001.0,
        "Low": 4999.0,
        "Close": 5000.0,
        "ATR_14": 1.0,
    }

    if volume is not None:
        data["Volume"] = volume

    return pd.DataFrame(data, index=idx)


def _run(side, symbols, capital, volume=10000.0):
    df = _make_frame(volume)

    sig = pd.Series(0, index=df.index)
    sig.iloc[21] = side
    sig.iloc[26] = -1

    return ps.run_portfolio_simulation(
        {s: df for s in symbols},
        {s: sig for s in symbols},
        capital,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )


@pytest.mark.parametrize(
    "capital, coefficient",
    [
        (100_000.0, 0.0),
        (50_000.0, 0.0),
        (100_000.0, 0.1),
        (50_000.0, 0.1),
    ],
    ids=[
        "full-capital-no-impact",
        "half-capital-no-impact",
        "full-capital-with-impact",
        "half-capital-with-impact",
    ],
)
def test_fractional_equity_short_sizing_preserves_fractional_units(
    settings, monkeypatch, capital, coefficient
):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", "fixed")
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", coefficient)

    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "overrides",
        {
            "TEST": {
                "asset_class": "equity",
                "margin_mode": "initial_margin",
                "initial_margin_pct": 1.0,
                "integer_units": False,
            }
        },
    )

    idx = pd.bdate_range("2024-01-02", periods=30)

    df = pd.DataFrame(
        {
            "Open": 26000.0,
            "High": 26100.0,
            "Low": 25900.0,
            "Close": 26000.0,
            "ATR_14": 100.0,
            "Volume": 10000.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = -2
    sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        capital,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]
    expected_units = capital / 26000.0

    assert trade["Shares"] > 0
    assert trade["Shares"] == pytest.approx(
        expected_units, rel=0.01
    )
    assert trade["Shares"] != int(trade["Shares"])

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
    df = _make_frame()
    sig = pd.Series(0, index=df.index)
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


def test_impact_that_costs_a_contract_is_reported(settings, monkeypatch):
    monkeypatch.setitem(ps.CONFIG, "fixed_contracts_per_trade", 4)

    result = _run(1, ["ESM6"], 100_000.0)

    assert result["trade_log"][0]["Shares"] == 3.0
    assert result["sizing_diagnostics"] == {"clamped_by_cash": 1}


@pytest.mark.parametrize(
    "capital, wanted, commission, coefficient, expected_contracts, expected_price",
    [
        (99_900.0, 4, 0.0, 0.1, 4, 4990.00),
        (24_999.0, 1, 0.0, 0.1, 1, 4995.00),
        (100_000.0, 100, 2.50, 0.1, 4, 4990.00),
        (100_000.0, 395, 0.0, 5.0, 4, 4500.00),
        (7_500_000.0, 395, 0.0, 5.0, 300, 669.87),
    ],
    ids=[
        "recover-four-contracts",
        "recover-single-contract",
        "commission-included",
        "high-impact-small-capital",
        "high-impact-large-capital",
    ],
)
def test_short_sizing_recovers_contracts_at_own_impacted_fill(
    settings,
    monkeypatch,
    capital,
    wanted,
    commission,
    coefficient,
    expected_contracts,
    expected_price,
):
    monkeypatch.setitem(ps.CONFIG, "fixed_contracts_per_trade", wanted)
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", coefficient)
    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "futures_commission_per_contract",
        commission,
    )

    result = _run(-2, ["ESM6"], capital)

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]

    assert trade["Shares"] == expected_contracts
    assert trade["EntryPrice"] == pytest.approx(
        expected_price, abs=0.02
    )


@pytest.mark.parametrize(
    "side, capital, expected",
    [(1, 31_000.0, 1.0), (-2, 31_500.0, 3.0)],
)
def test_next_entry_sees_the_margin_of_the_impacted_fill(
    settings, monkeypatch, side, capital, expected
):
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", 5.0)

    result = _run(side, ["ESM6", "MESM6"], capital)

    assert {
        t["Symbol"]: t["Shares"] for t in result["trade_log"]
    } == {
        "ESM6": 1.0,
        "MESM6": expected,
    }


def test_fractional_equity_sizing_uses_impact_adjusted_affordability(
    settings, monkeypatch
):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", "fixed")
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", 0.1)

    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "overrides",
        {
            "TEST": {
                "asset_class": "equity",
                "margin_mode": "initial_margin",
                "initial_margin_pct": 1.0,
                "integer_units": False,
            }
        },
    )

    idx = pd.bdate_range("2024-01-02", periods=30)

    df = pd.DataFrame(
        {
            "Open": 26000.0,
            "High": 26100.0,
            "Low": 25900.0,
            "Close": 26000.0,
            "ATR_14": 100.0,
            "Volume": 100.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = 1
    sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        100_000.0,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]

    assert trade["Shares"] > 3.7
    assert trade["Shares"] < 100_000.0 / 26_000.0

@pytest.mark.parametrize(
    "capital, coefficient, expected_shares",
    [
        (100_000.0, 0.0, 100_000.0 / 26_000.0),
        (50_000.0, 0.0, 50_000.0 / 26_000.0),
        (100_000.0, 0.1, 100_000.0 / 26_000.0),
        (50_000.0, 0.1, 50_000.0 / 26_000.0),
    ],
)
def test_fractional_equity_short_preserves_fractional_sizing(
    settings, monkeypatch, capital, coefficient, expected_shares
):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", "fixed")
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", coefficient)

    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "overrides",
        {
            "TEST": {
                "asset_class": "equity",
                "margin_mode": "initial_margin",
                "initial_margin_pct": 1.0,
                "integer_units": False,
            }
        },
    )

    idx = pd.bdate_range("2024-01-02", periods=30)

    df = pd.DataFrame(
        {
            "Open": 26000.0,
            "High": 26100.0,
            "Low": 25900.0,
            "Close": 26000.0,
            "ATR_14": 100.0,
            "Volume": 10000.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = -2
    sig.iloc[26] = 1

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        capital,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]

    assert trade["Shares"] == pytest.approx(
        expected_shares, rel=0.01
    )


def test_futures_without_volume_column_does_not_reuse_adv(
    settings, monkeypatch
):
    monkeypatch.setitem(ps.CONFIG, "fixed_contracts_per_trade", 1)
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", 0.1)

    idx = pd.bdate_range("2024-01-02", periods=30)

    first_df = _make_frame(volume=10000.0)
    second_df = _make_frame(volume=None)

    first_sig = pd.Series(0, index=idx)
    second_sig = pd.Series(0, index=idx)

    first_sig.iloc[21] = -2
    second_sig.iloc[21] = -2

    first_sig.iloc[26] = -1
    second_sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {
            "ESM6": first_df,
            "MESM6": second_df,
        },
        {
            "ESM6": first_sig,
            "MESM6": second_sig,
        },
        100_000.0,
        1.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None

    trades = {
        trade["Symbol"]: trade
        for trade in result["trade_log"]
    }

    assert "ESM6" in trades
    assert "MESM6" in trades

    # ESM6 has usable volume, so its short entry includes market impact.
    assert trades["ESM6"]["EntryPrice"] < 5000.0

    # MESM6 has no Volume column, so it must use the unadjusted price.
    assert trades["MESM6"]["EntryPrice"] == pytest.approx(5000.0)

@pytest.mark.parametrize("impact_coeff", [0.0, 0.1])
def test_fractional_short_recovers_affordable_units_with_impact(
    settings, monkeypatch, impact_coeff
):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", "fixed")
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", impact_coeff)

    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "overrides",
        {
            "TEST": {
                "asset_class": "equity",
                "margin_mode": "initial_margin",
                "initial_margin_pct": 1.0,
                "integer_units": False,
            }
        },
    )

    idx = pd.bdate_range("2024-01-02", periods=30)

    df = pd.DataFrame(
        {
            "Open": 26000.0,
            "High": 26100.0,
            "Low": 25900.0,
            "Close": 26000.0,
            "ATR_14": 100.0,
            "Volume": 10000.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = -2
    sig.iloc[26] = -1

    capital = 100_000.0

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        capital,
        2.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]
    shares = trade["Shares"]

    # Confirm that this regression test actually opened a short.
    base_short_fill = 26000.0 * (1.0 - 0.0005)
    expected_entry = base_short_fill * (
        1.0 - impact_coeff * np.sqrt(shares / 10000.0)
    )
    assert trade["EntryPrice"] == pytest.approx(expected_entry)
    baseline_affordable_units = capital / 26000.0

    assert shares > 0
    assert shares < capital * 2.0 / 26000.0
    assert shares == pytest.approx(
        baseline_affordable_units, rel=0.01
    )
    assert shares != int(shares)

    if impact_coeff == 0.0:
        assert shares == pytest.approx(
            baseline_affordable_units, rel=0.01
        )
    else:
        assert shares > baseline_affordable_units

def test_fractional_short_survives_margin_boundary_rounding(
    settings, monkeypatch
):
    monkeypatch.setitem(ps.CONFIG, "position_sizing_method", "fixed")
    monkeypatch.setitem(ps.CONFIG, "volume_impact_coeff", 0.0)

    monkeypatch.setitem(
        ps.CONFIG["instruments"],
        "overrides",
        {
            "TEST": {
                "asset_class": "equity",
                "margin_mode": "initial_margin",
                "initial_margin_pct": 0.30,
                "integer_units": False,
            }
        },
    )

    idx = pd.bdate_range("2024-01-02", periods=30)

    price = 6395.12
    capital = 1_681_136.79

    df = pd.DataFrame(
        {
            "Open": price,
            "High": price + 10.0,
            "Low": price - 10.0,
            "Close": price,
            "ATR_14": 10.0,
            "Volume": 10000.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = -2
    sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        capital,
        2.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]

    assert trade["Shares"] >= 1
    assert trade["Shares"] != int(trade["Shares"])

    # Short execution applies the base price adjustment before market impact.
    expected_entry = price * (1.0 - 0.0005)
    assert trade["EntryPrice"] == pytest.approx(expected_entry)

    # Check affordability using the actual executed entry price.
    required_margin = trade["Shares"] * trade["EntryPrice"] * 0.30
    assert required_margin <= capital + 1e-6

    # The engine should retain the largest affordable fractional quantity.
    max_affordable_shares = capital / (trade["EntryPrice"] * 0.30)
    assert trade["Shares"] == pytest.approx(
        max_affordable_shares, rel=1e-4
    )

    price = 6395.12
    capital = 1_681_136.79

    df = pd.DataFrame(
        {
            "Open": price,
            "High": price + 10.0,
            "Low": price - 10.0,
            "Close": price,
            "ATR_14": 10.0,
            "Volume": 10000.0,
        },
        index=idx,
    )

    sig = pd.Series(0, index=idx)
    sig.iloc[21] = -2
    sig.iloc[26] = -1

    result = ps.run_portfolio_simulation(
        {"TEST": df},
        {"TEST": sig},
        capital,
        2.0,
        None,
        None,
        None,
        {"type": "none"},
    )

    assert result is not None
    assert len(result["trade_log"]) == 1

    trade = result["trade_log"][0]

    assert trade["Shares"] >= 1
    assert trade["Shares"] != int(trade["Shares"])

    # Short execution applies the base price adjustment before market impact.
    expected_entry = price * (1.0 - 0.0005)
    assert trade["EntryPrice"] == pytest.approx(expected_entry)

    # Check affordability using the actual executed entry price.
    required_margin = trade["Shares"] * trade["EntryPrice"] * 0.30
    assert required_margin <= capital + 1e-6
