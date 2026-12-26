"""The MC tail-risk and DD-realism tests use compounded daily account returns (#768)."""
import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main
from config import CONFIG
from helpers.mc_scoring import simulate_daily_drawdowns

DAYS = pd.bdate_range("2004-01-01", periods=2500, tz="UTC")


def _curve(yearly_growth, seed=0):
    noise = np.random.default_rng(seed).normal(0, 0.01, len(DAYS))
    daily = (1 + yearly_growth) ** (1 / 252) * np.exp(noise - noise.mean())
    return pd.Series(100_000.0 * np.cumprod(daily), index=DAYS)


@pytest.mark.parametrize("sampling", ["iid", "block"])
def test_growth_does_not_inflate_the_simulated_drawdown(sampling):
    tail = [np.percentile(simulate_daily_drawdowns(
        _curve(growth), 100_000.0, 300, np.random.default_rng(1), sampling)[1], 95)
        for growth in (0.05, 0.20, 0.50)]
    assert 1 > tail[0] > tail[1] > tail[2]


def test_first_day_loss_and_intraday_bars():
    """The start is the initial capital, and intraday bars count as one day."""
    index = pd.to_datetime(["2024-01-02 10:00", "2024-01-02 16:00", "2024-01-03 16:00"], utc=True)
    curve = pd.Series([50_000.0, 90_000.0, 95_000.0], index=index)
    historical, _ = simulate_daily_drawdowns(curve, 100_000.0, 5, np.random.default_rng(1))
    assert historical == pytest.approx(0.10)


def test_wiped_out_account_is_a_full_drawdown():
    curve = pd.Series([90_000.0, -5_000.0, 20_000.0], index=DAYS[:3])
    historical, simulated = simulate_daily_drawdowns(
        curve, 100_000.0, 200, np.random.default_rng(1))
    assert historical == 1.0
    assert np.isfinite(simulated).all() and simulated.max() == 1.0


def _run(monkeypatch, symbols, seed=42):
    """Real pipeline: the same price path held in ``symbols`` equal positions."""
    for key, value in {"min_trades_for_mc": 5, "num_mc_simulations": 300, "mc_sampling": "iid",
                       "random_seed": seed, "allocation_per_trade": 0.9 / symbols,
                       "max_portfolio_heat": 1.0, "max_pct_adv": 0.0,
                       "commission_per_share": 0.0}.items():
        monkeypatch.setitem(CONFIG, key, value)
    price = 100 * np.exp(np.cumsum(np.random.default_rng(3).normal(0.0002, 0.02, len(DAYS))))
    bars = pd.DataFrame({"Open": price, "High": price * 1.01, "Low": price * 0.99,
                         "Close": price, "Volume": 1e9}, index=DAYS)

    def toggle(df, **_):
        signal = pd.Series(0, index=df.index)
        signal.iloc[1::20], signal.iloc[16::20] = 1, -1
        return df.assign(Signal=signal)

    captured = {}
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
