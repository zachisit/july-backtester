# tests/test_signal_column_stop_548.py
"""
Issue #548: a strategy-supplied stop level, ``{"type": "signal_column",
"column": "StopPrice"}``, read through the same resolver that sets the
position's stop, so ``fixed_risk`` / ``risk_pct_capped`` size from it.

  TestFixedRiskSizing     -- 1% risk of sizing equity on every trade, both
                             execution_time modes; stop recorded = StopPrice
  TestRiskPctCapped       -- risk_pct_capped honours the same stop
  TestStopHit             -- exit at the level, or at the open on a gap; both
                             execution modes; a -1 exit that comes first wins
  TestNoUsableStop        -- NaN / missing / wrong-side -> no trade + WARNING,
                             under every sizing method; entry-day gap -> #499
  TestShort               -- stop above the entry, sized and hit
  TestValidator           -- known type; missing column rejected; engine raises
  TestMainPlumbing        -- main.py forwards the configured column and names it
"""

import logging
import os
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers.portfolio_simulations import run_portfolio_simulation  # noqa: E402
from helpers.config_validator import (  # noqa: E402
    KNOWN_STOP_TYPES, validate_config, validate_stop_loss_configs,
)

BASE_CFG = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "position_sizing_method": "fixed_risk",
    "risk_per_trade": 0.01, "max_position_pct": 1.0,
    "risk_pct_per_trade": 0.01, "risk_pct_capped_max_notional_pct": 1.0,
    "target_risk_per_trade": 0.02, "max_portfolio_heat": 1.0,
    "entry_priority": "alphabetical", "exclude_open_positions": False,
    "include_delisted": False, "intrabar_resolution": False,
    "stop_gap_fill": "open", "entry_bar_stop_check": True,
    "gap_below_stop_on_entry": "skip", "time_stop": None,
    "entry_trigger": "edge",
    "instruments": {"default_asset_class": "equity", "overrides": {}},
}
SC = {"type": "signal_column", "column": "StopPrice"}


def _frame(rows, start="2024-01-02"):
    idx = pd.bdate_range(start, periods=len(rows))
    idx.name = "Datetime"
    o, h, l, c = zip(*rows)
    return pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c,
                         "Volume": [1e6] * len(rows)}, index=idx, dtype=float)


def _aux(df, stops, col="StopPrice"):
    """StopPrice column: value on the given bar positions, NaN elsewhere."""
    s = pd.Series(np.nan, index=df.index, dtype=float)
    for i, v in stops.items():
        s.iloc[i] = v
    return pd.DataFrame({col: s})


def _run(data, sigs, stop_cfg=SC, cfg_over=None, aux=None, capital=100_000.0):
    if isinstance(data, pd.DataFrame):
        data, sigs = {"AAA": data}, {"AAA": sigs}
        aux = {"AAA": aux} if aux is not None else None
    signals = {k: pd.Series(v, index=data[k].index, dtype=float) for k, v in sigs.items()}
    cfg = {**BASE_CFG, **(cfg_over or {})}
    with patch.dict("config.CONFIG", cfg, clear=False):
        return run_portfolio_simulation(
            portfolio_data=data, signals=signals, initial_capital=capital,
            allocation_pct=0.10, spy_df=None, vix_df=None, tnx_df=None,
            stop_config=stop_cfg, signal_aux=aux)


def _flat(n, px=100.0):
    return [(px, px + 1, px - 1, px)] * n


def _diag(r):
    return (r or {}).get("sizing_diagnostics", {}) or {}


# ---------------------------------------------------------------------------
# Multi-trade fixture: three entries at different prices and stop distances.
# Under "open" the signal bar is i and the fill is bar i+1's open; under
# "close" the fill is bar i's close. Every trade exits on a -1 signal.
def _three_trade_fixture(mode):
    rows = (
        [(100, 101, 99, 100)] * 2 + [(100, 101, 99, 100)] * 3        # trade 1 @100
        + [(50, 51, 49, 50)] * 5                                       # trade 2 @50
        + [(200, 202, 198, 200)] * 5                                   # trade 3 @200
    )
    df = _frame(rows)
    sig = [0] * len(rows)
    # signal bars: 1, 6, 11 ; exits signalled 2 bars later (fills stay in-segment)
    stops = {1: 93.0, 6: 48.0, 11: 180.0}   # distances 7, 2, 20 off the fills
    for i in stops:
        sig[i] = 1
        sig[i + 2] = -1
    return df, sig, _aux(df, stops), stops


