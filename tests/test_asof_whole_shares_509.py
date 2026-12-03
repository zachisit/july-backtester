# tests/test_asof_whole_shares_509.py
"""Issue #509: ``fixed_risk`` floors to whole shares, but on split-ADJUSTED
prices. A name that later reverse-splits 900:1 (1:10, 1:10, 1:9) shows a
$27,000 bar on a day it traded at $30, so ``floor(5,000 / 27,000) = 0`` and a
trade that happened (166 real shares) was refused -- look-ahead in trade
selection. With the symbol's split history the floor is on whole AS-TRADED
shares at the fill; without it the adjusted floor stays and the refusal is
counted as ``zero_size_adjusted_scale``.
"""
import os
import sys
from unittest.mock import patch

import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers import portfolio_simulations as ps
from helpers.portfolio_simulations import run_portfolio_simulation

_CFG = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "position_sizing_method": "fixed_risk", "max_portfolio_heat": 1.0,
    "risk_per_trade": 0.01, "max_position_pct": 0.05, "entry_priority": "alphabetical",
    "exclude_open_positions": False, "include_delisted": False,
    "gap_below_stop_on_entry": "skip", "short_margin_requirement": 0.5,
}
_IDX = pd.bdate_range("2024-01-01", periods=6, name="Datetime")
_STOP = {"type": "percentage", "value": 0.05}
# 1:10, 1:10, 1:9 after the backtest: a 900x factor (ratio = split_to / split_from).
_LATER = [("2025-01-02", 0.1), ("2025-06-02", 0.1), ("2025-09-02", 1 / 9)]


def _flat(px, idx=_IDX):
    return pd.DataFrame({"Open": px, "High": px, "Low": px, "Close": px, "Volume": 1e9},
                        index=idx)


def _run(data, sigs, split_events=None, signal_aux=None, size_mults=None, **cfg):
    signals = {s: pd.Series(v, index=data[s].index, dtype=float) for s, v in sigs.items()}
    with patch.dict("helpers.portfolio_simulations.CONFIG", {**_CFG, **cfg}, clear=False):
        return run_portfolio_simulation(
            portfolio_data=data, signals=signals, initial_capital=100_000.0,
            allocation_pct=0.1, spy_df=None, vix_df=None, tnx_df=None,
            stop_config=_STOP, split_events=split_events, signal_aux=signal_aux,
            size_mults=size_mults)


def _diag(res, reason):
    return (res or {}).get("sizing_diagnostics", {}).get(reason, 0)


def _reasons(res):
    return set((res or {}).get("sizing_diagnostics", {}))


# --- the repro ----------------------------------------------------------------

def test_without_split_history_the_adjusted_floor_refuses_and_is_counted():
    # 5% cap of 100,000 = 5,000 notional at an adjusted 27,000: 0.185 adjusted
    # shares -> floor 0 -> refused. That refusal is now counted.
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]})
    assert res is None or not res["trade_log"]


def test_split_history_floors_whole_as_traded_shares():
    # At the as-traded $30: 5,000 / 30 = 166.67 -> 166 real shares
    # = 166 / 900 adjusted shares.
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}})
    t, = res["trade_log"]
    assert t["Shares"] == pytest.approx(166 / 900, rel=1e-12)
    assert t["Shares"] * 900 == pytest.approx(166.0, abs=1e-9)
    assert "zero_size_adjusted_scale" not in _reasons(res)


def test_zero_size_adjusted_scale_is_recorded_on_the_refusal():
    # A split source was consulted ({}) but has no history for REV: it is
    # refused on the adjusted floor and counted; OK trades so there is a result.
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]}, split_events={})
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]
    assert _diag(res, "zero_size_adjusted_scale") == 1


def test_no_split_source_no_count():
    # split_events=None: no source applies (already as-traded data, or a
    # provider without one) -- a genuinely too-expensive name is not flagged.
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]})
    assert "zero_size_adjusted_scale" not in _reasons(res)


def test_a_name_with_no_later_splits_is_unchanged():
    # Empty history (never split): the as-traded scale is 1, the size is the
    # same whole-share floor as before -- 5,000 / 30 = 166.
    base = _run({"A": _flat(30.0)}, {"A": [1, 0, 0, 0, 0, 0]})
    hist = _run({"A": _flat(30.0)}, {"A": [1, 0, 0, 0, 0, 0]},
                split_events={"A": {"events": [], "from": None}})
    assert base["trade_log"][0]["Shares"] == hist["trade_log"][0]["Shares"] == 166.0


# --- the factor as of the fill --------------------------------------------------

def test_a_split_between_the_signal_and_the_fill_uses_the_fill_factor():
    # Signal d1, fill d2 open. A 1:10 reverse split executes ON d2 (the fill
    # bar), so the fill already trades on the post-split basis: the adjusted
    # 300 is the as-traded 300 -> 5,000 / 300 = 16 shares. Taking the factor at
    # the signal bar would have used the d2 split too: 5,000 / 30 -> 166 / 10.
    res = _run({"R": _flat(300.0)}, {"R": [0, 1, 0, 0, 0, 0]},
               split_events={"R": {"events": [(str(_IDX[2].date()), 0.1)], "from": None}})
    t, = res["trade_log"]
    assert t["EntryDate"][:10] == str(_IDX[2].date())
    assert t["Shares"] == 16.0


