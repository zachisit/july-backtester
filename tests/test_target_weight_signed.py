"""Signed target weights (long/short) in the target-weight engine.

``simulate_target_weights(allow_short=True)`` runs a margin-account path where a
negative weight is a short. Default (``allow_short=False``) must stay
byte-identical to the frozen pre-change engine. The P&L tests below rebuild the
expected numbers by hand from the documented contract, not from the engine.
"""
import importlib.util
import os

import numpy as np
import pandas as pd
import pytest

from helpers import target_weight_portfolio as twp

HERE = os.path.dirname(os.path.abspath(__file__))
DATES = pd.bdate_range("2024-01-02", periods=6)


def _load(name, path):
    import sys
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _daily(annual):
    return (1 + annual) ** (1 / 252) - 1


def _frames(opens: dict, closes: dict, cash=100.0, cash_closes=None):
    op = pd.DataFrame(opens, index=DATES, dtype=float)
    cl = pd.DataFrame(closes, index=DATES, dtype=float)
    op["CASH"] = cash
    cl["CASH"] = cash if cash_closes is None else cash_closes
    return op, cl


def _targets(**cols):
    return pd.DataFrame(cols, index=DATES, dtype=float)


# ---------------------------------------------------------------------------
# (a) flag off = identical
# ---------------------------------------------------------------------------

class TestFlagOffIsUnchanged:
    def test_flag_off_matches_frozen_engine_and_ignores_short_args(self):
        parity = _load("_tw_parity_for_signed", os.path.join(HERE, "test_target_weight_default_parity_0a.py"))
        for seed in range(12):
            for settlement in ("settled_only", "gfv_aware", "immediate"):
                opens, closes, targets, risk, kw = parity._inputs(seed, seed % 2 == 1)
                settle = None if settlement == "immediate" else parity.SETTLE
                frozen = parity.frozen.simulate_target_weights(
                    opens, closes, targets, risk, "CASH", settlement=settlement,
                    settle_map=settle, **kw)
                off = twp.simulate_target_weights(
                    opens, closes, targets, risk, "CASH", settlement=settlement, settle_map=settle,
                    allow_short=False, short_borrow_fee=0.5, short_rebate_rate="cash_sleeve",
                    short_rebate_spread=0.3, max_gross_leverage=0.1, **kw)
                parity._assert_identical(off, frozen)
                assert "gross_exposure" not in off.ledger.columns

    def test_negative_weights_still_refused_without_the_flag(self):
        op, cl = _frames({"A": [100.0] * 6}, {"A": [100.0] * 6})
        with pytest.raises(ValueError, match="negative target weights"):
            twp.simulate_target_weights(op, cl, _targets(A=[-0.5] * 6), ["A"], "CASH")


# ---------------------------------------------------------------------------
# (b) constant -1 weight, hand-computed P&L with borrow and rebate
# ---------------------------------------------------------------------------

