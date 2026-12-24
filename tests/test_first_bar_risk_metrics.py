# tests/test_first_bar_risk_metrics.py
"""
Regression tests for #612: Sharpe, max drawdown, Calmar and recovery days count
the first simulated bar, measured against initial_capital.

  TestEngineFirstBar   - run_portfolio_simulation on three-bar windows (first bar
                         loses, is flat, gains)
  TestMetricsBaseline  - calculate_advanced_metrics with and without initial_capital
"""
import os
import sys
from unittest.mock import patch
import numpy as np
import pandas as pd
import pytest
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
from helpers.portfolio_simulations import run_portfolio_simulation
from helpers.simulations import calculate_advanced_metrics

# The issue's config: fills at the open, no costs, rf 0, daily bars (252/yr).
CFG = dict(execution_time="open", slippage_pct=0., commission_per_share=0., risk_free_rate=0., htb_rate_annual=0.,
           volume_impact_coeff=0., max_pct_adv=0., position_sizing_method="fixed", max_portfolio_heat=1.,
           entry_priority="alphabetical", exclude_open_positions=False, include_delisted=False,
           entry_trigger="edge", timeframe="D", timeframe_multiplier=1, time_stop=None)
IDX = pd.bdate_range("2024-01-02", periods=4)   # bar 0 is warm-up; the window is IDX[1:]
C0 = 100_000.0


def _run(opens, closes, signal):
    df = pd.DataFrame(dict(Open=opens, Close=closes, High=np.maximum(opens, closes),
                           Low=np.minimum(opens, closes), Volume=1e9), index=IDX)
    with patch.dict("helpers.portfolio_simulations.CONFIG", CFG):
        return run_portfolio_simulation({"AAA": df}, {"AAA": pd.Series(signal, index=IDX)}, C0, 1.,
                                        None, None, None, {"type": "none"}, start_date=IDX[1])


class TestEngineFirstBar:
    def test_first_bar_loss_is_in_every_risk_metric(self):
        """Issue case: buy 1,000 @ 100 at the first open, close 80, then flat.
        Returns [-0.2, 0, 0]: Sharpe = mean/std(ddof=1)*sqrt(252) = -9.1652;
        MDD = 1 - 80k/100k = 0.20; Calmar = (0.8**(365.25/2) - 1) / 0.2 = -5.0."""
        r = _run([100., 100., 80., 80.], [100., 80., 80., 80.], [1, 0, 0, 0])
        assert r["portfolio_timeline"].tolist() == [80000.0] * 3
        assert r["pnl_percent"] == pytest.approx(-0.2)
        assert r["max_drawdown"] == pytest.approx(0.2)
        assert r["sharpe_ratio"] == pytest.approx(-9.165151389911678)
        assert r["calmar_ratio"] == pytest.approx(-5.0)

    def test_flat_first_bar_keeps_drawdown_calmar_recovery(self):
        """First bar in cash (equity = 100k), entry on bar 2 loses 20%.
        Drawdown, Calmar and recovery equal the curve-only result; Sharpe gains
        the flat bar's 0 return: returns [0, -0.2, 0] -> -9.1652."""
        r = _run([100., 100., 100., 80.], [100., 100., 80., 80.], [0, 1, 0, 0])
        assert r["portfolio_timeline"].iloc[0] == C0
        curve_only = calculate_advanced_metrics(r["trade_pnl_list"], r["portfolio_timeline"],
                                                [t["HoldDuration"] for t in r["trade_log"]])
        for key in ("max_drawdown", "calmar_ratio", "max_recovery_days", "avg_recovery_days"):
            assert r[key] == curve_only[key], key
        assert r["max_drawdown"] == pytest.approx(0.2)
        assert r["sharpe_ratio"] == pytest.approx(-9.165151389911678)

    def test_first_bar_gain_counts_toward_sharpe_and_calmar(self):
        """Buy @ 100, close 110, then 104.5 and flat. Returns [0.1, -0.05, 0]:
        Sharpe = 3.4641; MDD = 1 - 104.5/110 = 0.05 (peak is the 110k bar, not
        initial capital); Calmar = (1.045**(365.25/2) - 1) / 0.05 = 61944.44."""
        r = _run([100., 100., 110., 104.5], [100., 110., 104.5, 104.5], [1, 0, 0, 0])
        assert r["portfolio_timeline"].tolist() == pytest.approx([110000.0, 104500.0, 104500.0])
        assert r["pnl_percent"] == pytest.approx(0.045)
        assert r["max_drawdown"] == pytest.approx(0.05)
        assert r["sharpe_ratio"] == pytest.approx(3.464101615137755)
        assert r["calmar_ratio"] == pytest.approx(61944.441344259816, rel=1e-9)


_UNIT_CFG = {"risk_free_rate": 0.0, "timeframe": "D", "timeframe_multiplier": 1}


def _curve(values):
    return pd.Series(values, index=pd.to_datetime(["2024-01-03", "2024-01-04", "2024-01-05"]))


class TestMetricsBaseline:
    def test_recovery_counts_drawdown_that_starts_on_first_bar(self):
        """[80k, 90k, 100k] from 100k: the drawdown starts on bar 0 against the
        100k peak and recovers on 01-05, 2 days later; MDD 0.2."""
        with patch.dict("config.CONFIG", _UNIT_CFG):
            m = calculate_advanced_metrics([1.0], _curve([80000., 90000., 100000.]), [1], initial_capital=C0)
            base = calculate_advanced_metrics([1.0], _curve([80000., 90000., 100000.]), [1])
        assert m["max_recovery_days"] == 2
        assert m["max_drawdown"] == pytest.approx(0.2)
        assert base["max_recovery_days"] is None
        assert base["max_drawdown"] == 0

    def test_none_matches_omitted_argument(self):
        """initial_capital=None is the curve-only path: case A's flat curve gives 0 / 0 / inf."""
        tl = _curve([80000.] * 3)
        with patch.dict("config.CONFIG", _UNIT_CFG):
            a = calculate_advanced_metrics([-20000.0], tl, [1], initial_capital=None)
            b = calculate_advanced_metrics([-20000.0], tl, [1])
        assert a == b
        assert (a["max_drawdown"], a["sharpe_ratio"], a["calmar_ratio"]) == (0, 0, np.inf)

    def test_curve_starting_at_capital_keeps_drawdown_and_calmar(self):
        """A curve whose first point is initial_capital has no extra drawdown or growth."""
        tl = _curve([C0, 90000., 95000.])
        with patch.dict("config.CONFIG", _UNIT_CFG):
            a = calculate_advanced_metrics([-5000.0], tl, [1], initial_capital=C0)
            b = calculate_advanced_metrics([-5000.0], tl, [1])
        assert a["max_drawdown"] == b["max_drawdown"]
        assert a["calmar_ratio"] == b["calmar_ratio"]
