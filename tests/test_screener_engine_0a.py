"""Phase 0A engine fixtures (zachisit/july-backtester-private-strategies-2#2).

Synthetic data, hand-computed expectations. Each class covers one item:

* explicit rebalance calendar with lagged (next-open) execution
* full equal-weight rebalance that resizes retained positions
* notional costs (15 bp/side) on resizes and sleeve trades, no per-share commission
* active + benchmark sleeve netting
* PIT hold-through vs forced exit, and buys gated by membership
* missing prices and the terminal-event hook
* identity-safe loading (parquet, merged provider, PIT aliases)
* the parquet delisting adapter
* scale: hundreds of symbols that list and end mid-run
"""
import os
import sys

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from helpers.target_weight_portfolio import (  # noqa: E402
    MissingTerminalEvent, TerminalEvent, active_plus_sleeve_weights, simulate_target_weights,
)

CASH = "CASH"
F = 0.0015  # 15 bp per side
D = pd.bdate_range("2024-01-08", periods=8)  # Mon 2024-01-08 .. Wed 2024-01-17


def _frames(prices: dict, n: int):
    """``{sym: [(open, close), ...]}`` -> (opens, closes), plus a CASH column at 1.0."""
    idx = D[:n]
    opens = pd.DataFrame({s: [p[0] for p in v] for s, v in prices.items()}, index=idx, dtype=float)
    closes = pd.DataFrame({s: [p[1] for p in v] for s, v in prices.items()}, index=idx, dtype=float)
    opens[CASH] = 1.0
    closes[CASH] = 1.0
    return opens, closes


def _targets(rows: dict, symbols, n: int):
    """``{session_pos: {sym: w}}``; unspecified rows are all zero."""
    t = pd.DataFrame(0.0, index=D[:n], columns=list(symbols))
    for pos, w in rows.items():
        for s, v in w.items():
            t.iloc[pos, t.columns.get_loc(s)] = v
    return t


def _run(opens, closes, targets, symbols, **kw):
    kw.setdefault("settlement", "immediate")
    kw.setdefault("initial_capital", 1000.0)
    return simulate_target_weights(opens, closes, targets, list(symbols), CASH, **kw)


def _fills_on(result, pos):
    f = result.fills
    return f[f["Date"] == D[pos]]


def _risk_fills_on(result, pos):
    f = _fills_on(result, pos)
    return f[f["Symbol"] != CASH]


# ---------------------------------------------------------------------------
# 1 + 2. Explicit schedule, lagged execution, retained positions resized
# ---------------------------------------------------------------------------

