# tests/test_open_sizing_equity.py
"""Issue #490: under execution_time="open", entries fill at the bar's Open and
must be sized from equity that is known at the open. Held positions are marked
at that bar's Open (prior close when the bar or its Open is missing), never at
the same bar's Close. Under execution_time="close" the fill is the bar's last
print, so close-marked sizing equity remains correct and is unchanged.

The recorded timeline point is the post-trade, close-marked equity (issue #438);
the two-symbol test below pins that alongside the sizing change."""
import os
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers.portfolio_simulations import run_portfolio_simulation

_CFG = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "position_sizing_method": "fixed", "max_portfolio_heat": 1.0,
    "entry_priority": "alphabetical", "exclude_open_positions": False,
    "include_delisted": False,
}
_IDX = pd.bdate_range("2024-01-01", periods=6, name="Datetime")


def _frame(opens, closes, idx=_IDX):
    return pd.DataFrame({
        "Open": opens, "Close": closes,
        "High": [max(o, c) for o, c in zip(opens, closes)],
        "Low": [min(o, c) for o, c in zip(opens, closes)],
        "Volume": 1e9,
    }, index=idx)


def _run(data, sigs, alloc, execution_time="open"):
    signals = {s: pd.Series(v, index=data[s].index, dtype=int) for s, v in sigs.items()}
    cfg = {**_CFG, "execution_time": execution_time}
    with patch.dict("helpers.portfolio_simulations.CONFIG", cfg, clear=False):
        return run_portfolio_simulation(
            portfolio_data=data, signals=signals, initial_capital=100_000.0,
            allocation_pct=alloc, spy_df=None, vix_df=None, tnx_df=None,
            stop_config={"type": "none"})


def _trade(res, symbol):
    return next(t for t in res["trade_log"] if t["Symbol"] == symbol)


# --- (a) sizing must not see the fill bar's Close --------------------------

def _gap_book(aaa_close_d3):
    # AAA: signal d0 -> buy d1 open 100 (25% of 100k = 250 sh); held all run.
    # d3: AAA opens 100 and closes at `aaa_close_d3` (the open->close gap).
    # BBB: signal d2 -> buy d3 open 50, sized at that open.
    aaa = _frame([100, 100, 100, 100, 100, 100],
                 [100, 100, 100, aaa_close_d3, 100, 100])
    bbb = _frame([50] * 6, [50] * 6)
    return _run({"AAA": aaa, "BBB": bbb},
                {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]},
                alloc=0.25)


def test_open_entry_sized_from_open_marked_equity():
    res = _gap_book(aaa_close_d3=200)
    assert _trade(res, "AAA")["Shares"] == 250.0
    # Equity at the d3 open = 75,000 cash + 250 * 100 (AAA's d3 Open) = 100,000
    # -> 25% / 50 = 500 sh. Marking AAA at its d3 Close (200) gave 125,000 -> 625.
    assert _trade(res, "BBB")["Shares"] == 500.0


def test_open_entry_size_is_invariant_to_same_bar_close():
    shares = {c: _trade(_gap_book(aaa_close_d3=c), "BBB")["Shares"] for c in (20, 100, 200)}
    assert len(set(shares.values())) == 1, shares


def _short_gap_book(aaa_close_d3):
    # AAA: signal -2 on d0 -> short at d1 open 100 (25% of 100k = 250 sh), held.
    # d3: AAA opens 100 and closes at `aaa_close_d3`.
    # BBB: signal d2 -> long at d3 open 50, sized at that open.
    aaa = _frame([100, 100, 100, 100, 100, 100],
                 [100, 100, 100, aaa_close_d3, 100, 100])
    bbb = _frame([50] * 6, [50] * 6)
    return _run({"AAA": aaa, "BBB": bbb},
                {"AAA": [-2, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]},
                alloc=0.25)