def test_history_usable_only_from_its_start_date():
    # known_since_coverage-style history: usable for fills on/after "from".
    late = {"REV": {"events": _LATER, "from": "2030-01-01"}, "OK": {"events": [], "from": None}}
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]}, split_events=late)
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]
    assert _diag(res, "zero_size_adjusted_scale") == 1
    early = {"REV": {"events": _LATER, "from": "2003-09-10"}}
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]}, split_events=early)
    assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(166.0)


# --- raw_low / Low_raw cross-check ------------------------------------------------

def _aux(symbol, raw_low):
    return {symbol: pd.DataFrame({"raw_low": [raw_low] * 6}, index=_IDX)}


def test_raw_low_alone_gives_the_as_traded_scale():
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               signal_aux=_aux("REV", 30.0))
    assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(166.0)


def test_low_raw_column_is_read_too():
    df = _flat(27_000.0)
    df["Low_raw"] = 30.0
    res = _run({"REV": df}, {"REV": [1, 0, 0, 0, 0, 0]})
    assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(166.0)


def test_raw_low_wins_a_conflict_and_it_is_counted():
    # The history says 900x, the strategy's raw print says 90x (raw 300): the
    # print wins -> 5,000 / 300 = 16 real shares = 16 / 90 adjusted.
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}},
               signal_aux=_aux("REV", 300.0))
    assert res["trade_log"][0]["Shares"] * 90 == pytest.approx(16.0)
    assert _diag(res, "split_factor_conflict") == 1


def test_a_dividend_sized_gap_is_not_a_conflict():
    # Total-return corpus: raw / (adjusted x split factor) is a dividend factor
    # (> 1). 900x splits and a 1.2 dividend factor: raw = 30 * 1.2 = 36.
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}},
               signal_aux=_aux("REV", 36.0))
    assert "split_factor_conflict" not in _reasons(res)
    # The print is the exact ratio: 5,000 / 36 = 138 real shares.
    assert res["trade_log"][0]["Shares"] * 750 == pytest.approx(138.0)


# --- the shared whole-unit helper: cash clamp (#536) and the short leg ----------------

@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_cash_clamp_floors_whole_as_traded_shares(signal):
    # AAA (sized at half the book via size_mults) leaves 50,000 of buying
    # power. REV is sized to the whole book (3,333 real shares at $30), so the
    # cash clamp binds: 50,000 / 30 = 1,666.67 -> 1,666 real shares, not the
    # adjusted floor(50,000 / 27,000) = 1 adjusted share (900 real).
    half = {"AAA": pd.Series(0.5, index=_IDX)}
    res = _run({"AAA": _flat(50.0), "REV": _flat(27_000.0)},
               # Same side: short entries run before long ones, so AAA must
               # take its half of the book on REV's leg.
               {"AAA": [signal, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}}, size_mults=half,
               max_position_pct=1.0, risk_per_trade=1.0, short_margin_requirement=1.0)
    rev = next(t for t in res["trade_log"] if t["Symbol"] == "REV")
    assert rev["Shares"] * 900 == pytest.approx(1666.0)
    assert res["sizing_diagnostics"].get("clamped_by_cash", 0) >= 1


def test_short_leg_floors_whole_as_traded_shares():
    res = _run({"REV": _flat(27_000.0)}, {"REV": [-2, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}})
    t, = res["trade_log"]
    assert t["Trade"].startswith("Short")
    assert t["Shares"] * 900 == pytest.approx(166.0)


def test_short_leg_without_history_is_refused_and_counted():
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [-2, 0, 0, 0, 0, 0]}, split_events={})
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]
    assert _diag(res, "zero_size_adjusted_scale") == 1


def test_helpers_are_identity_at_scale_one():
    from types import SimpleNamespace
    eq = SimpleNamespace(integer_units=False)
    fut = SimpleNamespace(integer_units=True)
    for scale in (None, 1.0):
        assert ps._clamp_units(3.7, True, scale) == 3.0
        assert ps._clamp_units(3.7, False, scale) == 3.7
        assert ps._unit_step(scale) == 1.0
        assert ps._round_units_traded(fut, 3.7, scale) == 3.0
        assert ps._round_units_traded(eq, 3.7, scale) == 3.7
    assert ps._clamp_units(3.7037, True, 900.0) == pytest.approx(3333 / 900)
    assert ps._unit_step(900.0) == pytest.approx(1 / 900)
    assert ps._round_units_traded(fut, 0.5, 10.0) == pytest.approx(0.5)
    assert ps._round_units_traded(eq, 0.5, 10.0) == 0.5