class TestScheduleAndEqualWeightResize:
    SYMS = ["A", "B", "C"]
    PRICES = {
        "A": [(10, 10), (10, 10), (11, 12), (12, 12), (12, 12), (12, 12)],
        "B": [(10, 10), (10, 10), (10, 10), (10, 8), (8, 8), (8, 8)],
        "C": [(10, 10)] * 6,
    }
    # d1 and d3 are decision closes. d2 and d4/d5 carry other targets that an
    # explicit calendar must ignore.
    ROWS = {1: {"A": .5, "B": .5}, 2: {"C": 1.0},
            3: {"A": 1 / 3, "B": 1 / 3, "C": 1 / 3}, 4: {"A": 1.0}, 5: {"A": 1.0}}

    def _result(self, **kw):
        opens, closes = _frames(self.PRICES, 6)
        return _run(opens, closes, _targets(self.ROWS, self.SYMS, 6), self.SYMS,
                    rebalance_signal_dates=[D[1], D[3]], **kw)

    def test_trades_only_at_the_open_after_each_decision_close(self):
        r = self._result()
        assert _risk_fills_on(r, 1).empty, "the decision session itself must not trade"
        assert _risk_fills_on(r, 3).empty and _risk_fills_on(r, 5).empty
        traded = sorted(set(r.fills.loc[r.fills["Symbol"] != CASH, "Date"]))
        assert traded == [D[2], D[4]]
        assert list(r.ledger["rebalanced"]) == [True, False, True, False, True, False]

    def test_fills_at_next_open_price(self):
        r = self._result()
        f = _risk_fills_on(r, 2).set_index("Symbol")
        # A filled at the d2 OPEN (11), not the d1 close (10) or d2 close (12).
        assert f.loc["A", "Price"] == 11.0
        assert f.loc["A", "Shares"] == pytest.approx(500 / 11, rel=1e-12)
        assert f.loc["B", "Shares"] == pytest.approx(50.0, rel=1e-12)

    def test_retained_positions_are_resized_to_equal_weight(self):
        r = self._result()
        # d4 open: A = 500/11 sh x 12, B = 50 x 8, C = 0.
        a_val, b_val = 500 / 11 * 12, 50 * 8
        nav = a_val + b_val
        third = nav / 3
        f = _risk_fills_on(r, 4).set_index("Symbol")
        assert f.loc["A", "Side"] == "SELL" and f.loc["A", "Notional"] == pytest.approx(a_val - third)
        assert f.loc["B", "Side"] == "SELL" and f.loc["B", "Notional"] == pytest.approx(b_val - third)
        assert f.loc["C", "Side"] == "BUY" and f.loc["C", "Notional"] == pytest.approx(third)
        row = r.ledger.loc[D[4]]
        assert row["A_shares"] == pytest.approx(third / 12)
        assert row["B_shares"] == pytest.approx(third / 8)
        assert row["C_shares"] == pytest.approx(third / 10)
        assert r.ledger.loc[D[5], "nav"] == pytest.approx(nav)

    def test_without_the_schedule_the_band_engine_trades_off_calendar(self):
        """Contrast: the default band rule acts on the d2 row (C 100%) at d3."""
        opens, closes = _frames(self.PRICES, 6)
        r = _run(opens, closes, _targets(self.ROWS, self.SYMS, 6), self.SYMS)
        assert not _risk_fills_on(r, 3).empty

    def test_non_session_signal_date_snaps_to_prior_close(self):
        opens, closes = _frames(self.PRICES, 6)
        sat = D[1] + pd.Timedelta(days=4)  # Sat 2024-01-13 -> Fri 2024-01-12 = D[4]
        assert D[4] == pd.Timestamp("2024-01-12")
        r = _run(opens, closes, _targets({4: {"C": 1.0}}, self.SYMS, 6), self.SYMS,
                 rebalance_signal_dates=[sat])
        assert sorted(set(r.fills.loc[r.fills["Symbol"] != CASH, "Date"])) == [D[5]]

    def test_bad_schedules_raise(self):
        opens, closes = _frames(self.PRICES, 6)
        t = _targets({}, self.SYMS, 6)
        for bad in ([], "2024-01-09", [None]):
            with pytest.raises(ValueError):
                _run(opens, closes, t, self.SYMS, rebalance_signal_dates=bad)


# ---------------------------------------------------------------------------
# 5. Notional costs: 15 bp per side, on resizes, no per-share commission
# ---------------------------------------------------------------------------

class TestNotionalCosts:
    def _result(self, price=10.0):
        p = {"A": [(price, price)] * 3, "B": [(price, price)] * 3}
        opens, closes = _frames(p, 3)
        rows = {0: {"A": 1.0}, 1: {"A": .5, "B": .5}}
        return _run(opens, closes, _targets(rows, ["A", "B"], 3), ["A", "B"],
                    cost_bps={"A": 15, "B": 15}, rebalance_signal_dates=[D[0], D[1]])

    def test_initial_buy_costs_15bp_of_notional(self):
        r = self._result()
        v = 1000 / (1 + F)              # after = 1000 - F * after
        assert r.ledger.loc[D[1], "cost"] == pytest.approx(1000 - v, rel=1e-10)
        a = _risk_fills_on(r, 1).set_index("Symbol").loc["A"]
        assert a["Notional"] == pytest.approx(v, rel=1e-10)
        assert a["Cost"] == pytest.approx(F * v, rel=1e-10)

    def test_resize_of_retained_position_costs_15bp_both_legs(self):
        r = self._result()
        v = 1000 / (1 + F)
        # 100% A -> 50/50: after = V(1 - F); sell A 0.5V(1+F), buy B 0.5V(1-F),
        # traded notional V, cost F*V.
        f = _risk_fills_on(r, 2).set_index("Symbol")
        assert f.loc["A", "Side"] == "SELL"
        assert f.loc["A", "Notional"] == pytest.approx(.5 * v * (1 + F), rel=1e-10)
        assert f.loc["B", "Notional"] == pytest.approx(.5 * v * (1 - F), rel=1e-10)
        assert r.ledger.loc[D[2], "cost"] == pytest.approx(F * v, rel=1e-10)
        assert r.ledger.loc[D[2], "cost"] == pytest.approx(F * f["Notional"].sum(), rel=1e-10)
        assert r.ledger.loc[D[2], "nav"] == pytest.approx(v * (1 - F), rel=1e-10)

    def test_cost_does_not_depend_on_share_count(self):
        """A per-share commission would cost 100x less at a 100x price."""
        cheap, dear = self._result(10.0), self._result(1000.0)
        np.testing.assert_allclose(cheap.ledger["cost"], dear.ledger["cost"], rtol=1e-12)
        np.testing.assert_allclose(cheap.ledger["nav"], dear.ledger["nav"], rtol=1e-12)


