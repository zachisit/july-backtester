"""#550: risk-based sizing must not put more than the budget at risk.

``fixed_risk`` and ``risk_pct_capped`` size a position so that a stop-out loses
``risk_per_trade`` / ``risk_pct_per_trade`` of equity. The distance they size
against has to be the one the trade actually carries: from the SLIPPED fill the
trade records to the stop level it is given. Before #550:

* the short path measured it from the raw open (``_s_stop - ep``) for every
  method and asset class, then filled at the slipped price (+5% over budget on
  a 1-tick future, +20% on a 1%-slippage equity);
* long ``risk_pct_capped`` re-derived the distance per stop type, from the raw
  price (``percentage``/``points``/``signal_bar``) or as a bare ATR multiple
  (``atr``), so it missed the entry slippage, and for ``atr`` under
  ``execution_time="open"`` also the gap between the signal-bar close the level
  hangs off and the next open (+33% at ZERO slippage on a 2-point gap).

Stop LEVELS are deliberately unchanged; only the sizing / InitialRisk distance
moved. Each test derives the level independently of the engine.

Budget = 1% of $100,000 = $1,000 throughout.
"""
import math
import os
import sys
from unittest.mock import patch

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from helpers.portfolio_simulations import run_portfolio_simulation  # noqa: E402

BUDGET = 1_000.0
PV = 50.0
TICK = 0.25
ATR = 2.0

_BASE = {
    "slippage_pct": 0.0, "commission_per_share": 0.0, "execution_time": "open",
    "risk_free_rate": 0.0, "htb_rate_annual": 0.0, "volume_impact_coeff": 0.0,
    "max_pct_adv": 0.0, "risk_per_trade": 0.01, "risk_pct_per_trade": 0.01,
    "risk_pct_capped_max_notional_pct": 1.0, "max_position_pct": 1.0,
    "max_contracts_cap": 1000, "max_portfolio_heat": 1.0,
    "entry_priority": "alphabetical", "exclude_open_positions": False,
    "include_delisted": False, "intrabar_resolution": False,
    "stop_gap_fill": "open", "entry_bar_stop_check": True,
    "gap_below_stop_on_entry": "skip", "time_stop": None, "entry_trigger": "edge",
    "instruments": {"default_asset_class": "equity", "overrides": {}},
}


def _fut(ticks):
    return {"instruments": {"default_asset_class": "equity", "futures_slippage_ticks": ticks,
                            "futures_commission_per_contract": 0.0,
                            "overrides": {"AAA": {"asset_class": "future", "point_value": PV,
                                                  "tick_size": TICK, "initial_margin": 5000.0}}}}


ASSETS = {
    # name: (config overrides, point value, raw->fill slip for a buy, is_future)
    "future_1tick": (_fut(1.0), PV, lambda raw, side: raw + (TICK if side == "long" else -TICK), True),
    "future_0tick": (_fut(0.0), PV, lambda raw, side: raw, True),
    "equity_slip1pct": ({"slippage_pct": 0.01}, 1.0,
                        lambda raw, side: raw * (1.01 if side == "long" else 0.99), False),
    "equity_noslip": ({}, 1.0, lambda raw, side: raw, False),
}

STOPS = {
    "points": {"type": "points", "value": 5.0},
    "percentage": {"type": "percentage", "value": 0.05},
    "atr": {"type": "atr", "multiplier": 2.5},
    "signal_bar": {"type": "signal_bar", "buffer": 0.01},   # a fraction
    "trailing_atr": {"type": "trailing_atr", "stop_mult": 2.5, "trail_mult": 1.0, "t1_mult": 0.0},
    "signal_bar_low": {"type": "signal_bar_low", "offset": 0.5},
}


def _frame(n=30, gap_open=None):
    idx = pd.bdate_range("2024-01-02", periods=n)
    idx.name = "Datetime"
    df = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0,
                       "Volume": 1e6, "ATR_14": ATR}, index=idx)
    if gap_open is not None:
        df.iloc[21, df.columns.get_loc("Open")] = gap_open
        df.iloc[21, df.columns.get_loc("High")] = max(101.0, gap_open + 1.0)
    return df


def _run(stop, side, method, cfg, df=None):
    df = _frame() if df is None else df
    sig = pd.Series(0.0, index=df.index)
    sig.iloc[20], sig.iloc[23] = (1.0, -1.0) if side == "long" else (-2.0, 2.0)
    with patch.dict("config.CONFIG", {**_BASE, **cfg, "position_sizing_method": method},
                    clear=False):
        r = run_portfolio_simulation(
            portfolio_data={"AAA": df}, signals={"AAA": sig}, initial_capital=100_000.0,
            allocation_pct=0.10, spy_df=None, vix_df=None, tnx_df=None, stop_config=stop)
    return r["trade_log"][0] if r and r.get("trade_log") else None