def test_as_traded_scale_rules():
    t = pd.Timestamp
    ev = {"events": _LATER, "from": None}
    assert ps._as_traded_scale(ev, t("2024-06-03"))[0] == pytest.approx(900.0)
    assert ps._as_traded_scale(ev, t("2025-01-02"))[0] == pytest.approx(90.0)   # ON the ex day: priced in
    assert ps._as_traded_scale({"events": _LATER, "from": "2025-01-01"}, t("2024-06-03")) == (None, False)
    assert ps._as_traded_scale(None, t("2024-06-03")) == (None, False)
    # raw print bridged by a split between the signal and the fill
    s, c = ps._as_traded_scale(ev, t("2025-01-02"), raw_scale_at_signal=900.0,
                               signal_day=t("2024-12-31"))
    assert s == pytest.approx(90.0) and c is False


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_minimum_size_is_measured_in_as_traded_shares(signal):
    # 10,000x of later reverse splits: 5 real shares at $1,000 (5% cap of
    # 100,000) are 0.0005 adjusted shares -- under the 0.001 minimum on the
    # adjusted scale, but a real 5-share order.
    big = [("2025-01-02", 0.01), ("2025-06-02", 0.01)]
    res = _run({"X": _flat(10_000_000.0)}, {"X": [signal, 0, 0, 0, 0, 0]},
               split_events={"X": {"events": big, "from": None}})
    t, = res["trade_log"]
    assert t["Shares"] * 10_000 == pytest.approx(5.0)


# --- QA session 1 on #556 -----------------------------------------------------

_UTC = pd.bdate_range("2024-01-01", periods=6, name="Datetime", tz="UTC")


@pytest.mark.parametrize("frm", [None, "2003-09-10", "2024-01-02"], ids=["any", "coverage", "fill_day"])
def test_utc_bars_and_a_from_date(frm):
    # Every provider hands the engine UTC-aware bars; "from" is a naive day.
    # (A naive/aware comparison raised TypeError and errored the strategy.)
    # "2024-01-02" is the fill bar itself: usable on/after "from".
    res = _run({"REV": _flat(27_000.0, idx=_UTC)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": frm}})
    assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(166.0)


def test_futures_are_not_flagged_as_adjusted_scale():
    # A contract too big for the cap is a genuine 0, not a split artefact.
    fut = {"instruments": {"default_asset_class": "equity", "overrides": {},
                           "futures_initial_margin_pct": 0.1,
                           "futures_commission_per_contract": 0.0,
                           "futures_slippage_ticks": 0.0}}
    res = _run({"OK": _flat(50.0), "MESM6": _flat(500_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "MESM6": [1, 0, 0, 0, 0, 0]}, split_events={}, **fut)
    assert "zero_size_adjusted_scale" not in _reasons(res)


def test_conflict_band_tolerates_a_deep_dividend_factor_but_not_a_raw_above():
    # Never split, decades of dividends: raw 2.2x the adjusted Low (factor 0.45)
    # is not a conflict. A raw print BELOW the split-implied level (raw scale
    # above the events') is.
    none = {"A": {"events": [], "from": None}}
    res = _run({"A": _flat(30.0)}, {"A": [1, 0, 0, 0, 0, 0]}, split_events=none,
               signal_aux=_aux("A", 66.0))
    assert "split_factor_conflict" not in _reasons(res)
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}},
               signal_aux=_aux("REV", 29.0))      # 931x vs the history's 900x
    assert _diag(res, "split_factor_conflict") == 1


def test_integer_unit_equity_floors_whole_as_traded_units():
    # An integer_units override on an equity floors whole units (#530/#525),
    # on the as-traded scale: 10% of 100,000 at $30 -> 333, not floor(0.37)=0.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    for side in (1, -2):
        res = _run({"REV": _flat(27_000.0)}, {"REV": [side, 0, 0, 0, 0, 0]},
                   split_events={"REV": {"events": _LATER, "from": None}},
                   position_sizing_method="fixed", **over)
        assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(333.0), side


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_adv_cut_after_a_cash_clamp_floors_as_traded(signal):
    # Cash binds first (1,666 real shares), then the ADV cap (31 adjusted
    # shares/day x 5% = 1.55 adjusted = 1,395 real) cuts it: a whole-unit cut
    # on the as-traded scale, not floor(1.55) = 1 adjusted (900 real).
    half = {"AAA": pd.Series(0.5, index=_IDX)}
    rev = _flat(27_000.0)
    rev["Volume"] = 31.0
    res = _run({"AAA": _flat(50.0), "REV": rev},
               {"AAA": [signal, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}}, size_mults=half,
               max_position_pct=1.0, risk_per_trade=1.0, short_margin_requirement=1.0,
               max_pct_adv=0.05)
    t = next(t for t in res["trade_log"] if t["Symbol"] == "REV")
    assert t["Shares"] * 900 == pytest.approx(1395.0)


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_cash_step_down_is_one_as_traded_share(signal, monkeypatch):
    # REV's commission grows faster than its size, so the clamped count
    # overshoots its 50,000 budget and the step-down runs: one REAL share at a
    # time lands on the largest whole-real-share count that fits; a whole
    # adjusted share (900 real) per step lands hundreds of shares lower.
    from helpers import instruments as _instruments
    real = _instruments.commission
    monkeypatch.setattr(_instruments, "commission", lambda inst, units: real(inst, units) + (
        1000.0 * float(units) ** 2 if inst.symbol == "REV" else 0.0))
    half = {"AAA": pd.Series(0.5, index=_IDX)}
    res = _run({"AAA": _flat(50.0), "REV": _flat(27_000.0)},
               {"AAA": [signal, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}}, size_mults=half,
               max_position_pct=1.0, risk_per_trade=1.0, short_margin_requirement=1.0)
    t = next(t for t in res["trade_log"] if t["Symbol"] == "REV")

    def cost(n):
        x = n / 900
        return 27_000 * x + 1000 * x * x
    best = max(n for n in range(1, 2000) if cost(n) <= 50_000.0)
    assert t["Shares"] * 900 == pytest.approx(best, abs=1e-6)