class TestFixedRiskSizing:
    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_risks_one_pct_of_sizing_equity_every_trade(self, mode):
        df, sig, aux, stops = _three_trade_fixture(mode)
        r = _run(df, sig, aux=aux, cfg_over={"execution_time": mode})
        log = r["trade_log"]
        assert len(log) == 3
        equity = 100_000.0
        for t, lvl in zip(log, stops.values()):
            dist = t["EntryPrice"] - lvl
            assert t["InitialRisk"] == pytest.approx(dist)
            # floor() to whole shares: risk within one share's distance of 1%.
            risk = t["Shares"] * dist
            assert risk <= 0.01 * equity + 1e-6
            assert risk > 0.01 * equity - dist
            equity += t["Profit"]      # flat bars, no costs -> equity unchanged

    def test_share_counts_exact(self):
        df, sig, aux, _ = _three_trade_fixture("open")
        r = _run(df, sig, aux=aux)
        # 1000 / 7 = 142.86 -> 142 ; 1000 / 2 = 500 ; 1000 / 20 = 50
        assert [t["Shares"] for t in r["trade_log"]] == [142, 500, 50]

    def test_slippage_only_moves_the_distance_by_the_slip(self):
        """± slippage: the distance is measured from the slipped fill, the
        level is the strategy's number unchanged."""
        df, sig, aux, stops = _three_trade_fixture("open")
        r = _run(df, sig, aux=aux, cfg_over={"slippage_pct": 0.001})
        for t, lvl in zip(r["trade_log"], stops.values()):
            assert t["EntryPrice"] - t["InitialRisk"] == pytest.approx(lvl)
            assert t["Shares"] * t["InitialRisk"] <= 1000.0 * 1.0001 + 1e-6

    def test_stop_not_taken_from_any_engine_rule(self):
        """Two different StopPrice values on otherwise identical data size
        differently -- the column is the only input."""
        df = _frame(_flat(6))
        a = _run(df, [0, 1, 0, 0, 0, 0], aux=_aux(df, {1: 95.0}))
        b = _run(df, [0, 1, 0, 0, 0, 0], aux=_aux(df, {1: 90.0}))
        assert a["trade_log"][0]["Shares"] == 200
        assert b["trade_log"][0]["Shares"] == 100

    def test_stop_price_on_other_bars_ignored(self):
        """Only the entry signal bar's value is read; later values do not move it."""
        df = _frame(_flat(5) + [(100, 101, 96, 100)] + _flat(2))
        aux = _aux(df, {1: 95.0, 3: 99.5, 4: 99.5, 5: 99.5})
        r = _run(df, [0, 1, 0, 0, 0, 0, 0, -1], aux=aux)
        t = r["trade_log"][0]
        assert not t["ExitReason"].startswith("Stop Loss")   # 96 low never reaches 95
        assert t["InitialRisk"] == pytest.approx(5.0)


class TestRiskPctCapped:
    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_risk_pct_capped_sizes_from_the_column(self, mode):
        df, sig, aux, stops = _three_trade_fixture(mode)
        r = _run(df, sig, aux=aux, cfg_over={
            "execution_time": mode, "position_sizing_method": "risk_pct_capped"})
        log = r["trade_log"]
        assert len(log) == 3
        for t, lvl in zip(log, stops.values()):
            dist = t["EntryPrice"] - lvl
            assert t["InitialRisk"] == pytest.approx(dist)
            # equities: fractional shares, exact 1%
            assert t["Shares"] * dist == pytest.approx(1000.0, rel=1e-6)


