"""Cash-funded (cash_full) SHORT positions with point_value != 1 (#528).

A cash_full short debits only commission at entry and the cover credits
``(entry - cover) * shares * point_value``; that part was already scaled. But
the entry budgeted and reserved collateral as ``shares * fill`` with no
multiplier, and stored ``notional`` (which drives borrow cost and ProfitPct)
the same way. At point_value 2.5, $100k of notional (400 units at $100)
reserved only $40k, so later entries could exceed buying power (#525 C1).

The reference for every check is an ordinary point_value=1 instrument with the
same dollar notional: units at ``price * point_value`` with the same per-unit
commission. A multiplier is a unit of measure, so collateral, clamps, borrow,
per-bar risk and P&L must match that twin exactly.
"""

import math

import pandas as pd
import pytest

from config import CONFIG
from helpers.portfolio_simulations import run_portfolio_simulation

CASH = 100_000.0
PV = 2.5
CV = 0.05            # per-unit commission_value (Whiz's repro)
P = 100.0
RTOL = 1e-12


def _overrides(pv_syms=("T", "W"), twin_syms=("V", "X")):
    o = {s: {"point_value": PV, "commission_value": CV} for s in pv_syms}
    o.update({s: {"point_value": 1.0, "commission_value": CV} for s in twin_syms})
    return {"default_asset_class": "equity", "overrides": o}


@pytest.fixture
def frictionless(monkeypatch):
    for key, value in {
            "execution_time": "open",
            "position_sizing_method": "fixed",
            "max_portfolio_heat": 1.0,
            "max_pct_adv": 0.0,
            "volume_impact_coeff": 0.0,
            "slippage_pct": 0.0,
            "commission_per_share": 0.002,
            "htb_rate_annual": 0.0,
            "short_margin_requirement": 1.0,
            "exclude_open_positions": False,
            "include_delisted": False,
            "intrabar_resolution": False,
            "gap_below_stop_on_entry": "skip",
            "entry_priority": "alphabetical",
            "end_date": "2030-01-01",
            "instruments": _overrides(),
    }.items():
        monkeypatch.setitem(CONFIG, key, value)


def _bar(p):
    return (p, p * 1.001, p * 0.999, p)


def _frame(prices, scale=1.0):
    idx = pd.bdate_range("2024-01-02", periods=len(prices))
    o, h, l, c = zip(*[_bar(p * scale) for p in prices])
    df = pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c,
                       "Volume": 1e9}, index=idx)
    df["ATR_14"] = 0.01
    return df


def _run(book, alloc=1.0, stop=None, cash=CASH):
    """book: {symbol: (prices, signals, price_scale)}."""
    data, sigs = {}, {}
    for sym, (prices, signal, scale) in book.items():
        data[sym] = _frame(prices, scale)
        sigs[sym] = pd.Series(signal, index=data[sym].index, dtype=float)
    return run_portfolio_simulation(
        data, sigs, cash, alloc, None, None, None, stop or {"type": "none"}), data


def _trades(result, sym):
    return [t for t in result["trade_log"] if t["Symbol"] == sym]


# --------------------------------------------------------------------------
class TestCollateralReservedAtEntry:
    """Whiz-style: $100k, $100, pv 2.5, all-in -> 400 units = $100,000 of
    notional. Collateral must be requirement x $100,000, not x $40,000.

    Reserved collateral is internal, so it is read off a probe: a pv-1 long in
    U on a later bar that wants more than buying power and is clamped to
    ``cash - reserved``."""

    @pytest.mark.parametrize("req", [0.5, 0.25])
    def test_reserved_equals_notional_times_point_value(self, frictionless, monkeypatch, req):
        monkeypatch.setitem(CONFIG, "short_margin_requirement", req)
        flat = [P] * 8
        result, _ = _run({"T": (flat, [0, -2, -2, -2, -2, -2, -2, -2], 1.0),
                          "U": (flat, [0, 0, 1, 0, 0, 0, 0, 0], 1.0)})
        short, = _trades(result, "T")
        long_, = _trades(result, "U")
        assert short["Shares"] == pytest.approx(400.0, rel=RTOL)
        notional = short["Shares"] * P * PV
        assert notional == pytest.approx(100_000.0, rel=RTOL)
        cash_after_short = CASH - short["Shares"] * CV
        u_cost = long_["Shares"] * P + long_["Shares"] * 0.002
        assert u_cost < cash_after_short - 1.0   # the probe was clamped
        reserved = cash_after_short - u_cost
        assert reserved == pytest.approx(req * notional, abs=0.01)

    def test_reserved_returns_to_zero_after_cover(self, frictionless, monkeypatch):
        # T shorts (fill bar 2) and covers (signal bar 5 -> fill bar 6). Probe U
        # buys during the hold and is clamped to cash - reserved; probe Y buys
        # after the cover and is clamped to all remaining cash (reserved == 0).
        # The release itself was already right; the hold-time reservation was not.
        monkeypatch.setitem(CONFIG, "short_margin_requirement", 0.5)
        flat = [P] * 10
        result, _ = _run({"T": (flat, [0, -2, 0, 0, 0, -1, 0, 0, 0, 0], 1.0),
                          "U": (flat, [0, 0, 1, 0, 0, 0, 0, 0, 0, 0], 1.0),
                          "Y": (flat, [0, 0, 0, 0, 0, 0, 0, 1, 0, 0], 1.0)})
        short, = _trades(result, "T")
        u, = _trades(result, "U")
        y, = _trades(result, "Y")
        assert short["ExitReason"] == "Short Cover"
        u_cost = u["Shares"] * P + u["Shares"] * 0.002
        reserved_during = CASH - short["Shares"] * CV - u_cost
        assert reserved_during == pytest.approx(0.5 * short["Shares"] * P * PV, abs=0.01)
        cash_before_y = CASH + short["Profit"] - u_cost
        y_cost = y["Shares"] * P + y["Shares"] * 0.002
        assert cash_before_y - y_cost == pytest.approx(0.0, abs=0.01)