def test_shadow_rerun_uses_the_split_history():
    # #500 shadow returns: a cash-skipped reverse-splitter is re-run alone; it
    # must be sized on the same as-traded scale (it was refused at 0 shares).
    from unittest.mock import patch as _p
    # REV is skipped by the one-new-position-per-bar limit (AAA goes first). Its
    # shadow re-run at the 5% cap is 166 real shares on the as-traded scale --
    # and floor(0.185) = 0 adjusted shares without the history.
    cfg = {**_CFG, "log_entry_candidates": True, "shadow_skipped_candidates": True,
           "max_new_positions_per_bar": 1}
    idx = pd.bdate_range("2024-01-01", periods=8, name="Datetime")
    a = _flat(50.0, idx=idx)
    r = pd.DataFrame({"Open": 27_000.0, "High": 30_000.0, "Low": 27_000.0,
                      "Close": [27_000.0] * 4 + [30_000.0] * 4, "Volume": 1e9}, index=idx)
    sigs = {"AAA": pd.Series([1] + [0] * 7, index=idx, dtype=float),
            "REV": pd.Series([1] + [0] * 7, index=idx, dtype=float)}
    with _p.dict("helpers.portfolio_simulations.CONFIG", cfg, clear=False):
        res = run_portfolio_simulation(
            {"AAA": a, "REV": r}, sigs, 100_000.0, 0.1, None, None, None, _STOP,
            split_events={"REV": {"events": _LATER, "from": None}, "AAA": {"events": [], "from": None}})
    c = next(c for c in res["entry_candidates"] if c["Symbol"] == "REV")
    assert c["Taken"] is False and c["skipped_reason"] == "bar_count"
    assert c.get("ShadowReturnPct") is not None


def test_main_forwards_split_events_to_the_engine():
    # Source pin: run_single_simulation passes the worker global through.
    import ast
    with open(os.path.join(PROJECT_ROOT, "main.py"), encoding="utf-8") as fh:
        src = fh.read()
    calls = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
             and getattr(n.func, "id", None) == "run_portfolio_simulation"]
    kws = {k.arg: ast.unparse(k.value) for c in calls for k in c.keywords}
    assert kws.get("split_events") == "split_events_global"


# --- QA session 2 on #556 -------------------------------------------------------

_FUT = {"instruments": {"default_asset_class": "equity", "overrides": {},
                        "futures_initial_margin_pct": 0.1,
                        "futures_commission_per_contract": 0.0,
                        "futures_slippage_ticks": 0.0}}


@pytest.mark.parametrize("method", ["fixed", "fixed_risk"])
def test_futures_raw_low_is_not_a_share_scale(method):
    # A back-adjusted futures series carries raw != adjusted (roll offsets);
    # contracts stay whole and the same as without the column.
    base = _flat(5_000.0)
    with_raw = base.copy()
    with_raw["Low_raw"] = with_raw["Low"] - 700.0
    sizes = []
    for df in (base, with_raw):
        res = _run({"MESM6": df}, {"MESM6": [1, 0, 0, 0, 0, 0]}, split_events={},
                   position_sizing_method=method, **_FUT)
        sizes.append(res["trade_log"][0]["Shares"] if res else 0.0)
    assert sizes[0] == sizes[1] and float(sizes[1]).is_integer()


def test_short_leg_flags_only_cash_funded_names_with_a_source():
    # Futures short over the cap, and a too-expensive equity short with no
    # split source: neither is counted.
    res = _run({"OK": _flat(50.0), "MESM6": _flat(500_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "MESM6": [-2, 0, 0, 0, 0, 0]}, split_events={}, **_FUT)
    assert "zero_size_adjusted_scale" not in _reasons(res)
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [-2, 0, 0, 0, 0, 0]})
    assert "zero_size_adjusted_scale" not in _reasons(res)


