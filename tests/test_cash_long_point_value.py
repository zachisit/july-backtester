"""Cash-funded (cash_full) LONG positions with point_value != 1.

A cash_full long debits ``margin_required + commission`` at entry, and
``margin_required`` is ``shares * price * point_value``. Every long exit must
credit the same scale back: ``shares * exit_price * point_value``. Before this
change four exit paths credited ``shares * exit_price`` with no multiplier, so
a flat $100 trade at point_value 2.5 ended at $39,972.01 instead of
$99,960.01 (#510 review W2), and net P&L was booked without the multiplier.

Each class drives one long exit path end to end:

  TestStrategyExit       signal exit (open + close execution) -- main exit block
  TestStopExit           stop exit -- same block, stop branch
  TestEntryGapExitAtOpen gap_below_stop_on_entry="exit_at_open" -- _close_long_now
  TestPartialExit        fractional exit signal -- partial scale-out block
  TestDelisting          in-loop liquidation + post-loop safety net -- _close_delisted
  TestEndOfBacktest      open position marked at the last bar (already scaled;
                         pinned here so it stays consistent with the others)

Every case checks the accounting invariant: final equity == initial cash +
sum of logged Profit. Flat-price cases end at initial cash minus fees only;
moving-price cases book (exit - entry) * shares * point_value. Equity marks
mid-hold use shares * close * point_value.
"""

import pandas as pd
import pytest

from config import CONFIG
from helpers.portfolio_simulations import run_portfolio_simulation

CASH = 100_000.0
PV = 2.5
CV = 0.05            # per-share commission_value override (Whiz's repro)
P = 100.0
# All-in sizing clips to cash / (price * point_value + commission).
SHARES = CASH / (P * PV + CV)
WHIZ_FLAT_FINAL = 99_960.01   # $100k - 2 * 399.92 shares * $0.05
RTOL = 1e-12

PV_OVERRIDE = {"T": {"point_value": PV, "commission_value": CV}}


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
            "exclude_open_positions": False,
            "include_delisted": False,
            "intrabar_resolution": False,
            "gap_below_stop_on_entry": "skip",
            "end_date": "2030-01-01",
            "instruments": {"default_asset_class": "equity", "overrides": PV_OVERRIDE},
    }.items():
        monkeypatch.setitem(CONFIG, key, value)


def _frame(bars):
    """bars: list of (Open, High, Low, Close)."""
    idx = pd.bdate_range("2024-01-02", periods=len(bars))
    o, h, l, c = zip(*bars)
    df = pd.DataFrame({"Open": o, "High": h, "Low": l, "Close": c,
                       "Volume": 1e9}, index=idx)
    df["ATR_14"] = 0.01
    return df


def _bar(p):
    return (p, p * 1.001, p * 0.999, p)


def _run(bars, signal, stop=None, **kw):
    df = _frame(bars)
    sig = pd.Series(signal, index=df.index, dtype=float)
    result = run_portfolio_simulation(
        {"T": df}, {"T": sig}, CASH, 1.0, None, None, None,
        stop or {"type": "none"}, **kw)
    assert result is not None and result["trade_log"], "no trade taken"
    return result, df


def _final(result):
    return result["portfolio_timeline"].iloc[-1]


def _assert_books_close(result):
    """Final equity == initial cash + every logged Profit."""
    total = sum(t["Profit"] for t in result["trade_log"])
    assert _final(result) == pytest.approx(CASH + total, rel=RTOL)


def _assert_flat_round_trip(result):
    shares = sum(t["Shares"] for t in result["trade_log"])
    assert shares == pytest.approx(SHARES, rel=1e-12)
    assert _final(result) == pytest.approx(WHIZ_FLAT_FINAL, abs=0.005)
    assert _final(result) == pytest.approx(CASH - 2 * shares * CV, rel=RTOL)
    _assert_books_close(result)


def _expected_pnl(trade):
    return ((trade["ExitPrice"] - trade["EntryPrice"]) * trade["Shares"] * PV
            - 2 * trade["Shares"] * CV)