class TestStopHit:
    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_exit_at_the_level(self, mode):
        # signal bar 1; bar 3 trades down through 95 without gapping.
        df = _frame(_flat(3) + [(99, 100, 94, 96)] + _flat(2))
        r = _run(df, [0, 1, 0, 0, 0, 0], aux=_aux(df, {1: 95.0}),
                 cfg_over={"execution_time": mode})
        t = r["trade_log"][0]
        assert t["ExitPrice"] == pytest.approx(95.0)
        assert t["ExitReason"] == "Stop Loss (signal_column)"

    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_gap_through_fills_at_the_open(self, mode):
        df = _frame(_flat(3) + [(90, 91, 88, 89)] + _flat(2))
        r = _run(df, [0, 1, 0, 0, 0, 0], aux=_aux(df, {1: 95.0}),
                 cfg_over={"execution_time": mode})
        t = r["trade_log"][0]
        assert t["ExitPrice"] == pytest.approx(90.0)
        assert t["ExitReason"] == "Stop Loss (gap, signal_column)"

    def test_entry_bar_breach_under_open(self):
        """execution_time=open: the fill bar's own Low is live against the stop (#426)."""
        df = _frame(_flat(2) + [(100, 101, 94, 96)] + _flat(2))
        r = _run(df, [0, 1, 0, 0, 0], aux=_aux(df, {1: 95.0}))
        t = r["trade_log"][0]
        assert t["EntryDate"] == t["ExitDate"]
        assert t["ExitPrice"] == pytest.approx(95.0)

    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_strategy_exit_first_wins(self, mode):
        # -1 on bar 2; the stop would only be hit on bar 4.
        df = _frame(_flat(4) + [(99, 100, 90, 92)] + _flat(2))
        r = _run(df, [0, 1, -1, 0, 0, 0, 0], aux=_aux(df, {1: 95.0}),
                 cfg_over={"execution_time": mode})
        t = r["trade_log"][0]
        assert not t["ExitReason"].startswith("Stop Loss")
        assert t["ExitPrice"] == pytest.approx(100.0)

    def test_stop_first_wins_over_later_exit(self):
        df = _frame(_flat(3) + [(99, 100, 94, 96)] + _flat(3))
        r = _run(df, [0, 1, 0, 0, 0, -1, 0], aux=_aux(df, {1: 95.0}))
        assert r["trade_log"][0]["ExitReason"] == "Stop Loss (signal_column)"


class TestNoUsableStop:
    @pytest.mark.parametrize("mode", ["open", "close"])
    @pytest.mark.parametrize("bad", [np.nan, 100.0, 101.0, 0.0, -5.0, np.inf])
    def test_nan_or_wrong_side_no_trade_and_warning(self, mode, bad, caplog):
        df = _frame(_flat(6))
        with caplog.at_level(logging.WARNING):
            r = _run(df, [0, 1, 0, 0, 0, 0], aux=_aux(df, {1: bad}),
                     cfg_over={"execution_time": mode})
        assert r is None
        assert "signal_column: no usable stop" in caplog.text
        assert "signal_column stop" in caplog.text   # the counted sizing report

    def test_missing_column_no_trade(self, caplog):
        df = _frame(_flat(6))
        with caplog.at_level(logging.WARNING):
            assert _run(df, [0, 1, 0, 0, 0, 0], aux=None) is None
        assert "signal_column: no usable stop" in caplog.text

    @pytest.mark.parametrize("method", ["fixed", "fixed_risk", "risk_pct_capped",
                                        "risk_parity", "vol_parity"])
    def test_no_trade_under_every_sizing_method_and_counted(self, method):
        """One bad entry and one good one: only the good one trades, and the
        bad one is counted under no_signal_column_stop (not no_stop_distance)."""
        df = _frame(_flat(10))
        df["ATR_14"] = 2.0
        aux = _aux(df, {1: np.nan, 5: 95.0})
        r = _run(df, [0, 1, 0, -1, 0, 1, 0, -1, 0, 0], aux=aux,
                 cfg_over={"position_sizing_method": method})
        assert len(r["trade_log"]) == 1
        assert r["trade_log"][0]["InitialRisk"] == pytest.approx(5.0)
        d = _diag(r)
        assert d.get("no_signal_column_stop") == 1
        assert "no_stop_distance" not in d

    def test_gap_below_valid_stop_is_the_499_case(self):
        """Valid at the signal bar (below its Close) but the next open gaps
        under it: gap_below_stop_on_entry decides, as for other structural stops."""
        df = _frame(_flat(2) + [(90, 91, 89, 90)] + _flat(2))
        aux = _aux(df, {1: 95.0})
        sig = [0, 1, 0, 0, 0]
        r = _run(df, sig, aux=aux)                             # default "skip"
        assert r is None
        # exit_at_open under "fixed" sizing: the gapped level is not a stop
        # distance, so fixed_risk would size zero here (as for signal_bar_low).
        r = _run(df, sig, aux=aux, cfg_over={"gap_below_stop_on_entry": "exit_at_open",
                                             "position_sizing_method": "fixed"})
        t = r["trade_log"][0]
        assert t["ExitReason"] == "Stop Loss (gap, signal_column)"
        assert t["EntryDate"] == t["ExitDate"]
        r = _run(df, sig, aux=aux, cfg_over={"gap_below_stop_on_entry": "ignore"})
        assert r is None   # ignore: the level is not protective -> no stop -> no trade

    def test_price_frame_column_fallback(self):
        """A StopPrice column on the price frame itself is read when no aux is given."""
        df = _frame(_flat(6))
        df["StopPrice"] = np.nan
        df.iloc[1, df.columns.get_loc("StopPrice")] = 95.0
        r = _run(df, [0, 1, 0, 0, 0, -1])
        assert r["trade_log"][0]["Shares"] == 200