def test_open_entry_size_ignores_held_short_same_bar_close():
    # The held short is marked at AAA's d3 Open (100): unrealised P&L 0, so
    # equity at the open is 100,000 -> 25% / 50 = 500 sh whatever AAA closes at.
    # Marking it at the d3 Close gave 562.5 / 500 / 437.5 sh for closes 50/100/150.
    res = {c: _short_gap_book(aaa_close_d3=c) for c in (50, 100, 150)}
    for c, r in res.items():
        assert _trade(r, "AAA")["Shares"] == 250.0, c
        assert _trade(r, "BBB")["Shares"] == 500.0, c


def test_open_entry_uses_prior_close_when_held_symbol_has_no_bar():
    # AAA has no d3 bar: its last known price at the d3 open is the d2 Close (120).
    idx_aaa = _IDX.delete(3)
    aaa = _frame([100, 100, 100, 100, 100], [100, 100, 120, 300, 300], idx=idx_aaa)
    bbb = _frame([50] * 6, [50] * 6)
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
    # 75,000 + 250 * 120 = 105,000 -> 26,250 / 50 = 525 sh.
    assert _trade(res, "BBB")["Shares"] == 525.0


def test_open_entry_ignores_nan_open_and_falls_back_to_prior_close():
    aaa = _frame([100, 100, 100, 100, 100, 100], [100, 100, 120, 200, 100, 100])
    aaa.loc[_IDX[3], "Open"] = np.nan
    bbb = _frame([50] * 6, [50] * 6)
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
    assert _trade(res, "BBB")["Shares"] == 525.0


def test_open_entry_treats_zero_equity_open_as_missing():
    # #494 review: the parquet corpus keeps equity bars with Open == 0 and a
    # valid Close (UFMC-200512). A zero Open is a data gap, so it must fall back
    # to the prior Close exactly like a NaN Open: 75,000 + 250 * 120 = 105,000
    # -> 26,250 / 50 = 525 sh. Marking AAA at 0 gave 75,000 -> 375 sh.
    for bad_open in (0.0, -1.0):
        aaa = _frame([100, 100, 100, 100, 100, 100], [100, 100, 120, 200, 100, 100])
        aaa.loc[_IDX[3], "Open"] = bad_open
        bbb = _frame([50] * 6, [50] * 6)
        res = _run({"AAA": aaa, "BBB": bbb},
                   {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
        assert _trade(res, "BBB")["Shares"] == 525.0, bad_open


def test_open_entry_falls_back_past_a_zero_prior_close():
    # AAA has no d3 bar and its d2 Close is 0 (a bad print): the latest VALID
    # prior Close is d1's 110 -> 75,000 + 250 * 110 = 102,500 -> 25,625 / 50 = 512.5 sh.
    idx_aaa = _IDX.delete(3)
    aaa = _frame([100, 100, 100, 100, 100], [100, 110, 0, 300, 300], idx=idx_aaa)
    bbb = _frame([50] * 6, [50] * 6)
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
    assert _trade(res, "BBB")["Shares"] == 512.5


def test_close_execution_still_sizes_from_close_marked_equity():
    # Under "close" the BBB order fills at the d2 close, after AAA's d2 Close is
    # known: AAA bought at d0 close 100 (250 sh), d2 close 200 ->
    # 75,000 + 250 * 200 = 125,000 -> 31,250 / 50 = 625 sh.
    aaa = _frame([100] * 6, [100, 100, 200, 200, 200, 200])
    bbb = _frame([50] * 6, [50] * 6)
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]},
               alloc=0.25, execution_time="close")
    assert _trade(res, "BBB")["Shares"] == 625.0


# --- (b) recorded equity is post-trade, marked at the close -----------------