class TestConstantShort:
    A_OPEN = [100.0, 100.0, 98.0, 95.0, 97.0, 90.0]
    A_CLOSE = [100.0, 99.0, 96.0, 96.0, 92.0, 91.0]

    def test_minus_one_weight_matches_hand_pnl(self):
        cap, fee, borrow, rebate = 1000.0, 0.001, 0.01, 0.005
        op, cl = _frames({"A": self.A_OPEN}, {"A": self.A_CLOSE})
        r = twp.simulate_target_weights(op, cl, _targets(A=[-1.0] * 6), ["A"], "CASH",
                                        band=10.0, cost_bps={"A": 10}, initial_capital=cap,
                                        allow_short=True, short_borrow_fee=borrow,
                                        short_rebate_rate=rebate)
        bd, rd = _daily(borrow), _daily(rebate)
        # Session 0: everything in the cash sleeve, no cost on CASH.
        navs = [cap]
        # Session 1 open: short NAV-worth of A, sleeve stays at N; N = cap - fee*N.
        n = cap / (1 + fee)
        short_sh = n / self.A_OPEN[1]
        cash = n                       # short proceeds + sleeve sale - fee
        fin_total = 0.0
        for i in range(1, 6):
            notional = short_sh * self.A_CLOSE[i]
            fin = notional * (rd - bd)
            cash += fin
            fin_total += fin
            navs.append(n + cash - notional)
        np.testing.assert_allclose(r.ledger["nav"].to_numpy(), navs, rtol=1e-12)
        # Same thing as one P&L identity: fee + short P&L + net financing.
        expected_end = cap - fee * n + short_sh * (self.A_OPEN[1] - self.A_CLOSE[-1]) + fin_total
        assert r.ledger["nav"].iloc[-1] == pytest.approx(expected_end, rel=1e-12)
        np.testing.assert_allclose(r.ledger["A_shares"].iloc[1:], -short_sh, rtol=1e-12)
        assert r.ledger["financing"].iloc[1:].sum() == pytest.approx(-fin_total, rel=1e-12)
        assert r.ledger["borrow_fee"].iloc[2] == pytest.approx(short_sh * self.A_CLOSE[2] * bd)
        assert r.ledger["short_rebate"].iloc[2] == pytest.approx(short_sh * self.A_CLOSE[2] * rd)
        # Short proceeds are credited to cash, not parked in the sleeve.
        assert r.ledger["CASH_value"].iloc[1] == pytest.approx(n)
        sides = r.fills[r.fills["Date"] == DATES[1]].set_index("Symbol")["Side"].to_dict()
        assert sides == {"A": "SHORT", "CASH": "SELL"}
        led = r.ledger.iloc[3]
        assert led["gross_exposure"] == pytest.approx(short_sh * 96.0 / led["nav"])
        assert led["net_exposure"] == pytest.approx(-led["gross_exposure"])

    def test_cash_sleeve_rebate_mode(self):
        sleeve = [100.0, 100.01, 100.03, 100.04, 100.06, 100.07]
        spread = 0.0025
        op, cl = _frames({"A": self.A_OPEN}, {"A": self.A_CLOSE}, cash_closes=sleeve)
        op["CASH"] = [100.0] + sleeve[:-1]
        r = twp.simulate_target_weights(op, cl, _targets(A=[-1.0] * 6), ["A"], "CASH",
                                        band=10.0, allow_short=True, short_borrow_fee=0.0,
                                        short_rebate_rate="cash_sleeve", short_rebate_spread=spread)
        short_sh = -r.ledger["A_shares"].iloc[1]
        for i in range(1, 6):
            want = short_sh * self.A_CLOSE[i] * (sleeve[i] / sleeve[i - 1] - 1 - _daily(spread))
            assert r.ledger["short_rebate"].iloc[i] == pytest.approx(want, rel=1e-12)

    def test_default_rebate_is_zero_and_borrow_is_25bps(self):
        op, cl = _frames({"A": self.A_OPEN}, {"A": self.A_CLOSE})
        r = twp.simulate_target_weights(op, cl, _targets(A=[-1.0] * 6), ["A"], "CASH",
                                        band=10.0, allow_short=True)
        assert (r.ledger["short_rebate"] == 0).all()
        short_sh = -r.ledger["A_shares"].iloc[1]
        assert r.ledger["borrow_fee"].iloc[1] == pytest.approx(short_sh * 99.0 * _daily(0.0025))


# ---------------------------------------------------------------------------
# (c) long -> short flip in one rebalance, (d) costs on both legs
# ---------------------------------------------------------------------------

