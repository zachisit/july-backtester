# tests/test_open_exit_funding_495.py
"""Issue #495: under execution_time="open" every entry fills at the bar's Open,
but the exit loops run first. Proceeds of exits that fill LATER in the bar
(stops, margin calls, close-priced exits, fill-bar stops on positions opened
at this open) must not fund that bar's opening entries, and the positions they
close were still held at the open, so they still count toward portfolio heat.

Exits whose order was known before the open and that fill AT the open (a
strategy exit / cover, an at-open PIT exit, a next_open time stop) fund the
same bar's entries as before. Under execution_time="close" nothing changes.
"""
import os
import sys
from unittest.mock import patch

import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers.portfolio_simulations import run_portfolio_simulation

_CFG = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "position_sizing_method": "fixed", "max_portfolio_heat": 1.0,
    "entry_priority": "alphabetical", "exclude_open_positions": False,
    "include_delisted": False, "short_margin_requirement": 0.5,
    "entry_bar_stop_check": True, "gap_below_stop_on_entry": "skip",
}
_IDX = pd.bdate_range("2024-01-01", periods=6, name="Datetime")
_STOP5 = {"type": "percentage", "value": 0.05}


def _frame(opens, highs, lows, closes):
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows,
                         "Close": closes, "Volume": 1e9, "ATR_14": 1.0}, index=_IDX)


def _flat(px):
    return _frame([px] * 6, [px] * 6, [px] * 6, [px] * 6)


def _dips_d3(low=90.0, high=100.0):
    """Opens/closes at 100 every bar; on d3 trades down to `low` (and up to `high`)."""
    return _frame([100] * 6, [100, 100, 100, high, 100, 100],
                  [100, 100, 100, low, 100, 100], [100] * 6)


def _run(data, sigs, alloc, stop=_STOP5, **cfg):
    signals = {s: pd.Series(v, index=_IDX, dtype=float) for s, v in sigs.items()}
    with patch.dict("helpers.portfolio_simulations.CONFIG", {**_CFG, **cfg}, clear=False):
        return run_portfolio_simulation(
            portfolio_data=data, signals=signals, initial_capital=100_000.0,
            allocation_pct=alloc, spy_df=None, vix_df=None, tnx_df=None,
            stop_config=stop)


def _trades(res, symbol):
    return [t for t in res["trade_log"] if t["Symbol"] == symbol]


# --- (1) intrabar stop on a fully invested book ------------------------------

@pytest.mark.parametrize("bbb_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_intrabar_stop_proceeds_do_not_fund_same_bar_open_entry(bbb_signal):
    # AAA: buy d1 open 100 with the whole book (1000 sh, cash 0); d3 trades to
    # 90 and stops out at 95 intrabar. BBB: signal d2 -> order at the d3 open,
    # when cash is 0. A long used to fill 1,900 sh from the 95,000 stop
    # proceeds; a short used to post its collateral from them.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, bbb_signal, 0, 0, 0]}, alloc=1.0)
    aaa, = _trades(res, "AAA")
    assert aaa["ExitReason"].startswith("Stop Loss") and aaa["ExitDate"][:10] == "2024-01-04"
    assert _trades(res, "BBB") == []


def test_open_entry_is_limited_to_start_of_bar_cash():
    # 60% in AAA leaves 40,000 cash at the d3 open: BBB (60% of 100,000 =
    # 1,200 sh wanted) is clamped to 40,000 / 50 = 800 sh, not to the
    # 40,000 + 57,000 post-stop cash (1,200 sh).
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.6)
    bbb, = _trades(res, "BBB")
    assert bbb["EntryDate"][:10] == "2024-01-04"
    assert bbb["Shares"] == 800.0


def test_stop_proceeds_fund_the_next_bar():
    # The cash is credited, only deferred: BBB's order at the d4 open sees it.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 0, 1, 0, 0]}, alloc=1.0)
    bbb, = _trades(res, "BBB")
    assert bbb["EntryDate"][:10] == "2024-01-05"
    assert bbb["Shares"] == 1900.0


# --- (2) exits AT the open still fund the open -------------------------------

