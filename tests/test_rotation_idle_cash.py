"""tests/test_rotation_idle_cash.py

Idle cash earns a return in the rotation engine (issue #516):
``rotation.cash_rate_annual`` (fixed rate, per trading day) and
``rotation.cash_sweep_symbol`` (idle cash follows an instrument's
close-to-close return).

Pure, deterministic, synthetic data, no network.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

from helpers import rotation
from helpers import registry as _registry
from helpers.registry import register_rotation

C0 = 100_000.0
DAILY_5PCT = 1.05 ** (1.0 / 252) - 1.0


# ---------------------------------------------------------------------------
# Synthetic helpers
# ---------------------------------------------------------------------------
def _make_df(closes, start="2020-01-01", opens=None, index=None):
    idx = index if index is not None else pd.date_range(start, periods=len(closes), freq="D")
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens, dtype=float) if opens is not None else c
    return pd.DataFrame(
        {"Open": o, "High": np.maximum(o, c) * 1.01, "Low": np.minimum(o, c) * 0.99,
         "Close": c, "Volume": 1e6},
        index=idx,
    )


def _cfg(initial_capital=C0, commission=0.0, slippage=0.0, alloc=0.10, **rot):
    r = {"enabled": True, "top_n": 1, "rebalance_days": 10, "weighting": "equal",
         "sell_buffer_rank": 0, "drift_trim_pct": 0.0}
    r.update(rot)
    return {
        "initial_capital": initial_capital,
        "allocation_per_trade": alloc,
        "max_position_pct": 1.0,
        "commission_per_share": commission,
        "slippage_pct": slippage,
        "rotation": r,
        "instruments": {"default_asset_class": "equity"},
    }


def _two_fund_universe(n=60):
    t = np.arange(n, dtype=float)
    return {
        "A": _make_df(100 + t * 0.5, opens=100 + t * 0.5 - 0.2),
        "B": _make_df(50 + t * 0.1, opens=50 + t * 0.1 + 0.05),
    }


def _rank_from(first_date, syms=("A",)):
    """Rank nothing (stay in cash) before *first_date*, then always *syms*."""
    def rank(data, rebalance_date, **kw):
        if rebalance_date < first_date:
            return {}
        return {s: float(len(syms) - i) for i, s in enumerate(syms) if s in data}
    return rank


def _always(syms=("A",)):
    return _rank_from(pd.Timestamp("1900-01-01"), syms)


def _golden_universe(n=90):
    """Noisy deterministic universe exercising rank drops, trims, adds and the
    regime gate (for the byte-for-byte default test)."""
    t = np.arange(n, dtype=float)
    out = {}
    for k, (drift, amp, ph) in {"P": (0.4, 3.0, 0.0), "Q": (0.25, 5.0, 1.3),
                                "R": (0.1, 2.0, 2.1), "S": (-0.05, 4.0, 0.7)}.items():
        c = 80 + drift * t + amp * np.sin(t / 4.0 + ph)
        out[k] = _make_df(c, opens=c + 0.3 * np.cos(t / 3.0 + ph))
    return out


def _golden_rank(data, rebalance_date, lookback=8, **kw):
    scores = {}
    for s, df in data.items():
        w = df.loc[:rebalance_date]
        if len(w) > lookback:
            scores[s] = float(w["Close"].iloc[-1] / w["Close"].iloc[-lookback - 1] - 1)
    return scores


def _golden_gate(data, rebalance_date):
    d = rebalance_date - pd.Timestamp("2020-01-01")
    return not (35 <= d.days < 55)


def _golden_cfg(**extra):
    return _cfg(commission=0.005, slippage=0.001, top_n=2, rebalance_days=7,
                sell_buffer_rank=1, drift_trim_pct=0.02, **extra)


# Pinned from origin/main BEFORE #516 (helpers/rotation.py at e76c7fc) on the
# golden scenario above — proves the default path is byte-for-byte unchanged.
# The scenario hits every exit path: Rank Drop, Rebalance Trim, Regime Off and
# End of Backtest.
GOLDEN_PNL_PERCENT = -0.0164925283132783
GOLDEN_TIMELINE_SUM = 9125814.604032326
GOLDEN_PROFITS = [
    1350.2598754339567, 1370.3659043834189, -1495.3493195387844, 1046.256638299038,
    -4533.620750429753, -31.229984066811767, 1755.1591390125259, 69.67686137913779,
    -2786.1914775688306, 159.94329231215852, 3726.055738345482, -2384.4463798590505,
]


# ---------------------------------------------------------------------------
# Default unchanged
# ---------------------------------------------------------------------------
class TestDefaultUnchanged:
    def _run(self, **extra):
        return rotation.run_rotation(_golden_universe(), _golden_rank, _golden_cfg(**extra),
                                     regime_gate=_golden_gate)

    def test_matches_pre_change_golden_master(self):
        res = self._run()
        assert res["pnl_percent"] == GOLDEN_PNL_PERCENT
        assert float(res["portfolio_timeline"].sum()) == GOLDEN_TIMELINE_SUM
        assert [t["Profit"] for t in res["trade_log"]] == GOLDEN_PROFITS

    @pytest.mark.parametrize("extra", [
        {"cash_rate_annual": 0.0},
        {"cash_sweep_symbol": None},
        {"cash_rate_annual": 0.0, "cash_sweep_symbol": None},
        {"cash_rate_annual": None, "cash_sweep_symbol": ""},
    ])
    def test_explicit_off_identical_to_absent(self, extra):
        base, off = self._run(), self._run(**extra)
        pd.testing.assert_series_equal(base["portfolio_timeline"], off["portfolio_timeline"],
                                       check_exact=True)
        assert base["trade_log"] == off["trade_log"]
        assert base["pnl_percent"] == off["pnl_percent"]
        assert "cash_interest_total" not in off
        assert "cash_yield_mode" not in off


# ---------------------------------------------------------------------------
# Fixed-rate accrual
# ---------------------------------------------------------------------------
class TestFixedRate:
    def _late_buy(self, rate):
        data = _two_fund_universe()
        first = data["A"].index[30]   # rebalance at idx 30 -> fill idx 31
        return data, rotation.run_rotation(data, _rank_from(first),
                                           _cfg(cash_rate_annual=rate))

    def test_exact_compounding_on_all_cash_account(self):
        _, res = self._late_buy(0.05)
        tl = res["portfolio_timeline"].to_numpy()
        for i in range(31):
            assert tl[i] == pytest.approx(C0 * (1 + DAILY_5PCT) ** i, rel=1e-12)
        assert res["cash_yield_mode"] == "fixed"

    def test_accrual_funds_later_buys(self):
        data, res = self._late_buy(0.05)
        _, base = self._late_buy(0.0)
        buy = res["trade_log"][0]
        assert buy["EntryDate"] == data["A"].index[31].isoformat()
        open31 = data["A"]["Open"].iloc[31]
        # Interest through the prior close (30 accrual days) funds the fill.
        assert buy["Shares"] == pytest.approx(C0 * (1 + DAILY_5PCT) ** 30 / open31, rel=1e-12)
        assert buy["Shares"] > base["trade_log"][0]["Shares"]

    def test_equity_rises_every_day_not_only_at_rebalances(self):
        _, res = self._late_buy(0.05)
        tl = res["portfolio_timeline"].to_numpy()[:31]
        assert np.all(np.diff(tl) > 0)
        # Rebalances are every 10 bars; days strictly between them still move.
        assert tl[5] > tl[4] > tl[3]

    def test_interest_only_on_idle_portion(self):
        data = _two_fund_universe()
        cfg = _cfg(cash_rate_annual=0.05, weighting="fixed_alloc", alloc=0.4,
                   rebalance_days=1000)
        res = rotation.run_rotation(data, _always(), cfg)
        (trade,) = res["trade_log"]          # single buy at idx 1, held to the end
        shares = trade["Shares"]
        closes = data["A"]["Close"].to_numpy()
        tl = res["portfolio_timeline"].to_numpy()
        for i in range(2, len(tl)):
            idle_prev = tl[i - 1] - shares * closes[i - 1]
            assert tl[i] - shares * closes[i] == pytest.approx(idle_prev * (1 + DAILY_5PCT),
                                                               rel=1e-12)
        idle_after_buy = tl[1] - shares * closes[1]
        assert idle_after_buy == pytest.approx(0.6 * C0 * (1 + DAILY_5PCT), rel=1e-9)

    def test_interest_not_in_trade_profit(self):
        data = _two_fund_universe(80)
        cutoff = data["A"].index[40]
        gate = lambda d, date: date < cutoff      # liquidate at idx 41's open
        cfg = _cfg(cash_rate_annual=0.08, commission=0.01, slippage=0.002,
                   rebalance_days=20, drift_trim_pct=10.0)
        res = rotation.run_rotation(data, _always(), cfg, regime_gate=gate)
        profits = [t["Profit"] for t in res["trade_log"]]
        assert res["trade_pnl_list"] == profits
        assert all(t["ExitReason"] != "End of Backtest" for t in res["trade_log"])
        final = res["portfolio_timeline"].iloc[-1]
        assert final == pytest.approx(C0 + sum(profits) + res["cash_interest_total"],
                                      rel=1e-12)
        assert res["cash_interest_total"] > 0

    def test_scale_invariant(self):
        data = _two_fund_universe()
        a = rotation.run_rotation(data, _always(), _cfg(cash_rate_annual=0.05,
                                                        weighting="fixed_alloc", alloc=0.5))
        b = rotation.run_rotation(data, _always(), _cfg(1_000_000.0, cash_rate_annual=0.05,
                                                        weighting="fixed_alloc", alloc=0.5))
        assert a["pnl_percent"] == pytest.approx(b["pnl_percent"], rel=1e-9)
        assert b["cash_interest_total"] == pytest.approx(a["cash_interest_total"] * 10, rel=1e-9)


# ---------------------------------------------------------------------------
# Sweep instrument
# ---------------------------------------------------------------------------
def _sweep_df(n=60, start="2020-01-01", index=None):
    t = np.arange(n, dtype=float)
    c = 100.0 * np.cumprod(1 + 0.0002 + 0.0001 * np.sin(t))
    return _make_df(c, start=start, index=index)


class TestSweep:
    def test_follows_sweep_returns_when_fully_in_cash(self):
        data = _two_fund_universe()
        data["SWEEP"] = _sweep_df()
        first = data["A"].index[30]
        res = rotation.run_rotation(data, _rank_from(first), _cfg(cash_sweep_symbol="SWEEP"))
        tl = res["portfolio_timeline"].to_numpy()
        s = data["SWEEP"]["Close"].to_numpy()
        for i in range(31):
            assert tl[i] == pytest.approx(C0 * s[i] / s[0], rel=1e-12)
        assert res["cash_yield_mode"] == "sweep"

    def test_sweep_never_traded_ranked_or_on_calendar(self):
        data = _two_fund_universe()
        # The sweep has EXTRA dates before and after the funds.
        data["SWEEP"] = _sweep_df(80, start="2019-12-22")
        seen = []

        def rank(d, date, **kw):
            seen.append(set(d))
            return {"SWEEP": 99.0, "A": 1.0}   # tries to rank the sweep first

        res = rotation.run_rotation(data, rank, _cfg(cash_sweep_symbol="SWEEP"))
        assert all("SWEEP" not in s for s in seen)
        assert {t["Symbol"] for t in res["trade_log"]} == {"A"}
        pd.testing.assert_index_equal(res["portfolio_timeline"].index, data["A"].index)

    def test_missing_bar_earns_zero_then_catches_up(self):
        data = _two_fund_universe()
        sw = _sweep_df()
        full = sw["Close"].to_numpy()
        data["SWEEP"] = sw.drop(sw.index[10])
        first = data["A"].index[30]
        res = rotation.run_rotation(data, _rank_from(first), _cfg(cash_sweep_symbol="SWEEP"))
        tl = res["portfolio_timeline"].to_numpy()
        assert tl[10] == tl[9]                                   # 0 on the gap
        assert tl[11] == pytest.approx(C0 * full[11] / full[0], rel=1e-12)  # caught up

    def test_cash_flow_inside_gap_is_attributed_per_day(self):
        """codex r1: a buy on a gap day must not forfeit the return the cash
        earned on the gap days BEFORE it (nor may a post-flow balance collect
        the whole span return). Sweep bars 29-31 missing, buy fills at idx 31."""
        data = _two_fund_universe()
        sw = _sweep_df()
        s = sw["Close"].to_numpy()
        data["SWEEP"] = sw.drop(sw.index[29:32])
        first = data["A"].index[30]
        # drift_trim_pct=10 -> no later drift adds; the idx-31 buy is the only fill.
        res = rotation.run_rotation(data, _rank_from(first),
                                    _cfg(cash_sweep_symbol="SWEEP", drift_trim_pct=10.0))
        tl = res["portfolio_timeline"].to_numpy()
        (trade,) = res["trade_log"]
        closes = data["A"]["Close"].to_numpy()
        B = tl[28]
        assert B == pytest.approx(C0 * s[28] / s[0], rel=1e-12)
        assert tl[29] == tl[30] == B                       # gap days: 0 on the day
        r31 = tl[31] - trade["Shares"] * closes[31]         # cash left after the buy
        g = (s[32] / s[28]) ** (1 / 4) - 1
        pending = 0.0
        for b in (B, B, r31, r31):
            pending += (b + pending) * g
        cash32 = tl[32] - trade["Shares"] * closes[32]
        assert cash32 == pytest.approx(r31 + pending, rel=1e-12)
        # The pre-buy gap days' return is kept (≈ B * 2 days of sweep return).
        assert pending > 0.9 * B * ((1 + g) ** 2 - 1)

    def test_late_start_earns_zero_before_and_warns_once(self, caplog):
        data = _two_fund_universe()
        idx = data["A"].index[10:]
        data["SWEEP"] = _sweep_df(len(idx), index=idx)
        s = data["SWEEP"]["Close"].to_numpy()
        first = data["A"].index[30]
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank_from(first),
                                        _cfg(cash_sweep_symbol="SWEEP"))
        tl = res["portfolio_timeline"].to_numpy()
        assert np.all(tl[:11] == C0)
        assert tl[15] == pytest.approx(C0 * s[5] / s[0], rel=1e-12)
        warns = [r for r in caplog.records if "SWEEP" in r.getMessage() and "starts on" in r.getMessage()]
        assert len(warns) == 1

    def test_sweep_missing_from_data_raises(self):
        with pytest.raises(ValueError, match="not present in data"):
            rotation.run_rotation(_two_fund_universe(), _always(),
                                  _cfg(cash_sweep_symbol="NOPE"))


# ---------------------------------------------------------------------------
# Config handling
# ---------------------------------------------------------------------------
class TestConfig:
    def test_both_set_raises(self):
        data = _two_fund_universe()
        data["SWEEP"] = _sweep_df()
        with pytest.raises(ValueError, match="mutually exclusive"):
            rotation.run_rotation(data, _always(),
                                  _cfg(cash_rate_annual=0.05, cash_sweep_symbol="SWEEP"))

    @pytest.mark.parametrize("bad", ["abc", float("nan"), -1.0, -2.0])
    def test_bad_rate_raises(self, bad):
        with pytest.raises(ValueError):
            rotation.run_rotation(_two_fund_universe(), _always(), _cfg(cash_rate_annual=bad))

    def test_defaults_declared(self):
        from config import CONFIG
        assert rotation._DEFAULT_ROTATION["cash_rate_annual"] == 0.0
        assert rotation._DEFAULT_ROTATION["cash_sweep_symbol"] is None
        assert CONFIG["rotation"]["cash_rate_annual"] == 0.0
        assert CONFIG["rotation"]["cash_sweep_symbol"] is None

    def test_config_entry_point_wiring(self):
        name = "test-idle-cash-cfg-rot"

        @register_rotation(name=name, params={})
        def _r(data, rebalance_date, **kw):
            return {"A": 1.0}

        try:
            data = _two_fund_universe()
            data["SWEEP"] = _sweep_df()
            cfg = _cfg(cash_sweep_symbol="SWEEP", weighting="fixed_alloc", alloc=0.5)
            cfg["rotation"]["rank_strategy"] = name
            res = rotation.run_rotation_from_config(data, cfg)
            assert res["cash_yield_mode"] == "sweep"
            assert res["cash_interest_total"] > 0

            cfg2 = _cfg(cash_rate_annual=0.05, weighting="fixed_alloc", alloc=0.5)
            cfg2["rotation"]["rank_strategy"] = name
            res2 = rotation.run_rotation_from_config(_two_fund_universe(), cfg2)
            assert res2["cash_yield_mode"] == "fixed"
            assert res2["cash_interest_total"] > 0
        finally:
            _registry._REGISTRY.pop(name, None)


# ---------------------------------------------------------------------------
# Review fixes (WhizIkem, PR #518): W1 shortfall, W2 cash-only, W3 intraday
# ---------------------------------------------------------------------------
class TestReviewFixes:
    def _gap_spend(self, caplog):
        """Sweep flat at 100 then 99.5 from idx 32; bars 29-31 missing; the
        only buy (top_n=1, equal weight -> all cash) fills at idx 31, inside
        the gap. The loss for gap days 29-30 lands on cash that was spent."""
        data = _two_fund_universe()
        c = np.full(60, 100.0)
        c[32:] = 99.5
        sw = _make_df(c)
        data["SWEEP"] = sw.drop(sw.index[29:32])
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank_from(data["A"].index[30]),
                                        _cfg(cash_sweep_symbol="SWEEP", drift_trim_pct=10.0))
        return data, res

    def test_w1_gap_spend_shortfall_kept_warned_and_recorded(self, caplog):
        data, res = self._gap_spend(caplog)
        (trade,) = res["trade_log"]
        tl = res["portfolio_timeline"].to_numpy()
        closes = data["A"]["Close"].to_numpy()
        assert tl[31] - trade["Shares"] * closes[31] == pytest.approx(0.0, abs=1e-6)
        # Loss attributed to the two gap days the cash was actually held.
        g = 0.995 ** (1 / 4) - 1
        B = tl[28]
        expected = 0.0
        for bal in (B, B, 0.0, 0.0):                # balances held over idx 29-32
            # W4: once the running balance is negative it holds no sweep
            # shares, so it stops compounding the loss.
            expected += max(bal + expected, 0.0) * g
        cash32 = tl[32] - trade["Shares"] * closes[32]
        assert cash32 == pytest.approx(expected, rel=1e-9)
        assert cash32 < 0                           # kept, never clamped
        assert res["cash_shortfall_max"] == pytest.approx(-cash32, rel=1e-9)
        assert res["cash_shortfall_first_date"] == data["A"].index[32].isoformat()
        warns = [r for r in caplog.records if "left cash at" in r.getMessage()]
        assert len(warns) == 1

    def test_w1_no_shortfall_reports_zero(self):
        data = _two_fund_universe()
        data["SWEEP"] = _sweep_df()
        res = rotation.run_rotation(data, _rank_from(data["A"].index[30]),
                                    _cfg(cash_sweep_symbol="SWEEP"))
        assert res["cash_shortfall_max"] == 0.0
        assert res["cash_shortfall_first_date"] is None

    @staticmethod
    def _never(data, rebalance_date, **kw):
        return {}

    def test_w2_cash_only_fixed_rate_returns_result(self):
        data = _two_fund_universe()
        res = rotation.run_rotation(data, self._never, _cfg(cash_rate_annual=0.05))
        assert res is not None
        tl = res["portfolio_timeline"].to_numpy()
        assert len(tl) == len(data["A"])
        for i in range(len(tl)):
            assert tl[i] == pytest.approx(C0 * (1 + DAILY_5PCT) ** i, rel=1e-12)
        assert res["cash_interest_total"] == pytest.approx(tl[-1] - C0, rel=1e-12)
        assert res["pnl_percent"] == pytest.approx(tl[-1] / C0 - 1, rel=1e-12)
        assert res["Trades"] == 0
        assert res["trade_log"] == [] and res["trade_pnl_list"] == []
        assert res["cash_yield_mode"] == "fixed"

    def test_w2_cash_only_sweep_returns_result(self):
        data = _two_fund_universe()
        data["SWEEP"] = _sweep_df()
        res = rotation.run_rotation(data, self._never, _cfg(cash_sweep_symbol="SWEEP"))
        s = data["SWEEP"]["Close"].to_numpy()
        assert res["portfolio_timeline"].iloc[-1] == pytest.approx(C0 * s[-1] / s[0], rel=1e-12)
        assert res["Trades"] == 0

    def test_c1_cash_only_equity_metrics_from_curve(self):
        """codex C1: a cash-only run must report drawdown/Sharpe from its equity
        curve, not calculate_advanced_metrics' empty-pnl_list defaults."""
        data = _two_fund_universe()
        t = np.arange(60, dtype=float)
        c = 100.0 + 5.0 * np.sin(t / 6.0)              # sweep that falls and rises
        data["SWEEP"] = _make_df(c)
        res = rotation.run_rotation(data, self._never, _cfg(cash_sweep_symbol="SWEEP"))
        tl = res["portfolio_timeline"]
        dd = abs(((tl - tl.cummax()) / tl.cummax()).min())
        assert dd > 0.05
        assert res["max_drawdown"] == pytest.approx(dd, rel=1e-12)
        assert res["sharpe_ratio"] != 0
        assert res["win_rate"] == 0 and res["profit_factor"] == 0
        assert res["avg_trade_duration"] == 0

    def test_w2_legacy_no_trade_run_still_none(self):
        assert rotation.run_rotation(_two_fund_universe(), self._never, _cfg()) is None

    def test_w3_intraday_accrues_once_per_session(self):
        # Two sessions of 300 one-minute bars each.
        d1 = pd.date_range("2024-01-02 14:30", periods=300, freq="min")
        d2 = pd.date_range("2024-01-03 14:30", periods=300, freq="min")
        idx = d1.append(d2)
        data = {"A": _make_df(np.full(len(idx), 100.0), index=idx)}
        # A late buy (signal idx 450 -> fill 451) so a trade exists either way.
        res = rotation.run_rotation(data, _rank_from(idx[450]),
                                    _cfg(cash_rate_annual=0.05, rebalance_days=50))
        tl = res["portfolio_timeline"].to_numpy()
        assert np.all(tl[:300] == C0)                       # session 1: no day elapsed
        assert np.all(tl[300:451] == pytest.approx(C0 * (1 + DAILY_5PCT), rel=1e-12))
        assert res["cash_interest_total"] == pytest.approx(C0 * DAILY_5PCT, rel=1e-12)