class TestFlipAndCosts:
    A_OPEN = [50.0, 50.0, 55.0, 52.0, 51.0, 53.0]
    A_CLOSE = [50.0, 54.0, 53.0, 50.0, 52.0, 53.0]

    def _run(self, weights, cash_bps=0.0):
        op, cl = _frames({"A": self.A_OPEN}, {"A": self.A_CLOSE})
        return twp.simulate_target_weights(op, cl, _targets(A=weights), ["A"], "CASH", band=10.0,
                                           cost_bps={"A": 20, "CASH": cash_bps},
                                           initial_capital=10000.0, allow_short=True,
                                           short_borrow_fee=0.0)

    def test_long_to_short_in_one_rebalance(self):
        fee = 0.002
        r = self._run([0.5, -0.5, -0.5, -0.5, -0.5, -0.5])
        # Hand-built, independent of the engine's ledger. Session 0: 10,000 in
        # the sleeve (CASH at 100, no cost). Session 1: long 0.5 N1 of A, sleeve
        # 0.5 N1, N1 = 10000 - fee * 0.5 N1; cash ends at 0.
        n1 = 10000.0 / (1 + 0.5 * fee)
        long_sh = 0.5 * n1 / self.A_OPEN[1]
        assert r.ledger["A_shares"].iloc[1] == pytest.approx(long_sh, rel=1e-12)
        long_value = long_sh * self.A_OPEN[2]
        before = 0.5 * n1 + long_value
        # N = before - fee*(long sold + new short); the sleeve trades free here.
        n = (before - fee * long_value) / (1 + 0.5 * fee)
        day = r.fills[r.fills["Date"] == DATES[2]]
        a = day[day["Symbol"] == "A"]
        assert list(a["Side"]) == ["SELL", "SHORT"]          # sell the long, then short
        assert a["Notional"].iloc[0] == pytest.approx(long_value, rel=1e-12)
        assert a["Notional"].iloc[1] == pytest.approx(0.5 * n, rel=1e-12)
        np.testing.assert_allclose(a["Cost"], fee * a["Notional"], rtol=1e-12)
        assert r.ledger["cost"].iloc[2] == pytest.approx(fee * (long_value + 0.5 * n), rel=1e-12)
        assert r.ledger["A_shares"].iloc[2] == pytest.approx(-0.5 * n / self.A_OPEN[2], rel=1e-12)
        # Never long and short at once (#313): one signed share count per symbol.
        assert r.ledger["A_shares"].iloc[2] < 0
        assert r.ledger["exposure_open_after"].iloc[2] == pytest.approx(-0.5, rel=1e-9)

    def test_short_to_long_covers_then_buys(self):
        r = self._run([-0.5, 0.5, 0.5, 0.5, 0.5, 0.5])
        a = r.fills[(r.fills["Date"] == DATES[2]) & (r.fills["Symbol"] == "A")]
        assert list(a["Side"]) == ["COVER", "BUY"]
        assert a["Notional"].iloc[0] == pytest.approx(-r.ledger["A_shares"].iloc[1] * self.A_OPEN[2])
        assert r.ledger["A_shares"].iloc[2] > 0

    def test_costs_charged_on_every_leg_and_open_is_self_financing(self):
        r = self._run([0.5, -0.5, 0.3, -0.7, 0.0, 0.4], cash_bps=5.0)
        rates = {"A": 0.002, "CASH": 0.0005}
        np.testing.assert_allclose(r.fills["Cost"],
                                   r.fills["Notional"] * r.fills["Symbol"].map(rates), rtol=1e-12)
        per_day = r.fills.groupby("Date")["Cost"].sum().reindex(DATES, fill_value=0.0)
        np.testing.assert_allclose(r.ledger["cost"], per_day, rtol=1e-12, atol=1e-12)
        # NetCash: sales/shorts bring notional minus cost, buys/covers pay notional plus cost.
        sign = r.fills["Side"].map({"SELL": 1.0, "SHORT": 1.0, "BUY": -1.0, "COVER": -1.0})
        np.testing.assert_allclose(r.fills["NetCash"], sign * r.fills["Notional"] - r.fills["Cost"],
                                   rtol=1e-12)
        # A zero target closes the short exactly.
        assert r.ledger["A_shares"].iloc[5] == 0.0
        assert r.ledger["A_shares"].iloc[4] < 0


    def test_band_triggered_partial_cover(self):
        """A rally grows a -0.5 short past the band; the rebalance covers part of it."""
        fee, cap = 0.002, 10000.0
        a_op = [50.0, 50.0, 60.0, 60.0, 61.0, 61.0]
        a_cl = [50.0, 59.0, 60.0, 60.0, 61.0, 61.0]
        op, cl = _frames({"A": a_op}, {"A": a_cl})
        r = twp.simulate_target_weights(op, cl, _targets(A=[-0.5] * 6), ["A"], "CASH", band=0.05,
                                        cost_bps={"A": 20}, initial_capital=cap, allow_short=True,
                                        short_borrow_fee=0.0)
        n1 = cap / (1 + 0.5 * fee)              # session 1: short 0.5 N1, sleeve stays N1
        sh = 0.5 * n1 / a_op[1]
        # Short proceeds 0.5 N1, plus the sleeve sold to pay the fee (cap - N1),
        # minus that fee (0.5 fee N1): cap - N1 = 0.5 fee N1, so cash = 0.5 N1.
        cash = 0.5 * n1 + (cap - n1) - 0.5 * fee * n1
        before = n1 + cash - sh * a_op[2]       # session 2 open: short is now ~-0.71 of NAV
        assert sh * a_op[2] / before > 0.55
        n2 = (before - fee * sh * a_op[2]) / (1 - 0.5 * fee)
        a = r.fills[(r.fills["Date"] == DATES[2]) & (r.fills["Symbol"] == "A")]
        assert list(a["Side"]) == ["COVER"]
        assert a["Notional"].iloc[0] == pytest.approx(sh * a_op[2] - 0.5 * n2, rel=1e-12)
        assert a["Cost"].iloc[0] == pytest.approx(fee * (sh * a_op[2] - 0.5 * n2), rel=1e-12)
        assert r.ledger["A_shares"].iloc[2] == pytest.approx(-0.5 * n2 / a_op[2], rel=1e-12)
        assert not r.ledger["rebalanced"].iloc[3]