def test_no_conflict_is_counted_for_a_history_not_yet_usable():
    # "from" after the fill: the history does not apply, so a disagreeing raw
    # print is no conflict (it is simply the only source).
    res = _run({"REV": _flat(27_000.0)}, {"REV": [1, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": "2030-01-01"}},
               signal_aux=_aux("REV", 300.0))
    assert "split_factor_conflict" not in _reasons(res)


def test_a_sizer_zero_without_a_stop_is_not_an_adjusted_scale_refusal():
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]}, split_events={},
               max_position_pct=0.05)
    # with a stop: counted (sanity) ...
    assert _diag(res, "zero_size_adjusted_scale") == 1
    with patch.dict("helpers.portfolio_simulations.CONFIG", {**_CFG}, clear=False):
        signals = {s: pd.Series([1, 0, 0, 0, 0, 0], index=_IDX, dtype=float) for s in ("OK", "REV")}
        res = run_portfolio_simulation({"OK": _flat(50.0), "REV": _flat(27_000.0)}, signals,
                                       100_000.0, 0.1, None, None, None, {"type": "none"},
                                       split_events={})
    # ... without one: the sizer declines for the stop, not the floor.
    assert "zero_size_adjusted_scale" not in _reasons(res)


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_a_cash_clamp_refusal_on_the_adjusted_floor_is_counted(signal):
    # AAA takes 90% of the book; REV (no history, a source consulted) is sized
    # to more than the 10,000 left, and the cash clamp's whole-share floor on
    # the adjusted $27,000 is 0: counted.
    nine = {"AAA": pd.Series(0.9, index=_IDX)}
    res = _run({"AAA": _flat(50.0), "REV": _flat(27_000.0)},
               {"AAA": [signal, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
               split_events={}, size_mults=nine, max_position_pct=1.0, risk_per_trade=1.0,
               short_margin_requirement=1.0)
    assert [t["Symbol"] for t in res["trade_log"]] == ["AAA"]
    assert _diag(res, "zero_size_adjusted_scale") == 1


def test_load_split_events_none_vs_consulted(monkeypatch, caplog):
    import helpers.split_events as se
    import main
    assert main._load_split_events(["X"], {"position_sizing_method": "fixed"}) is None
    def boom(*a, **k):
        raise ValueError("bad _splits.json")
    monkeypatch.setattr(se, "get_split_events", boom)
    assert main._load_split_events(["X"], {"position_sizing_method": "fixed_risk"}) == {}
    assert "bad _splits.json" in caplog.text


def test_split_day_is_the_new_york_date_for_an_after_hours_fill():
    # 19:30 ET on the evening before a split is already the split's date in
    # UTC; the split has not executed yet, so the full scale still applies.
    ev = {"events": [("2024-01-10", 0.1)], "from": None}
    for t in ("2024-01-09 19:00", "2024-01-09 19:30"):     # 19:00 ET = 00:00 UTC in winter
        bar = pd.Timestamp(t, tz="America/New_York").tz_convert("UTC")
        assert ps._as_traded_scale(ev, bar, intraday=True)[0] == pytest.approx(10.0), t
    next_open = pd.Timestamp("2024-01-10 09:30", tz="America/New_York").tz_convert("UTC")
    assert ps._as_traded_scale(ev, next_open, intraday=True)[0] == pytest.approx(1.0)
    # A daily bar stamped at midnight UTC is its own date.
    assert ps._as_traded_scale(ev, pd.Timestamp("2024-01-10", tz="UTC"))[0] == pytest.approx(1.0)
    assert ps._as_traded_scale(ev, pd.Timestamp("2024-01-09", tz="UTC"))[0] == pytest.approx(10.0)


def test_the_affordability_clamp_refusal_is_counted():
    # AAA takes 70% (30,000 left). REV is sized to 3 adjusted shares; the
    # notional pre-clamp cuts it to floor(30,000 / 27,000) = 1; its $5,000
    # commission then pushes that past cash, and the affordability clamp's
    # adjusted floor (30,000 / 32,000 -> 0) refuses it. Only that clamp counts.
    seventy = {"AAA": pd.Series(0.7, index=_IDX)}
    over = {"instruments": {"overrides": {"REV": {"commission_value": 5_000.0}}}}
    res = _run({"AAA": _flat(50.0), "REV": _flat(27_000.0)},
               {"AAA": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]},
               split_events={}, size_mults=seventy, max_position_pct=1.0, risk_per_trade=1.0,
               **over)
    assert "REV" not in [t["Symbol"] for t in res["trade_log"]]
    assert _diag(res, "zero_size_adjusted_scale") == 1


def test_a_cash_funded_futures_override_is_still_futures():
    # asset_class futures with margin_mode cash_full: no share scale from
    # Low_raw (whole contracts unchanged) and no adjusted-scale count.
    over = {"instruments": {"overrides": {"MESM6": {"asset_class": "future", "margin_mode": "cash_full",
                                                     "point_value": 5.0, "integer_units": True}}}}
    base = _flat(500.0)                      # 10% of 100,000 / (500 x 5) = 4 contracts
    with_raw = base.copy()
    with_raw["Low_raw"] = with_raw["Low"] - 70.0
    sizes = []
    for df in (base, with_raw):
        res = _run({"MESM6": df}, {"MESM6": [1, 0, 0, 0, 0, 0]}, split_events={},
                   position_sizing_method="fixed", **over)
        sizes.append(res["trade_log"][0]["Shares"])
    assert sizes[0] == sizes[1] and float(sizes[1]).is_integer()
    res = _run({"OK": _flat(50.0), "MESM6": _flat(500_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "MESM6": [1, 0, 0, 0, 0, 0]}, split_events={}, **over)
    assert "zero_size_adjusted_scale" not in _reasons(res)


@pytest.mark.parametrize("tf, mult", [("H", 1), ("MIN", 5)])
def test_hourly_run_fills_the_evening_before_a_split_on_the_pre_split_scale(tf, mult):
    # timeframe "H", UTC bars. The fill is the 19:00 ET bar of 2024-01-09
    # (00:00 UTC on the 10th); the 1:10 reverse split executes on the 10th,
    # so at the fill the adjusted $300 traded at $30: 5,000 / 30 = 166 real
    # shares (16.6 adjusted), not floor(5,000 / 300) = 16 adjusted shares.
    idx = pd.DatetimeIndex(["2024-01-09 22:00", "2024-01-09 23:00", "2024-01-10 00:00",
                            "2024-01-10 01:00", "2024-01-10 15:00", "2024-01-10 16:00"],
                           tz="UTC", name="Datetime")
    res = _run({"REV": _flat(300.0, idx=idx)}, {"REV": [0, 1, 0, 0, 0, 0]},
               split_events={"REV": {"events": [("2024-01-10", 0.1)], "from": None}},
               timeframe=tf, timeframe_multiplier=mult)
    t, = res["trade_log"]
    assert t["EntryDate"].startswith("2024-01-10T00:00")
    assert t["Shares"] * 10 == pytest.approx(166.0)


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_an_integer_unit_floor_refusal_is_counted(signal):
    # An equity integer_units override under "fixed": 10% of 100,000 at an
    # adjusted $27,000 floors to 0 whole adjusted units; a source was
    # consulted with no history for REV: counted (OK trades for a result).
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
               split_events={}, position_sizing_method="fixed", **over)
    assert "REV" not in [t["Symbol"] for t in res["trade_log"]]
    assert _diag(res, "zero_size_adjusted_scale") == 1


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
@pytest.mark.parametrize("k", [1, 2, 4, 8])
def test_integer_unit_override_keeps_an_exact_as_traded_count(signal, k):
    # fixed_risk + an equity integer_units override + the 900x history: the
    # sizer's whole as-traded count k (k / 900 adjusted) must survive the
    # integer-unit floor (it floored to k - 1 on float noise, refusing k = 1).
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    res = _run({"REV": _flat(27_000.0)}, {"REV": [signal, 0, 0, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}},
               max_position_pct=(k + 0.5) * 30 / 100_000, **over)
    t, = res["trade_log"]
    assert t["Shares"] * 900 == pytest.approx(float(k))


@pytest.mark.parametrize("signal", [1, -2], ids=["long", "short"])
def test_a_margined_equity_is_outside_the_fix_and_not_counted(signal):
    # An equity on initial_margin sizes through the margin branch (whole
    # adjusted units): no as-traded scale there, so it is neither rescaled nor
    # counted -- with or without a history (documented exclusion).
    over = {"instruments": {"overrides": {"REV": {"asset_class": "equity", "margin_mode": "initial_margin",
                                                   "initial_margin_pct": 1.0}}}}
    for events in ({}, {"REV": {"events": _LATER, "from": None}}):
        res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
                   {"OK": [1, 0, 0, 0, 0, 0], "REV": [signal, 0, 0, 0, 0, 0]},
                   split_events=events, **over)
        assert "REV" not in [t["Symbol"] for t in res["trade_log"]]
        assert "zero_size_adjusted_scale" not in _reasons(res)


