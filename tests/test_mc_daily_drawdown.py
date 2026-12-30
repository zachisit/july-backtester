"""The MC tail-risk test uses compounded daily account returns (#768)."""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main
from config import CONFIG
from helpers.mc_scoring import analyze_mc_results_v2, simulate_daily_drawdowns

DAYS = pd.bdate_range("2004-01-01", periods=2500, tz="UTC")


def _curve(yearly_growth, seed=0):
    noise = np.random.default_rng(seed).normal(0, 0.01, len(DAYS))
    daily = (1 + yearly_growth) ** (1 / 252) * np.exp(noise - noise.mean())
    return pd.Series(100_000.0 * np.cumprod(daily), index=DAYS)


def _simulate(curve, sims=300, **kwargs):
    return simulate_daily_drawdowns(curve, 100_000.0, sims, np.random.default_rng(1), **kwargs)


def _score(daily, pnl=(500.0, -200.0) * 30):
    mc = {"final_equities": np.ones(10), "max_drawdowns": np.full(10, 0.05)}
    return analyze_mc_results_v2({"initial_capital": 100_000.0}, mc, list(pnl),
                                 rng=np.random.default_rng(0), daily_drawdowns=daily)


@pytest.mark.parametrize("block_days", [1, 21])
def test_growth_does_not_inflate_the_simulated_drawdown(block_days):
    tail = [np.percentile(_simulate(_curve(growth), block_days=block_days)[1], 95)
            for growth in (0.05, 0.20, 0.50)]
    assert 1 > tail[0] > tail[1] > tail[2]


def test_first_day_loss_and_intraday_bars():
    """The start is the initial capital, and intraday bars count as one day."""
    index = pd.to_datetime(["2024-01-02 10:00", "2024-01-02 16:00", "2024-01-03 16:00"], utc=True)
    curve = pd.Series([50_000.0, 90_000.0, 95_000.0], index=index)
    assert _simulate(curve)[0] == pytest.approx(0.10)


def test_blocks_keep_clustered_losses_together():
    noise = np.random.default_rng(0).normal(0, 0.01, len(DAYS))
    daily = noise + 0.3 * np.roll(noise, 1) + 0.3 * np.roll(noise, 2)
    curve = pd.Series(100_000.0 * np.cumprod(1 + daily - daily.mean() + 0.0002), index=DAYS)
    blocks, single = (np.percentile(_simulate(curve, block_days=n)[1], 95) for n in (21, 1))
    assert blocks > single * 1.15


def test_drawdown_is_measured_from_the_peak():
    """A peak above the starting capital, then a fall that stays above it."""
    curve = pd.Series([150_000.0, 120_000.0], index=DAYS[:2])
    assert _simulate(curve)[0] == pytest.approx(0.20)


def test_wiped_out_path_stays_wiped_out():
    """A draw can put the winning day after the wipe."""
    curve = pd.Series([150_000.0, -7_500.0], index=DAYS[:2])
    assert _simulate(curve, block_days=1)[1].max() == pytest.approx(1.05)


def test_returns_the_requested_number_of_paths():
    """2,500 bars are drawn in chunks of 800 paths."""
    assert len(_simulate(_curve(0.05))[1]) == 300


@pytest.mark.parametrize("freq, expected", [("B", 21), ("W-FRI", 4), ("ME", 1)])
def test_block_length_follows_the_timeframe(freq, expected):
    index = pd.date_range("2004-01-01", periods=200, freq=freq, tz="UTC")
    curve = pd.Series(np.linspace(100_000.0, 150_000.0, 200), index=index)
    assert _simulate(curve)[2] == expected


@pytest.mark.parametrize("equity", [[-5_000.0], [100_000.0, -5_000.0, 20_000.0]])
def test_wiped_out_account_reports_the_real_loss(equity):
    """Includes an account wiped out on its first bar."""
    daily = _simulate(pd.Series(equity, index=DAYS[:len(equity)]))
    assert daily[0] == pytest.approx(1.05)
    assert daily[1].max() == pytest.approx(1.05)
    scored = _score(daily)
    assert scored["mc_tail_dd"] == pytest.approx(1.05)
    assert "High Tail Risk" in scored["mc_verdict"]


@pytest.mark.parametrize("equity, capital", [
    ([99_000.0], 100_000.0), ([1.0, 2.0, 3.0], 0.0), ([100_000.0, np.inf, 100_000.0], 100_000.0)])