# ---------------------------------------------------------------------------
# Financing combinations and equity checks
# ---------------------------------------------------------------------------

class TestFinancing:
    A_OPEN = [100.0, 100.0, 98.0, 95.0, 97.0, 90.0]
    A_CLOSE = [100.0, 99.0, 96.0, 96.0, 92.0, 91.0]
    B_OPEN = [20.0, 20.0, 21.0, 20.5, 20.0, 19.0]
    B_CLOSE = [20.0, 20.5, 21.0, 20.0, 19.5, 19.0]

    def test_two_short_symbols_with_borrow_and_fixed_rebate(self):
        borrow, rebate = 0.03, 0.01
        op, cl = _frames({"A": self.A_OPEN, "B": self.B_OPEN}, {"A": self.A_CLOSE, "B": self.B_CLOSE})
        cap = 1000.0
        r = twp.simulate_target_weights(op, cl, _targets(A=[-0.3] * 6, B=[-0.2] * 6), ["A", "B"],
                                        "CASH", band=10.0, initial_capital=cap, allow_short=True,
                                        short_borrow_fee=borrow, short_rebate_rate=rebate)
        bd, rd = _daily(borrow), _daily(rebate)
        a_sh, b_sh = 0.3 * cap / self.A_OPEN[1], 0.2 * cap / self.B_OPEN[1]
        cash, navs = 0.5 * cap, [cap]
        for i in range(1, 6):
            notional = a_sh * self.A_CLOSE[i] + b_sh * self.B_CLOSE[i]
            assert r.ledger["borrow_fee"].iloc[i] == pytest.approx(notional * bd, rel=1e-12)
            assert r.ledger["short_rebate"].iloc[i] == pytest.approx(notional * rd, rel=1e-12)
            cash += notional * (rd - bd)
            navs.append(cap + cash - notional)
        np.testing.assert_allclose(r.ledger["nav"], navs, rtol=1e-12)

    def test_borrow_and_cash_sleeve_rebate_together(self):
        sleeve = [100.0, 100.02, 100.03, 100.05, 100.06, 100.08]
        borrow, spread = 0.004, 0.001
        op, cl = _frames({"A": self.A_OPEN}, {"A": self.A_CLOSE}, cash_closes=sleeve)
        op["CASH"] = [100.0] + sleeve[:-1]
        cap = 1000.0
        r = twp.simulate_target_weights(op, cl, _targets(A=[-0.8] * 6), ["A"], "CASH", band=10.0,
                                        initial_capital=cap, allow_short=True, short_borrow_fee=borrow,
                                        short_rebate_rate="cash_sleeve", short_rebate_spread=spread)
        sleeve_sh = cap / 100.0                 # session 0; untouched at session 1 (no longs)
        # NAV at the session-1 open is the sleeve marked at its open (100.0 here).
        sh = 0.8 * (sleeve_sh * op["CASH"].iloc[1]) / self.A_OPEN[1]
        cash = sh * self.A_OPEN[1]
        for i in range(1, 6):
            notional = sh * self.A_CLOSE[i]
            fin = notional * (_daily(borrow) - (sleeve[i] / sleeve[i - 1] - 1 - _daily(spread)))
            assert r.ledger["financing"].iloc[i] == pytest.approx(fin, rel=1e-9)
            cash -= fin
            assert r.ledger["nav"].iloc[i] == pytest.approx(sleeve_sh * sleeve[i] + cash - notional,
                                                            rel=1e-12)

    def test_equity_wiped_out_at_a_close_raises(self):
        """A short squeeze on the last session takes NAV below zero at the close."""
        op, cl = _frames({"A": [100.0] * 6}, {"A": [100.0, 100.0, 100.0, 100.0, 100.0, 260.0]})
        with pytest.raises(twp.FundingViolation, match="at the close"):
            twp.simulate_target_weights(op, cl, _targets(A=[-1.0] * 6), ["A"], "CASH", band=10.0,
                                        allow_short=True)