class TestWithEntryGate:
    """Merge of #517 (entry_gate) into #518: both result-key sets coexist, and a
    closed entry gate leaves the account in cash that still earns the rate."""

    def test_closed_entry_gate_cash_earns_and_both_key_sets_present(self):
        data = _two_fund_universe()
        res = rotation.run_rotation(data, _always(), _cfg(cash_rate_annual=0.05),
                                    entry_gate=lambda d, date: False)
        assert res["trade_log"] == []
        tl = res["portfolio_timeline"].to_numpy()
        for i in range(len(tl)):
            assert tl[i] == pytest.approx(C0 * (1 + DAILY_5PCT) ** i, rel=1e-12)
        assert res["cash_yield_mode"] == "fixed"
        assert res["cash_interest_total"] == pytest.approx(tl[-1] - C0, rel=1e-12)
        assert res["entry_gate_closed_rebalances"] > 0
        assert res["entry_gate_blocked_entries"] > 0
        assert res["entry_gate_errors"] == 0

    def test_open_entry_gate_matches_no_gate(self):
        data = _two_fund_universe()
        cfg = _cfg(cash_rate_annual=0.05, weighting="fixed_alloc", alloc=0.4)
        gated = rotation.run_rotation(data, _always(), cfg, entry_gate=lambda d, date: True)
        plain = rotation.run_rotation(data, _always(), cfg)
        assert gated["trade_log"] == plain["trade_log"]
        assert gated["cash_interest_total"] == plain["cash_interest_total"]
        pd.testing.assert_series_equal(gated["portfolio_timeline"], plain["portfolio_timeline"])