@pytest.mark.parametrize("events, entry_real, sold_real", [
    (_LATER, 333, 166),                       # 900x later reverse splits
    ([("2025-01-02", 2.0)], 333, 166),        # a later 2:1 forward split
], ids=["reverse_900x", "forward_2x"])
def test_partial_scale_out_on_an_integer_unit_equity_sells_whole_real_shares(events, entry_real, sold_real):
    # An equity integer_units override, "fixed" sizing (10% of 100,000 at a $30
    # print = 333 real shares), then a -0.5 scale-out: floor(166.5) = 166
    # WHOLE real shares. It was skipped on the reverse-split name and sold
    # 166.5 real shares on the forward-split one.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    ratio = 1.0
    for _, r in events:
        ratio *= r
    px = 30.0 / ratio                          # adjusted price of a $30 print
    res = _run({"REV": _flat(px)}, {"REV": [1, 0, -0.5, 0, 0, 0]},
               split_events={"REV": {"events": events, "from": None}},
               position_sizing_method="fixed", max_pct_adv=0.0, **over)
    scale = 1.0 / ratio
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    assert part[0]["Shares"] * scale == pytest.approx(float(sold_real))
    rest = [t for t in res["trade_log"] if t["ExitReason"] != "Partial Scale-Out"]
    assert sum(t["Shares"] for t in res["trade_log"]) * scale == pytest.approx(float(entry_real))
    assert rest and rest[0]["Shares"] * scale == pytest.approx(float(entry_real - sold_real))