# --------------------------------------------------------------------------
class TestAffordabilityMatchesUnitTwin:
    """An entry the account cannot cover at the true collateral is clamped or
    refused exactly as a pv-1 twin of the same dollar notional is."""

    def _pair(self, scale, syms):
        a, b = syms
        flat = [P] * 8
        return {a: (flat, [0, -2, -2, -2, -2, -2, -2, -2], scale),
                b: (flat, [0, 0, -2, -2, -2, -2, -2, -2], scale)}

    def test_clamp_and_refusal_match(self, frictionless):
        pv_res, _ = _run(self._pair(1.0, ("T", "W")))
        twin_res, _ = _run(self._pair(PV, ("V", "X")))
        t, = _trades(pv_res, "T")
        v, = _trades(twin_res, "V")
        # Requirement 1.0, all-in: the first short clamps to cash / (P*pv + c).
        assert t["Shares"] == pytest.approx(CASH / (P * PV + CV), rel=RTOL)
        assert t["Shares"] == pytest.approx(v["Shares"], rel=RTOL)
        assert t["Shares"] * P * PV == pytest.approx(v["Shares"] * P * PV, rel=RTOL)
        # The second short finds no buying power left on either book.
        assert _trades(twin_res, "X") == []
        assert _trades(pv_res, "W") == []
        assert pv_res["portfolio_timeline"].tolist() == pytest.approx(
            twin_res["portfolio_timeline"].tolist(), rel=RTOL)

    def test_per_bar_risk_cap_matches(self, frictionless, monkeypatch):
        # 5% stop on 400 units of $100 x 2.5 = $5,000 at risk (5% of equity),
        # so a 3% per-bar cap must refuse it, as it does the twin.
        monkeypatch.setitem(CONFIG, "short_margin_requirement", 0.5)
        monkeypatch.setitem(CONFIG, "max_new_risk_per_bar", 0.03)
        stop = {"type": "percentage", "value": 0.05}
        flat = [P] * 6
        twin, _ = _run({"V": (flat, [0, -2, 0, 0, -1, 0], PV)}, stop=stop)
        assert twin is None or _trades(twin, "V") == []
        pv_res, _ = _run({"T": (flat, [0, -2, 0, 0, -1, 0], 1.0)}, stop=stop)
        assert pv_res is None or _trades(pv_res, "T") == []