def test_tail_risk_is_not_available_without_usable_returns(equity, capital):
    daily = simulate_daily_drawdowns(pd.Series(equity, index=DAYS[:len(equity)]), capital, 50)
    scored = _score(daily)
    assert scored["mc_verdict"] == "Tail Risk N/A" and scored["mc_score"] == 2
    assert scored["mc_tail_dd"] is None and scored["mc_tail_method"] == "daily returns"


def test_historical_drawdown_only_moves_the_rank():
    simulated = np.linspace(0.01, 0.40, 40)
    low, high = _score((0.10, simulated, 21)), _score((0.30, simulated, 21))
    assert low["mc_dd_rank"] == 0.25 and high["mc_dd_rank"] == 0.75
    assert low["mc_verdict"] == high["mc_verdict"] == "Robust"
    assert low["mc_score"] == high["mc_score"] == 4


def test_unseeded_draw_leaves_the_global_generator_alone():
    """The edge test draws from np.random next, so its p-value must not move."""
    before = np.random.get_state()[1:3]
    simulate_daily_drawdowns(_curve(0.05), 100_000.0, 5)
    after = np.random.get_state()[1:3]
    assert np.array_equal(before[0], after[0]) and before[1] == after[1]


def _run(monkeypatch, symbols, seed=42, sizing="fixed"):
    """Real pipeline: the same price path held in ``symbols`` equal positions."""
    for key, value in {"min_trades_for_mc": 5, "num_mc_simulations": 300, "mc_sampling": "iid",
                       "random_seed": seed, "allocation_per_trade": 0.9 / symbols,
                       "max_portfolio_heat": 1.0, "max_pct_adv": 0.0,
                       "commission_per_share": 0.0, "position_sizing_method": sizing,
                       "fixed_contracts_per_trade": 500}.items():
        monkeypatch.setitem(CONFIG, key, value)
    price = 100 * np.exp(np.cumsum(np.random.default_rng(3).normal(0.0002, 0.02, len(DAYS))))
    bars = pd.DataFrame({"Open": price, "High": price * 1.01, "Low": price * 0.99,
                         "Close": price, "Volume": 1e9}, index=DAYS)

    def toggle(df, **_):
        signal = pd.Series(0, index=df.index)
        signal.iloc[1::20], signal.iloc[16::20] = 1, -1
        return df.assign(Signal=signal)

    captured = {"tail": (None, None, None)}
    real = main.simulate_daily_drawdowns

    def spy(*args, **kwargs):
        captured["tail"] = real(*args, **kwargs)
        return captured["tail"]

    monkeypatch.setattr(main, "simulate_daily_drawdowns", spy)
    main.init_worker({}, {}, {}, {f"S{i}": bars.copy() for i in range(symbols)})
    result = main.run_single_simulation(
        ("P", "Probe", toggle, [], {"type": "none"}, {}, None, None, None))
    monkeypatch.setattr(main, "simulate_daily_drawdowns", real)
    return result, captured["tail"][1]


def test_splitting_one_position_into_ten_keeps_the_risk(monkeypatch):
    one, one_dds = _run(monkeypatch, 1)
    ten, ten_dds = _run(monkeypatch, 10)
    assert ten["Trades"] == 10 * one["Trades"]
    assert np.percentile(ten_dds, 95) == pytest.approx(np.percentile(one_dds, 95), abs=0.02)
    assert ("Tail Risk" in ten["mc_verdict"]) == ("Tail Risk" in one["mc_verdict"])


def test_random_seed_repeats_the_drawdowns(monkeypatch):
    _, first = _run(monkeypatch, 1)
    _, second = _run(monkeypatch, 1)
    _, other = _run(monkeypatch, 1, seed=43)
    assert np.array_equal(first, second)
    assert not np.array_equal(first, other)


def test_tail_draw_does_not_move_the_edge_test(monkeypatch):
    drawn, _ = _run(monkeypatch, 1)
    monkeypatch.setattr(main, "simulate_daily_drawdowns", lambda *a, **k: (None, None, None))
    skipped, _ = _run(monkeypatch, 1)
    assert drawn["mc_edge_pvalue"] == skipped["mc_edge_pvalue"]


def test_fixed_contracts_keep_the_dollar_method(monkeypatch):
    fixed, drawn = _run(monkeypatch, 1, sizing="fixed_contracts")
    sized, _ = _run(monkeypatch, 1)
    assert drawn is None and fixed["mc_tail_method"] == "closed trades"
    assert (sized["mc_tail_method"], sized["mc_tail_block"]) == ("daily returns", 21)