def test_exit_and_entry_bar_recorded_post_trade_at_close():
    # AAA: buy d1 open 100 (250 sh at 25%); signal d2 -> sell at d3 open 120,
    #      d3 close 60 (the sold shares must not be marked at 60).
    # BBB: signal d2 -> buy at d3 open 50, d3 close 80 (the new shares must be
    #      marked at 80 on d3, not a bar late).
    aaa = _frame([100, 100, 100, 120, 60, 60], [100, 100, 100, 60, 60, 60])
    bbb = _frame([50, 50, 50, 50, 80, 80], [50, 50, 50, 80, 80, 80])
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
    a, b = _trade(res, "AAA"), _trade(res, "BBB")
    assert a["ExitPrice"] == 120.0 and a["Profit"] == 5_000.0
    # Sizing at the d3 open: 75,000 cash + 250 * 120 (AAA's d3 Open) = 105,000
    # -> 26,250 / 50 = 525 sh.
    assert b["Shares"] == 525.0
    tl = res["portfolio_timeline"]
    # d3 close: cash = 75,000 + 30,000 - 26,250 = 78,750; BBB 525 * 80 = 42,000.
    assert tl.loc[_IDX[2]] == 100_000.0
    assert tl.loc[_IDX[3]] == 78_750.0 + 525 * 80.0


# --- (c) non-finite prices are never a mark (#494 review W3) ---------------

def _inf_book(open_d3=np.nan, close_d2=120.0, idx_drop=None):
    # Float prices: pandas 3 refuses to write inf into an int64 column (#527).
    aaa = _frame([100.0] * 6, [100.0, 100.0, close_d2, 200.0, 100.0, 100.0])
    aaa.loc[_IDX[3], "Open"] = open_d3
    bbb = _frame([50] * 6, [50] * 6)
    return _run({"AAA": aaa, "BBB": bbb},
                {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)


def test_open_entry_treats_infinite_open_as_missing():
    # Open=inf marked AAA at inf -> a 1,500-share order. It must fall back to
    # the d2 Close like a NaN Open: 75,000 + 250 * 120 = 105,000 -> 525 sh.
    for bad_open in (np.inf, -np.inf):
        assert _trade(_inf_book(open_d3=bad_open), "BBB")["Shares"] == 525.0, bad_open


def test_open_entry_falls_back_past_an_infinite_prior_close():
    # No d3 bar; the d2 Close is inf: the latest FINITE prior Close is d1's 110
    # -> 75,000 + 250 * 110 = 102,500 -> 512.5 sh.
    idx_aaa = _IDX.delete(3)
    aaa = _frame([100, 100, 100, 100, 100], [100, 110, np.inf, 300, 300], idx=idx_aaa)
    bbb = _frame([50] * 6, [50] * 6)
    res = _run({"AAA": aaa, "BBB": bbb},
               {"AAA": [1, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.25)
    assert _trade(res, "BBB")["Shares"] == 512.5


def _futures_book(open_d3):
    # AAA is a future (point_value 1, initial margin) held from d1; BBB an
    # equity sized at the d3 open from equity that includes AAA's mark.
    # Float prices: pandas 3 refuses to write inf into an int64 column (#527).
    aaa = _frame([100.0] * 6, [100.0, 100.0, 120.0, 200.0, 100.0, 100.0])
    aaa.loc[_IDX[3], "Open"] = open_d3
    bbb = _frame([50] * 6, [50] * 6)
    signals = {s: pd.Series(v, index=_IDX, dtype=int) for s, v in
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}.items()}
    cfg = {**_CFG, "instruments": {"overrides": {"AAA": {
        "asset_class": "future", "point_value": 1.0, "tick_size": 0.01,
        "initial_margin": 1_000.0}}}}
    with patch.dict("helpers.portfolio_simulations.CONFIG", cfg, clear=False):
        res = run_portfolio_simulation(
            portfolio_data={"AAA": aaa, "BBB": bbb}, signals=signals,
            initial_capital=100_000.0, allocation_pct=0.25, spy_df=None, vix_df=None,
            tnx_df=None, stop_config={"type": "none"})
    bbb_trades = [t for t in res["trade_log"] if t["Symbol"] == "BBB"]
    return bbb_trades[0]["Shares"] if bbb_trades else None


def test_futures_keep_finite_zero_and_negative_opens_but_not_inf():
    missing = _futures_book(np.nan)          # falls back to the d2 Close (120)
    assert missing is not None
    assert _futures_book(np.inf) == missing   # inf is not a price either
    # A back-adjusted series can print 0 or below: those marks are USED (the
    # large futures book then has no equity left for BBB), not skipped as gaps.
    for finite in (0.0, -5.0):
        assert _futures_book(finite) != missing, finite