# ---------------------------------------------------------------------------
# 4. Active slots + benchmark sleeve, netted
# ---------------------------------------------------------------------------

class TestSleeveNetting:
    def test_helper_hand_values(self):
        w = active_plus_sleeve_weights(["A"], ["A", "B", "C", "D"], slot_weight=.5, n_slots=2)
        assert w == pytest.approx({"A": .625, "B": .125, "C": .125, "D": .125})
        full = active_plus_sleeve_weights([f"S{i}" for i in range(10)], ["X", "Y"])
        assert full == pytest.approx({f"S{i}": .1 for i in range(10)})   # no sleeve left
        seven = active_plus_sleeve_weights([f"S{i}" for i in range(7)], ["S0", "X", "Y"])
        assert seven["S0"] == pytest.approx(.1 + .3 / 3) and seven["X"] == pytest.approx(.1)
        assert sum(seven.values()) == pytest.approx(1.0)
        with pytest.raises(ValueError):
            active_plus_sleeve_weights(["A", "B", "C"], [], n_slots=2)

    def test_engine_trades_only_the_net_change(self):
        syms = ["A", "B", "C", "D"]
        opens, closes = _frames({s: [(10, 10)] * 5 for s in syms}, 5)
        w1 = active_plus_sleeve_weights(["A"], syms, slot_weight=.5, n_slots=2)
        w2 = active_plus_sleeve_weights(["B"], syms, slot_weight=.5, n_slots=2)
        r = _run(opens, closes, _targets({0: w1, 1: w1, 2: w2, 3: w2, 4: w2}, syms, 5), syms,
                 cost_bps={s: 15 for s in syms}, rebalance_signal_dates=[D[0], D[2]])
        v = 1000 / (1 + F)
        # Second rebalance: a = V - F(|.125a-.625V| + |.625a-.125V| + 2 x .125|a-V|)
        #                    = V(1 - .75F) / (1 + .25F)
        a = v * (1 - .75 * F) / (1 + .25 * F)
        f = _risk_fills_on(r, 3)
        by = f.groupby("Symbol")
        assert by.size().to_dict() == {"A": 1, "B": 1, "C": 1, "D": 1}  # one net fill each
        fa, fb = f.set_index("Symbol").loc["A"], f.set_index("Symbol").loc["B"]
        assert fa["Side"] == "SELL" and fa["Notional"] == pytest.approx(.625 * v - .125 * a, rel=1e-9)
        assert fb["Side"] == "BUY" and fb["Notional"] == pytest.approx(.625 * a - .125 * v, rel=1e-9)
        # 5. sleeve trades pay the same 15 bp per side
        assert r.ledger.loc[D[3], "cost"] == pytest.approx(F * f["Notional"].sum(), rel=1e-9)
        assert r.ledger.loc[D[3], "cost"] == pytest.approx(v - a, rel=1e-9)
        assert r.ledger.loc[D[3], "A_weight"] == pytest.approx(.125, rel=1e-6)
        assert r.ledger.loc[D[3], "B_weight"] == pytest.approx(.625, rel=1e-6)