class TestReviewFixesRound2:
    """Whiz's review at 1581ba5: W4 (a negative cash balance moved with later
    sweep prices) and W5 (a constant-return cash-only curve gave a huge Sharpe
    from rounding noise)."""

    def test_w4_negative_balance_does_not_move_with_later_sweep_prices(self, caplog):
        """The W1 scenario, then the sweep jumps 20% while cash is still
        negative: the debt stays fixed in dollars."""
        data = _two_fund_universe()
        c = np.full(60, 100.0)
        c[32:] = 99.5
        c[40:] = 119.4                     # +20% later, while cash is negative
        sw = _make_df(c)
        data["SWEEP"] = sw.drop(sw.index[29:32])
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank_from(data["A"].index[30]),
                                        _cfg(cash_sweep_symbol="SWEEP", drift_trim_pct=10.0))
        (trade,) = res["trade_log"]
        tl = res["portfolio_timeline"].to_numpy()
        closes = data["A"]["Close"].to_numpy()
        cash = tl - trade["Shares"] * closes
        assert cash[32] < 0
        # Unchanged from day 32 to the end, through the +20% sweep move.
        np.testing.assert_allclose(cash[32:], cash[32], rtol=0, atol=1e-9)
        assert res["cash_shortfall_max"] == pytest.approx(-cash[32], rel=1e-12)

    def test_w4_positive_balances_unchanged(self):
        """Positive balances still earn the full sweep return (no regression)."""
        data = _two_fund_universe()
        data["SWEEP"] = _sweep_df()
        res = rotation.run_rotation(data, self._never, _cfg(cash_sweep_symbol="SWEEP"))
        s = data["SWEEP"]["Close"].to_numpy()
        assert res["portfolio_timeline"].iloc[-1] == pytest.approx(C0 * s[-1] / s[0], rel=1e-12)

    @staticmethod
    def _never(data, rebalance_date, **kw):
        return {}

    @pytest.mark.parametrize("g", [0.04, 0.05, 0.0525])
    def test_w5_constant_growth_sweep_sharpe_is_zero(self, g):
        data = _two_fund_universe()
        t = np.arange(60, dtype=float)
        data["SWEEP"] = _make_df(100 * (1 + g) ** (t / 252))
        res = rotation.run_rotation(data, self._never, _cfg(cash_sweep_symbol="SWEEP"))
        assert res["sharpe_ratio"] == 0

    def test_w5_varying_sweep_keeps_its_sharpe(self):
        data = _two_fund_universe()
        t = np.arange(60, dtype=float)
        data["SWEEP"] = _make_df(100.0 + 5.0 * np.sin(t / 6.0))
        res = rotation.run_rotation(data, self._never, _cfg(cash_sweep_symbol="SWEEP"))
        assert res["sharpe_ratio"] != 0 and abs(res["sharpe_ratio"]) < 1e3


class TestFirstPointIsStartingBalance612:
    """#612: rotation seeds its curve with the starting cash and fills at the next
    Open, so point 0 is initial_capital and rotation does not pass it to
    calculate_advanced_metrics (that would add a zero-return bar)."""
    def test_first_point_is_initial_capital_with_trades(self):
        res = rotation.run_rotation(_two_fund_universe(), _always(), _cfg())
        assert len(res["trade_log"]) > 0
        assert res["portfolio_timeline"].iloc[0] == C0