def test_strategy_exit_at_open_funds_same_bar_entry():
    # AAA's -1 on d2 sells at the d3 open (100): its 100,000 funds BBB's order
    # at the same open -> 2,000 sh. Unchanged by #495.
    res = _run({"AAA": _flat(100), "BBB": _flat(50)},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0,
               stop={"type": "none"})
    aaa, = _trades(res, "AAA")
    assert aaa["ExitReason"] == "Strategy Exit"
    bbb, = _trades(res, "BBB")
    assert bbb["Shares"] == 2000.0


def test_next_open_time_stop_funds_same_bar_entry():
    # A next_open time stop is a market-on-open order known before the open.
    res = _run({"AAA": _flat(100), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 1, 0, 0, 0, 0]}, alloc=1.0,
               stop={"type": "none", "time_stop": {"sessions": 1, "exit": "next_open"}})
    aaa = _trades(res, "AAA")[0]
    assert aaa["ExitReason"] == "Time Stop" and aaa["ExitDate"][:10] == "2024-01-03"
    bbb = _trades(res, "BBB")[0]
    assert bbb["EntryDate"][:10] == "2024-01-03" and bbb["Shares"] == 2000.0


# --- (3) execution_time="close" is unchanged ---------------------------------

def test_close_execution_still_reuses_same_bar_stop_proceeds():
    # Under "close" the entry fills at the bar's last print, after the stop.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 0, 1, 0, 0]}, alloc=1.0,
               execution_time="close")
    bbb, = _trades(res, "BBB")
    assert bbb["EntryDate"][:10] == "2024-01-04"
    assert bbb["Shares"] == 1900.0


# --- (4) portfolio heat sees positions held at the open ----------------------

@pytest.mark.parametrize("bbb_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_heat_counts_a_position_stopped_later_in_the_bar(bbb_signal):
    # `fixed` sizing registers notional * target_risk_per_trade (2%) of heat:
    # 50,000 * 2% = 1% of equity for each leg. At the d3 open AAA is still
    # held, so BBB would take heat to 2% > 1.5% and must be refused; dropping
    # AAA from the heat book (it stops out later in the bar) admitted it.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, bbb_signal, 0, 0, 0]}, alloc=0.5,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "BBB") == []


def test_heat_is_released_on_the_next_bar():
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 0, 1, 0, 0]}, alloc=0.5,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    bbb, = _trades(res, "BBB")
    assert bbb["EntryDate"][:10] == "2024-01-05"


# --- (5) the same rule on the other books ------------------------------------