# --------------------------------------------------------------------------
class TestStrategyExit:
    @pytest.mark.parametrize("execution_time", ["open", "close"])
    def test_flat_round_trip_costs_only_fees(self, frictionless, monkeypatch, execution_time):
        monkeypatch.setitem(CONFIG, "execution_time", execution_time)
        result, _ = _run([_bar(P)] * 6, [0, 1, 0, 0, -1, 0])
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "Strategy Exit"
        _assert_flat_round_trip(result)

    @pytest.mark.parametrize("execution_time", ["open", "close"])
    def test_moving_price_pnl_scales_by_point_value(self, frictionless, monkeypatch,
                                                    execution_time):
        monkeypatch.setitem(CONFIG, "execution_time", execution_time)
        # open: signal bar 1, fill bar 2 open (100); exit signal bar 4, fill bar 5 open (110).
        # close: fill bar 1 close (100); exit bar 4 close (110).
        prices = [P, P, P, 104.0, 110.0, 110.0, 110.0]
        result, df = _run([_bar(p) for p in prices], [0, 1, 0, 0, -1, 0, 0])
        trade, = result["trade_log"]
        assert trade["EntryPrice"] == P and trade["ExitPrice"] == 110.0
        assert trade["Profit"] == pytest.approx(_expected_pnl(trade), rel=RTOL)
        assert trade["Profit"] == pytest.approx(10.0 * SHARES * PV - 2 * SHARES * CV, rel=1e-12)
        _assert_books_close(result)
        # Mid-hold mark at bar 3 (close 104): cash after entry + shares * 104 * pv.
        mid = result["portfolio_timeline"].loc[df.index[3]]
        assert mid == pytest.approx(CASH - SHARES * CV + 4.0 * SHARES * PV, rel=RTOL)


# --------------------------------------------------------------------------
class TestStopExit:
    def test_percentage_stop_pnl_scales_by_point_value(self, frictionless):
        # Entry at bar 2 open (100); bar 4 trades down through the 95 stop.
        bars = [_bar(P), _bar(P), _bar(P), _bar(P), (P, P, 90.0, 92.0), _bar(92.0)]
        result, _ = _run(bars, [0, 1, 0, 0, 0, 0], {"type": "percentage", "value": 0.05})
        trade, = result["trade_log"]
        assert trade["ExitReason"].startswith("Stop Loss")
        assert trade["ExitPrice"] == pytest.approx(95.0)
        assert trade["Profit"] == pytest.approx(_expected_pnl(trade), rel=RTOL)
        assert trade["Profit"] == pytest.approx(-5.0 * SHARES * PV - 2 * SHARES * CV, rel=1e-9)
        _assert_books_close(result)


# --------------------------------------------------------------------------
class TestEntryGapExitAtOpen:
    def test_flat_same_bar_round_trip_costs_only_fees(self, frictionless, monkeypatch):
        monkeypatch.setitem(CONFIG, "gap_below_stop_on_entry", "exit_at_open")
        # signal_bar stop = signal-bar Low (101); the fill bar opens at 100,
        # already through it, so the entry round-trips at the same price.
        bars = [_bar(102.0), (102.0, 103.0, 101.0, 102.0), (P, 101.0, 99.0, P),
                _bar(P), _bar(P)]
        result, _ = _run(bars, [0, 1, 0, 0, 0],
                         {"type": "signal_bar", "buffer": 0.0, "bars_back": 0})
        trade, = result["trade_log"]
        assert trade["EntryDate"] == trade["ExitDate"]
        assert trade["EntryPrice"] == trade["ExitPrice"] == P
        _assert_flat_round_trip(result)


# --------------------------------------------------------------------------
class TestPartialExit:
    def test_flat_partial_then_full_costs_only_fees(self, frictionless):
        result, _ = _run([_bar(P)] * 8, [0, 1, 0, -0.5, 0, -1, 0, 0])
        assert [t["ExitReason"] for t in result["trade_log"]] == [
            "Partial Scale-Out", "Strategy Exit"]
        _assert_flat_round_trip(result)

    def test_moving_partial_pnl_scales_by_point_value(self, frictionless):
        # Fill bar 2 open (100); partial fill bar 4 open (104); full bar 6 open (110).
        prices = [P, P, P, 102.0, 104.0, 106.0, 110.0, 110.0]
        result, df = _run([_bar(p) for p in prices], [0, 1, 0, -0.5, 0, -1, 0, 0])
        part, full = result["trade_log"]
        assert part["ExitPrice"] == 104.0 and full["ExitPrice"] == 110.0
        assert part["Shares"] == pytest.approx(SHARES / 2, rel=1e-12)
        for t in (part, full):
            assert t["Profit"] == pytest.approx(_expected_pnl(t), rel=RTOL)
        _assert_books_close(result)
        # After the partial (bar 5 close 106): half the units still marked at pv.
        mid = result["portfolio_timeline"].loc[df.index[5]]
        half = SHARES / 2
        assert mid == pytest.approx(
            CASH - SHARES * CV + part["Profit"] + half * CV   # realised half + its entry fee
            + half * 6.0 * PV, rel=1e-9)