# --------------------------------------------------------------------------
class TestRoundTrip:
    SHARES = CASH / (P * PV + CV)

    def test_flat_round_trip_costs_only_fees(self, frictionless):
        result, _ = _run({"T": ([P] * 6, [0, -2, 0, 0, -1, 0], 1.0)})
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "Short Cover"
        assert trade["Shares"] == pytest.approx(self.SHARES, rel=RTOL)
        final = result["portfolio_timeline"].iloc[-1]
        assert final == pytest.approx(CASH - 2 * self.SHARES * CV, rel=RTOL)
        assert final == pytest.approx(CASH + trade["Profit"], rel=RTOL)

    def test_flat_round_trip_borrow_matches_unit_twin(self, frictionless, monkeypatch):
        # Borrow is charged on the position's dollar notional.
        monkeypatch.setitem(CONFIG, "htb_rate_annual", 0.5)
        sig = [0, -2, 0, 0, 0, 0, -1, 0]
        result, _ = _run({"T": ([P] * 8, sig, 1.0)})
        twin, _ = _run({"V": ([P] * 8, sig, PV)})
        trade, = result["trade_log"]
        tw, = twin["trade_log"]
        borrow = -(trade["Profit"] + 2 * trade["Shares"] * CV)
        assert borrow > 1.0
        assert trade["Profit"] == pytest.approx(tw["Profit"], rel=RTOL)
        final = result["portfolio_timeline"].iloc[-1]
        assert final == pytest.approx(CASH - 2 * self.SHARES * CV - borrow, rel=RTOL)
        assert final == pytest.approx(twin["portfolio_timeline"].iloc[-1], rel=RTOL)

    @pytest.mark.parametrize("execution_time", ["open", "close"])
    def test_moving_price_pnl_and_mid_hold_mark(self, frictionless, monkeypatch, execution_time):
        monkeypatch.setitem(CONFIG, "execution_time", execution_time)
        # open: fill bar 2 open (100), cover signal bar 4 -> bar 5 open (90).
        # close: fill bar 1 close (100), cover bar 4 close (90).
        prices = [P, P, P, 96.0, 90.0, 90.0, 90.0]
        result, data = _run({"T": (prices, [0, -2, 0, 0, -1, 0, 0], 1.0)})
        trade, = result["trade_log"]
        assert trade["EntryPrice"] == P and trade["ExitPrice"] == 90.0
        assert trade["Shares"] == pytest.approx(self.SHARES, rel=RTOL)
        expected = (P - 90.0) * self.SHARES * PV - 2 * self.SHARES * CV
        assert trade["Profit"] == pytest.approx(expected, rel=1e-12)
        assert trade["ProfitPct"] == pytest.approx(
            trade["Profit"] / (self.SHARES * P * PV), rel=1e-12)
        # Mid-hold mark at bar 3 (close 96): cash after entry fee + (100-96)*u*pv.
        mid = result["portfolio_timeline"].loc[data["T"].index[3]]
        assert mid == pytest.approx(CASH - self.SHARES * CV + 4.0 * self.SHARES * PV, rel=RTOL)
        assert result["portfolio_timeline"].iloc[-1] == pytest.approx(
            CASH + trade["Profit"], rel=RTOL)


# --------------------------------------------------------------------------
class TestWholeUnitsStayWhole:
    """QA on #530: an integer_units cash_full instrument (a multiplier funded
    in cash) is floored to whole units on the long clamp (#525), but the short
    clamp left it fractional: 385.65 units at pv 2.5 and $103.70. Now that
    pv != 1 shorts run, the short count is whole and still fits buying power,
    on both the cash clamp and the ADV cap."""

    PRICE = 103.7

    def _whole(self, monkeypatch, pv):
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"point_value": pv, "commission_value": CV,
                                "integer_units": True}}})

    @pytest.mark.parametrize("pv", [1.0, PV])
    @pytest.mark.parametrize("req", [1.0, 0.5])
    def test_cash_clamp_count_is_whole_and_fits(self, frictionless, monkeypatch, pv, req):
        monkeypatch.setitem(CONFIG, "short_margin_requirement", req)
        self._whole(monkeypatch, pv)
        result, _ = _run({"T": ([P] * 6, [0, -2, 0, 0, -1, 0], self.PRICE / P)})
        trade, = result["trade_log"]
        units = trade["Shares"]
        # Fixed sizing wants CASH / (price * pv) units; the cash clamp caps it
        # at CASH / (price * pv * req + commission). Both floor to whole units.
        want = min(CASH / (self.PRICE * pv), CASH / (self.PRICE * pv * req + CV))
        assert units == math.floor(want)
        assert units * self.PRICE * pv * req + units * CV <= CASH

    def test_adv_cap_count_is_whole(self, frictionless, monkeypatch):
        # Volume 1e9 and max_pct_adv 1.005e-7 cap the order at 100.5 units.
        monkeypatch.setitem(CONFIG, "short_margin_requirement", 0.5)
        monkeypatch.setitem(CONFIG, "max_pct_adv", 1.005e-7)
        self._whole(monkeypatch, PV)
        result, _ = _run({"T": ([P] * 6, [0, -2, 0, 0, -1, 0], 1.0)})
        trade, = result["trade_log"]
        assert trade["Shares"] == 100.0

    def test_fractional_units_unchanged(self, frictionless):
        # Without integer_units the clamp keeps its fractional size.
        result, _ = _run({"T": ([P] * 6, [0, -2, 0, 0, -1, 0], self.PRICE / P)})
        trade, = result["trade_log"]
        assert trade["Shares"] == pytest.approx(CASH / (self.PRICE * PV + CV), rel=RTOL)
        assert trade["Shares"] != int(trade["Shares"])
