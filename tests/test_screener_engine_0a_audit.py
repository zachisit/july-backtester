"""Regression tests for the PR #574 audit of the Phase 0A engine options
(zachisit/july-backtester#574, private-strategies-2#2).

Each class reproduces one audit finding with the auditor's own scenario and
hand-computed expectations. Numbering follows the audit.
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from helpers.target_weight_portfolio import (  # noqa: E402
    MissingTerminalEvent, TerminalEvent, simulate_target_weights,
)

CASH = "CASH"
NAN = float("nan")
D = pd.bdate_range("2024-01-08", periods=10)  # Mon 01-08 .. Fri 01-19
# D[1] = Tue 01-09, D[2] = Wed 01-10, D[4] = Fri 01-12


def _frames(prices: dict, n: int):
    idx = D[:n]
    opens = pd.DataFrame({s: [p[0] for p in v] for s, v in prices.items()}, index=idx, dtype=float)
    closes = pd.DataFrame({s: [p[1] for p in v] for s, v in prices.items()}, index=idx, dtype=float)
    opens[CASH] = 1.0
    closes[CASH] = 1.0
    return opens, closes


def _targets(rows: dict, symbols, n: int):
    t = pd.DataFrame(0.0, index=D[:n], columns=list(symbols))
    for pos, w in rows.items():
        for s, v in w.items():
            t.iloc[pos, t.columns.get_loc(s)] = v
    return t


def _settle(lag: int, n: int):
    """Trade date D[i] settles on D[i + lag] (a hand-made calendar)."""
    full = pd.bdate_range(D[0], periods=n + lag + 1)
    return {full[i]: full[i + lag] for i in range(n)}


def _run(opens, closes, targets, symbols, **kw):
    kw.setdefault("settlement", "immediate")
    kw.setdefault("initial_capital", 1000.0)
    if kw["settlement"] != "immediate":
        kw.setdefault("settle_map", _settle(3, len(targets)))
    return simulate_target_weights(opens, closes, targets, list(symbols), CASH, **kw)


def _risk_fills(r, pos=None):
    f = r.fills[r.fills["Symbol"] != CASH]
    return f if pos is None else f[f["Date"] == D[pos]]


# ---------------------------------------------------------------------------
# 1. Successor conversions carry GFV restrictions (and settlement) over
# ---------------------------------------------------------------------------

class TestSuccessorConversionRestrictions:
    """A bought 01-09 with proceeds that settle 01-12; 01-10 A -> 0.5 B; the
    book is set to all cash at the 01-10 open and again at the 01-12 open."""

    SYMS = ["A", "B"]
    N = 7

    def _run(self, settlement, event, rows=None, **kw):
        p = {"A": [(10, 10)] * self.N, "B": [(20, 20)] * self.N}
        opens, closes = _frames(p, self.N)
        rows = rows or {0: {"A": 1.0}}
        return _run(opens, closes, _targets(rows, self.SYMS, self.N), self.SYMS,
                    settlement=settlement, rebalance_signal_dates=[D[0], D[1], D[3]],
                    terminal_events={"A": event}, **kw)

    def test_gfv_successor_shares_stay_restricted_until_the_free_date(self):
        r = self._run("gfv_aware", TerminalEvent(D[2], successor="B", ratio=.5))
        buy = _risk_fills(r, 1).set_index("Symbol").loc["A"]
        assert buy["Shares"] == pytest.approx(100) and buy["RestrictedUntil"] == D[4]
        # 01-10: the 50 B shares came from restricted A shares -> not sellable.
        assert _risk_fills(r, 2).empty
        assert r.ledger.loc[D[2], "B_shares"] == pytest.approx(50)
        assert r.ledger.loc[D[3], "B_shares"] == pytest.approx(50)
        # 01-12: the lot is free; the rebalance to cash sells them.
        sell = _risk_fills(r, 4).set_index("Symbol").loc["B"]
        assert sell["Side"] == "SELL" and sell["Shares"] == pytest.approx(50)
        lots = r.restrictions[r.restrictions["Symbol"] == "B"]
        assert lots["Shares"].tolist() == pytest.approx([50.0])
        assert lots["FreeDate"].tolist() == [D[4]] and lots["Date"].tolist() == [D[2]]

    def test_gfv_existing_successor_restrictions_are_kept(self):
        r = self._run("gfv_aware", TerminalEvent(D[2], successor="B", ratio=.5),
                      rows={0: {"A": .5, "B": .5}})
        # 01-09: 50 A + 25 B, both restricted to 01-12. 01-10: + 25 B from A.
        assert r.ledger.loc[D[2], "B_shares"] == pytest.approx(50)
        assert _risk_fills(r, 2).empty
        lots = r.restrictions[r.restrictions["Symbol"] == "B"].sort_values("Date")
        assert lots["Shares"].tolist() == pytest.approx([25.0, 25.0])
        assert set(lots["FreeDate"]) == {D[4]}
        assert _risk_fills(r, 4).set_index("Symbol").loc["B", "Shares"] == pytest.approx(50)

    def test_gfv_cash_consideration_of_restricted_shares_settles_on_the_free_date(self):
        r = self._run("gfv_aware", TerminalEvent(D[2], cash_per_share=12.0))
        row = r.ledger.loc[D[2]]
        assert row["A_shares"] == 0.0
        # 1200 attributable to shares paid with unsettled money: a receivable
        # due 01-12, not settled cash (so it is not parked in the cash sleeve).
        assert row["unsettled"] == pytest.approx(1200)
        assert row["nav"] == pytest.approx(1200)
        assert r.ledger.loc[D[4], "unsettled"] == pytest.approx(0)
        assert r.ledger.loc[D[4], f"{CASH}_value"] == pytest.approx(1200)

    def test_gfv_mixed_consideration_splits_cash_and_restricted_shares(self):
        r = self._run("gfv_aware", TerminalEvent(D[2], cash_per_share=2.0, successor="B", ratio=.5))
        row = r.ledger.loc[D[2]]
        assert row["B_shares"] == pytest.approx(50) and row["unsettled"] == pytest.approx(200)
        assert _risk_fills(r, 2).empty
        assert _risk_fills(r, 4).set_index("Symbol").loc["B", "Shares"] == pytest.approx(50)

    def test_unrestricted_shares_convert_freely(self):
        # Settlement lag 1: the 01-09 purchase is free by 01-10.
        r = self._run("gfv_aware", TerminalEvent(D[2], cash_per_share=2.0, successor="B", ratio=.5),
                      settle_map=_settle(1, self.N))
        sell = _risk_fills(r, 2).set_index("Symbol").loc["B"]
        assert sell["Shares"] == pytest.approx(50)
        assert r.ledger.loc[D[2], "unsettled"] == pytest.approx(1000)   # 1000 sale only

    def test_settled_only_successor_shares_are_sellable(self):
        # settled_only buys only with settled cash, so no shares are restricted:
        # 01-08 park, 01-09 sell CASH (settles 01-10), 01-10 buy A, 01-11 A -> B, sell B.
        p = {"A": [(10, 10)] * self.N, "B": [(20, 20)] * self.N}
        opens, closes = _frames(p, self.N)
        r = _run(opens, closes, _targets({0: {"A": 1.0}, 1: {"A": 1.0}}, self.SYMS, self.N), self.SYMS,
                 settlement="settled_only", settle_map=_settle(1, self.N),
                 rebalance_signal_dates=[D[0], D[1], D[2]],
                 terminal_events={"A": TerminalEvent(D[3], successor="B", ratio=.5)})
        assert _risk_fills(r, 2).set_index("Symbol").loc["A", "Shares"] == pytest.approx(100)
        assert _risk_fills(r, 3).set_index("Symbol").loc["B", "Shares"] == pytest.approx(50)
        assert r.restrictions.empty
        assert r.ledger.loc[D[3], "unsettled"] == pytest.approx(1000)


# ---------------------------------------------------------------------------
# 2. Partial bars (Open without Close, or Close without Open)
# ---------------------------------------------------------------------------

class TestPartialBars:
    SYMS = ["A"]

    def test_open_without_close_is_rejected(self):
        p = {"A": [(NAN, NAN), (10, NAN), (10, 10), (10, 10)]}
        opens, closes = _frames(p, 4)
        with pytest.raises(ValueError, match="paired"):
            _run(opens, closes, _targets({0: {"A": 1.0}}, self.SYMS, 4), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)

    def test_close_without_open_is_rejected(self):
        p = {"A": [(10, 10), (NAN, 10), (10, 10)]}
        opens, closes = _frames(p, 3)
        with pytest.raises(ValueError, match="paired"):
            _run(opens, closes, _targets({0: {"A": 1.0}}, self.SYMS, 3), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)

    def test_final_open_without_close_is_not_a_missing_terminal_event(self):
        p = {"A": [(10, 10), (10, 10), (10, NAN)]}
        opens, closes = _frames(p, 3)
        with pytest.raises(ValueError, match="paired") as exc:
            _run(opens, closes, _targets({0: {"A": 1.0}}, self.SYMS, 3), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)
        assert not isinstance(exc.value, MissingTerminalEvent)

    def test_paired_bars_never_mark_a_holding_at_zero(self):
        p = {"A": [(NAN, NAN), (10, 10), (NAN, NAN), (11, 11)]}
        opens, closes = _frames(p, 4)
        r = _run(opens, closes, _targets({0: {"A": 1.0}}, self.SYMS, 4), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)
        assert r.nav.tolist() == pytest.approx([1000, 1000, 1000, 1100])
        assert np.isfinite(r.returns).all()


# ---------------------------------------------------------------------------
# 5. Terminal-event chains
# ---------------------------------------------------------------------------

class TestTerminalEventChains:
    SYMS = ["A", "B"]

    def _run(self, events, n=4):
        p = {"A": [(10, 10)] * n, "B": [(20, 20)] * n}
        opens, closes = _frames(p, n)
        return _run(opens, closes, _targets({0: {"A": 1.0}}, self.SYMS, n), self.SYMS,
                    rebalance_signal_dates=[D[0]], terminal_events=events)

    @pytest.mark.parametrize("order", ["AB", "BA"])
    def test_same_day_chain_is_order_independent(self, order):
        a = ("A", TerminalEvent(D[2], successor="B", ratio=.5))
        b = ("B", TerminalEvent(D[2], cash_per_share=30.0))
        events = dict([a, b] if order == "AB" else [b, a])
        r = self._run(events)
        row = r.ledger.loc[D[2]]
        assert row["A_shares"] == 0.0 and row["B_shares"] == 0.0
        assert row[f"{CASH}_value"] == pytest.approx(1500) and row["nav"] == pytest.approx(1500)

    def test_order_does_not_change_the_ledger(self):
        a = ("A", TerminalEvent(D[2], successor="B", ratio=.5))
        b = ("B", TerminalEvent(D[2], cash_per_share=30.0))
        ab, ba = self._run(dict([a, b])), self._run(dict([b, a]))
        pd.testing.assert_frame_equal(ab.ledger, ba.ledger, check_exact=True)
        # Issue #594 (M12): the event log must not change either. Settled before
        # A's conversion, B would log 0 shares, then a pass-through row for A's 50.
        pd.testing.assert_frame_equal(ab.events, ba.events, check_exact=True)
        assert list(zip(ab.events["Symbol"], ab.events["Event"])) == [
            ("A", "terminal_settlement"), ("B", "terminal_settlement")]

    def test_conversion_into_an_already_terminated_successor_applies_its_settlement(self):
        r = self._run({"A": TerminalEvent(D[3], successor="B", ratio=.5),
                       "B": TerminalEvent(D[2], cash_per_share=30.0)})
        row = r.ledger.loc[D[3]]
        assert row["B_shares"] == 0.0 and row[f"{CASH}_value"] == pytest.approx(1500)

    def test_cycles_are_rejected(self):
        with pytest.raises(ValueError, match="cycle"):
            self._run({"A": TerminalEvent(D[2], successor="B", ratio=.5),
                       "B": TerminalEvent(D[3], successor="A", ratio=2.0)})


# ---------------------------------------------------------------------------
# 6. Constrained cost sizing
# ---------------------------------------------------------------------------

class TestConstrainedCostSizing:
    def test_ineligible_weight_stays_in_cash_and_is_not_charged(self):
        opens, closes = _frames({"A": [(10, 10)] * 3, "B": [(10, 10)] * 3}, 3)
        eligible = pd.DataFrame({"A": [True] * 3, "B": [False] * 3}, index=D[:3])
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, ["A", "B"], 3), ["A", "B"],
                 cost_bps={"A": 15, "B": 15}, rebalance_signal_dates=[D[0]],
                 eligible=eligible, pit_exit_policy="force_exit")
        # A = 0.5 x (1000 - 0.0015 A)  ->  A = 500 / 1.00075
        a = 500 / 1.00075
        assert a == pytest.approx(499.625281, abs=1e-6)
        fill = _risk_fills(r, 1).set_index("Symbol").loc["A"]
        assert fill["Notional"] == pytest.approx(a, rel=1e-12)
        nav = r.ledger.loc[D[1], "nav"]
        assert nav == pytest.approx(1000 - .0015 * a, rel=1e-12)
        assert r.ledger.loc[D[1], "A_weight"] == pytest.approx(.5, rel=1e-12)

    def test_unpriced_name_is_not_charged(self):
        opens, closes = _frames({"A": [(10, 10)] * 3, "B": [(NAN, NAN), (NAN, NAN), (10, 10)]}, 3)
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, ["A", "B"], 3), ["A", "B"],
                 cost_bps={"A": 15, "B": 15}, rebalance_signal_dates=[D[0]], allow_missing_prices=True)
        a = 500 / 1.00075
        assert _risk_fills(r, 1).set_index("Symbol").loc["A", "Notional"] == pytest.approx(a, rel=1e-12)

    def test_cash_sleeve_cost_is_part_of_the_solve(self):
        # A held 100% at 10; target A=50%, B=50% with B ineligible. The A sale
        # and the cash-sleeve purchase both pay their own rates:
        #   after = v - fA (v - A') - fC (after - A'),  A' = after / 2
        #   ->  after = v (1 - fA) / (1 - fA/2 + fC/2)
        opens, closes = _frames({"A": [(10, 10)] * 4, "B": [(10, 10)] * 4}, 4)
        eligible = pd.DataFrame({"A": [True] * 4, "B": [True, False, False, False]}, index=D[:4])
        r = _run(opens, closes, _targets({0: {"A": 1.0}, 1: {"A": .5, "B": .5}}, ["A", "B"], 4),
                 ["A", "B"], cost_bps={"A": 15, "B": 15, CASH: 5}, rebalance_signal_dates=[D[0], D[1]],
                 eligible=eligible, pit_exit_policy="hold_through")
        v = r.ledger.loc[D[1], "nav"]                                 # A after its 15 bp entry
        fa, fc = .0015, .0005
        after = v * (1 - fa) / (1 - fa / 2 + fc / 2)
        f = r.fills[r.fills["Date"] == D[2]].set_index("Symbol")
        assert f.loc["A", "Notional"] == pytest.approx(v - after / 2, rel=1e-10)
        assert r.ledger.loc[D[2], "nav"] == pytest.approx(after, rel=1e-10)
        assert r.ledger.loc[D[2], "A_weight"] == pytest.approx(.5, rel=1e-10)


# ---------------------------------------------------------------------------
# 8. Zero NAV: an exhausted account
# ---------------------------------------------------------------------------

class TestExhaustedAccount:
    def test_zero_recovery_of_the_whole_book(self):
        opens, closes = _frames({"A": [(10, 10)] * 5}, 5)
        t = _targets({i: {"A": 1.0} for i in range(5)}, ["A"], 5)
        r = _run(opens, closes, t, ["A"], rebalance_signal_dates=[D[0], D[2], D[3]],
                 terminal_events={"A": TerminalEvent(D[2])})
        led = r.ledger
        assert led["nav"].tolist() == pytest.approx([1000, 1000, 0, 0, 0])
        assert led["return"].tolist() == pytest.approx([0, 0, -1, 0, 0])
        numeric = led.select_dtypes(include=[float, int]).to_numpy(dtype=float)
        assert np.isfinite(numeric).all()
        assert (led.loc[D[2]:, ["exposure_open_before", "exposure_open_after", "exposure_close",
                                "turnover", "cost", "unsettled_weight"]] == 0).all().all()
        assert not led.loc[D[3]:, "rebalanced"].any()
        assert r.fills[r.fills["Date"] > D[1]].empty
        ev = r.events[r.events["Event"] == "account_exhausted"]
        assert ev["Date"].tolist() == [D[2]]


# ---------------------------------------------------------------------------
# 11. Forced exits are logged in events, as documented
# ---------------------------------------------------------------------------

class TestForcedExitEvents:
    def test_forced_exit_is_an_event(self):
        opens, closes = _frames({"A": [(10, 10)] * 4, "B": [(10, 10)] * 4}, 4)
        eligible = pd.DataFrame({"A": [True, False, False, False], "B": [True] * 4}, index=D[:4])
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, ["A", "B"], 4), ["A", "B"],
                 rebalance_signal_dates=[D[0]], eligible=eligible, pit_exit_policy="force_exit")
        assert _risk_fills(r, 2)["Reason"].tolist() == ["pit_forced_exit"]
        ev = r.events[r.events["Event"] == "pit_forced_exit"]
        assert ev["Symbol"].tolist() == ["A"] and ev["Date"].tolist() == [D[2]]
        assert "shares=" in ev.iloc[0]["Detail"]


# ---------------------------------------------------------------------------
# New-mode scenario under gfv_aware: a forced exit of restricted shares waits
# ---------------------------------------------------------------------------

class TestGfvForcedExit:
    def test_restricted_forced_exit_is_deferred_to_the_free_date(self):
        n = 6
        opens, closes = _frames({"A": [(10, 10)] * n}, n)
        eligible = pd.DataFrame({"A": [True] + [False] * (n - 1)}, index=D[:n])
        r = _run(opens, closes, _targets({0: {"A": 1.0}}, ["A"], n), ["A"],
                 settlement="gfv_aware", rebalance_signal_dates=[D[0]],
                 eligible=eligible, pit_exit_policy="force_exit")
        # 01-09: 100 A bought with proceeds settling 01-12 (restricted).
        assert _risk_fills(r, 1).set_index("Symbol").loc["A", "RestrictedUntil"] == D[4]
        # 01-10 and 01-11: the forced exit is due but would be a good-faith violation.
        assert _risk_fills(r, 2).empty and _risk_fills(r, 3).empty
        deferred = r.events[r.events["Event"] == "forced_exit_deferred"]
        assert deferred["Date"].tolist() == [D[2], D[3]]
        assert all("restricted" in d for d in deferred["Detail"])
        # 01-12: free -> sold in full; the proceeds settle three sessions later.
        sell = _risk_fills(r, 4).set_index("Symbol").loc["A"]
        assert sell["Reason"] == "pit_forced_exit" and sell["Shares"] == pytest.approx(100)
        assert r.ledger.loc[D[4], "A_shares"] == 0.0
        assert r.ledger.loc[D[4], "unsettled"] == pytest.approx(1000)


# ===========================================================================
# PR #574 round-2 review (zachisit/july-backtester#574)
# ===========================================================================

# ---------------------------------------------------------------------------
# R2-2. gfv restrictions and settlement funding inside the constrained solve
# ---------------------------------------------------------------------------

class TestRestrictedAllocationInTheSolve:
    """Flat A, B (and C) at $10, CASH at $1, $1,000, gfv_aware, 3-session lag.
    01-09: A = 50% (bought with CASH proceeds settling 01-12, so restricted).
    01-10: A = 0%, B = 25%. A cannot be sold before 01-12; B is attainable by
    selling CASH, and those proceeds fund B as a restricted purchase."""

    SYMS = ["A", "B", "C"]
    N = 6

    def _run(self, second, fee=0.0):
        p = {s: [(10, 10)] * self.N for s in self.SYMS}
        opens, closes = _frames(p, self.N)
        t = _targets({0: {"A": .5}, 1: second}, self.SYMS, self.N)
        return _run(opens, closes, t, self.SYMS, settlement="gfv_aware",
                    rebalance_signal_dates=[D[0], D[1]],
                    cost_bps={"A": fee, "B": fee, "C": fee})

    def test_restricted_floor_and_cash_funded_buy(self):
        r = self._run({"B": .25})
        row = r.ledger.loc[D[2]]
        assert row["A_value"] == pytest.approx(500, rel=1e-12)
        assert row["B_value"] == pytest.approx(250, rel=1e-12)
        assert row[f"{CASH}_value"] == pytest.approx(250, rel=1e-12)
        assert row["nav"] == pytest.approx(1000, rel=1e-12) and row["unsettled"] == pytest.approx(0, abs=1e-9)
        f = r.fills[r.fills["Date"] == D[2]].set_index("Symbol")
        assert "A" not in f.index                                   # restricted: never sold
        assert f.loc[CASH, "Side"] == "SELL" and f.loc[CASH, "Notional"] == pytest.approx(250, rel=1e-12)
        assert f.loc["B", "Side"] == "BUY" and f.loc["B", "Shares"] == pytest.approx(25, rel=1e-12)
        # B was paid with the CASH sale's receivable -> restricted until it settles.
        assert f.loc["B", "UnsettledFunding"] == pytest.approx(250, rel=1e-12)
        assert f.loc["B", "RestrictedUntil"] == D[5]

    def test_restricted_floor_with_15bp_fees(self):
        r = self._run({"B": .25}, fee=15)
        f = .0015
        n1 = 1000 / (1 + f / 2)                  # 01-09: N = 1000 - f * N/2
        a = n1 / 2                               # A bought 01-09, restricted
        n2 = n1 / (1 + f / 4)                    # 01-10: N = n1 - f * N/4 (only B trades, CASH free)
        b = n2 / 4
        cash = n1 / 2 - b * (1 + f)              # CASH sold to fund B and its fee
        assert a == pytest.approx(499.625281, abs=1e-6)
        row = r.ledger.loc[D[2]]
        assert row["A_value"] == pytest.approx(a, rel=1e-12)
        assert row["B_value"] == pytest.approx(b, rel=1e-12)
        assert row[f"{CASH}_value"] == pytest.approx(cash, rel=1e-12)
        assert row["nav"] == pytest.approx(n2, rel=1e-12)
        assert row["B_weight"] == pytest.approx(.25, rel=1e-10)
        assert row["cost"] == pytest.approx(f * b, rel=1e-12)

    def test_funding_limit_is_shared_proportionally(self):
        # 01-10: B = C = 30% while A (50%) stays restricted. Only the $500 of
        # CASH can fund them, so each gets half ($250), not B $300 / C $200.
        r = self._run({"B": .3, "C": .3})
        row = r.ledger.loc[D[2]]
        assert row["A_value"] == pytest.approx(500, rel=1e-12)
        assert row["B_value"] == pytest.approx(250, rel=1e-12)
        assert row["C_value"] == pytest.approx(250, rel=1e-12)
        assert row[f"{CASH}_value"] == pytest.approx(0, abs=1e-9)


# ---------------------------------------------------------------------------
# R2-3. The post-cost solve converges (or raises), at any accepted fee
# ---------------------------------------------------------------------------

class TestSolverConvergence:
    def _run(self, **kw):
        opens, closes = _frames({"A": [(10, 10)] * 3, "B": [(10, 10)] * 3}, 3)
        return _run(opens, closes, _targets({0: {"A": .9, "B": .1}}, ["A", "B"], 3), ["A", "B"],
                    rebalance_signal_dates=[D[0]], cost_bps={"A": 9900, "B": 9900}, **kw)

    def test_9900_bps_reaches_the_exact_fixed_point(self):
        r = self._run()
        nav = 1000 / 1.99                        # N = 1000 - 0.99 N
        assert nav == pytest.approx(502.512562814, abs=1e-9)
        row = r.ledger.loc[D[1]]
        assert row["nav"] == pytest.approx(nav, rel=1e-12)
        assert row["A_weight"] == pytest.approx(.9, rel=1e-12)
        assert row["B_weight"] == pytest.approx(.1, rel=1e-12)
        f = _risk_fills(r, 1).set_index("Symbol")
        assert f.loc["A", "Notional"] == pytest.approx(.9 * nav, rel=1e-12)
        assert f.loc["B", "Notional"] == pytest.approx(.1 * nav, rel=1e-12)

    def test_unconverged_solve_raises(self, monkeypatch):
        import helpers.target_weight_portfolio as twp
        monkeypatch.setattr(twp, "_SOLVE_RTOL", -1.0)       # nothing can satisfy it
        with pytest.raises(twp.SolverConvergenceError):
            self._run()


# ---------------------------------------------------------------------------
# Round-3 follow-ups: bisection overflow and the settled_only sparse-schedule caveat
# ---------------------------------------------------------------------------

class TestRound3FollowUps:
    def test_bisection_midpoint_does_not_overflow_near_float_max(self):
        import helpers.target_weight_portfolio as twp
        before = 1e308
        n = twp._solve_post_cost_nav(lambda x: before - 0.0015 * x - x, before)
        assert n == pytest.approx(before / 1.0015, rel=1e-12)   # ~9.98502e307

    def test_large_capital_engine_run_converges(self):
        opens, closes = _frames({"A": [(10, 10)] * 3}, 3)
        r = _run(opens, closes, _targets({0: {"A": 1.0}}, ["A"], 3), ["A"],
                 rebalance_signal_dates=[D[0]], cost_bps={"A": 15}, initial_capital=1e308)
        assert r.ledger.loc[D[1], "nav"] == pytest.approx(1e308 / 1.0015, rel=1e-12)

    def _sparse(self, settlement):
        opens, closes = _frames({"A": [(10, 10)] * 10}, 10)
        t = _targets({i: {"A": 1.0} for i in range(10)}, ["A"], 10)
        return _run(opens, closes, t, ["A"], settlement=settlement,
                    rebalance_signal_dates=[D[0], D[5]])     # Mon 01-08 and Mon 01-15

    def test_settled_only_sparse_schedule_never_invests(self):
        """Documented caveat: scheduled orders are not retried when cash settles,
        so a sparse settled_only schedule can stay uninvested indefinitely."""
        r = self._sparse("settled_only")
        assert _risk_fills(r).empty
        assert (r.ledger["A_weight"] == 0).all()

    @pytest.mark.parametrize("mode", ["immediate", "gfv_aware"])
    def test_other_modes_invest_on_the_first_scheduled_open(self, mode):
        r = self._sparse(mode)
        f = _risk_fills(r, 1)
        assert list(f["Symbol"]) == ["A"]
        assert f["Notional"].iloc[0] == pytest.approx(1000.0, rel=1e-12)