# --------------------------------------------------------------------------
class TestDelisting:
    def _cfg(self, monkeypatch):
        monkeypatch.setitem(CONFIG, "include_delisted", True)
        monkeypatch.setitem(CONFIG, "delisting_price_assumption", "last_close")

    def test_flat_in_loop_liquidation_costs_only_fees(self, frictionless, monkeypatch):
        self._cfg(monkeypatch)
        df = _frame([_bar(P)] * 8)
        result, _ = _run([_bar(P)] * 8, [0, 1, 0, 0, 0, 0, 0, 0],
                         delisting_dates={"T": str(df.index[4].date())})
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "Delisting"
        _assert_flat_round_trip(result)

    def test_moving_in_loop_liquidation_scales_by_point_value(self, frictionless, monkeypatch):
        self._cfg(monkeypatch)
        prices = [P, P, P, 96.0, 90.0, 90.0, 90.0, 90.0]
        df = _frame([_bar(p) for p in prices])
        result, _ = _run([_bar(p) for p in prices], [0, 1, 0, 0, 0, 0, 0, 0],
                         delisting_dates={"T": str(df.index[4].date())})
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "Delisting" and trade["ExitPrice"] == 90.0
        assert trade["Profit"] == pytest.approx(_expected_pnl(trade), rel=RTOL)
        _assert_books_close(result)

    def test_moving_post_loop_safety_net_scales_by_point_value(self, frictionless, monkeypatch):
        self._cfg(monkeypatch)
        prices = [P, P, P, 104.0, 108.0]
        # Delisted after the last bar: closed by the post-loop safety net at
        # the last close on/before the delisting date (108).
        result, _ = _run([_bar(p) for p in prices], [0, 1, 0, 0, 0],
                         delisting_dates={"T": "2024-03-01"})
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "Delisting" and trade["ExitPrice"] == 108.0
        assert trade["Profit"] == pytest.approx(_expected_pnl(trade), rel=RTOL)
        _assert_books_close(result)


# --------------------------------------------------------------------------
class TestEndOfBacktest:
    """The open position is marked, not sold: equity carries one commission
    (entry) while the logged Profit is a hypothetical close net of two."""

    def test_flat_open_position(self, frictionless):
        result, _ = _run([_bar(P)] * 5, [0, 1, 0, 0, 0])
        trade, = result["trade_log"]
        assert trade["ExitReason"] == "End of Backtest"
        assert trade["Profit"] == pytest.approx(-2 * SHARES * CV, rel=1e-9)
        assert _final(result) == pytest.approx(CASH - SHARES * CV, rel=RTOL)

    def test_moving_open_position_marks_by_point_value(self, frictionless):
        prices = [P, P, P, 104.0, 108.0]
        result, df = _run([_bar(p) for p in prices], [0, 1, 0, 0, 0])
        trade, = result["trade_log"]
        assert trade["Profit"] == pytest.approx(_expected_pnl(trade), rel=RTOL)
        mid = result["portfolio_timeline"].loc[df.index[3]]
        assert mid == pytest.approx(CASH - SHARES * CV + 4.0 * SHARES * PV, rel=RTOL)
        assert _final(result) == pytest.approx(
            CASH - SHARES * CV + 8.0 * SHARES * PV, rel=RTOL)


