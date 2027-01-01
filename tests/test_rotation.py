"""tests/test_rotation.py

Tests for the cross-sectional rotation mechanism (issue #294) and the QA
findings F1-F7 raised on PR #296.

Covers:
- registry: kind="rotation" registration + register_rotation sugar + backward
  compatibility of the classic signal path;
- portfolio construction (top-N selection, equal weighting);
- rebalance / rank-drop / regime mechanics;
- F1 no same-bar look-ahead (decide on signal bar, fill at next bar's Open);
- F2 no zero-duration same-bar buy+sell round trips;
- F4 coherent weighting over exactly-held names;
- F5 drift add/top-up of under-weight holdings;
- F6 a real (non-tautological) sell-buffer churn assertion;
- F7 config-driven entry point honoring rotation.enabled / rank_strategy;
- config-key validation;
- CRITICAL: scale-invariance regression — 100k vs 1M produce identical %
  returns and proportional share counts (the #293 lesson).

Pure, deterministic, no network.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from helpers import rotation
from helpers.registry import (
    register_strategy,
    register_rotation,
    REGISTRY,
    SIGNAL,
    ROTATION,
)


# ---------------------------------------------------------------------------
# Deterministic synthetic universe
# ---------------------------------------------------------------------------
def _make_df(prices, start="2020-01-01", opens=None):
    idx = pd.date_range(start, periods=len(prices), freq="D")
    p = np.asarray(prices, dtype=float)
    o = np.asarray(opens, dtype=float) if opens is not None else p
    return pd.DataFrame(
        {"Open": o, "High": np.maximum(o, p) * 1.01, "Low": np.minimum(o, p) * 0.99,
         "Close": p, "Volume": 1e6},
        index=idx,
    )


def _linear_universe(n_days=120):
    """Four symbols with strictly ordered, monotonic uptrends so the momentum
    ranking is deterministic: STRONG > MID > WEAK > FLAT every day."""
    base = np.arange(n_days, dtype=float)
    return {
        "STRONG": _make_df(100 + base * 2.0),
        "MID": _make_df(100 + base * 1.0),
        "WEAK": _make_df(100 + base * 0.3),
        "FLAT": _make_df(100 + base * 0.0 + 100.0),  # constant 200
    }


def _momentum_rank(lookback=20):
    def rank(data, rebalance_date, **kwargs):
        scores = {}
        for sym, df in data.items():
            w = df.loc[:rebalance_date]
            if len(w) <= lookback:
                continue
            past = w["Close"].iloc[-lookback - 1]
            now = w["Close"].iloc[-1]
            if past > 0:
                scores[sym] = float(now / past - 1.0)
        return scores
    return rank


def _base_config(initial_capital=100_000.0, **rotation_overrides):
    rot = {
        "enabled": True,
        "top_n": 2,
        "rebalance_days": 21,
        "weighting": "equal",
        "sell_buffer_rank": 0,
        "drift_trim_pct": 0.0,
    }
    rot.update(rotation_overrides)
    return {
        "initial_capital": initial_capital,
        "allocation_per_trade": 0.10,
        "max_position_pct": 1.0,
        "commission_per_share": 0.0,
        "slippage_pct": 0.0,
        "rotation": rot,
        "instruments": {"default_asset_class": "equity"},
    }


# ---------------------------------------------------------------------------
# Registry: kind + backward compat
# ---------------------------------------------------------------------------
class TestRegistryKind:
    def test_register_rotation_sets_kind(self):
        name = "test-rot-plugin-xyz"

        @register_rotation(name=name, params={"lookback": 10})
        def _r(data, rebalance_date, **kwargs):
            return list(data.keys())

        entry = REGISTRY[name]
        assert entry["kind"] == ROTATION
        assert entry["logic"] is _r
        assert entry["params"] == {"lookback": 10}
        assert entry["regime_gate"] is None

    def test_register_strategy_defaults_to_signal_kind(self):
        name = "test-sig-plugin-xyz"

        @register_strategy(name=name)
        def _s(df, **kwargs):
            return df

        entry = REGISTRY[name]
        assert entry["kind"] == SIGNAL
        assert set(["logic", "dependencies", "params"]).issubset(entry.keys())

    def test_get_active_strategies_excludes_rotation(self, monkeypatch):
        from helpers import registry

        name_rot = "test-active-rot"
        name_sig = "test-active-sig"

        @register_rotation(name=name_rot)
        def _r(data, rebalance_date, **kwargs):
            return []

        @register_strategy(name=name_sig)
        def _s(df, **kwargs):
            return df

        import config as _cfg
        monkeypatch.setitem(_cfg.CONFIG, "strategies", "all")

        active = registry.get_active_strategies(directory="does_not_exist_dir")
        assert name_sig in active
        assert name_rot not in active

    def test_get_rotation_strategies_returns_only_rotation(self):
        from helpers import registry

        name_rot = "test-getrot-rot"

        @register_rotation(name=name_rot)
        def _r(data, rebalance_date, **kwargs):
            return []

        rots = registry.get_rotation_strategies(directory="does_not_exist_dir")
        assert name_rot in rots
        assert all(e["kind"] == ROTATION for e in rots.values())


# ---------------------------------------------------------------------------
# Rebalance calendar + ranking normalisation
# ---------------------------------------------------------------------------
class TestHelpers:
    def test_build_rebalance_dates_stride_and_last(self):
        data = _linear_universe(n_days=100)
        dates = rotation.build_rebalance_dates(data, rebalance_days=21)
        all_dates = sorted(set(data["STRONG"].index))
        assert dates[0] == all_dates[0]
        assert dates[-1] == all_dates[-1]
        assert dates[1] == all_dates[21]

    def test_normalise_ranking_dict_sorts_desc(self):
        out = rotation._normalise_ranking({"A": 0.1, "B": 0.9, "C": 0.5})
        assert out == ["B", "C", "A"]

    def test_normalise_ranking_list_passthrough(self):
        assert rotation._normalise_ranking(["X", "Y"]) == ["X", "Y"]

    def test_normalise_ranking_none_empty(self):
        assert rotation._normalise_ranking(None) == []

    def test_carry_forward_close_fills_gap(self):
        df = _make_df([10, 11, 12], start="2020-01-01")
        # A date between bars carries the last known close forward.
        gap = pd.Timestamp("2020-01-02T12:00:00")
        assert rotation._carry_forward_close(df, gap) == 11.0
        # A date before the first bar -> NaN.
        assert np.isnan(rotation._carry_forward_close(df, pd.Timestamp("2019-12-01")))


# ---------------------------------------------------------------------------
# Portfolio construction
# ---------------------------------------------------------------------------
class TestConstruction:
    def test_top_n_selection_holds_strongest(self):
        data = _linear_universe()
        cfg = _base_config(top_n=2)
        res = rotation.run_rotation(data, _momentum_rank(), cfg)
        assert res is not None
        held = {t["Symbol"] for t in res["trade_log"]}
        assert held == {"STRONG", "MID"}

    def test_equal_weight_two_positions_half_each(self):
        # Suppress drift churn (drift_trim_pct high) so each symbol has exactly one
        # closing trade whose entry notional is the original equal-weight sizing.
        data = _linear_universe()
        cfg = _base_config(top_n=2, rebalance_days=21, drift_trim_pct=99.0)
        res = rotation.run_rotation(data, _momentum_rank(), cfg)
        assert res is not None
        entries = {t["Symbol"]: t["EntryPrice"] * t["Shares"] for t in res["trade_log"]}
        assert set(entries) == {"STRONG", "MID"}
        # Equity is 100% cash at the first buy -> 50% each, exact with fractional
        # shares and zero commission/slippage.
        for notional in entries.values():
            assert notional == pytest.approx(50_000.0, rel=1e-9)

    def test_result_shape_matches_pipeline(self):
        data = _linear_universe()
        res = rotation.run_rotation(data, _momentum_rank(), _base_config())
        for key in ("trade_log", "portfolio_timeline", "trade_pnl_list",
                    "initial_capital", "pnl_percent", "Trades",
                    "max_drawdown", "sharpe_ratio", "win_rate"):
            assert key in res
        assert isinstance(res["portfolio_timeline"], pd.Series)
        t0 = res["trade_log"][0]
        for key in ("Symbol", "EntryDate", "ExitDate", "EntryPrice", "ExitPrice",
                    "Shares", "Profit", "ProfitPct", "HoldDuration", "ExitReason",
                    "InitialRisk", "RMultiple", "is_win"):
            assert key in t0

    def test_empty_data_returns_none(self):
        assert rotation.run_rotation({}, _momentum_rank(), _base_config()) is None


# ---------------------------------------------------------------------------
# F1: no same-bar look-ahead — decide on signal bar, fill at NEXT bar Open
# ---------------------------------------------------------------------------
class TestNoLookAhead:
    def _spike_universe(self):
        # A rises steadily; C is worthless until a one-bar spike on d3.
        # Open == Close for a clean fill-price assertion.
        A = _make_df([10, 11, 12, 13, 14, 15, 16, 17])
        B = _make_df([9, 9, 9, 9, 9, 9, 9, 9])
        C = _make_df([1, 1, 1, 100, 1, 1, 1, 1])
        return {"A": A, "B": B, "C": C}

    def _close_ranker(self):
        # Ranks purely by the Close ON the rebalance date (no history needed).
        def rank(data, rebalance_date, **kwargs):
            return {s: rotation._price(df, rebalance_date, "Close")
                    for s, df in data.items()
                    if rebalance_date in df.index}
        return rank

    def test_execution_bar_not_visible_to_ranking(self):
        data = self._spike_universe()
        cfg = _base_config(top_n=1, rebalance_days=1, drift_trim_pct=99.0)
        res = rotation.run_rotation(data, self._close_ranker(), cfg)
        assert res is not None
        d3 = pd.Timestamp("2020-01-04").isoformat()  # the spike bar
        # If the ranking could see the execution bar (d3), the d2->d3 rebalance
        # would rank C highest and buy it. With correct next-bar execution the
        # decision uses d2 (C worthless) so C is NEVER entered on the spike bar.
        c_entries_on_spike = [t for t in res["trade_log"]
                              if t["Symbol"] == "C" and t["EntryDate"] == d3]
        assert c_entries_on_spike == []

    def test_fill_is_next_bar_open_not_signal_bar(self):
        # Distinct Open != Close so we can tell which bar the fill used.
        opens = [10, 20, 30, 40, 50, 60]
        closes = [11, 21, 31, 41, 51, 61]
        data = {"ONLY": _make_df(closes, opens=opens),
                "CASH": _make_df([5, 5, 5, 5, 5, 5], opens=[5, 5, 5, 5, 5, 5])}

        def rank(data_, rebalance_date, **kwargs):
            # ONLY always wins; decision is made on the signal bar.
            return {"ONLY": 1.0, "CASH": 0.0} if rebalance_date in data_["ONLY"].index else {}

        cfg = _base_config(top_n=1, rebalance_days=1, drift_trim_pct=99.0)
        res = rotation.run_rotation(data, rank, cfg)
        assert res is not None
        first = min(res["trade_log"], key=lambda t: t["EntryDate"])
        # First rebalance signals on d0 and MUST fill at d1's Open (20), never d0's.
        assert first["Symbol"] == "ONLY"
        assert first["EntryPrice"] == pytest.approx(20.0)
        assert first["EntryDate"] == pd.Timestamp("2020-01-02").isoformat()


# ---------------------------------------------------------------------------
# F2: no zero-duration same-bar buy+sell round trips
# ---------------------------------------------------------------------------
class TestNoZeroDurationRoundTrip:
    def test_no_trade_has_same_entry_and_exit_date(self):
        data = _linear_universe()
        res = rotation.run_rotation(data, _momentum_rank(), _base_config(top_n=2))
        assert res is not None
        for t in res["trade_log"]:
            assert t["EntryDate"] != t["ExitDate"], (
                f"same-bar round trip: {t}")
            assert t["HoldDuration"] >= 1

    def test_terminal_close_is_end_of_backtest_mtm(self):
        data = _linear_universe()
        res = rotation.run_rotation(data, _momentum_rank(), _base_config(top_n=2))
        # Open positions are closed via an EoB mark, not a buy+sell friction trade.
        assert any(t["ExitReason"] == "End of Backtest" for t in res["trade_log"])


# ---------------------------------------------------------------------------
# F4 / F5 / mechanics: rank-drop, regime, drift add & trim, buffer
# ---------------------------------------------------------------------------
class TestMechanics:
    def test_rank_drop_triggers_sell(self):
        n = 80
        base = np.arange(n, dtype=float)
        up_then_flat = np.concatenate([100 + base[:40] * 3.0, np.full(40, 100 + 39 * 3.0)])
        flat_then_up = np.concatenate([np.full(40, 100.0), 100 + base[:40] * 5.0])
        data = {
            "EARLY": _make_df(up_then_flat),
            "LATE": _make_df(flat_then_up),
            "NOISE": _make_df(100 + base * 0.1),
        }
        cfg = _base_config(top_n=1, rebalance_days=10, sell_buffer_rank=0)
        res = rotation.run_rotation(data, _momentum_rank(lookback=10), cfg)
        assert res is not None
        reasons = {t["ExitReason"] for t in res["trade_log"]}
        assert "Rank Drop" in reasons
        symbols = {t["Symbol"] for t in res["trade_log"]}
        assert "EARLY" in symbols and "LATE" in symbols

    def test_regime_gate_off_liquidates(self):
        data = _linear_universe()

        def gate(_data, date):
            return pd.Timestamp(date) < pd.Timestamp("2020-02-10")

        cfg = _base_config(top_n=2, rebalance_days=10)
        res = rotation.run_rotation(data, _momentum_rank(), cfg, regime_gate=gate)
        assert res is not None
        reasons = [t["ExitReason"] for t in res["trade_log"]]
        assert "Regime Off" in reasons
        tl = res["portfolio_timeline"]
        # After liquidation the book is pure cash -> the tail is flat.
        assert tl.iloc[-1] == pytest.approx(tl.iloc[-5], rel=1e-9)

    def test_drift_add_tops_up_underweight_holding(self):
        # A declines after entry so its value drifts BELOW target; with drift
        # rebalancing on it must be topped up (more shares accumulated) vs a run
        # where rebalancing is suppressed. B is flat to provide the second slot.
        decline = np.concatenate([np.linspace(100, 100, 10),
                                   np.linspace(100, 40, 70)])
        flat = np.full(80, 100.0)
        data = {"A": _make_df(decline), "B": _make_df(flat)}

        def rank(data_, rebalance_date, **kwargs):
            # Fixed ranking: A then B, both always eligible after some history.
            out = {}
            for s in ("A", "B"):
                if rebalance_date in data_[s].index:
                    out[s] = 2.0 if s == "A" else 1.0
            return out

        cfg_add = _base_config(top_n=2, rebalance_days=10, drift_trim_pct=0.0)
        cfg_none = _base_config(top_n=2, rebalance_days=10, drift_trim_pct=99.0)
        res_add = rotation.run_rotation(data, rank, cfg_add)
        res_none = rotation.run_rotation(data, rank, cfg_none)
        assert res_add is not None and res_none is not None

        def a_shares(res):
            a_trades = [t for t in res["trade_log"] if t["Symbol"] == "A"]
            # total shares that eventually exited A (trims + final close)
            return sum(t["Shares"] for t in a_trades)

        # With top-ups the accumulated A share count strictly exceeds the
        # no-rebalance baseline (which only ever holds the initial buy).
        assert a_shares(res_add) > a_shares(res_none)

    def test_sell_buffer_reduces_churn(self):
        # Two anti-phase oscillators: without a buffer the top_n=1 leader flips
        # every phase and churns; a buffer keeps the incumbent while it stays
        # within the band, strictly cutting the trade count.
        n = 120
        t = np.arange(n, dtype=float)
        wave = np.sin(2 * np.pi * t / 40.0)
        A = _make_df(100 + 8 * wave)
        B = _make_df(100 - 8 * wave)
        data = {"A": A, "B": B}
        cfg_nb = _base_config(top_n=1, rebalance_days=5, sell_buffer_rank=0,
                              drift_trim_pct=99.0)
        cfg_b = _base_config(top_n=1, rebalance_days=5, sell_buffer_rank=1,
                             drift_trim_pct=99.0)
        res_nb = rotation.run_rotation(data, _momentum_rank(lookback=10), cfg_nb)
        res_b = rotation.run_rotation(data, _momentum_rank(lookback=10), cfg_b)
        assert res_nb is not None and res_b is not None
        # Real assertion (F6): the buffer STRICTLY reduces the number of trades.
        assert res_b["Trades"] < res_nb["Trades"]

    def test_weights_never_exceed_one_with_fixed_alloc(self):
        # fixed_alloc with alloc 0.5 on top_n=3 would sum to 1.5 pre-normalisation;
        # the framework must normalise so the book never over-commits (F4).
        data = _linear_universe()
        # drift_trim_pct pinned high so no later drift-add/trim can fold
        # into a name's position before the backtest ends — the trade_log
        # row for each name then reflects *only* the very first buy, with
        # nothing else blended into its EntryPrice/Shares.
        cfg = _base_config(top_n=3, rebalance_days=21, weighting="fixed_alloc",
                            drift_trim_pct=99.0)
        cfg["allocation_per_trade"] = 0.5
        res = rotation.run_rotation(data, _momentum_rank(), cfg)
        assert res is not None

        # Equity curve must never require negative cash.
        tl = res["portfolio_timeline"]
        assert (tl > 0).all()

        # Real check on the normalisation itself, not a positivity proxy: at
        # the very first rebalance (no existing positions, so every fill is a
        # fresh buy against known starting equity), each name's entry notional
        # must reflect the normalised (not raw) weight — 0.5 / 1.5 = 1/3 each,
        # not 0.5 each — and the three together must not exceed capital. A
        # disabled `total_w > 1.0` normalisation still passes the positivity
        # check above (buys are clamped by `_over_budget`, not rejected) but
        # produces unequal, order-dependent notionals here: the first name(s)
        # processed get their full raw (uncapped) weight, and whichever name
        # is processed last is starved of whatever cash remains.
        first_date = min(t["EntryDate"] for t in res["trade_log"])
        first_trades = [t for t in res["trade_log"] if t["EntryDate"] == first_date]
        symbols_entered = {t["Symbol"] for t in first_trades}
        assert symbols_entered == {"STRONG", "MID", "WEAK"}

        notional_by_symbol = {}
        for t in first_trades:
            notional_by_symbol[t["Symbol"]] = (
                notional_by_symbol.get(t["Symbol"], 0.0) + t["Shares"] * t["EntryPrice"]
            )

        assert sum(notional_by_symbol.values()) <= cfg["initial_capital"] * (1 + 1e-6)

        expected_each = cfg["initial_capital"] * (0.5 / 1.5)
        for notional in notional_by_symbol.values():
            assert notional == pytest.approx(expected_each, rel=0.05)


# ---------------------------------------------------------------------------
# F7: config-driven entry point honoring rotation.enabled / rank_strategy
# ---------------------------------------------------------------------------
class TestConfigDriven:
    def test_disabled_returns_none(self):
        data = _linear_universe()
        cfg = _base_config()
        cfg["rotation"]["enabled"] = False
        assert rotation.run_rotation_from_config(data, cfg) is None

    def test_missing_rank_strategy_returns_none(self):
        data = _linear_universe()
        cfg = _base_config()
        cfg["rotation"]["rank_strategy"] = None
        assert rotation.run_rotation_from_config(data, cfg) is None

    def test_runs_named_registered_plugin(self):
        name = "test-cfg-driven-rot"

        @register_rotation(name=name, params={})
        def _r(data, rebalance_date, **kwargs):
            # rank by close level on the rebalance date
            return {s: rotation._price(df, rebalance_date, "Close")
                    for s, df in data.items() if rebalance_date in df.index}

        data = _linear_universe()
        cfg = _base_config(top_n=2)
        cfg["rotation"]["rank_strategy"] = name
        res = rotation.run_rotation_from_config(data, cfg)
        assert res is not None
        assert res["Trades"] > 0


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------
class TestConfigValidation:
    def test_rotation_keys_recognised(self):
        from helpers.config_validator import validate_config, KNOWN_KEYS
        assert "rotation" in KNOWN_KEYS
        assert "max_position_pct" in KNOWN_KEYS
        cfg = {"rotation": {"enabled": True}, "max_position_pct": 0.25}
        warnings = validate_config(cfg)
        assert not any("rotation" in w or "max_position_pct" in w for w in warnings)

    def test_config_py_has_rotation_disabled_by_default(self):
        from config import CONFIG
        assert CONFIG["rotation"]["enabled"] is False
        assert CONFIG["max_position_pct"] == 1.0


# ---------------------------------------------------------------------------
# CRITICAL: scale invariance (issue #293)
# ---------------------------------------------------------------------------
class TestScaleInvariance:
    def test_returns_identical_across_capital_scales(self):
        data = _linear_universe()
        rank = _momentum_rank()

        res_100k = rotation.run_rotation(data, rank, _base_config(100_000.0, top_n=2))
        res_1m = rotation.run_rotation(data, rank, _base_config(1_000_000.0, top_n=2))

        assert res_100k["pnl_percent"] == pytest.approx(res_1m["pnl_percent"], rel=1e-9)
        assert res_100k["max_drawdown"] == pytest.approx(res_1m["max_drawdown"], rel=1e-9)
        assert res_100k["Trades"] == res_1m["Trades"]

        # Same deterministic order in both runs -> pair by index; shares & profit
        # scale by exactly 10x.
        for a, b in zip(res_100k["trade_log"], res_1m["trade_log"]):
            assert a["Symbol"] == b["Symbol"]
            assert a["EntryDate"] == b["EntryDate"]
            assert b["Shares"] == pytest.approx(a["Shares"] * 10.0, rel=1e-9)
            assert b["Profit"] == pytest.approx(a["Profit"] * 10.0, rel=1e-9)

    def test_equity_curve_scales_proportionally(self):
        data = _linear_universe()
        rank = _momentum_rank()
        res_100k = rotation.run_rotation(data, rank, _base_config(100_000.0, top_n=2))
        res_1m = rotation.run_rotation(data, rank, _base_config(1_000_000.0, top_n=2))
        a = res_100k["portfolio_timeline"]
        b = res_1m["portfolio_timeline"]
        assert list(a.index) == list(b.index)
        ratio = (b / a).dropna()
        assert np.allclose(ratio.values, 10.0, rtol=1e-9)


# ---------------------------------------------------------------------------
# Regression: drift-loop trims must run before adds, so an add's fill cannot
# depend on the arbitrary order rank_fn returns names in (the single-pass ->
# two-pass restructuring of the drift-control loop, MED-1 in the second
# adversarial review).
# ---------------------------------------------------------------------------
class TestDriftLoopOrderIndependence:
    @staticmethod
    def _crash_rally_universe(n_days=80):
        # A crashes 50%, B rallies 2x, over the same middle stretch. With
        # top_n=2 BOTH names are held in BOTH runs below — only the order
        # rank_fn returns them in differs. B's trim (over-weight, since it
        # rallied) frees cash that A's add (under-weight, since it crashed)
        # needs in the same cycle.
        a = np.concatenate([np.full(20, 100.0), np.linspace(100, 50, 40), np.full(20, 50.0)])
        b = np.concatenate([np.full(20, 100.0), np.linspace(100, 200, 40), np.full(20, 200.0)])
        return {"A": _make_df(a), "B": _make_df(b)}

    def test_final_equity_independent_of_rank_return_order(self):
        data = self._crash_rally_universe()

        def rank_a_first(data_, rebalance_date, **kwargs):
            return {"A": 2.0, "B": 1.0}

        def rank_b_first(data_, rebalance_date, **kwargs):
            return {"B": 2.0, "A": 1.0}

        cfg = _base_config(top_n=2, rebalance_days=5, sell_buffer_rank=0,
                            drift_trim_pct=0.0, weighting="equal")

        res_a_first = rotation.run_rotation(data, rank_a_first, cfg)
        res_b_first = rotation.run_rotation(data, rank_b_first, cfg)
        assert res_a_first is not None and res_b_first is not None

        assert res_a_first["portfolio_timeline"].iloc[-1] == pytest.approx(
            res_b_first["portfolio_timeline"].iloc[-1], abs=1e-6
        )
        assert res_a_first["Trades"] == res_b_first["Trades"]


# ---------------------------------------------------------------------------
# Regression: zombie position when a symbol's data ends mid-backtest (the
# `_do_sell` carry-forward fallback added on top of the F1/F2 patch)
# ---------------------------------------------------------------------------
class TestDelistedSymbolLiquidation:
    def test_delisted_symbol_liquidates_not_zombies(self):
        # ENDS's data stops well before the backtest's terminal date; STAY
        # spans the full window and only outranks ENDS once ENDS's history is
        # exhausted. Regression for `_do_sell`'s carry-forward fallback: the
        # unpatched code silently no-op'd (`return`) when `exec_date` had no
        # bar for the symbol being sold (e.g. a delisting/provider dropout),
        # which left the position in `positions` forever. With top_n=1 that
        # permanently occupies the only slot, so the newly top-ranked name
        # (STAY) could never actually be bought.
        ends = _make_df(100 + np.arange(40, dtype=float))
        stay = _make_df(100 + np.arange(120, dtype=float) * 0.1)
        data = {"ENDS": ends, "STAY": stay}
        ends_last = ends.index[-1]

        def rank(data_, rebalance_date, **kwargs):
            if rebalance_date <= ends_last:
                return {"ENDS": 2.0}
            return {"STAY": 2.0}

        cfg = _base_config(top_n=1, rebalance_days=10, sell_buffer_rank=0,
                            drift_trim_pct=99.0)
        res = rotation.run_rotation(data, rank, cfg)
        assert res is not None

        ends_exits = [t for t in res["trade_log"] if t["Symbol"] == "ENDS"]
        assert len(ends_exits) == 1
        # Actively rank-dropped (via the carry-forward fallback), not left
        # open until a forced End of Backtest close.
        assert ends_exits[0]["ExitReason"] == "Rank Drop"

        # The freed top_n=1 slot must actually go to STAY once ENDS is
        # dropped -- the sharp regression check. Pre-fix, ENDS never leaves
        # `positions`, so `slots` stays 0 forever and this trade never exists.
        stay_entries = [t for t in res["trade_log"] if t["Symbol"] == "STAY"]
        assert len(stay_entries) >= 1


# ---------------------------------------------------------------------------
# Regression: a risk-off liquidation whose sell is skipped (no usable Open or
# Close on the fill bar) must leave that holding in the equity curve
# ---------------------------------------------------------------------------

class TestRiskOffSkippedSellStaysOnBook:
    """`_do_sell` skips a sale when the fill bar has no usable Open and no
    usable carry-forward Close, so the position stays in `positions`. The
    risk-off `_go_flat` snapshot must then still list it. Pre-fix it
    hard-coded an empty book, so the curve dropped the held name's value
    from the fill bar on, while the trade log still closed it at End of
    Backtest."""

    @staticmethod
    def _run(cadence, blank_fill_bar):
        # Flat prices and no costs: every trade books 0, so equity must stay
        # at 100,000 (apart from the blank bar itself, where AAA has no price).
        a = _make_df(np.full(9, 100.0))
        b = _make_df(np.full(9, 50.0))
        if blank_fill_bar:
            a.iloc[6, :4] = np.nan  # no Open/High/Low/Close on the risk-off fill bar
        off_from = a.index[5]

        def rank(_data, _date, **_kw):
            return ["AAA", "BBB"]

        def gate(_data, date):
            return pd.Timestamp(date) < off_from

        cfg = _base_config(top_n=2, rebalance_days=5, gate_cadence=cadence)
        res = rotation.run_rotation({"AAA": a, "BBB": b}, rank, cfg,
                                    regime_gate=gate)
        return a, res

    @pytest.mark.parametrize("cadence", [None, "daily"])
    def test_unsold_holding_stays_in_equity_curve(self, cadence):
        a, res = self._run(cadence, blank_fill_bar=True)
        # The headline return must agree with the trade log (both 0 here).
        assert res["pnl_percent"] == pytest.approx(
            sum(t["Profit"] for t in res["trade_log"]) / 100_000.0)
        log = {t["Symbol"]: t for t in res["trade_log"]}
        assert log["BBB"]["ExitReason"] == "Regime Off"
        assert log["AAA"]["ExitReason"] == "End of Backtest"  # skipped sell stays held
        tl = res["portfolio_timeline"]
        # From the next priced bar on, the 500 held AAA shares count again.
        assert tl.loc[a.index[7]] == pytest.approx(100_000.0)
        assert tl.iloc[-1] == pytest.approx(100_000.0)

    def test_control_all_sells_fill(self):
        # Same scenario with AAA priced on the fill bar: both names are
        # liquidated by the gate, so the run does reach `_go_flat`.
        a, res = self._run(None, blank_fill_bar=False)
        exits = {t["Symbol"]: t for t in res["trade_log"]}
        for sym in ("AAA", "BBB"):
            assert exits[sym]["ExitReason"] == "Regime Off"
            assert pd.Timestamp(exits[sym]["ExitDate"]) == a.index[6]
        tl = res["portfolio_timeline"]
        assert np.allclose(tl.to_numpy(dtype=float), 100_000.0)
        assert res["pnl_percent"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Regression: drift-add must not fire on the terminal bar (the `allow_new`
# gate added to the drift-control loop's add branch on top of F2)
# ---------------------------------------------------------------------------
class TestTerminalBarAddIsBlocked:
    """An under-weight holding must not receive a drift ADD on the terminal
    rebalance -- that capital would be committed on the very last bar and
    immediately unwound by the End of Backtest close, hiding a same-day
    buy+sell inside what looks like a longer-duration trade."""

    @staticmethod
    def _decline_universe(n_days=41):
        # Single-symbol universe on fixed_alloc weighting (50% of equity) so
        # the other 50% sits idle as cash from the very first buy -- the
        # drift-add is never cash-starved, isolating `allow_new` as the only
        # thing that can block it.
        decline = np.linspace(100.0, 50.0, n_days)
        return {"A": _make_df(decline)}

    @staticmethod
    def _fixed_rank(data_, rebalance_date, **kwargs):
        return {"A": 1.0}

    def _config(self, rebalance_days):
        # allocation_per_trade is a top-level config key (fixed_alloc weighting
        # reads it from there), not a rotation sub-key -- set it after
        # construction, same pattern as test_weights_never_exceed_one_with_fixed_alloc.
        cfg = _base_config(top_n=1, rebalance_days=rebalance_days,
                            weighting="fixed_alloc", drift_trim_pct=0.0)
        cfg["allocation_per_trade"] = 0.5
        return cfg

    def test_add_blocked_when_exec_date_is_terminal(self):
        data = self._decline_universe()
        # rebalance_days=39 -> rebalance dates land on [day0, day39, day40]
        # (41-day universe, terminal = day40). day39's exec_date is day40,
        # the terminal bar itself, so its drift-add on A (declining,
        # underweight by then) must be skipped.
        res_terminal = rotation.run_rotation(data, self._fixed_rank, self._config(39))
        assert res_terminal is not None

        # rebalance_days=38 -> rebalance dates land on [day0, day38, day40].
        # day38's exec_date is day39, NOT terminal, so the identical drift
        # condition (A is underweight by day38 too) is allowed to add.
        res_control = rotation.run_rotation(data, self._fixed_rank, self._config(38))
        assert res_control is not None

        def a_shares(res):
            a_trades = [t for t in res["trade_log"] if t["Symbol"] == "A"]
            return sum(t["Shares"] for t in a_trades)

        # The control run's add actually fires (more capital committed to A
        # one day before the terminal bar); the terminal run's identical
        # drift signal must be blocked by `allow_new`, so it ends up having
        # closed out strictly fewer A shares in total.
        assert a_shares(res_terminal) < a_shares(res_control)

        # And directly confirm no zero-duration same-day round trip was
        # created on the terminal bar itself: no trade both entered and
        # exited on the terminal date.
        terminal_date = max(d for df in data.values() for d in df.index)
        for t in res_terminal["trade_log"]:
            assert not (pd.Timestamp(t["EntryDate"]) == terminal_date
                        and pd.Timestamp(t["ExitDate"]) == terminal_date)


# ---------------------------------------------------------------------------
# Calendar / explicit rebalance schedules (rotation.rebalance_schedule)
# ---------------------------------------------------------------------------
def _business_day_universe(start="2020-01-01", end="2020-12-31"):
    idx = pd.bdate_range(start, end)
    n = len(idx)
    out = {}
    for sym, slope in (("A", 1.0), ("B", 0.5)):
        p = 100 + np.arange(n, dtype=float) * slope
        out[sym] = pd.DataFrame({"Open": p, "High": p * 1.01, "Low": p * 0.99, "Close": p, "Volume": 1e6}, index=idx)
    return out


class TestRebalanceSchedule:
    def test_quarter_end_is_last_trading_day_of_mar_jun_sep_dec(self):
        data = _business_day_universe()
        dates = rotation.build_rebalance_dates(data, 21, "quarter_end")
        assert [d.strftime("%Y-%m-%d") for d in dates] == ["2020-03-31", "2020-06-30", "2020-09-30", "2020-12-31"]

    def test_month_end_handles_weekend_month_ends(self):
        data = _business_day_universe()
        dates = rotation.build_rebalance_dates(data, 21, "month_end")
        assert len(dates) == 12
        # 2020-05-31 is a Sunday -> the last trading day is Friday 2020-05-29
        assert pd.Timestamp("2020-05-29") in dates and pd.Timestamp("2020-05-31") not in dates

    def test_explicit_dates_snap_back_drop_early_and_dedupe(self):
        data = _business_day_universe()
        dates = rotation.build_rebalance_dates(
            data, 21, ["2019-06-28", "2020-05-30", "2020-05-31", "2020-05-29", "2020-09-30"])
        assert dates == [pd.Timestamp("2020-05-29"), pd.Timestamp("2020-09-30")]

    def test_unknown_schedule_name_raises(self):
        with pytest.raises(ValueError, match="rebalance_schedule"):
            rotation.build_rebalance_dates(_business_day_universe(), 21, "weekly")

    def test_run_rotation_trades_only_after_quarter_ends(self):
        data = _business_day_universe()
        cfg = _base_config(top_n=1, rebalance_schedule="quarter_end", drift_trim_pct=0.0)
        rank = lambda d, t, **k: ["A"] if t.month in (3, 9) else ["B"]  # noqa: E731
        res = rotation.run_rotation(data, rank, cfg)
        assert res is not None
        # fills land on the bar after each quarter-end signal (next Open), never in between
        fills = sorted({pd.Timestamp(t["EntryDate"]) for t in res["trade_log"]})
        assert fills == [pd.Timestamp(x) for x in ("2020-04-01", "2020-07-01", "2020-10-01")]


# ---------------------------------------------------------------------------
# #491 review: T1-T12 (explicit dates on intraday bars, silent zero-trade schedules,
# run_rotation-level default parity, and pins for the documented semantics)
# ---------------------------------------------------------------------------
def _hourly_universe(start="2020-03-25", end="2020-04-03"):
    days = pd.bdate_range(start, end)
    idx = pd.DatetimeIndex([d + pd.Timedelta(hours=9, minutes=30) + pd.Timedelta(hours=h) for d in days for h in range(7)])
    p = 100 + np.arange(len(idx), dtype=float)
    df = pd.DataFrame({"Open": p, "High": p * 1.01, "Low": p * 0.99, "Close": p, "Volume": 1e6}, index=idx)
    return {"A": df, "B": df * 0.5}


def _spy(ranking):
    calls = []

    def rank(data_, rebalance_date, **kwargs):
        calls.append(pd.Timestamp(rebalance_date))
        return ranking(rebalance_date) if callable(ranking) else ranking
    return rank, calls


class TestRebalanceScheduleReview491:
    # T1 (item 1)
    def test_t1_explicit_date_on_hourly_bars_snaps_to_that_days_last_bar(self):
        data = _hourly_universe()
        explicit = rotation.build_rebalance_dates(data, 21, ["2020-03-31"])
        quarter = rotation.build_rebalance_dates(data, 21, "quarter_end")
        assert explicit == [pd.Timestamp("2020-03-31 15:30")]
        assert explicit[0] == quarter[0]                      # both modes agree on the same date
        # midnight Timestamp = whole day; an explicit time still means "at/before that instant"
        assert rotation.build_rebalance_dates(data, 21, [pd.Timestamp("2020-03-31")]) == explicit
        assert rotation.build_rebalance_dates(data, 21, ["2020-03-31 12:00"]) == [pd.Timestamp("2020-03-31 11:30")]

    def test_t1_daily_data_unchanged(self):
        data = _business_day_universe()
        assert rotation.build_rebalance_dates(data, 21, ["2020-03-31"]) == [pd.Timestamp("2020-03-31")]

    # T2 (item 2)
    @pytest.mark.parametrize("bad", [[], [None], [None, "2020-03-31"], [pd.NaT], ["not-a-date"]])
    def test_t2_malformed_explicit_schedule_raises(self, bad):
        with pytest.raises(ValueError, match="rotation.rebalance_schedule"):
            rotation.build_rebalance_dates(_business_day_universe(), 21, bad)
        with pytest.raises(ValueError, match="rotation.rebalance_schedule"):
            rotation.run_rotation(_business_day_universe(), lambda d, t, **k: ["A"],
                                  _base_config(top_n=1, rebalance_schedule=bad))

    def test_t2_all_future_dates_warn_and_return_none_not_silently(self, caplog):
        data = _business_day_universe()
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            dates = rotation.build_rebalance_dates(data, 21, ["2030-01-01"])
        assert dates == [pd.Timestamp("2020-12-31")]          # collapses onto the terminal bar...
        assert "after the last bar" in caplog.text            # ...and says so
        caplog.clear()
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule=["2030-01-01"]))
        assert res is None
        assert "no executable signal" in caplog.text

    def test_t2_dates_before_first_bar_are_dropped_with_warning(self, caplog):
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            dates = rotation.build_rebalance_dates(_business_day_universe(), 21, ["2019-06-28", "2020-03-31"])
        assert dates == [pd.Timestamp("2020-03-31")]
        assert "before the first bar were dropped" in caplog.text

    def test_t2_config_load_flags_bad_schedule(self):
        from helpers.config_validator import validate_config
        for bad in ([], [None], "weekly", pd.Timestamp("2020-03-31")):
            w = validate_config({"rotation": {"rebalance_schedule": bad}})
            assert any("rotation.rebalance_schedule" in m for m in w), bad
        assert not validate_config({"rotation": {"rebalance_schedule": ["2020-03-31"]}})
        assert not validate_config({"rotation": {"rebalance_schedule": "quarter_end"}})

    # T3 (item 3): run_rotation-level parity, pinned to literals computed from the
    # pre-PR helpers/rotation.py (main @ 567d29f), so a refactor of the stride branch
    # cannot pass silently.
    def test_t3_default_parity_key_absent_vs_none_pinned(self):
        data = _linear_universe()
        rank = _momentum_rank()
        absent = rotation.run_rotation(data, rank, _base_config(top_n=2))
        explicit_none = rotation.run_rotation(data, rank, _base_config(top_n=2, rebalance_schedule=None))
        assert absent["trade_log"] == explicit_none["trade_log"]
        pd.testing.assert_series_equal(absent["portfolio_timeline"], explicit_none["portfolio_timeline"])
        for res in (absent, explicit_none):
            log = res["trade_log"]
            assert [(t["Symbol"], t["EntryDate"], t["ExitDate"]) for t in log] == [
                ("STRONG", "2020-01-23T00:00:00", "2020-02-13T00:00:00"),
                ("STRONG", "2020-01-23T00:00:00", "2020-03-05T00:00:00"),
                ("STRONG", "2020-01-23T00:00:00", "2020-03-26T00:00:00"),
                ("STRONG", "2020-01-23T00:00:00", "2020-04-16T00:00:00"),
                ("STRONG", "2020-01-23T00:00:00", "2020-04-29T00:00:00"),
                ("MID", "2020-01-23T00:00:00", "2020-04-29T00:00:00"),
            ]
            assert [t["Shares"] for t in log] == pytest.approx(
                [16.066602033021915, 10.664746693616172, 7.599715834922379, 5.691886963681473,
                 307.19927069698025, 465.2726818323196], rel=1e-12)
            assert sum(t["Profit"] for t in log) == pytest.approx(105728.07081685733, rel=1e-12)
            tl = res["portfolio_timeline"]
            assert len(tl) == 120 and tl.index[0] == pd.Timestamp("2020-01-01")
            assert tl.iloc[0] == 100000.0
            assert tl.iloc[-1] == pytest.approx(205728.07081685733, rel=1e-12)
            assert float(tl.sum()) == pytest.approx(17203060.39665522, rel=1e-12)

    # T4: the calendar comes from the data, not a business-day rule
    def test_t4_holiday_quarter_end_uses_data_calendar(self):
        data = _business_day_universe("2024-01-01", "2024-12-31")
        data = {k: v.drop(pd.Timestamp("2024-03-29")) for k, v in data.items()}   # Good Friday
        dates = rotation.build_rebalance_dates(data, 21, "quarter_end")
        assert dates[0] == pd.Timestamp("2024-03-28")

    # T5 (item 7): partial final period -> final element is the terminal bar, never traded on
    def test_t5_partial_final_period_returns_terminal_bar_and_no_trade_on_it(self):
        data = _business_day_universe("2020-01-01", "2020-12-15")
        dates = rotation.build_rebalance_dates(data, 21, "quarter_end")
        assert [d.strftime("%Y-%m-%d") for d in dates] == ["2020-03-31", "2020-06-30", "2020-09-30", "2020-12-15"]
        rank, calls = _spy(["A"])
        res = rotation.run_rotation(data, rank, _base_config(top_n=1, rebalance_schedule="quarter_end"))
        assert pd.Timestamp("2020-12-15") not in calls
        assert all(pd.Timestamp(t["EntryDate"]) < pd.Timestamp("2020-12-15") for t in res["trade_log"])

    # T6 (item 5): rank_fn AND regime_gate run only on the schedule's signal dates
    def test_t6_rank_and_gate_called_only_on_quarter_ends(self):
        rank, rank_calls = _spy(["A"])
        gate_calls = []

        def gate(_data, date):
            gate_calls.append(pd.Timestamp(date))
            return True
        rotation.run_rotation(_business_day_universe(), rank, _base_config(top_n=1, rebalance_schedule="quarter_end"),
                              regime_gate=gate)
        expected = [pd.Timestamp(x) for x in ("2020-03-31", "2020-06-30", "2020-09-30")]   # minus terminal 12-31
        assert rank_calls == expected
        assert gate_calls == expected

    # T7 (item 4): cash before the first scheduled fill
    def test_t7_equity_is_initial_capital_until_first_fill(self):
        data = _business_day_universe()
        q = rotation.run_rotation(data, lambda d, t, **k: ["A"], _base_config(top_n=1, rebalance_schedule="quarter_end"))
        tl = q["portfolio_timeline"]
        assert (tl.loc[:"2020-03-31"] == 100_000.0).all()
        assert min(pd.Timestamp(t["EntryDate"]) for t in q["trade_log"]) == pd.Timestamp("2020-04-01")
        s = rotation.run_rotation(data, lambda d, t, **k: ["A"], _base_config(top_n=1))
        assert min(pd.Timestamp(t["EntryDate"]) for t in s["trade_log"]) == pd.Timestamp("2020-01-02")

    # T8
    def test_t8_unsorted_explicit_input_returns_sorted(self):
        dates = rotation.build_rebalance_dates(_business_day_universe(), 21, ["2020-09-30", "2020-03-31", "2020-06-30"])
        assert dates == [pd.Timestamp(x) for x in ("2020-03-31", "2020-06-30", "2020-09-30")]

    # T9 (item 9)
    def test_t9_tz_aware_calendar_with_naive_dates(self):
        data = {k: v.tz_localize("UTC") for k, v in _business_day_universe().items()}
        assert rotation.build_rebalance_dates(data, 21, ["2020-03-31"]) == [pd.Timestamp("2020-03-31", tz="UTC")]
        assert rotation.build_rebalance_dates(data, 21, "quarter_end")[0] == pd.Timestamp("2020-03-31", tz="UTC")

    def test_t9_clean_errors_for_tz_aware_on_naive_and_scalar(self):
        data = _business_day_universe()
        with pytest.raises(ValueError, match="tz-aware"):
            rotation.build_rebalance_dates(data, 21, [pd.Timestamp("2020-03-31", tz="UTC")])
        with pytest.raises(ValueError, match="list of dates"):
            rotation.build_rebalance_dates(data, 21, pd.Timestamp("2020-03-31"))

    # T10: the config-driven entry point passes rebalance_schedule through
    def test_t10_run_rotation_from_config_honours_schedule(self):
        name = "test-491-schedule-passthrough"
        calls = []

        @register_rotation(name=name, params={})
        def _r(data, rebalance_date, **kwargs):
            calls.append(pd.Timestamp(rebalance_date))
            return ["A"]
        cfg = _base_config(top_n=1, rebalance_schedule="quarter_end")
        cfg["rotation"]["rank_strategy"] = name
        assert rotation.run_rotation_from_config(_business_day_universe(), cfg) is not None
        assert calls == [pd.Timestamp(x) for x in ("2020-03-31", "2020-06-30", "2020-09-30")]

    # T11 (item 6): unknown rotation sub-key warns at config load and at run time
    def test_t11_unknown_rotation_subkey_warns(self, caplog):
        from helpers.config_validator import validate_config
        w = validate_config({"rotation": {"rebalance_shedule": "quarter_end"}})
        assert any("rebalance_shedule" in m and "did you mean 'rotation.rebalance_schedule'" in m for m in w)
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            rotation.run_rotation(_business_day_universe(), lambda d, t, **k: ["A"],
                                  _base_config(top_n=1, rebalance_shedule="quarter_end"))
        assert "rebalance_shedule" in caplog.text

    # T12: scale invariance (#293) under a calendar schedule
    def test_t12_quarter_end_scale_invariant(self):
        data = _business_day_universe()
        rank = lambda d, t, **k: ["A"] if t.month in (3, 9) else ["B"]  # noqa: E731
        a = rotation.run_rotation(data, rank, _base_config(100_000.0, top_n=1, rebalance_schedule="quarter_end"))
        b = rotation.run_rotation(data, rank, _base_config(1_000_000.0, top_n=1, rebalance_schedule="quarter_end"))
        assert a["pnl_percent"] == pytest.approx(b["pnl_percent"], rel=1e-9)
        assert np.allclose((b["portfolio_timeline"] / a["portfolio_timeline"]).values, 10.0, rtol=1e-9)


# ---------------------------------------------------------------------------
# #491 re-review at e3b29bd: C1-C3
# ---------------------------------------------------------------------------
def _hourly_24h_ny(start, end):
    """24h hourly bars on a tz-aware America/New_York calendar (futures-style), spanning a DST change."""
    idx = pd.date_range(pd.Timestamp(start, tz="America/New_York"), pd.Timestamp(end, tz="America/New_York"), freq="h")
    p = 100 + np.arange(len(idx), dtype=float)
    return {"A": pd.DataFrame({"Open": p, "High": p * 1.01, "Low": p * 0.99, "Close": p, "Volume": 1e6}, index=idx)}


class TestReview491Round2:
    # C1: rebalance_days is parsed only in stride mode
    @pytest.mark.parametrize("schedule", ["quarter_end", ["2020-03-31", "2020-06-30"]])
    def test_c1_rebalance_days_ignored_by_calendar_and_explicit_schedules(self, schedule):
        data = _business_day_universe()
        res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_days=None, rebalance_schedule=schedule))
        assert res is not None
        ref = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_days=21, rebalance_schedule=schedule))
        assert res["trade_log"] == ref["trade_log"]
        pd.testing.assert_series_equal(res["portfolio_timeline"], ref["portfolio_timeline"])

    def test_c1_stride_mode_still_parses_rebalance_days(self):
        with pytest.raises(TypeError):
            rotation.run_rotation(_business_day_universe(), lambda d, t, **k: ["A"], _base_config(top_n=1, rebalance_days=None))

    # C2: whole-day explicit dates use the next LOCAL midnight as the boundary (DST days)
    def test_c2_spring_forward_day_snaps_to_that_days_last_bar(self):
        data = _hourly_24h_ny("2020-03-06 00:00", "2020-03-10 23:00")
        got = rotation.build_rebalance_dates(data, 21, ["2020-03-08"])
        assert got == [pd.Timestamp("2020-03-08 23:00", tz="America/New_York")]      # not 03-09 00:00 (next day)

    def test_c2_fall_back_day_snaps_to_that_days_last_bar(self):
        data = _hourly_24h_ny("2020-10-30 00:00", "2020-11-03 23:00")
        got = rotation.build_rebalance_dates(data, 21, ["2020-11-01"])
        assert got == [pd.Timestamp("2020-11-01 23:00", tz="America/New_York")]      # not 22:00 (misses the last bar)

    def test_c2_dst_day_as_final_day_is_not_beyond(self, caplog):
        data = _hourly_24h_ny("2020-10-30 00:00", "2020-11-01 23:00")             # data ends on the fall-back day
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            got = rotation.build_rebalance_dates(data, 21, ["2020-11-01"])
        assert got == [pd.Timestamp("2020-11-01 23:00", tz="America/New_York")]
        assert "after the last bar" not in caplog.text

    def test_c2_utc_and_naive_calendars_unchanged(self):
        daily = _business_day_universe()
        assert rotation.build_rebalance_dates(daily, 21, ["2020-03-31"]) == [pd.Timestamp("2020-03-31")]
        utc = {k: v.tz_localize("UTC") for k, v in _hourly_universe().items()}
        assert rotation.build_rebalance_dates(utc, 21, ["2020-03-31"]) == [pd.Timestamp("2020-03-31 15:30", tz="UTC")]

    # C3: a schedule whose dates all fall before the first bar is a schedule problem, said out loud
    def test_c3_all_dates_before_first_bar_warn_no_executable_signal(self, caplog):
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            res = rotation.run_rotation(_business_day_universe(), lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule=["2019-06-30"]))
        assert res is None
        assert "before the first bar were dropped" in caplog.text
        assert "no executable signal" in caplog.text


# ---------------------------------------------------------------------------
# #491 item 13: public golden regression for rebalance_schedule="quarter_end".
# Synthetic, fixed-seed data (4 symbols, 2023-01-02 .. 2024-12-31 business days,
# Good Friday 2024-03-29 removed so Q1-2024's signal is 2024-03-28: the calendar
# comes from the data). Literals were captured from this PR's code BEFORE the
# gate_cadence change (identical on e3b29bd); they must not move under the default
# gate_cadence=None. Floats are pinned at rel=1e-9, not bit-exact, so the test is
# robust to last-ulp platform differences in numpy's exp/cumprod.
# ---------------------------------------------------------------------------
def _golden_universe():
    idx = pd.bdate_range("2023-01-02", "2024-12-31").drop(pd.Timestamp("2024-03-29"))
    rng = np.random.default_rng(491)
    out = {}
    for k, (sym, mu) in enumerate({"AAA": 0.0012, "BBB": 0.0006, "CCC": 0.0000, "DDD": -0.0004}.items()):
        r = np.round(rng.normal(mu, 0.018, len(idx)), 6)
        close = np.round(50.0 * (k + 1) * np.cumprod(1 + r), 4)
        gap = np.round(rng.normal(0.0, 0.004, len(idx)), 6)
        opn = np.round(np.r_[close[0], close[:-1]] * (1 + gap), 4)
        out[sym] = pd.DataFrame({"Open": opn, "High": np.maximum(opn, close) * 1.005, "Low": np.minimum(opn, close) * 0.995,
                                 "Close": close, "Volume": 1e6}, index=idx)
    return out


def _golden_rank(data, rebalance_date, **kwargs):
    """63-bar close momentum, reading bars up to and including the signal bar only."""
    s = {}
    for sym, df in data.items():
        c = df["Close"].loc[:rebalance_date]
        if len(c) > 63:
            s[sym] = float(c.iloc[-1] / c.iloc[-64] - 1.0)
    return s


def _golden_gate(data, date):
    """Risk-on while the equal-weight index of the 4 names is at/above its 100-bar mean (data to `date` only)."""
    idx = pd.concat([df["Close"].loc[:date] / df["Close"].iloc[0] for df in data.values()], axis=1).mean(axis=1)
    return True if len(idx) < 100 else bool(idx.iloc[-1] >= idx.iloc[-100:].mean())


def _golden_config(**rotation_overrides):
    rot = dict(enabled=True, top_n=2, rebalance_schedule="quarter_end", weighting="equal",
               sell_buffer_rank=0, drift_trim_pct=0.0)
    rot.update(rotation_overrides)
    return {"initial_capital": 100_000.0, "allocation_per_trade": 0.10, "max_position_pct": 1.0,
            "commission_per_share": 0.005, "slippage_pct": 0.001, "rotation": rot,
            "instruments": {"default_asset_class": "equity"}}


_GOLDEN_PLAIN = dict(
    trades=[
        ("AAA", "2023-04-03", "2023-07-03", "Rank Drop", 801.6802358341872),
        ("CCC", "2023-04-03", "2023-07-03", "Rebalance Trim", 47.562089514605574),
        ("BBB", "2023-07-03", "2023-10-02", "Rebalance Trim", 2.101213136066529),
        ("CCC", "2023-04-03", "2024-01-01", "Rank Drop", 310.0597196548185),
        ("BBB", "2023-07-03", "2024-01-01", "Rank Drop", 616.8555941831123),
        ("DDD", "2024-01-01", "2024-04-01", "Rank Drop", 365.34443690700516),
        ("AAA", "2024-01-01", "2024-04-01", "Rebalance Trim", 274.5227035149889),
        ("AAA", "2024-01-01", "2024-07-01", "Rank Drop", 1180.791450761183),
        ("BBB", "2024-04-01", "2024-07-01", "Rank Drop", 610.6997374860553),
        ("CCC", "2024-07-01", "2024-10-01", "Rank Drop", 193.93730396330534),
        ("DDD", "2024-07-01", "2024-10-01", "Rebalance Trim", 18.32735254829962),
        ("DDD", "2024-07-01", "2024-12-31", "End of Backtest", 375.712286024633),
        ("AAA", "2024-10-01", "2024-12-31", "End of Backtest", 970.769284272463),
    ],
    final=102258.35272663034, length=521, total=52636604.665354386, profit=2149.3619716775206)

_GOLDEN_GATED = dict(
    trades=[
        ("AAA", "2023-04-03", "2023-07-03", "Regime Off", 801.6802358341872),
        ("CCC", "2023-04-03", "2023-07-03", "Regime Off", 356.565698078067),
        ("CCC", "2024-07-01", "2024-10-01", "Rank Drop", 216.80468906777386),
        ("DDD", "2024-07-01", "2024-10-01", "Rebalance Trim", 20.488353140257068),
        ("DDD", "2024-07-01", "2024-12-31", "End of Backtest", 420.0129819579492),
        ("AAA", "2024-10-01", "2024-12-31", "End of Backtest", 1085.2338798783085),
    ],
    final=114315.76037415997, length=521, total=53581448.333306864, profit=14193.918385765171)


def _assert_golden(res, g):
    log = res["trade_log"]
    assert len(log) == len(g["trades"])
    assert [(t["Symbol"], t["EntryDate"], t["ExitDate"], t["ExitReason"]) for t in log] == \
        [(s, f"{e}T00:00:00", f"{x}T00:00:00", why) for s, e, x, why, _ in g["trades"]]
    assert [t["Shares"] for t in log] == pytest.approx([sh for *_, sh in g["trades"]], rel=1e-9)
    assert sum(t["Profit"] for t in log) == pytest.approx(g["profit"], rel=1e-9)
    tl = res["portfolio_timeline"]
    assert len(tl) == g["length"] and tl.index[0] == pd.Timestamp("2023-01-02") and tl.iloc[0] == 100_000.0
    assert tl.iloc[-1] == pytest.approx(g["final"], rel=1e-9)
    assert float(tl.sum()) == pytest.approx(g["total"], rel=1e-9)


class TestQuarterEndGolden491:
    def test_golden_calendar_includes_holiday_boundary(self):
        dates = rotation.build_rebalance_dates(_golden_universe(), 21, "quarter_end")
        assert [d.strftime("%Y-%m-%d") for d in dates] == [
            "2023-03-31", "2023-06-30", "2023-09-29", "2023-12-29", "2024-03-28", "2024-06-28", "2024-09-30", "2024-12-31"]

    def test_golden_quarter_end_no_gate(self):
        _assert_golden(rotation.run_rotation(_golden_universe(), _golden_rank, _golden_config()), _GOLDEN_PLAIN)

    def test_golden_quarter_end_with_regime_gate(self):
        _assert_golden(rotation.run_rotation(_golden_universe(), _golden_rank, _golden_config(), regime_gate=_golden_gate),
                       _GOLDEN_GATED)


# ---------------------------------------------------------------------------
# #491 re-review: rotation.gate_cadence (None = signal dates only | "daily")
# ---------------------------------------------------------------------------
def _gate_spy(fn):
    calls = []

    def gate(_data, date):
        calls.append(pd.Timestamp(date))
        return fn(pd.Timestamp(date))
    return gate, calls


class TestGateCadence491:
    QE = [pd.Timestamp(x) for x in ("2020-03-31", "2020-06-30", "2020-09-30")]   # 2020 quarter ends minus terminal 12-31

    # 1. call dates: every bar under "daily", signal dates only under the default
    def test_gate_call_dates_daily_vs_default(self):
        data = _business_day_universe()
        bars = list(data["A"].index)
        for cadence, expected in (("daily", bars[:-1]), (None, self.QE)):
            gate, calls = _gate_spy(lambda t: True)
            rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                  _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence=cadence), regime_gate=gate)
            assert calls == expected, cadence

    # 2. gate turns off mid-quarter: liquidate at the next bar's Open, trade nothing else
    def test_gate_off_mid_quarter_liquidates_next_open_only(self):
        data = _business_day_universe()
        rank, rank_calls = _spy(["A"])
        gate, _ = _gate_spy(lambda t: t < pd.Timestamp("2020-05-01"))           # off from Fri 2020-05-01
        res = rotation.run_rotation(data, rank, _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"),
                                    regime_gate=gate)
        log = res["trade_log"]
        assert [(t["Symbol"], t["EntryDate"], t["ExitDate"], t["ExitReason"]) for t in log] == [
            ("A", "2020-04-01T00:00:00", "2020-05-04T00:00:00", "Regime Off")]  # Monday's Open
        assert log[0]["ExitPrice"] == data["A"].at[pd.Timestamp("2020-05-04"), "Open"]
        assert rank_calls == [pd.Timestamp("2020-03-31")]                       # off at 06-30 and 09-30: no ranking
        tl = res["portfolio_timeline"]
        assert tl.loc["2020-05-04":].nunique() == 1                             # flat in cash afterwards
        # the default cadence would have held A until the 06-30 signal
        d = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                  _base_config(top_n=1, rebalance_schedule="quarter_end"), regime_gate=gate)
        assert d["trade_log"][0]["ExitDate"] == "2020-07-01T00:00:00"

    # 3. re-entry when the gate turns back on: rank on that bar, fill at the next Open
    def test_gate_back_on_reforms_book_on_the_change(self):
        data = _business_day_universe()
        rank, rank_calls = _spy(["A"])
        off = (pd.Timestamp("2020-05-01"), pd.Timestamp("2020-05-14"))
        gate, _ = _gate_spy(lambda t: not (off[0] <= t <= off[1]))              # back on Fri 2020-05-15
        res = rotation.run_rotation(data, rank, _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"),
                                    regime_gate=gate)
        assert rank_calls == [pd.Timestamp(x) for x in ("2020-03-31", "2020-05-15", "2020-06-30", "2020-09-30")]
        entries = sorted({t["EntryDate"] for t in res["trade_log"]})
        assert entries == ["2020-04-01T00:00:00", "2020-05-18T00:00:00"]
        reentry = [t for t in res["trade_log"] if t["EntryDate"] == "2020-05-18T00:00:00"]
        assert all(t["EntryPrice"] == data["A"].at[pd.Timestamp("2020-05-18"), "Open"] for t in reentry)
        first = [t for t in res["trade_log"] if t["EntryDate"] == "2020-04-01T00:00:00"]
        assert [(t["ExitDate"], t["ExitReason"]) for t in first] == [("2020-05-04T00:00:00", "Regime Off")]

    # 4. quarter_end + "daily" makes no extra rank calls (or trades) while the gate state doesn't change
    def test_daily_cadence_with_unchanging_gate_matches_default(self):
        data = _golden_universe()
        rank_d, calls_d = _spy(lambda t: _golden_rank(data, t))
        rank_n, calls_n = _spy(lambda t: _golden_rank(data, t))
        always_on = lambda _d, _t: True  # noqa: E731
        daily = rotation.run_rotation(data, rank_d, _golden_config(gate_cadence="daily"), regime_gate=always_on)
        default = rotation.run_rotation(data, rank_n, _golden_config(), regime_gate=always_on)
        assert calls_d == calls_n == rotation.build_rebalance_dates(data, 21, "quarter_end")[:-1]
        assert daily["trade_log"] == default["trade_log"]
        pd.testing.assert_series_equal(daily["portfolio_timeline"], default["portfolio_timeline"])

    # 5. default parity: absent == None == the pinned goldens; "daily" without a gate is the default
    def test_default_parity_absent_none_and_no_gate(self):
        data = _golden_universe()
        for kw, g in (({}, _GOLDEN_PLAIN), ({"regime_gate": _golden_gate}, _GOLDEN_GATED)):
            absent = rotation.run_rotation(data, _golden_rank, _golden_config(), **kw)
            none = rotation.run_rotation(data, _golden_rank, _golden_config(gate_cadence=None), **kw)
            _assert_golden(absent, g)
            _assert_golden(none, g)
            assert absent["trade_log"] == none["trade_log"]
        no_gate_daily = rotation.run_rotation(data, _golden_rank, _golden_config(gate_cadence="daily"))
        _assert_golden(no_gate_daily, _GOLDEN_PLAIN)

    # validation
    def test_gate_cadence_validation(self, caplog):
        from helpers.config_validator import validate_config
        for bad in ("weekly", "Daily", 1):
            w = validate_config({"rotation": {"gate_cadence": bad}})
            assert any("rotation.gate_cadence" in m for m in w), bad
            with pytest.raises(ValueError, match="rotation.gate_cadence"):
                rotation.run_rotation(_business_day_universe(), lambda d, t, **k: ["A"],
                                      _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence=bad))
        for ok in (None, "daily"):
            assert not validate_config({"rotation": {"gate_cadence": ok, "rebalance_schedule": "quarter_end"}})

    # daily cadence on the golden gated scenario: every fill is the bar after a signal date or a gate change
    def test_daily_cadence_trades_only_after_signals_or_gate_changes(self):
        data = _golden_universe()
        bars = list(data["AAA"].index)
        state = {b: _golden_gate(data, b) for b in bars[:-1]}
        changes = {b for i, b in enumerate(bars[1:-1], start=1) if state[b] != state[bars[i - 1]]}
        triggers = set(rotation.build_rebalance_dates(data, 21, "quarter_end")) | changes
        nxt = {bars[i]: bars[i + 1] for i in range(len(bars) - 1)}
        allowed = {nxt[t] for t in triggers if t in nxt} | {bars[-1]}           # + the end-of-backtest mark
        res = rotation.run_rotation(data, _golden_rank, _golden_config(gate_cadence="daily"), regime_gate=_golden_gate)
        fills = {pd.Timestamp(t["ExitDate"]) for t in res["trade_log"]} | {pd.Timestamp(t["EntryDate"]) for t in res["trade_log"]}
        assert fills <= allowed
        assert any(t["ExitReason"] == "Regime Off" for t in res["trade_log"])


class TestGateExceptionsD1:
    """#491 D1: under gate_cadence="daily" a raising regime_gate warns ONCE per run and the rest are counted
    (result["gate_exception_count"] + one INFO summary line). The default cadence still warns once per signal date.
    The defined failure behaviour is unchanged: an exception counts as risk-on, never as a risk-off signal."""
    QE = TestGateCadence491.QE

    @staticmethod
    def _warnings(caplog):
        return [r for r in caplog.records if r.levelname == "WARNING" and "regime_gate raised" in r.getMessage()]

    def test_daily_always_raising_gate_warns_once_and_counts_every_bar(self, caplog):
        data = _business_day_universe()
        bars = list(data["A"].index)
        gate, calls = _gate_spy(lambda t: (_ for _ in ()).throw(RuntimeError("feed down")))
        with caplog.at_level("INFO", logger="helpers.rotation"):
            res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"), regime_gate=gate)
        assert len(calls) == len(bars) - 1                                   # evaluated (and raised) on every bar with a next bar
        assert len(self._warnings(caplog)) == 1                              # exactly one warning over the run
        assert res["gate_exception_count"] == len(calls)                     # every raising bar is counted
        assert any(r.levelname == "INFO" and f"raised on {len(calls)} bar(s)" in r.getMessage() for r in caplog.records)
        no_gate = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"))
        assert res["trade_log"] == no_gate["trade_log"]                      # raising = risk-on (defined behaviour), no Regime Off

    def test_daily_intermittent_raises_are_counted_exactly(self, caplog):
        data = _business_day_universe()
        bad = {pd.Timestamp("2020-05-05"), pd.Timestamp("2020-08-11")}

        def fn(t):
            if t in bad: raise ValueError("stale bar")
            return True
        gate, _ = _gate_spy(fn)
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"), regime_gate=gate)
        assert len(self._warnings(caplog)) == 1 and "2020-05-05" in self._warnings(caplog)[0].getMessage()
        assert res["gate_exception_count"] == 2

    def test_default_cadence_still_warns_once_per_signal_date(self, caplog):
        data = _business_day_universe()
        gate, calls = _gate_spy(lambda t: (_ for _ in ()).throw(RuntimeError("feed down")))
        with caplog.at_level("WARNING", logger="helpers.rotation"):
            res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                        _base_config(top_n=1, rebalance_schedule="quarter_end"), regime_gate=gate)
        assert calls == self.QE
        assert len(self._warnings(caplog)) == len(self.QE)                   # unchanged: one per signal date
        assert all(r.getMessage().startswith("[WARNING] rotation regime_gate raised: feed down") for r in self._warnings(caplog))
        assert "gate_exception_count" not in res                             # default result dict unchanged

    def test_daily_clean_gate_reports_zero(self):
        data = _business_day_universe()
        res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"),
                                    regime_gate=lambda _d, _t: True)
        assert res["gate_exception_count"] == 0


class TestEntryGateDailyCadence491:
    """Merge of #491 with #517: entry_gate under rotation.gate_cadence="daily".
    It is consulted once per re-formation of the book (scheduled signal dates with the regime gate on, and the
    off -> on re-form bar), never on plain monitoring bars and never while the regime gate is off."""
    OFF = (pd.Timestamp("2020-05-01"), pd.Timestamp("2020-05-14"))         # regime off Fri 05-01 .. Thu 05-14, back on Fri 05-15
    REFORM = pd.Timestamp("2020-05-15")

    def _run(self, entry_fn, regime_fn=None, cadence="daily", **kw):
        data = _business_day_universe()
        regime, regime_calls = _gate_spy(regime_fn or (lambda t: not (self.OFF[0] <= t <= self.OFF[1])))
        entry, entry_calls = _gate_spy(entry_fn)
        rank, rank_calls = _spy(["A"])
        res = rotation.run_rotation(data, rank, _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence=cadence),
                                    regime_gate=regime, entry_gate=entry, **kw)
        return data, res, entry_calls, rank_calls, regime_calls

    def test_entry_gate_consulted_on_reform_and_signals_only(self):
        _, res, entry_calls, rank_calls, regime_calls = self._run(lambda t: True)
        expected = [pd.Timestamp("2020-03-31"), self.REFORM, pd.Timestamp("2020-06-30"), pd.Timestamp("2020-09-30")]
        assert entry_calls == expected                                       # the off -> on re-form is gated
        assert entry_calls == rank_calls                                     # exactly one consult per re-formation
        assert len(regime_calls) > 200 and len(entry_calls) == 4            # daily monitoring does not consult it
        assert res["entry_gate_closed_rebalances"] == 0 and res["entry_gate_errors"] == 0

    def test_closed_gate_on_reform_blocks_the_reentry(self):
        data, res, entry_calls, _, _ = self._run(lambda t: t != self.REFORM)  # closed only on the re-form bar
        log = res["trade_log"]
        assert not any(t["EntryDate"] == "2020-05-18T00:00:00" for t in log)  # no buy at the re-form fill (Mon 05-18)
        assert res["entry_gate_closed_rebalances"] == 1
        assert res["entry_gate_blocked_entries"] == 1                       # A was a real, fillable entry it withheld
        assert sorted({t["EntryDate"] for t in log}) == ["2020-04-01T00:00:00", "2020-07-01T00:00:00"]
        tl = res["portfolio_timeline"]
        assert tl.loc["2020-05-04":"2020-06-30"].nunique() == 1              # stays in cash until the 06-30 signal
        assert self.REFORM in entry_calls

    def test_unchanging_regime_does_not_add_entry_gate_calls(self):
        always = lambda t: True  # noqa: E731
        _, daily, d_calls, _, _ = self._run(always, regime_fn=always)
        _, default, n_calls, _, _ = self._run(always, regime_fn=always, cadence=None)
        assert d_calls == n_calls == TestGateCadence491.QE                  # signal dates only, same as the default cadence
        assert daily["trade_log"] == default["trade_log"]

    def test_counters_and_keys_stay_separate(self):
        def entry(t):
            if t == self.REFORM: raise RuntimeError("entry feed down")
            return True
        _, res, _, _, _ = self._run(entry)
        assert res["entry_gate_errors"] == 1 and res["gate_exception_count"] == 0
        assert any(t["EntryDate"] == "2020-05-18T00:00:00" for t in res["trade_log"])   # an errored gate fails open (#517)

        def regime(t):
            if t == pd.Timestamp("2020-08-11"): raise ValueError("stale bar")
            return True
        _, res2, _, _, _ = self._run(lambda t: True, regime_fn=regime)
        assert res2["gate_exception_count"] == 1 and res2["entry_gate_errors"] == 0

    def test_defaults_unchanged(self):
        data = _business_day_universe()
        res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_schedule="quarter_end", gate_cadence="daily"),
                                    regime_gate=lambda _d, _t: True)
        assert not any(k.startswith("entry_gate_") for k in res)            # no entry_gate -> no entry_gate keys
        # default cadence: a regime-off signal date liquidates and never consults the entry gate (#517 precedence)
        _, d, calls, _, _ = self._run(lambda t: True, regime_fn=lambda t: t != pd.Timestamp("2020-06-30"), cadence=None)
        assert calls == [pd.Timestamp("2020-03-31"), pd.Timestamp("2020-09-30")]
        assert "gate_exception_count" not in d


# ---------------------------------------------------------------------------
# #491 x #518 (idle cash, issue #516): schedules and daily gate cadence compose
# with the idle-cash accrual. Interest is credited before every fill — scheduled
# re-forms and daily-cadence liquidations / re-forms alike.
# ---------------------------------------------------------------------------
_DAILY_5PCT = 1.05 ** (1.0 / 252) - 1.0


class TestIdleCashWithSchedule491:
    def test_idle_cash_keys_are_known_rotation_subkeys(self):
        assert rotation.validate_rotation_config(
            {"cash_rate_annual": 0.05, "cash_sweep_symbol": None,
             "rebalance_schedule": "quarter_end", "gate_cadence": "daily"}) == []

    def test_quarter_end_cash_stretch_earns_fixed_rate_until_first_fill(self):
        data = _business_day_universe()
        res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_schedule="quarter_end",
                                                 cash_rate_annual=0.05))
        tl = res["portfolio_timeline"]
        pre = tl.loc[:"2020-03-31"]                       # flat in cash until the 04-01 fill
        expected = 100_000.0 * (1 + _DAILY_5PCT) ** np.arange(len(pre))
        np.testing.assert_allclose(pre.to_numpy(), expected, rtol=1e-12)
        assert res["cash_interest_total"] > 0 and res["cash_yield_mode"] == "fixed"
        # the fill on 04-01 is funded by the interest accrued through 03-31
        assert sorted({t["EntryDate"] for t in res["trade_log"]})[0] == "2020-04-01T00:00:00"

    def test_daily_cadence_unchanging_gate_matches_default_with_idle_cash(self):
        data = _business_day_universe()
        rank = lambda d, t, **k: ["A"] if t.month in (3, 9) else ["B"]  # noqa: E731
        runs = [rotation.run_rotation(data, rank,
                                      _base_config(top_n=1, rebalance_schedule="quarter_end",
                                                   cash_rate_annual=0.05, gate_cadence=c),
                                      regime_gate=lambda d, t: True)
                for c in (None, "daily")]
        a, b = runs
        assert a["trade_log"] == b["trade_log"]
        pd.testing.assert_series_equal(a["portfolio_timeline"], b["portfolio_timeline"])
        assert a["cash_interest_total"] == b["cash_interest_total"]

    def test_daily_cadence_liquidation_keeps_accruing(self):
        data = _business_day_universe()
        gate = lambda d, t: t < pd.Timestamp("2020-05-01")  # noqa: E731  off from Fri 05-01
        res = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                    _base_config(top_n=1, rebalance_schedule="quarter_end",
                                                 cash_rate_annual=0.05, gate_cadence="daily"),
                                    regime_gate=gate)
        assert [t["ExitReason"] for t in res["trade_log"]] == ["Regime Off"]
        # Interest through Friday's close is credited on the pre-liquidation balance
        # (accrued before the 05-04 fills): up to 05-01 the curve is identical to a
        # run whose gate never turns off.
        on = rotation.run_rotation(data, lambda d, t, **k: ["A"],
                                   _base_config(top_n=1, rebalance_schedule="quarter_end",
                                                cash_rate_annual=0.05, gate_cadence="daily"),
                                   regime_gate=lambda d, t: True)
        pd.testing.assert_series_equal(res["portfolio_timeline"].loc[:"2020-05-01"],
                                       on["portfolio_timeline"].loc[:"2020-05-01"])
        tl = res["portfolio_timeline"].loc["2020-05-04":]  # all cash after Monday's Open fill
        growth = (tl / tl.shift(1)).dropna().to_numpy()
        np.testing.assert_allclose(growth, 1 + _DAILY_5PCT, rtol=1e-12)