def _expected_level(stype, side, raw, fill, is_future):
    """The stop LEVEL the engine sets (unchanged by #550), derived by hand.

    Long percentage/points/trailing_atr anchor to the raw price for futures and
    to the slipped fill for equities (golden-master pinned); every short anchors
    to the raw price. Structural levels hang off the signal bar (Close 100,
    High 101, Low 99, ATR 2).
    """
    sgn = -1.0 if side == "long" else 1.0
    anchor = raw if (side == "short" or is_future) else fill
    if stype == "points":
        return anchor + sgn * 5.0
    if stype == "percentage":
        return anchor * (1.0 + sgn * 0.05)
    if stype == "trailing_atr":
        return anchor + sgn * 2.5 * ATR
    if stype == "atr":
        return 100.0 + sgn * 2.5 * ATR
    if stype == "signal_bar":
        return 99.0 * (1 - 0.01) if side == "long" else 101.0 * (1 + 0.01)
    if stype == "signal_bar_low":
        return round(99.0 - 0.5, 2)
    raise ValueError(stype)


_CASES = [(a, s, m, side)
          for a in ASSETS for s in STOPS for m in ("fixed_risk", "risk_pct_capped")
          for side in ("long", "short")
          if not (s == "signal_bar_low" and side == "short")]   # long-only stop type


@pytest.mark.parametrize("asset,stype,method,side", _CASES,
                         ids=["-".join(c) for c in _CASES])
def test_realised_initial_risk_within_budget(asset, stype, method, side):
    cfg, pv, slip, is_future = ASSETS[asset]
    t = _run(STOPS[stype], side, method, cfg)
    assert t is not None, "the stop arms on this series, so a trade must be taken"
    raw = 100.0
    fill = slip(raw, side)
    assert t["EntryPrice"] == pytest.approx(fill, abs=1e-12)
    level = _expected_level(stype, side, raw, fill, is_future)
    dist = abs(fill - level)
    units = abs(t["Shares"])
    risk = units * pv * dist
    assert risk <= BUDGET * (1 + 1e-9), f"{risk:.4f} at risk > {BUDGET} budget"
    # Exact sizing: the floor for whole-unit answers, the full budget otherwise.
    if is_future or method == "fixed_risk":
        assert units == math.floor(BUDGET / (dist * pv) + 1e-9)
    else:
        assert risk == pytest.approx(BUDGET, rel=1e-9)
    # R basis == sized basis, on both sides.
    assert t["InitialRisk"] == pytest.approx(dist, rel=1e-12)


# ---------------------------------------------------------------------------
# Futures tick arithmetic and budget boundaries (points stop, $50/point)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("method", ["fixed_risk", "risk_pct_capped"])
@pytest.mark.parametrize("side", ["long", "short"])
class TestFuturesBoundaries:
    def test_exact_integer_steps_down_with_one_tick(self, side, method):
        # 5 points x $50 = $250 -> exactly 4 contracts with no slippage.
        t0 = _run({"type": "points", "value": 5.0}, side, method, _fut(0.0))
        assert abs(t0["Shares"]) == 4
        # One tick makes it 5.25 -> 3.81: must floor to 3, never round to 4.
        t1 = _run({"type": "points", "value": 5.0}, side, method, _fut(1.0))
        assert abs(t1["Shares"]) == 3

    def test_fill_is_tick_exact_and_distance_off_tick_grid(self, side, method):
        # 5.1 points is not a multiple of the 0.25 tick; the fill still is.
        t = _run({"type": "points", "value": 5.1}, side, method, _fut(1.0))
        assert t["EntryPrice"] == (100.25 if side == "long" else 99.75)
        dist = 5.1 + TICK
        assert t["InitialRisk"] == pytest.approx(dist)
        assert abs(t["Shares"]) == math.floor(BUDGET / (dist * PV))   # 3.738 -> 3

    def test_smallest_distance_that_still_buys_one_contract(self, side, method):
        # 19.75 + one tick = 20.00 points = exactly $1,000 per contract.
        t = _run({"type": "points", "value": 19.75}, side, method, _fut(1.0))
        assert t is not None and abs(t["Shares"]) == 1
        assert abs(t["Shares"]) * PV * t["InitialRisk"] <= BUDGET + 1e-9

    def test_one_contract_over_budget_takes_no_trade(self, side, method):
        # 19.80 + one tick = 20.05 points = $1,002.50 for a single contract.
        # Sized from the raw open (19.80 -> $990) this used to take 1 contract.
        assert _run({"type": "points", "value": 19.80}, side, method, _fut(1.0)) is None
        assert _run({"type": "points", "value": 30.0}, side, method, _fut(1.0)) is None