# --------------------------------------------------------------------------
class TestCashFullShortPointValueSupported:
    """#525 C1 kept pv != 1 cash_full shorts rejected because their collateral
    ignored the multiplier. #528 scales it, so shorts run; the collateral,
    clamp, borrow and P&L checks live in tests/test_cash_short_point_value.py."""

    def test_short_entry_supported(self, frictionless):
        # Default requirement 0.5: 400 units ($100k notional) need $50k
        # collateral, so the all-in sizing is not clamped. Flat round trip
        # costs two commissions only.
        result, _ = _run([_bar(P)] * 6, [0, -2, 0, 0, -1, 0])
        trade, = result["trade_log"]
        assert trade["Trade"].startswith("Short") and trade["ExitReason"] == "Short Cover"
        assert trade["Shares"] == pytest.approx(CASH / P / PV, rel=1e-12)
        assert trade["Profit"] == pytest.approx(-2 * trade["Shares"] * CV, rel=1e-12)
        assert _final(result) == pytest.approx(CASH + trade["Profit"], rel=RTOL)

    def test_long_only_signals_not_rejected(self, frictionless):
        # -1 exits and fractional exits are not short entries.
        result, _ = _run([_bar(P)] * 8, [0, 1, 0, -0.5, 0, -1, 0, 0])
        assert len(result["trade_log"]) == 2

    def test_unit_point_value_short_runs(self, frictionless, monkeypatch):
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"point_value": 1.0, "commission_value": CV}}})
        result, _ = _run([_bar(P)] * 6, [0, -2, 0, 0, -1, 0])
        assert result["trade_log"][0]["Trade"].startswith("Short")

    def test_futures_short_not_rejected(self, frictionless, monkeypatch):
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"asset_class": "future", "point_value": 20.0,
                                "commission_value": 1.0, "initial_margin_pct": 0.1}}})
        result, _ = _run([_bar(P)] * 6, [0, -2, 0, 0, -1, 0])
        assert result["trade_log"][0]["Trade"].startswith("Short")


# --------------------------------------------------------------------------
class TestCashPreClampScalesByPointValue:
    """#525 C2: the full-notional cash pre-clamp divided buying power by the
    raw quote. At point_value < 1 that undersized the order (1,000 units at
    pv 0.5 when ~1,998 are affordable) and the later affordability check,
    seeing an order that already fit, never grew it back."""

    @pytest.mark.parametrize("pv", [0.5, 2.5])
    def test_oversized_order_clamps_to_full_buying_power(self, frictionless, monkeypatch, pv):
        # Codex's repro: 3,000 units wanted, more than $100k buys at either pv,
        # so the pre-clamp fires. Correct clamp: cash / (price * pv + c).
        monkeypatch.setitem(CONFIG, "position_sizing_method", "fixed_contracts")
        monkeypatch.setitem(CONFIG, "fixed_contracts_per_trade", 3000)
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"point_value": pv, "commission_value": CV}}})
        assert 3000 * (P * pv + CV) > CASH   # precondition: the clamp binds
        result, _ = _run([_bar(P)] * 6, [0, 1, 0, 0, -1, 0])
        trade, = result["trade_log"]
        assert trade["Shares"] == pytest.approx(CASH / (P * pv + CV), rel=1e-12)
        assert trade["Shares"] * P * pv + trade["Shares"] * CV <= CASH
        _assert_books_close(result)


# --------------------------------------------------------------------------
class TestPointValueMustBeFinitePositive:
    """#525 review (Whiz): pv=-2.5 turned a +$2,490 winner into a $2,510 loss,
    and pv=0 opened a position with zero purchase value. A point_value that is
    not a finite number > 0 is now refused when the instrument is resolved."""

    @pytest.mark.parametrize("pv", [-2.5, 0, 0.0, float("nan"), float("inf"), -float("inf"), True, "2.5"])
    def test_bad_point_value_rejected(self, frictionless, monkeypatch, pv):
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"point_value": pv, "commission_value": CV}}})
        with pytest.raises(ValueError, match="point_value for T must be a finite number > 0"):
            _run([_bar(P), _bar(P), _bar(110.0), _bar(110.0), _bar(110.0)], [0, 1, 0, -1, 0])

    def test_bad_futures_point_value_rejected(self, frictionless, monkeypatch):
        monkeypatch.setitem(CONFIG, "instruments", {
            "default_asset_class": "equity",
            "overrides": {"T": {"asset_class": "future", "point_value": -20.0,
                                "commission_value": 1.0, "initial_margin_pct": 0.1}}})
        with pytest.raises(ValueError, match="finite number > 0"):
            _run([_bar(P)] * 6, [0, 1, 0, 0, -1, 0])

    def test_whiz_positive_case_unchanged(self, frictionless):
        # 100-unit long $100 -> $110 at pv 2.5: +$2,500 gross, +$2,490 after fees.
        import numpy as np
        for pv in (2.5, np.float64(2.5), 5):
            from helpers import instruments as _inst
            cfg = {"instruments": {"overrides": {"T": {"point_value": pv}}}}
            assert _inst.resolve_instrument("T", cfg).point_value == pv