# ---------------------------------------------------------------------------
# (e) mixed long/short across two symbols
# ---------------------------------------------------------------------------

class TestMixedBook:
    def test_long_one_short_another(self):
        a_op, a_cl = [100.0, 100.0, 102.0, 101.0, 103.0, 104.0], [100.0, 101.0, 103.0, 102.0, 104.0, 104.0]
        b_op, b_cl = [40.0, 40.0, 39.0, 41.0, 40.0, 42.0], [40.0, 39.5, 40.0, 40.5, 41.0, 41.5]
        op, cl = _frames({"A": a_op, "B": b_op}, {"A": a_cl, "B": b_cl})
        cap = 5000.0
        r = twp.simulate_target_weights(op, cl, _targets(A=[0.6] * 6, B=[-0.4] * 6), ["A", "B"],
                                        "CASH", band=10.0, initial_capital=cap, allow_short=True,
                                        short_borrow_fee=0.0)
        led = r.ledger
        a_sh, b_sh = 0.6 * cap / a_op[1], -0.4 * cap / b_op[1]
        assert led["A_shares"].iloc[1] == pytest.approx(a_sh)
        assert led["B_shares"].iloc[1] == pytest.approx(b_sh)
        assert led["CASH_value"].iloc[1] == pytest.approx(0.4 * cap)       # 1 - long weights
        assert led["cash"].iloc[1] == pytest.approx(0.4 * cap)             # short proceeds
        for i in range(1, 6):
            want = 0.4 * cap + 0.4 * cap + a_sh * a_cl[i] + b_sh * b_cl[i]
            assert led["nav"].iloc[i] == pytest.approx(want, rel=1e-12)
            assert led["gross_exposure"].iloc[i] == pytest.approx(
                (a_sh * a_cl[i] - b_sh * b_cl[i]) / want, rel=1e-12)
            assert led["net_exposure"].iloc[i] == pytest.approx(
                (a_sh * a_cl[i] + b_sh * b_cl[i]) / want, rel=1e-12)
        assert led["exposure_open_after"].iloc[1] == pytest.approx(0.2)
        assert set(r.fills.loc[r.fills["Date"] == DATES[1], "Side"]) == {"BUY", "SHORT", "SELL"}


# ---------------------------------------------------------------------------
# Options and refusals
# ---------------------------------------------------------------------------