# ---------------------------------------------------------------------------
# 3. PIT eligibility: hold-through vs forced exit; buys gated
# ---------------------------------------------------------------------------

class TestPitExitPolicy:
    SYMS = ["A", "B"]
    PRICES = {"A": [(10, 10)] * 3 + [(9, 9), (9, 9), (8, 8), (8, 8)], "B": [(10, 10)] * 7}

    def _result(self, policy, later=None):
        opens, closes = _frames(self.PRICES, 7)
        first = {"A": .5, "B": .5}
        later = later or {"A": 0.0, "B": .5}
        rows = {i: first for i in range(4)} | {i: later for i in range(4, 7)}
        eligible = pd.DataFrame({"A": [True, True] + [False] * 5, "B": [True] * 7}, index=D[:7])
        return _run(opens, closes, _targets(rows, self.SYMS, 7), self.SYMS,
                    rebalance_signal_dates=[D[0], D[4]], eligible=eligible, pit_exit_policy=policy)

    def test_force_exit_sells_at_next_open_off_schedule(self):
        r = self._result("force_exit")
        f = _risk_fills_on(r, 3)
        assert list(f["Symbol"]) == ["A"] and f.iloc[0]["Reason"] == "pit_forced_exit"
        assert f.iloc[0]["Shares"] == pytest.approx(50) and f.iloc[0]["Price"] == 9.0
        assert r.ledger.loc[D[3], "A_shares"] == 0.0
        # d5: 450 cash sleeve + 500 B -> B to 50% of 950.
        assert r.ledger.loc[D[6], "nav"] == pytest.approx(950.0)
        assert r.ledger.loc[D[5], "B_value"] == pytest.approx(475.0)

    def test_hold_through_keeps_the_name_until_the_next_rebalance(self):
        r = self._result("hold_through")
        assert _risk_fills_on(r, 3).empty and _risk_fills_on(r, 4).empty
        assert r.ledger.loc[D[4], "A_shares"] == pytest.approx(50)
        f = _risk_fills_on(r, 5).set_index("Symbol")
        assert f.loc["A", "Price"] == 8.0 and f.loc["A", "Notional"] == pytest.approx(400)
        assert f.loc["A", "Reason"] == "rebalance"
        assert r.ledger.loc[D[6], "nav"] == pytest.approx(900.0)

    def test_hold_through_never_tops_up_a_non_member(self):
        r = self._result("hold_through", later={"A": .5, "B": .5})
        # d5 open: A 400, B 500 (NAV 900). A target 450 is capped at the 400 held.
        assert _risk_fills_on(r, 5)["Symbol"].tolist() == ["B"]
        assert r.ledger.loc[D[5], "A_value"] == pytest.approx(400)
        assert r.ledger.loc[D[5], "B_value"] == pytest.approx(450)
        assert r.ledger.loc[D[5], f"{CASH}_value"] == pytest.approx(50)
        ev = r.events[r.events["Event"] == "buy_blocked_ineligible"]
        assert ev["Symbol"].tolist() == ["A"] and ev["Date"].tolist() == [D[5]]

    def test_new_buy_of_non_member_is_refused_and_stays_in_cash(self):
        opens, closes = _frames({"A": [(10, 10)] * 3, "B": [(10, 10)] * 3}, 3)
        eligible = pd.DataFrame({"A": [True] * 3, "B": [False] * 3}, index=D[:3])
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, ["A", "B"], 3), ["A", "B"],
                 rebalance_signal_dates=[D[0]], eligible=eligible, pit_exit_policy="force_exit")
        assert r.ledger.loc[D[1], "B_shares"] == 0.0
        assert r.ledger.loc[D[1], f"{CASH}_value"] == pytest.approx(500)

    def test_configuration_errors(self):
        opens, closes = _frames(self.PRICES, 7)
        t = _targets({}, self.SYMS, 7)
        eligible = pd.DataFrame(True, index=D[:7], columns=self.SYMS)
        with pytest.raises(ValueError, match="pit_exit_policy"):
            _run(opens, closes, t, self.SYMS, rebalance_signal_dates=[D[0]], eligible=eligible)
        with pytest.raises(ValueError, match="needs eligible"):
            _run(opens, closes, t, self.SYMS, pit_exit_policy="force_exit")
        with pytest.raises(ValueError, match="rebalance_signal_dates"):
            _run(opens, closes, t, self.SYMS, eligible=eligible, pit_exit_policy="force_exit")