@pytest.mark.parametrize("events, frac, sold_real", [
    ([("2024-01-03", 2.0)], 0.5, 333),        # 2:1 forward during the hold: 666 held
    ([("2024-01-03", 2.0)], 0.002, 1),        # ...a tiny fraction still sells one
    ([("2024-01-03", 0.1)], 0.5, 16),         # 1:10 reverse during the hold: 33.3 held
], ids=["forward_half", "forward_tiny", "reverse_half"])
def test_partial_scale_out_after_a_split_during_the_hold(events, frac, sold_real):
    # Entry fills 2024-01-02 (before the split), the split executes 2024-01-03,
    # the partial fills 2024-01-04: it rounds on TODAY's as-traded scale.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    ratio = events[0][1]
    res = _run({"REV": _flat(30.0 / ratio)}, {"REV": [1, 0, -frac, 0, 0, 0]},
               split_events={"REV": {"events": events, "from": None}},
               position_sizing_method="fixed", **over)
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    # After the split, adjusted shares ARE real shares.
    assert part[0]["Shares"] == pytest.approx(float(sold_real))


@pytest.mark.parametrize("split, sold_real", [(0.1, 16), (2.0, 333)], ids=["reverse", "forward"])
@pytest.mark.parametrize("events", [None, {}, {"REV": {"events": [], "from": None}}],
                         ids=["no_source", "no_history", "empty_history"])
def test_partial_after_a_split_with_only_a_raw_print(split, sold_real, events):
    # No split history: the scale comes from the per-bar Low_raw column. The split
    # on 2024-01-03 changes the print, and the partial (signal 01-03, fill
    # 01-04) rounds on that day's raw scale, not the entry's.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    adj = 30.0 / split                                 # adjusted basis = today's
    df = _flat(adj)
    df["Low_raw"] = [30.0, 30.0, adj, adj, adj, adj]   # per-bar as-traded: before / after the split
    res = _run({"REV": df}, {"REV": [1, 0, -0.5, 0, 0, 0]}, split_events=events,
               position_sizing_method="fixed", **over)
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    assert part[0]["Shares"] == pytest.approx(float(sold_real))


# --- a split on the fill day, with only a raw print (Codex QA) ------------------

_FILL_SPLIT = {"R": {"events": [(str(_IDX[2].date()), 0.1)], "from": None}}


@pytest.mark.parametrize("source, events", [
    ("Low_raw", None), ("Low_raw", {}), ("Low_raw", _FILL_SPLIT), ("raw_low", _FILL_SPLIT),
], ids=["column-no_source", "column-no_history", "column-history", "aux-history"])
def test_raw_print_split_on_the_fill_day_uses_the_fill_bars_print(source, events):
    # Signal 01-02 (raw $30, adjusted $300: a 1:10 reverse split is still
    # ahead), fill 01-03 open, the split's ex-date: the fill trades at $300,
    # so 5,000 / 300 = 16 whole shares. The signal bar's 10x ratio carried to
    # the fill would size 166 as-traded shares on a $30 basis = 16.6 adjusted.
    # With the history too, the fill bar's print is already post-split: it is
    # not bridged by the 01-03 split again (that would size 1.6). The
    # strategy's raw_low is a signal-bar value: read at the signal bar, bridged
    # by the history.
    raw = [30.0, 30.0, 300.0, 300.0, 300.0, 300.0]
    df = _flat(300.0)
    aux = None
    if source == "Low_raw":
        df["Low_raw"] = raw
    else:
        aux = {"R": pd.DataFrame({"raw_low": raw}, index=_IDX)}
    res = _run({"R": df}, {"R": [0, 1, 0, 0, 0, 0]}, split_events=events, signal_aux=aux)
    t, = res["trade_log"]
    assert t["EntryDate"][:10] == str(_IDX[2].date())
    assert t["Shares"] == 16.0


def test_raw_print_on_the_signal_bar_is_used_when_the_fill_bar_has_none():
    # No print on the fill bar: the signal bar's ratio (900x) is used, as before.
    df = _flat(27_000.0)
    df["Low_raw"] = [30.0, 30.0, float("nan"), 30.0, 30.0, 30.0]
    res = _run({"REV": df}, {"REV": [0, 1, 0, 0, 0, 0]})
    assert res["trade_log"][0]["Shares"] * 900 == pytest.approx(166.0)


def test_partial_with_only_a_raw_print_and_a_split_on_its_fill_day():
    # Entry 01-02 at $30 (333 shares), the -0.5 signal on 01-03 (still $30),
    # the partial fills 01-04: a 1:10 reverse split's ex-date, 33.3 shares
    # held at $300. It rounds on the FILL day's print: floor(16.65) = 16.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    adj = 300.0
    df = _flat(adj)
    df["Low_raw"] = [30.0, 30.0, 30.0, adj, adj, adj]
    res = _run({"REV": df}, {"REV": [1, 0, -0.5, 0, 0, 0]},
               position_sizing_method="fixed", **over)
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    assert part[0]["ExitDate"][:10] == str(_IDX[3].date())
    assert part[0]["Shares"] == pytest.approx(16.0)


def test_a_carried_forward_raw_low_is_not_read_at_the_fill_bar():
    # signal_aux['raw_low'] is a signal-bar value: a strategy may carry it
    # forward. Fill bar Low 33 with a carried-forward 30 is not a 1.1 split
    # factor; no splits, so cap 5,000 / 34 = 147 whole shares (QA session 13).
    df = _flat(34.0)
    df.loc[_IDX[1], "Low"] = 30.0
    df.loc[_IDX[2], "Low"] = 33.0
    aux = {"R": pd.DataFrame({"raw_low": [float("nan")] + [30.0] * 5}, index=_IDX)}
    for events in (None, {}):
        res = _run({"R": df}, {"R": [0, 1, 0, 0, 0, 0]}, split_events=events, signal_aux=aux)
        t, = res["trade_log"]
        assert t["Shares"] == 147.0