# ---------------------------------------------------------------------------
# risk_pct_capped notional ceiling, bound and unbound (equities, 1% slippage)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("side", ["long", "short"])
def test_risk_pct_capped_ceiling_binding_and_not(side):
    cfg = {"slippage_pct": 0.01, "risk_pct_capped_max_notional_pct": 0.5}
    fill = 101.0 if side == "long" else 99.0
    # Not binding: 5-point stop, notional ~ $20k.
    t = _run({"type": "points", "value": 5.0}, side, "risk_pct_capped", cfg)
    dist = 5.0 if side == "long" else 6.0       # long equity anchors to the fill
    assert abs(t["Shares"]) * dist == pytest.approx(BUDGET, rel=1e-9)
    # Binding: 0.5-point stop wants ~$100k+ of notional, ceiling is $50k.
    t = _run({"type": "points", "value": 0.5}, side, "risk_pct_capped", cfg)
    dist = 0.5 if side == "long" else 1.5
    assert abs(t["Shares"]) == pytest.approx(50_000.0 / fill, rel=1e-9)
    assert abs(t["Shares"]) * dist <= BUDGET * (1 + 1e-9)


# ---------------------------------------------------------------------------
# ATR long risk_pct_capped: gap between signal close and fill, ZERO slippage
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("method", ["fixed_risk", "risk_pct_capped"])
def test_atr_long_sizes_from_fill_across_an_overnight_gap(method):
    """Signal close 100, ATR 2 x 3 -> stop 94; the fill opens at 102.

    The real distance is 8, so the budget buys 125 shares. The old
    risk_pct_capped ladder sized against the bare ATR multiple (6) and bought
    166.67 shares: $1,333 at risk, +33%, with no slippage at all.
    """
    t = _run({"type": "atr", "multiplier": 3.0}, "long", method, {}, df=_frame(gap_open=102.0))
    assert t["EntryPrice"] == 102.0
    assert t["InitialRisk"] == pytest.approx(8.0)
    assert t["Shares"] == pytest.approx(125.0)
    assert t["Shares"] * 8.0 <= BUDGET * (1 + 1e-9)


# ---------------------------------------------------------------------------
# Heat checks read the same fill-based risk the position is sized to
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("side,stop", [("short", {"type": "points", "value": 5.0}),
                                       ("long", {"type": "percentage", "value": 0.05})])
def test_heat_check_sees_true_one_percent_risk(side, stop):
    """risk_pct_capped puts exactly 1.00% at risk here. A heat cap just under it
    must reject and one just over it must admit. Measured against the raw price
    instead, the short reads 0.99% (admitted under 0.995%) and the long 1.01%
    (rejected under 1.005%)."""
    cfg = {"slippage_pct": 0.01}
    assert _run(stop, side, "risk_pct_capped", {**cfg, "max_portfolio_heat": 0.00995}) is None
    assert _run(stop, side, "risk_pct_capped", {**cfg, "max_portfolio_heat": 0.01005}) is not None


# ---------------------------------------------------------------------------
# Documented decision: the budget is measured BEFORE volume market impact
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("method", ["fixed_risk", "risk_pct_capped"])
def test_budget_is_pre_impact(side, method):
    stop = {"type": "points", "value": 5.0}
    base = {"slippage_pct": 0.01}
    t0 = _run(stop, side, method, base)
    t1 = _run(stop, side, method, {**base, "volume_impact_coeff": 0.1})
    assert t1["Shares"] == t0["Shares"]           # size is decided before impact
    assert t1["EntryPrice"] != t0["EntryPrice"]    # ...which then moves the fill


# ---------------------------------------------------------------------------
# Entry admission under the non-default entry-gap modes (#499)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["ignore", "exit_at_open"])
@pytest.mark.parametrize("method", ["fixed_risk", "risk_pct_capped"])
def test_short_gapped_through_stop_is_still_not_sized(mode, method):
    """#550 changes the SIZE, not which entries are taken. The raw open (105.05)
    is already through the 105 ATR stop; 1% slippage puts the fill (104.0)
    back under it. Measured from that fill the distance looks like 1.0, which
    would size ~961 shares and stop them out on the entry bar. As on main, a
    stop at or below the raw open gives no distance, so no trade."""
    t = _run({"type": "atr", "multiplier": 2.5}, "short", method,
             {"gap_below_stop_on_entry": mode, "slippage_pct": 0.01},
             df=_frame(gap_open=105.05))
    assert t is None


@pytest.mark.parametrize("mode", ["ignore", "exit_at_open"])
@pytest.mark.parametrize("method", ["fixed_risk", "risk_pct_capped"])
def test_long_fill_through_atr_stop_takes_no_risk_sized_trade(mode, method):
    """The long fill (94.9) is already below its 95 ATR stop. There is no
    protective distance, so neither risk method sizes a position. Before #550
    risk_pct_capped sized 200 shares off the bare ATR multiple (5.0) and took
    it; fixed_risk already declined. Both now read the same resolver."""
    t = _run({"type": "atr", "multiplier": 2.5}, "long", method,
             {"gap_below_stop_on_entry": mode}, df=_frame(gap_open=94.9))
    assert t is None