class TestOptions:
    def _frames(self):
        return _frames({"A": [100.0] * 6, "B": [50.0] * 6}, {"A": [100.0] * 6, "B": [50.0] * 6})

    def test_gross_cap_scales_rows_and_logs_events(self):
        op, cl = self._frames()
        r = twp.simulate_target_weights(op, cl, _targets(A=[1.0] * 6, B=[-1.0] * 6), ["A", "B"],
                                        "CASH", band=10.0, allow_short=True, short_borrow_fee=0.0,
                                        max_gross_leverage=1.5)
        assert r.ledger["gross_exposure"].iloc[1] == pytest.approx(1.5)
        assert r.ledger["A_weight"].iloc[1] == pytest.approx(0.75)
        assert r.ledger["B_weight"].iloc[1] == pytest.approx(-0.75)
        assert (r.events["Event"] == "gross_capped").sum() == 6

    def test_longs_above_equity_refused(self):
        op, cl = self._frames()
        with pytest.raises(ValueError, match="borrowing"):
            twp.simulate_target_weights(op, cl, _targets(A=[0.8] * 6, B=[0.3] * 6), ["A", "B"],
                                        "CASH", allow_short=True)

    def test_rebalance_calendar(self):
        op, cl = self._frames()
        w = _targets(A=[0.0, -0.5, -0.5, -0.5, -0.5, -0.5], B=[0.0] * 6)
        r = twp.simulate_target_weights(op, cl, w, ["A", "B"], "CASH", allow_short=True,
                                        rebalance_signal_dates=[DATES[3]])
        assert list(r.ledger["rebalanced"]) == [True, False, False, False, True, False]
        assert r.ledger["A_shares"].iloc[3] == 0 and r.ledger["A_shares"].iloc[4] < 0

    def test_settlement_mode_does_not_change_a_margin_run(self):
        op, cl = self._frames()
        w = _targets(A=[0.4, -0.3, 0.2, -0.6, 0.0, 0.5], B=[-0.2, 0.5, 0.1, 0.3, -0.4, 0.0])
        runs = [twp.simulate_target_weights(op, cl, w, ["A", "B"], "CASH", allow_short=True, band=0.0,
                                            settlement=m) for m in ("settled_only", "immediate")]
        pd.testing.assert_frame_equal(runs[0].ledger, runs[1].ledger, check_exact=True)

    @pytest.mark.parametrize("kw, match", [
        ({"exposure": {"A": 1.0, "B": 1.0}}, "exposure=None"),
        ({"short_borrow_fee": -0.01}, "short_borrow_fee"),
        ({"short_rebate_rate": "libor"}, "short_rebate_rate"),
        ({"max_gross_leverage": 0}, "max_gross_leverage"),
        ({"allow_missing_prices": True}, "does not support"),
    ])
    def test_refusals(self, kw, match):
        op, cl = self._frames()
        with pytest.raises(ValueError, match=match):
            twp.simulate_target_weights(op, cl, _targets(A=[-0.5] * 6, B=[0.0] * 6), ["A", "B"],
                                        "CASH", allow_short=True, **kw)


# ---------------------------------------------------------------------------
# Runner config plumbing
# ---------------------------------------------------------------------------

def _entry(**over):
    entry = {"name": "Signed test", "symbols": ["TLT", "IEF"], "cash_symbol": "BIL", "band": 0.02,
             "cost_bps": {}, "exposure": None, "signal_symbols": {}, "valid_from": None}
    entry.update(over)
    return entry


def _cfg(**over):
    cfg = {"start_date": "2020-01-01", "data_provider": "csv", "portfolio_benchmark_ticker": None}
    cfg.update(over)
    return cfg