def test_equity_short_stop_collateral_does_not_fund_same_bar_long():
    # AAA short 1000 sh at the d1 open (100); 50% collateral reserves 50,000,
    # so long buying power at the d3 open is 50,000. d3 trades to 106 and the
    # 5% stop covers at 105 intrabar: cash 95,000, collateral released. BBB at
    # the d3 open is clamped to 50,000 / 50 = 1,000 sh, not 95,000 / 50 = 1,900.
    res = _run({"AAA": _dips_d3(low=100.0, high=106.0), "BBB": _flat(50)},
               {"AAA": [-2, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    aaa, = _trades(res, "AAA")
    assert aaa["ExitReason"].startswith("Stop Loss") and aaa["ExitDate"][:10] == "2024-01-04"
    bbb, = _trades(res, "BBB")
    assert bbb["Shares"] == 1000.0


def test_fill_bar_stop_proceeds_do_not_fund_a_later_entry_on_that_open():
    # AAA and BBB both order at the d3 open. AAA (first, alphabetical) takes the
    # whole book and is stopped on its own fill bar (#426) at 95; BBB's order
    # went in at the same open with cash 0 and must not fill from AAA's stop.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [0, 0, 1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    aaa, = _trades(res, "AAA")
    assert aaa["EntryDate"][:10] == aaa["ExitDate"][:10] == "2024-01-04"
    assert _trades(res, "BBB") == []


_FUT = {
    "position_sizing_method": "fixed_contracts", "max_portfolio_heat": 10.0,
    "instruments": {"default_asset_class": "equity", "overrides": {},
                    "futures_initial_margin_pct": 0.1,
                    "futures_commission_per_contract": 0.0,
                    "futures_slippage_ticks": 0.0},
}


def _mes(opens, lows):
    return _frame(opens, [max(o, 100) for o in opens], lows, [100] * 6)


@pytest.mark.parametrize("contracts, d3_open, want", [
    # 2000 MES at 100 post 100,000 margin (pv 5, 10%): no free margin at the
    # d3 open. The 5% stop at 95 loses 50,000 and releases the margin, so
    # post-stop free margin is 50,000 (1000 contracts) -- not available at the open.
    (2000, 100.0, None),
    # 1000 contracts leave 50,000 free at the open, but a gap to 80 loses
    # 100,000: post-stop free margin is 0. A later-in-bar LOSS still binds
    # (min of the two), so nothing fills -- it is not "restored" to the open's 50,000.
    (1000, 80.0, None),
])
@pytest.mark.parametrize("mesz_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_futures_stop_margin_does_not_fund_same_bar_entry(contracts, d3_open, want, mesz_signal):
    opens = [100, 100, 100, d3_open, 100, 100]
    res = _run({"MESM6": _mes(opens, [100, 100, 100, min(90, d3_open), 100, 100]),
                "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESM6": [1, 0, 0, 0, 0, 0], "MESZ6": [0, 0, mesz_signal, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=contracts, **_FUT)
    mesm, = _trades(res, "MESM6")
    assert mesm["ExitReason"].startswith("Stop Loss") and mesm["ExitDate"][:10] == "2024-01-04"
    assert _trades(res, "MESZ6") == ([] if want is None else want)


def test_futures_free_margin_clamp_withholds_with_other_margin_held():
    # The long pre-gate alone cannot catch this one: cash stays positive. MESH6
    # and MESM6 hold 1000 contracts each (50,000 margin apiece, cash 100,000,
    # free margin 0 at the d3 open). MESM6's stop at 95 loses 25,000 and frees
    # 50,000 -> post-stop free margin 25,000 (500 contracts), none at the open.
    hold = _mes([100] * 6, [100] * 6)
    res = _run({"MESH6": hold,
                "MESM6": _mes([100] * 6, [100, 100, 100, 90, 100, 100]),
                "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESH6": [1, 0, 0, 0, 0, 0], "MESM6": [1, 0, 0, 0, 0, 0],
                "MESZ6": [0, 0, 1, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=1000, **_FUT)
    assert _trades(res, "MESM6")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "MESZ6") == []


@pytest.mark.parametrize("mesz_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_futures_heat_counts_a_position_stopped_later_in_the_bar(mesz_signal):
    # 100 MES with a 5-point stop carry 100 * 5 * 5 = 2,500 (2.5%) of heat
    # each. At the d3 open MESM6 is still held: 5% > 4% refuses MESZ6.
    res = _run({"MESM6": _mes([100] * 6, [100, 100, 100, 90, 100, 100]),
                "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESM6": [1, 0, 0, 0, 0, 0], "MESZ6": [0, 0, mesz_signal, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=100,
               **{**_FUT, "max_portfolio_heat": 0.04})
    assert _trades(res, "MESM6")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "MESZ6") == []


def test_fill_bar_short_stop_collateral_does_not_fund_a_later_entry_on_that_open():
    # AAA shorts 1000 sh at the d3 open (50,000 collateral, 50,000 buying power
    # left) and its fill-bar stop covers at 105. BBB's order at the same open
    # is clamped to 50,000 / 50 = 1,000 sh, not to the 95,000 post-cover cash.
    res = _run({"AAA": _dips_d3(low=100.0, high=106.0), "BBB": _flat(50)},
               {"AAA": [0, 0, -2, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    aaa, = _trades(res, "AAA")
    assert aaa["EntryDate"][:10] == aaa["ExitDate"][:10] == "2024-01-04"
    bbb, = _trades(res, "BBB")
    assert bbb["Shares"] == 1000.0


@pytest.mark.parametrize("aaa_signals, d3, want_bbb", [
    # Long: AAA's -1 on d2 is a market-on-open sell at the d3 open. d3 also
    # trades to 90, and the 5% stop is what the engine logs (it is checked
    # first, a pre-existing ordering) -- but the sell order was already in at
    # the open, so its proceeds (95,000 as booked) fund BBB: 1,900 sh.
    ([1, 0, -1, 0, 0, 0], {"low": 90.0}, 1900.0),
    # Short mirror: AAA's -1 cover order is in at the d3 open; d3 trades to
    # 106 and the stop at 105 is logged. Its released collateral funds BBB.
    ([-2, 0, -1, 0, 0, 0], {"low": 100.0, "high": 106.0}, 1900.0),
], ids=["long", "short"])
def test_pending_strategy_exit_logged_as_stop_still_funds_the_open(aaa_signals, d3, want_bbb):
    res = _run({"AAA": _dips_d3(**d3), "BBB": _flat(50)},
               {"AAA": aaa_signals, "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    aaa, = _trades(res, "AAA")
    assert aaa["ExitReason"].startswith("Stop Loss") and aaa["ExitDate"][:10] == "2024-01-04"
    bbb, = _trades(res, "BBB")
    assert bbb["EntryDate"][:10] == "2024-01-04"
    assert bbb["Shares"] == want_bbb


def test_futures_short_commission_recheck_uses_at_open_free_margin():
    # $1/contract commission, 1000 contracts per trade. MESH6 at 80 (40,000
    # margin) + MESM6 at 100 (50,000) + 2,000 commission leave 8,000 free at
    # the d3 open. MESM6's stop frees 24,000 more later in the bar. MESZ6's
    # short is clamped to 8,000 / 50 = 160, then the commission recheck
    # shrinks it to floor(8,000 / 51) = 156. Rechecking against the post-stop
    # free margin (32,000) kept 160.
    fut = {**_FUT, "instruments": {**_FUT["instruments"], "futures_commission_per_contract": 1.0}}
    res = _run({"MESH6": _frame([80] * 6, [80] * 6, [80] * 6, [80] * 6),
                "MESM6": _mes([100] * 6, [100, 100, 100, 90, 100, 100]),
                "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESH6": [1, 0, 0, 0, 0, 0], "MESM6": [1, 0, 0, 0, 0, 0],
                "MESZ6": [0, 0, -2, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=1000, **fut)
    assert _trades(res, "MESH6")[0]["Shares"] == 1000.0
    assert _trades(res, "MESM6")[0]["ExitReason"].startswith("Stop Loss")
    mesz, = _trades(res, "MESZ6")
    assert mesz["Shares"] == 156.0


def test_at_open_pit_exit_funds_same_bar_entry():
    # AAA leaves the index before d3: the PIT exit sells at the d3 open (no
    # strategy signal involved), so its 100,000 funds BBB at that open even
    # though d3 also trades through AAA's stop.
    aaa = _dips_d3()
    aaa["_pit_member"] = [True, True, True, False, False, False]
    res = _run({"AAA": aaa, "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    aaa_t, = _trades(res, "AAA")
    assert aaa_t["ExitReason"] == "PIT Membership Exit"
    bbb, = _trades(res, "BBB")
    assert bbb["Shares"] == 2000.0


def test_pending_exit_without_an_open_does_not_fund():
    # No d3 Open: the -1 order could not fill at the open, so the stop that
    # fills intrabar is a later-in-bar exit and BBB's order sees $0.
    aaa = _dips_d3()
    aaa.loc[_IDX[3], "Open"] = float("nan")
    res = _run({"AAA": aaa, "BBB": _flat(50)},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "BBB") == []


def test_pending_partial_scale_out_logged_as_stop_does_not_fund():
    # A -0.5 is a partial scale-out, not a full exit order. When the stop
    # takes the whole position on that bar, nothing is treated as filled at
    # the open (conservative; the fill ordering is #554).
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, -0.5, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "BBB") == []


def test_next_open_time_stop_without_an_open_fills_at_close_and_does_not_fund():
    # The next_open time stop falls back to the Close when the bar has no Open:
    # that fill is later in the bar, so it cannot fund BBB's order at the open.
    aaa = _flat(100)
    aaa.loc[_IDX[2], "Open"] = float("nan")
    res = _run({"AAA": aaa, "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 1, 0, 0, 0, 0]}, alloc=1.0,
               stop={"type": "none", "time_stop": {"sessions": 1, "exit": "next_open"}})
    aaa_t = _trades(res, "AAA")[0]
    assert aaa_t["ExitReason"] == "Time Stop" and aaa_t["ExitDate"][:10] == "2024-01-03"
    assert [t for t in _trades(res, "BBB") if t["EntryDate"][:10] == "2024-01-03"] == []


@pytest.mark.parametrize("gap_fill", ["open", "level"])
def test_pending_exit_releases_only_what_the_open_paid(gap_fill):
    # AAA (600 sh at 100) has a -1 pending and gaps to an 80 Open, below its
    # 95 stop. Its sell order was in at the open, so 600 * 80 = 48,000 funds
    # that open: 40,000 + 48,000 = 88,000. BBB (60% of equity at the open,
    # 40,000 + 600 * 80 = 88,000 -> 52,800) fills; CCC gets the remaining
    # 35,200 -> 704 sh. Under stop_gap_fill="level" the stop is booked at 95
    # (57,000), but only the 48,000 the open paid may fund the open.
    d = _frame([100, 100, 100, 80, 80, 80], [100, 100, 100, 80, 80, 80],
               [100, 100, 100, 80, 80, 80], [100, 100, 100, 80, 80, 80])
    res = _run({"AAA": d, "BBB": _flat(50), "CCC": _flat(50)},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0],
                "CCC": [0, 0, 1, 0, 0, 0]}, alloc=0.6, stop_gap_fill=gap_fill)
    assert _trades(res, "BBB")[0]["Shares"] == 1056.0
    assert _trades(res, "CCC")[0]["Shares"] == 704.0


def test_heat_book_keeps_every_later_in_bar_exit_with_reentry_guard_off():
    # Guard off: AAA (0.6% heat) is stopped later on d3, re-enters at the d3
    # open and is stopped again on its fill bar -- two closed AAA positions,
    # both held at the open. With BBB that is 1.8% > 1.5%: BBB is refused.
    # Keying the heat book by symbol collapsed the two AAA entries (1.2%).
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, 1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.3,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02,
               open_exec_same_bar_reentry_guard=False, entry_trigger="level")
    aaa = _trades(res, "AAA")
    assert [t["ExitDate"][:10] for t in aaa] == ["2024-01-04", "2024-01-04"]
    assert _trades(res, "BBB") == []



def _gap_book(side):
    """AAA with a pending exit/cover on d2 and a d3 gap through its 5% stop."""
    if side == "long":
        px, sig = 80, [1, 0, -1, 0, 0, 0]
    else:
        px, sig = 120, [-2, 0, -1, 0, 0, 0]
    rows = [100, 100, 100, px, px, px]
    return _frame(rows, rows, rows, rows), sig


@pytest.mark.parametrize("side", ["long", "short"])
def test_open_cap_includes_slippage(side):
    # With 2% slippage the at-Open proceeds are the slipped Open. Booking the
    # stop at its level (95 / 105) must not fund BBB beyond what the gap fill
    # at the Open would have: both gap modes give BBB the same size.
    d, sig = _gap_book(side)
    shares = {}
    for gap_fill in ("open", "level"):
        res = _run({"AAA": d, "BBB": _flat(50)}, {"AAA": sig, "BBB": [0, 0, 1, 0, 0, 0]},
                   alloc=1.0, stop_gap_fill=gap_fill, slippage_pct=0.02)
        shares[gap_fill] = _trades(res, "BBB")[0]["Shares"]
    assert shares["level"] == pytest.approx(shares["open"], rel=1e-12), shares


@pytest.mark.parametrize("side", ["long", "short"])
def test_open_cap_on_futures_uses_point_value_and_margin_book(side):
    # 1500 MES post 75,000 margin; the d3 gap (to 80 / 120) loses 150,000 at
    # the Open. Booked at the 95 / 105 stop level it loses only 37,500. Only
    # the Open's outcome may fund MESZ6 at that open: nothing is left.
    d, sig = _gap_book(side)
    for gap_fill in ("open", "level"):
        res = _run({"MESM6": d, "MESZ6": _mes([100] * 6, [100] * 6)},
                   {"MESM6": sig, "MESZ6": [0, 0, 1, 0, 0, 0]},
                   alloc=0.1, fixed_contracts_per_trade=1500, stop_gap_fill=gap_fill, **_FUT)
        assert _trades(res, "MESZ6") == [], gap_fill


def test_worse_than_open_fill_does_not_offset_another_withheld_exit():
    # AAA and CCC hold 500 sh each (cash 0). On d3 both trade from 100 to 90
    # and stop at 95. AAA had a -1 pending: its 47,500 funds the open. CCC's
    # 47,500 is withheld. AAA's booked fill (95) is worse than its Open (100),
    # but that shortfall must not shrink CCC's withholding: BBB gets 47,500 /
    # 50 = 950 sh, not 1,000.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50), "CCC": _dips_d3()},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0],
                "CCC": [1, 0, 0, 0, 0, 0]}, alloc=0.5)
    assert _trades(res, "BBB")[0]["Shares"] == 950.0


@pytest.mark.parametrize("aaa_signals, d3", [
    ([-2, 0, -0.5, 0, 0, 0], {"low": 100.0, "high": 106.0}),   # any non -2 negative covers a short
    ([1, 0, -2, 0, 0, 0], {"low": 90.0}),                      # -2 also exits a held long
], ids=["short_fractional_cover", "long_reversal"])
def test_other_pending_exit_values_fund_the_open(aaa_signals, d3):
    res = _run({"AAA": _dips_d3(**d3), "BBB": _flat(50)},
               {"AAA": aaa_signals, "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    bbb = [t for t in _trades(res, "BBB") if t["EntryDate"][:10] == "2024-01-04"]
    assert [t["Shares"] for t in bbb] == [1900.0]


def test_pending_exit_does_not_count_toward_heat():
    # AAA's -1 sold it at the open: it is not held when BBB's order goes in,
    # so BBB alone (1%) fits the 1.5% cap, although the stop is what is logged.
    res = _run({"AAA": _dips_d3(), "BBB": _flat(50)},
               {"AAA": [1, 0, -1, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=0.5,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    assert len(_trades(res, "BBB")) == 1


# --- (6) every later-in-bar exit kind the issue names is withheld ----------

def test_close_mode_time_stop_does_not_fund_the_open():
    # A 2-session close-mode time stop sells AAA at the d2 Close: BBB's order
    # at the d2 open saw $0 of cash.
    res = _run({"AAA": _flat(100), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 1, 0, 0, 0, 0]}, alloc=1.0,
               stop={"type": "none", "time_stop": {"sessions": 2, "exit": "close"}})
    aaa, = _trades(res, "AAA")
    assert aaa["ExitReason"] == "Time Stop" and aaa["ExitDate"][:10] == "2024-01-03"
    assert _trades(res, "BBB") == []


def test_last_close_pit_exit_does_not_fund_the_open():
    aaa = _flat(100)
    aaa["_pit_force_exit"] = [False, False, True, False, False, False]
    res = _run({"AAA": aaa, "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 1, 0, 0, 0, 0]}, alloc=1.0,
               stop={"type": "none"})
    aaa_t, = _trades(res, "AAA")
    assert aaa_t["ExitReason"] == "PIT Membership Exit (last available close)"
    assert _trades(res, "BBB") == []


@pytest.mark.parametrize("side, sig, px", [
    ("long", [1, 0, 0, 0, 0, 0], 94), ("short", [-2, 0, 0, 0, 0, 0], 106)])
def test_futures_margin_call_at_close_does_not_fund_the_open(side, sig, px):
    # 1500 MES post 75,000 margin: 25,000 free at the d3 open -> 500 contracts.
    # The margin call at the d3 Close loses 45,000 and frees 75,000 (55,000
    # free after it); that must not fund the open (it gave 1,100).
    d = _frame([100] * 6, [100, 100, 100, max(px, 100), max(px, 100), max(px, 100)],
               [100, 100, 100, min(px, 100), min(px, 100), min(px, 100)],
               [100, 100, 100, px, px, px])
    res = _run({"MESM6": d, "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESM6": sig, "MESZ6": [0, 0, 1, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=1500, maintenance_margin_pct=0.05,
               stop={"type": "none"}, **_FUT)
    assert _trades(res, "MESM6")[0]["ExitReason"] == "Margin Call"
    assert _trades(res, "MESZ6")[0]["Shares"] == 500.0


def test_later_in_bar_loss_binds_without_double_counting():
    # MESH6 + MESM6 hold 600 contracts each (60,000 margin, 40,000 free at the
    # open). MESM6 gaps to 80 and loses 60,000 while freeing 30,000: free
    # margin after the bar is 10,000. The loss binds (200 contracts, not the
    # open's 800) and is charged once (not 0).
    gap = _frame([100, 100, 100, 80, 80, 80], [100, 100, 100, 80, 80, 80],
                 [100, 100, 100, 80, 80, 80], [100, 100, 100, 80, 80, 80])
    res = _run({"MESH6": _flat(100), "MESM6": gap, "MESZ6": _flat(100)},
               {"MESH6": [1, 0, 0, 0, 0, 0], "MESM6": [1, 0, 0, 0, 0, 0],
                "MESZ6": [0, 0, 1, 0, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=600, **_FUT)
    assert _trades(res, "MESZ6")[0]["Shares"] == 200.0


# --- (7) the Open cap is exact under impact and tick slippage ---------------

@pytest.mark.parametrize("side", ["long", "short"])
def test_open_cap_includes_market_impact(side):
    d, sig = _gap_book(side)
    d["Volume"] = 6000.0
    shares = {}
    for gap_fill in ("open", "level"):
        res = _run({"AAA": d, "BBB": _flat(50)}, {"AAA": sig, "BBB": [0, 0, 1, 0, 0, 0]},
                   alloc=1.0, stop_gap_fill=gap_fill, volume_impact_coeff=0.1)
        shares[gap_fill] = _trades(res, "BBB")[0]["Shares"]
    assert shares["level"] == pytest.approx(shares["open"], rel=1e-12), shares


@pytest.mark.parametrize("side", ["long", "short"])
def test_open_cap_includes_tick_slippage(side):
    # 4-tick futures slippage is additive, so the slippage direction matters.
    _, sig = _gap_book(side)
    px = 90 if side == "long" else 110
    rows = [100, 100, 100, px, px, px]
    fut = {**_FUT, "instruments": {**_FUT["instruments"], "futures_slippage_ticks": 4.0}}
    got = {}
    for gap_fill in ("open", "level"):
        res = _run({"MESM6": _frame(rows, rows, rows, rows), "MESZ6": _flat(400)},
                   {"MESM6": sig, "MESZ6": [0, 0, 1, 0, 0, 0]},
                   alloc=0.1, fixed_contracts_per_trade=500, stop_gap_fill=gap_fill, **fut)
        got[gap_fill] = _trades(res, "MESZ6")[0]["Shares"]
    assert got == {"open": 349.0, "level": 349.0}


def test_gap_stop_without_a_pending_exit_does_not_fund_the_open():
    # AAA holds the whole book and opens at 80, below its 95 stop, with no
    # strategy exit pending: whether a resting stop fills is unknown when the
    # opening orders go in, so its 80,000 does not fund BBB at that open.
    rows = [100, 100, 100, 80, 80, 80]
    res = _run({"AAA": _frame(rows, rows, rows, rows), "BBB": _flat(50)},
               {"AAA": [1, 0, 0, 0, 0, 0], "BBB": [0, 0, 1, 0, 0, 0]}, alloc=1.0,
               stop_gap_fill="open")
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss (gap")
    assert _trades(res, "BBB") == []


@pytest.mark.parametrize("bbb_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_heat_counts_a_short_covered_later_in_the_bar(bbb_signal):
    # AAA short (1% heat) is stopped at 105 later on d3; at the open it is
    # still held, so BBB (another 1%) breaches the 1.5% cap.
    res = _run({"AAA": _dips_d3(low=100.0, high=106.0), "BBB": _flat(50)},
               {"AAA": [-2, 0, 0, 0, 0, 0], "BBB": [0, 0, bbb_signal, 0, 0, 0]}, alloc=0.5,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    assert _trades(res, "AAA")[0]["ExitReason"].startswith("Stop Loss")
    assert _trades(res, "BBB") == []


def test_futures_margin_withholding_is_released_on_the_next_bar():
    # MESM6's d3 stop frees 50,000 of margin later in the bar; MESZ6's order
    # at the d4 open sees it: 1,000 contracts.
    res = _run({"MESM6": _mes([100] * 6, [100, 100, 100, 90, 100, 100]),
                "MESZ6": _mes([100] * 6, [100] * 6)},
               {"MESM6": [1, 0, 0, 0, 0, 0], "MESZ6": [0, 0, 0, 1, 0, 0]},
               alloc=0.1, fixed_contracts_per_trade=2000, **_FUT)
    mesz, = _trades(res, "MESZ6")
    assert mesz["EntryDate"][:10] == "2024-01-05" and mesz["Shares"] == 1000.0


@pytest.mark.parametrize("bbb_signal", [1, -2], ids=["long_entry", "short_entry"])
def test_heat_counts_a_short_stopped_on_its_fill_bar(bbb_signal):
    # AAA shorts at the d3 open (1% heat) and its fill-bar stop covers at 105.
    # It was held at the open, so BBB (another 1%) breaches the 1.5% cap.
    res = _run({"AAA": _dips_d3(low=100.0, high=106.0), "BBB": _flat(50)},
               {"AAA": [0, 0, -2, 0, 0, 0], "BBB": [0, 0, bbb_signal, 0, 0, 0]}, alloc=0.5,
               max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    aaa, = _trades(res, "AAA")
    assert aaa["EntryDate"][:10] == aaa["ExitDate"][:10] == "2024-01-04"
    assert _trades(res, "BBB") == []


@pytest.mark.parametrize("aaa_signals, stop, bbb_signal", [
    ([1, 0, -1, 0, 0, 0], {"type": "none"}, 1),        # Strategy Exit
    ([-2, 0, -1, 0, 0, 0], {"type": "none"}, 1),       # Short Cover
    ([1, 0, -1, 0, 0, 0], {"type": "none"}, -2),       # Strategy Exit, short entry
    ([1, 0, 0, 0, 0, 0], {"type": "none", "time_stop": {"sessions": 2, "exit": "next_open"}}, 1),
], ids=["strategy_exit", "short_cover", "exit_then_short", "next_open_time_stop"])
def test_exit_at_the_open_leaves_the_heat_book(aaa_signals, stop, bbb_signal):
    # AAA closes AT the d3 open, so it is not held when BBB's order goes in:
    # BBB alone (1%) fits the 1.5% cap.
    res = _run({"AAA": _flat(100), "BBB": _flat(50)},
               {"AAA": aaa_signals, "BBB": [0, 0, bbb_signal, 0, 0, 0]}, alloc=0.5,
               stop=stop, max_portfolio_heat=0.015, target_risk_per_trade=0.02)
    assert _trades(res, "AAA")[0]["ExitDate"][:10] == "2024-01-04"
    bbb = _trades(res, "BBB")
    assert bbb and bbb[0]["EntryDate"][:10] == "2024-01-04" and bbb[0]["Shares"] == 1000.0


def test_equity_short_cover_collateral_does_not_fund_a_same_bar_short():
    # AAA shorts 2,000 sh at 100 (alloc 2.0): 100,000 of collateral, so equity
    # buying power at the d3 open is 0. Its 5% stop covers at 105 later on d3
    # and releases that collateral. BBB's short at the same open is refused
    # (the short clamp reads the equity bucket; it shorted 3,600 sh from it).
    res = _run({"AAA": _dips_d3(low=100.0, high=106.0), "BBB": _flat(50)},
               {"AAA": [-2, 0, 0, 0, 0, 0], "BBB": [0, 0, -2, 0, 0, 0]}, alloc=2.0)
    aaa, = _trades(res, "AAA")
    assert aaa["Shares"] == 2000.0 and aaa["ExitDate"][:10] == "2024-01-04"
    assert _trades(res, "BBB") == []