class TestShort:
    @pytest.mark.parametrize("mode", ["open", "close"])
    def test_short_sized_from_column_and_stopped(self, mode):
        df = _frame(_flat(3) + [(101, 106, 100, 104)] + _flat(2))
        r = _run(df, [0, -2, 0, 0, 0, 0], aux=_aux(df, {1: 105.0}),
                 cfg_over={"execution_time": mode})
        t = r["trade_log"][0]
        assert t["Shares"] == 200                       # 1000 / 5
        assert t["ExitPrice"] == pytest.approx(105.0)
        assert t["ExitReason"] == "Stop Loss (signal_column)"

    def test_short_wrong_side_no_trade(self, caplog):
        df = _frame(_flat(6))
        with caplog.at_level(logging.WARNING):
            assert _run(df, [0, -2, 0, 0, 0, 0], aux=_aux(df, {1: 95.0})) is None
        assert "signal_column: no usable stop" in caplog.text


class TestValidator:
    def test_known_type(self):
        assert "signal_column" in KNOWN_STOP_TYPES
        assert not any("unknown stop type" in w
                       for w in validate_config({"stop_loss_configs": [SC]}))

    def test_valid_config_passes(self):
        assert validate_stop_loss_configs({"stop_loss_configs": [SC, {"type": "none"}]}) == []

    @pytest.mark.parametrize("bad", [
        {"type": "signal_column"},
        {"type": "signal_column", "column": ""},
        {"type": "signal_column", "column": "   "},
        {"type": "signal_column", "column": None},
        {"type": "signal_column", "column": 3},
    ])
    def test_missing_column_rejected(self, bad):
        errs = validate_stop_loss_configs({"stop_loss_configs": [{"type": "none"}, bad]})
        assert len(errs) == 1 and "stop_loss_configs[1]" in errs[0] and "column" in errs[0]

    def test_unknown_type_warned(self):
        w = validate_config({"stop_loss_configs": [{"type": "signal_colum"}]})
        assert any("did you mean 'signal_column'" in m for m in w)

    def test_engine_raises_without_column(self):
        df = _frame(_flat(4))
        with pytest.raises(ValueError, match="column"):
            _run(df, [0, 1, 0, 0], stop_cfg={"type": "signal_column"})


class TestMainPlumbing:
    def test_stop_label(self):
        from main import _build_strat_name
        assert _build_strat_name("S", SC) == "S w/ SigCol(StopPrice) SL"

    def test_run_single_simulation_forwards_the_column(self):
        """main.run_single_simulation passes the configured column through
        signal_aux, so a strategy that returns it gets sized from it."""
        import main
        df = _frame(_flat(8))

        def strat(d, **kw):
            d = d.copy()
            d["Signal"] = 0
            d.iloc[1, d.columns.get_loc("Signal")] = 1
            d.iloc[5, d.columns.get_loc("Signal")] = -1
            d["MyStop"] = np.nan
            d.iloc[1, d.columns.get_loc("MyStop")] = 96.0
            return d

        captured = {}

        def fake_sim(*a, **kw):
            captured.update(kw)
            return None

        stop = {"type": "signal_column", "column": "MyStop"}
        with patch.object(main, "portfolio_data_global", {"AAA": df}, create=True), \
                patch.object(main, "comparison_dfs_global", {}, create=True), \
                patch.object(main, "dependency_map_global", {}, create=True), \
                patch.object(main, "pit_member_masks_global", None, create=True), \
                patch.object(main, "delisting_dates_global", None, create=True), \
                patch.object(main, "intrabar_data_global", None, create=True), \
                patch.object(main, "benchmark_returns_global", {}, create=True), \
                patch.object(main, "run_portfolio_simulation", fake_sim):
            main.run_single_simulation(("P", "S", strat, [], stop, {}, None, None, None))
        aux = captured["signal_aux"]["AAA"]
        assert "MyStop" in aux.columns
        assert aux["MyStop"].iloc[1] == 96.0