def test_a_weekly_bar_uses_no_raw_print_scale():
    # A weekly bar spans several sessions: no single as-of-fill factor, so the
    # adjusted floor stays (QA session 18) -- 27,000 adjusted is refused.
    df = _flat(27_000.0)
    df["Low_raw"] = 30.0
    res = _run({"REV": df, "OK": _flat(50.0)}, {"REV": [1, 0, 0, 0, 0, 0], "OK": [1, 0, 0, 0, 0, 0]},
               timeframe="W")
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]



def test_a_multi_day_bar_uses_no_raw_print_scale():
    df = _flat(27_000.0)
    df["Low_raw"] = 30.0
    res = _run({"REV": df, "OK": _flat(50.0)}, {"REV": [1, 0, 0, 0, 0, 0], "OK": [1, 0, 0, 0, 0, 0]},
               timeframe="D", timeframe_multiplier=2)
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]



@pytest.mark.parametrize("events", [None, {}], ids=["no_source", "no_history"])
def test_a_partial_never_reads_a_carried_forward_raw_low(events):
    # QA session 21: no splits at all; raw_low carried forward at 30 while
    # later Lows are 40. Read at the exit bar it looked like a 1.333 "split"
    # and the partial sold 124.5 shares. It keeps the entry's scale: whole.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    df = _flat(30.0)
    df.loc[_IDX[2]:, "Low"] = 40.0
    aux = {"REV": pd.DataFrame({"raw_low": [30.0] * 6}, index=_IDX)}
    res = _run({"REV": df}, {"REV": [1, 0, -0.5, 0, 0, 0]}, split_events=events,
               signal_aux=aux, position_sizing_method="fixed", **over)
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    assert part[0]["Shares"] == int(part[0]["Shares"])
    held = sum(t["Shares"] for t in res["trade_log"])
    assert part[0]["Shares"] == float(int(held * 0.5))



def test_a_partial_with_history_bridges_the_entry_print():
    # QA session 22: the entry's scale comes from a raw print that carries a
    # dividend factor (adjusted 24,300 vs raw 30: 810, not the history's 900).
    # With a history, the partial bridges THAT scale to today (no split in
    # between: 810) and sells 166 whole real shares; re-deriving it from the
    # history alone gave 900 and sold 166.5.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    px = 30 * 900 * 0.9
    aux = {"REV": pd.DataFrame({"raw_low": [30.0] + [float("nan")] * 5}, index=_IDX)}
    res = _run({"REV": _flat(px)}, {"REV": [1, 0, -0.5, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}}, signal_aux=aux,
               position_sizing_method="fixed", **over)
    part = [t for t in res["trade_log"] if t["ExitReason"] == "Partial Scale-Out"]
    assert len(part) == 1
    assert part[0]["Shares"] * 810 == pytest.approx(166.0)


@pytest.mark.parametrize("method", ["fixed_risk", "fixed"])
def test_a_cash_full_futures_short_is_never_counted(method, caplog):
    # QA session 22: a future overridden to cash_full reaches the short leg's
    # whole-unit sites (one contract is unaffordable: the cash clamp fires);
    # it has no split scale, so no zero_size_adjusted_scale. No trade is
    # made, so the diagnostics are read from the run's log.
    import logging
    df = _flat(5000.0)
    over = {"instruments": {"overrides": {"ESM6": {"asset_class": "future", "margin_mode": "cash_full"}}},
            "allow_short": True, "risk_per_trade": 0.5, "max_position_pct": 5.0, "short_margin_requirement": 0.0}
    with caplog.at_level(logging.INFO):
        res = _run({"ESM6": df}, {"ESM6": [-2, 0, 0, -1, 0, 0]}, split_events={},
                   position_sizing_method=method, **over)
    if method == "fixed_risk":
        # The site was reached (the cash clamp fired), in the result or the log.
        assert "clamped_by_cash" in _reasons(res) or "fit available cash" in caplog.text
    assert "zero_size_adjusted_scale" not in _reasons(res)
    assert "whole-share floor came to zero" not in caplog.text


def test_a_partial_records_no_conflict_diagnostic():
    # The print/history conflict is an entry diagnostic: a partial scale-out
    # that re-reads the same print does not count it again.
    over = {"instruments": {"overrides": {"REV": {"integer_units": True}}}}
    df = _flat(27_000.0)
    df["Low_raw"] = 300.0                       # 90x, the history says 900x: a conflict
    res = _run({"REV": df}, {"REV": [1, 0, -0.5, 0, 0, 0]},
               split_events={"REV": {"events": _LATER, "from": None}},
               position_sizing_method="fixed", **over)
    assert any(t["ExitReason"] == "Partial Scale-Out" for t in res["trade_log"])
    assert _diag(res, "split_factor_conflict") == 1