# ---------------------------------------------------------------------------
# Missing prices and terminal events (6.)
# ---------------------------------------------------------------------------

NAN = float("nan")


class TestTerminalEvents:
    SYMS = ["A", "B"]

    def _frames(self):
        # A's data ends after d2 (close 11). B trades throughout at 20.
        p = {"A": [(10, 10), (10, 10), (10, 11), (NAN, NAN), (NAN, NAN), (NAN, NAN)],
             "B": [(20, 20)] * 6}
        return _frames(p, 6)

    def _run(self, **kw):
        opens, closes = self._frames()
        return _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, self.SYMS, 6), self.SYMS,
                    rebalance_signal_dates=[D[0]], allow_missing_prices=True, **kw)

    def test_data_ending_without_an_event_raises(self):
        with pytest.raises(MissingTerminalEvent, match="A"):
            self._run()

    def test_cash_consideration(self):
        r = self._run(terminal_events={"A": TerminalEvent(D[4], cash_per_share=12.0)})
        # d3: A held, no bar -> marked at its last close 11: 50*11 + 25*20.
        assert r.ledger.loc[D[3], "nav"] == pytest.approx(1050)
        # d4 open: 50 x 12 cash, parked in the cash sleeve.
        row = r.ledger.loc[D[4]]
        assert row["A_shares"] == 0.0 and row[f"{CASH}_value"] == pytest.approx(600)
        assert row["nav"] == pytest.approx(1100)
        assert r.events["Event"].tolist() == ["terminal_settlement"]
        assert r.fills.loc[r.fills["Symbol"] == "A", "Side"].tolist() == ["BUY"]  # no sale fill

    def test_stock_plus_cash_into_successor(self):
        ev = TerminalEvent(D[3], cash_per_share=2.0, successor="B", ratio=.5, note="merger")
        r = self._run(terminal_events={"A": ev})
        row = r.ledger.loc[D[3]]
        assert row["B_shares"] == pytest.approx(25 + 50 * .5)
        assert row[f"{CASH}_value"] == pytest.approx(100)
        assert row["nav"] == pytest.approx(50 * 20 + 100)

    def test_bankruptcy_with_no_recovery(self):
        r = self._run(terminal_events={"A": TerminalEvent(D[3])})
        assert r.ledger.loc[D[3], "nav"] == pytest.approx(500)

    def test_terminated_security_cannot_be_bought_again(self):
        p = {"A": [(10, 10)] * 5, "B": [(20, 20)] * 5}
        opens, closes = _frames(p, 5)
        rows = {0: {"A": .5, "B": .5}, 2: {"A": .5, "B": .5}}
        r = _run(opens, closes, _targets(rows, self.SYMS, 5), self.SYMS,
                 rebalance_signal_dates=[D[0], D[2]],
                 terminal_events={"A": TerminalEvent(D[2], cash_per_share=10.0)})
        assert r.ledger.loc[D[3], "A_shares"] == 0.0
        assert "buy_blocked_terminated" in r.events["Event"].tolist()

    def test_gap_is_carried_not_settled(self):
        p = {"A": [(10, 10), (10, 10), (10, 11), (NAN, NAN), (12, 12), (12, 12)], "B": [(20, 20)] * 6}
        opens, closes = _frames(p, 6)
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, self.SYMS, 6), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)
        assert r.ledger.loc[D[3], "A_value"] == pytest.approx(50 * 11)
        assert r.ledger.loc[D[4], "A_value"] == pytest.approx(50 * 12)

    def test_unpriced_name_is_not_bought(self):
        p = {"A": [(NAN, NAN), (NAN, NAN), (10, 10)], "B": [(20, 20)] * 3}
        opens, closes = _frames(p, 3)
        r = _run(opens, closes, _targets({0: {"A": .5, "B": .5}}, self.SYMS, 3), self.SYMS,
                 rebalance_signal_dates=[D[0]], allow_missing_prices=True)
        assert r.ledger.loc[D[1], "A_shares"] == 0.0
        assert r.ledger.loc[D[1], f"{CASH}_value"] == pytest.approx(500)
        assert r.events["Event"].tolist() == ["trade_blocked_no_price"]

    def test_event_validation(self):
        with pytest.raises(ValueError, match="successor"):
            self._run(terminal_events={"A": TerminalEvent(D[3], successor="ZZZ", ratio=1.0)})
        with pytest.raises(ValueError, match="successor with ratio"):
            self._run(terminal_events={"A": TerminalEvent(D[3], ratio=1.0)})

    def test_missing_prices_need_the_flag(self):
        opens, closes = self._frames()
        with pytest.raises(ValueError, match="finite and positive"):
            _run(opens, closes, _targets({}, self.SYMS, 6), self.SYMS, rebalance_signal_dates=[D[0]])