class TestRunnerSettings:
    def test_default_has_no_short_settings(self):
        from helpers.target_weight_runner import resolve_settings
        assert resolve_settings(_entry(), _cfg())["short"] is None

    def test_opt_in_resolves_defaults(self):
        from helpers.target_weight_runner import resolve_settings
        s = resolve_settings(_entry(), _cfg(portfolio_allow_short=True))["short"]
        assert s == {"allow_short": True, "short_borrow_fee": 0.0025, "short_rebate_rate": 0.0,
                     "short_rebate_spread": 0.0, "max_gross_leverage": None}

    @pytest.mark.parametrize("over", [
        {"portfolio_allow_short": "yes"},
        {"portfolio_allow_short": True, "portfolio_short_borrow_fee": float("nan")},
        {"portfolio_allow_short": True, "portfolio_short_rebate_rate": "sofr"},
        {"portfolio_allow_short": True, "portfolio_max_gross_leverage": -1},
    ])
    def test_bad_values_refused(self, over):
        from helpers.target_weight_runner import PortfolioConfigError, resolve_settings
        with pytest.raises(PortfolioConfigError):
            resolve_settings(_entry(), _cfg(**over))

    def test_exposure_strategy_refused(self):
        from helpers.target_weight_runner import PortfolioConfigError, resolve_settings
        with pytest.raises(PortfolioConfigError, match="exposure=None"):
            resolve_settings(_entry(exposure={"TLT": 1.0, "IEF": 1.0}),
                             _cfg(portfolio_allow_short=True))

    def test_keys_are_known_to_the_validator(self):
        from config import CONFIG
        from helpers.config_validator import KNOWN_KEYS
        for key in ("portfolio_allow_short", "portfolio_short_borrow_fee", "portfolio_short_rebate_rate",
                    "portfolio_short_rebate_spread", "portfolio_max_gross_leverage"):
            assert key in KNOWN_KEYS and key in CONFIG
        assert CONFIG["portfolio_allow_short"] is False


def test_end_to_end_runner_with_a_short_book(tmp_path):
    """A registered long/short plugin runs through the runner and writes metrics."""
    from helpers.registry import _REGISTRY, register_target_weight
    from helpers.target_weight_runner import run_target_weight_backtest

    name = "Signed weights test (TLT/IEF)"
    idx = twp.xnys_sessions("2021-01-04", "2021-12-31")
    rng = np.random.default_rng(3)
    uni = {}
    for sym, drift in (("TLT", -0.0004), ("IEF", -0.0002), ("BIL", 0.00001), ("SPY", 0.0005)):
        close = 100 * np.cumprod(1 + rng.normal(drift, 0.006 if sym != "BIL" else 0.0, len(idx)))
        uni[sym] = pd.DataFrame({"Open": close * (1 + rng.normal(0, 0.001, len(idx))),
                                 "High": close * 1.01, "Low": close * 0.99, "Close": close,
                                 "Volume": 1e6}, index=idx)

    def fetch(symbol, start, end, config):
        df = uni.get(symbol)
        if df is None:
            return None
        df = df.copy()
        df.index = df.index.tz_localize("UTC")
        return df.loc[pd.Timestamp(start, tz="UTC"):pd.Timestamp(end, tz="UTC")]

    @register_target_weight(name=name, symbols=["TLT", "IEF"], cash_symbol="BIL", band=0.05,
                            cost_bps={"TLT": 2, "IEF": 2, "BIL": 1})
    def _weights(data):
        out = pd.DataFrame(index=data["TLT"].index)
        month = out.index.month
        out["TLT"] = np.where(month % 2 == 0, 0.5, -0.3)
        out["IEF"] = np.where(month % 2 == 0, -0.6, 0.4)
        return out

    try:
        cfg = {"portfolio_strategy": name, "start_date": "2021-02-01", "end_date": "2021-12-31",
               "initial_capital": 100000.0, "pit_warmup_days": 0, "data_provider": "csv",
               "portfolio_allow_short": True, "portfolio_max_gross_leverage": 1.0}
        s = run_target_weight_backtest(cfg, str(tmp_path), "signed", fetch)
    finally:
        _REGISTRY.pop(name, None)
    assert s["short"]["allow_short"] is True and s["short"]["max_gross_leverage"] == 1.0
    v = s["validation"]
    assert v["share_shorting"] is True
    # Cap 1.0 on target gross; the 0.05 band is per product, so realised gross
    # can drift up to ~n_risk x band above it before a rebalance.
    assert v["max_gross_exposure"] <= 1.0 + 2 * 0.05 + 1e-9
    assert v["borrowing"] > 0 and v["borrow_fee_total"] > 0
    assert v["cash_interest_added"] is False          # default rebate is 0
    assert v["gross_capped_sessions"] > 0             # 0.5 + 0.6 = 1.1 > 1.0 on even months
    assert np.isfinite(s["final_nav"]) and s["final_nav"] > 0
    # One simulation, one strategy series; the engine's events are written.
    assert s["settlement_modes"] == ["settled_only"]
    art = os.path.join(str(tmp_path), "portfolio_runs")
    run_dir = [os.path.join(dp) for dp, _, files in os.walk(art) if "metrics.json" in files][0]
    files = set(os.listdir(run_dir))
    assert "events.csv" in files and "comparison_ledger.csv" not in files
    assert "settlement_calendar.csv" not in files
    events = pd.read_csv(os.path.join(run_dir, "events.csv"))
    assert (events["Event"] == "gross_capped").sum() == v["gross_capped_sessions"]
    daily = pd.read_csv(os.path.join(run_dir, "daily_returns.csv"), index_col=0)
    assert not any("settlement" in c for c in daily.columns)

    # The tearsheet renders the short book and states the margin-account terms.
    from trade_analyzer import portfolio_report as pr
    csv = [os.path.join(dp, f) for dp, _, fs in os.walk(os.path.join(str(tmp_path), "analyzer_csvs"))
           for f in fs if f.endswith(".csv") and not f.endswith("_equity.csv")][0]
    out = pr.generate_portfolio_report(csv, str(tmp_path / "report"), "signed")
    assert out["pages"] == 4 and os.path.isfile(out["pdf"])
    md = open(out["md"], encoding="utf-8").read()
    assert "LONG/SHORT MARGIN ACCOUNT" in md
    assert "No borrowing or share shorting" not in md
    assert "Short borrow fee" in md and "Net financing" in md
    assert "settled_only: only settled cash buys" not in md
    note_text = " ".join(pr.notes(pr.load_artifacts(csv)["summary"]))
    assert "borrow fee 0.25%/yr" in note_text and "gross cap 1x NAV" in note_text
    led = pr.load_artifacts(csv)["ledger"]
    ax = pr.plot_holdings(led, ["TLT", "IEF"], "BIL", signed=True).axes[0]
    assert ax.get_ylim()[0] < -10                        # shorts drawn below zero
    assert "shorts below zero" in ax.get_title(loc="left")
    labels = ax.get_legend_handles_labels()[1]
    assert "Cash (short-sale collateral)" in labels and any(lbl.endswith(" short") for lbl in labels)