# ---------------------------------------------------------------------------
# Scale: hundreds of names listing and ending mid-run
# ---------------------------------------------------------------------------

def _scale_run(n_sym, n_ses, seed=7):
    """Synthetic universe: ~20% list late, ~20% end early (each with a cash
    terminal event at its last close), quarterly 7-active + sleeve targets."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2019-01-02", periods=n_ses)
    syms = [f"S{i:03d}" for i in range(n_sym)]
    close = 50 * np.exp(np.cumsum(rng.normal(0, .02, (n_ses, n_sym)), axis=0))
    open_ = close * np.exp(rng.normal(0, .005, (n_ses, n_sym)))
    start = np.where(rng.random(n_sym) < .2, rng.integers(0, n_ses // 2, n_sym), 0)
    end = np.where(rng.random(n_sym) < .2, rng.integers(n_ses // 2, n_ses - 5, n_sym), n_ses - 1)
    for j in range(n_sym):
        for arr in (close, open_):
            arr[:start[j], j] = np.nan
            arr[end[j] + 1:, j] = np.nan
    op = pd.DataFrame(open_, index=dates, columns=syms)
    cl = pd.DataFrame(close, index=dates, columns=syms)
    op[CASH] = cl[CASH] = 1.0
    listed = cl.notna() & cl.shift(-1).notna()
    member = listed[syms] & pd.DataFrame(rng.random((n_ses, n_sym)) > .02, index=dates, columns=syms)
    signals = list(dates[::63][1:])
    t = pd.DataFrame(0.0, index=dates, columns=syms)
    for d in signals:
        elig = [s for s in syms if member.at[d, s]]
        w = active_plus_sleeve_weights(list(rng.choice(elig, 7, replace=False)), elig)
        t.loc[d, list(w)] = list(w.values())
    t = t.loc[t.index.isin(signals)].reindex(dates).ffill().fillna(0.0)
    events = {s: TerminalEvent(dates[end[j] + 1], cash_per_share=float(close[end[j], j]))
              for j, s in enumerate(syms) if end[j] < n_ses - 1}
    return dates, syms, op, cl, t, member, signals, events


def _check_scale(policy, dates, syms, op, cl, t, member, signals, events,
                 settlement="immediate", bps=15.0, lag=3):
    fee = bps / 10000
    kw = {}
    if settlement != "immediate":
        # Hand-made T+lag calendar on the input sessions (no exchange calendar).
        full = dates.append(pd.bdate_range(dates[-1] + pd.offsets.BDay(), periods=lag + 1))
        kw["settle_map"] = {full[i]: full[i + lag] for i in range(len(dates))}
    r = simulate_target_weights(op, cl, t, syms, CASH, cost_bps={s: bps for s in syms},
                                settlement=settlement, initial_capital=1e6,
                                rebalance_signal_dates=signals, eligible=member,
                                pit_exit_policy=policy, allow_missing_prices=True,
                                terminal_events=events, **kw)
    led = r.ledger
    assert np.isfinite(r.nav).all() and (r.nav > 0).all()
    # Allowed trade dates come from the INPUTS only (PR #574 audit: never
    # from the fills being checked): the open after each decision close and
    # terminal-event dates; a forced exit is checked per sold symbol below.
    sched = {dates[dates.get_loc(d) + 1] for d in signals}
    allowed = sched | {dates[dates.searchsorted(ev.date)] for ev in events.values()}
    risk = r.fills[r.fills["Symbol"] != CASH]
    forced = risk[risk["Reason"] == "pit_forced_exit"]
    if policy == "force_exit":
        # Round-2 review: each forced sale's OWN symbol was not a member at
        # the decision close before it (not merely "some symbol was not").
        for d, s, side in zip(forced["Date"], forced["Symbol"], forced["Side"]):
            i = dates.get_loc(d)
            assert side == "SELL" and i > 0 and not member.iloc[i - 1][s], (d, s)
        assert set(risk.loc[risk["Reason"] != "pit_forced_exit", "Date"]) <= allowed
    else:
        assert forced.empty and set(risk["Date"]) <= allowed
        assert (risk["Reason"] == "rebalance").all()
    assert set(risk.loc[risk["Reason"] == "rebalance", "Date"]) <= sched
    # Accounting: shares per symbol are exactly the signed fills, except a
    # terminated symbol drops to zero at its event (cash consideration only).
    signed = risk.assign(q=np.where(risk["Side"] == "BUY", risk["Shares"], -risk["Shares"]))
    flows = signed.pivot_table(index="Date", columns="Symbol", values="q", aggfunc="sum")
    flows = flows.reindex(index=dates, columns=syms).fillna(0.0)
    held = flows.cumsum()                       # before any terminal settlement
    expected = held.copy()
    for s, ev in events.items():
        expected.loc[expected.index >= ev.date, s] = 0.0
    shares = led[[f"{s}_shares" for s in syms]].set_axis(syms, axis=1)
    np.testing.assert_allclose(shares.to_numpy(), expected.to_numpy(), rtol=1e-9, atol=1e-6)
    # Cash, rebuilt independently (round-2 review): capital + every fill's
    # NetCash + each terminal event's consideration (shares held the session
    # before x cash_per_share) must equal the ledger's settled cash plus
    # receivables, every session. A wrong terminal credit cannot balance out.
    terminal = pd.Series(0.0, index=dates)
    for s, ev in events.items():
        pos = dates.searchsorted(ev.date)
        if pos < len(dates):
            terminal.iloc[pos] += held[s].iloc[pos - 1] * ev.cash_per_share
    net = r.fills.groupby("Date")["NetCash"].sum().reindex(dates).fillna(0.0)
    rebuilt = 1e6 + (net + terminal).cumsum()
    np.testing.assert_allclose((led["cash"] + led["unsettled"]).to_numpy(), rebuilt.to_numpy(),
                               rtol=0, atol=1e-6)
    # Costs: the ledger's cost column is exactly the fills' fee (CASH costs 0).
    assert led["cost"].sum() == pytest.approx(r.fills["Cost"].sum(), rel=1e-12)
    assert r.fills.loc[r.fills["Symbol"] != CASH, "Cost"].to_numpy() == pytest.approx(
        fee * risk["Notional"].to_numpy(), rel=1e-12)
    # NAV identity at every close.
    vals = led[[f"{s}_value" for s in syms + [CASH]]].sum(axis=1)
    np.testing.assert_allclose(led["nav"], vals + led["cash"] + led["unsettled"], rtol=1e-12)
    # Every PIT exit and terminal settlement is an event.
    assert (r.events["Event"] == "terminal_settlement").sum() == len(events)
    assert (r.events["Event"] == "pit_forced_exit").sum() == len(forced)
    if settlement == "gfv_aware":
        # No share is sold while restricted: a sale never exceeds the shares
        # held minus the restricted lots still locked on that date.
        lots = r.restrictions
        for d, s, n in zip(risk.loc[risk["Side"] == "SELL", "Date"],
                           risk.loc[risk["Side"] == "SELL", "Symbol"],
                           risk.loc[risk["Side"] == "SELL", "Shares"]):
            i = dates.get_loc(d)
            mine = lots[(lots["Symbol"] == s) & (lots["Date"] < d) & (lots["FreeDate"] > d)]
            assert n <= held[s].iloc[i - 1] - mine["Shares"].sum() + 1e-6, (d, s)
        assert not r.restrictions.empty
    # Allocation (round-2 review #2, #3): at every scheduled open each
    # tradable risk name holds its goal, clip(w x N, restricted floor, cap),
    # N = post-open NAV; a forced exit's goal is its floor, a non-member is
    # capped at its holding. Sales reach the goal exactly; purchases all reach
    # the same fraction of their gap (one funding factor), and a factor below
    # 1 only when no funding is left idle (cash sleeve, cash, receivables ~ 0).
    prior = cl.ffill().shift(1)
    mark = op.where(op.notna(), prior)
    lots = r.restrictions
    factors = []
    for d in signals:
        i = dates.get_loc(d) + 1
        row, prev = led.iloc[i], led.iloc[i - 1]
        q = row[[f"{s}_shares" for s in syms + [CASH]]].to_numpy()
        m = mark.iloc[i][syms + [CASH]].fillna(0.0).to_numpy()
        post = float((q * m).sum()) + row["cash"] + row["unsettled"]
        f_open = []
        for j, s in enumerate(syms):
            if not np.isfinite(op.iat[i, j]) or (s in events and events[s].date <= dates[i]):
                continue
            px = op.iat[i, j]
            was, now = prev[f"{s}_shares"] * px, q[j] * px
            locked = lots[(lots["Symbol"] == s) & (lots["Date"] < dates[i])
                          & (lots["FreeDate"] > dates[i])]["Shares"].sum()
            floor = min(locked, prev[f"{s}_shares"]) * px
            goal = 0.0 if (policy == "force_exit" and not member.at[d, s]) else t.at[d, s] * post
            if not member.at[d, s]:
                goal = min(goal, was)
            goal = max(goal, floor)
            if goal <= was + 1e-9 * post:
                assert now == pytest.approx(goal, rel=1e-7, abs=1e-6), (d, s, "sell")
            else:
                f_open.append((now - was) / (goal - was))
        if f_open:
            assert max(f_open) - min(f_open) < 1e-7, (d, f_open)
            if min(f_open) < 1 - 1e-7:
                idle = row[f"{CASH}_value"] + row["cash"] + row["unsettled"]
                assert idle < 1e-6 * post, (d, idle)
            factors.extend(f_open)
    r.funding_factors = factors
    return r


@pytest.mark.parametrize("policy,settlement,bps,lag", [
    ("hold_through", "immediate", 15.0, 3),
    ("force_exit", "immediate", 15.0, 3),
    # gfv_aware with a settlement lag longer than the 63-session rebalance
    # spacing: every rebalance meets restricted floors and limited funding.
    ("force_exit", "gfv_aware", 15.0, 70),
    ("hold_through", "gfv_aware", 15.0, 70),
    ("hold_through", "immediate", 9000.0, 3),   # high fees: the solve converges
])
def test_scale_hundreds_of_symbols_with_listings_and_terminations(policy, settlement, bps, lag):
    """300 symbols x 260 sessions (about one year) in the default suite."""
    r = _check_scale(policy, *_scale_run(300, 260), settlement=settlement, bps=bps, lag=lag)
    if settlement == "gfv_aware":
        # The scenario really is funding-limited (otherwise it tests nothing).
        assert min(r.funding_factors) < 0.99


@pytest.mark.slow
@pytest.mark.parametrize("policy,settlement", [
    ("hold_through", "immediate"), ("force_exit", "immediate"), ("force_exit", "gfv_aware"),
])
def test_scale_500_symbols_by_2750_sessions(policy, settlement):
    """The study's shape, 500 symbols x 2,750 sessions (about 11 years); slow."""
    _check_scale(policy, *_scale_run(500, 2750), settlement=settlement,
                 lag=70 if settlement == "gfv_aware" else 3)