def test_short_run_with_immediate_settlement_is_not_flagged_non_deployable():
    from trade_analyzer import portfolio_report as pr
    assert pr._is_immediate({"settlement": "immediate"})
    assert not pr._is_immediate({"settlement": "immediate", "short": {"allow_short": True}})


def test_zero_rebate_is_not_negative_zero_in_the_cost_table():
    from trade_analyzer import portfolio_report as pr
    summary = {"cash_symbol": "BIL", "cost_bps": {"BIL": 1},
               "costs": {"total": 1.0, "by_symbol": {"BIL": 1.0}, "traded_notional_by_symbol": {"BIL": 1e4}},
               "short": {"allow_short": True, "short_borrow_fee": 0.0025, "short_rebate_rate": 0.0},
               "validation": {"borrow_fee_total": 5.0, "short_rebate_total": 0.0, "financing_total": 5.0}}
    table = pr.cost_table(summary).set_index("Symbol")
    assert table.loc["Short rebate (credit)", "Cost paid"] == "$0"


def test_price_only_short_run_is_flagged():
    from trade_analyzer import portfolio_report as pr
    summary = {"cash_symbol": "BIL", "short": {"allow_short": True},
               "validation": {"price_basis": "price_only", "distribution_treatment": "split-only"}}
    assert any("shorts owe no dividends" in line for line in pr.flag_lines(summary))
    del summary["short"]
    assert not any("shorts owe no dividends" in line for line in pr.flag_lines(summary))
