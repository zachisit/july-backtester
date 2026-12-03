"""tests/test_rotation_regime_gate_errors.py

Issue #533 (follow-up to #517): a broken ``regime_gate`` is visible in the
rotation result as ``regime_gate_errors``, without changing any verdict
(Option 1: count, don't change). Also covers the zero-trade gated run, which
still returns ``None`` but logs its gate counters. Synthetic data only.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

from helpers import rotation


def _make_df(prices, start="2020-01-01"):
    idx = pd.date_range(start, periods=len(prices), freq="D")
    p = np.asarray(prices, dtype=float)
    return pd.DataFrame(
        {"Open": p, "High": p * 1.01, "Low": p * 0.99, "Close": p, "Volume": 1e6},
        index=idx,
    )


def _universe(n_days=120):
    base = np.arange(n_days, dtype=float)
    return {
        "STRONG": _make_df(100 + base * 2.0),
        "MID": _make_df(100 + base * 1.0),
        "WEAK": _make_df(100 + base * 0.3),
        "FLAT": _make_df(np.full(n_days, 200.0)),
    }


def _rank(data, rebalance_date, **kwargs):
    scores = {}
    for sym, df in data.items():
        w = df.loc[:rebalance_date]
        if len(w) > 20 and w["Close"].iloc[-21] > 0:
            scores[sym] = float(w["Close"].iloc[-1] / w["Close"].iloc[-21] - 1.0)
    return scores


def _cfg():
    return {
        "initial_capital": 100_000.0, "allocation_per_trade": 0.10,
        "max_position_pct": 1.0, "commission_per_share": 0.0, "slippage_pct": 0.0,
        "rotation": {"enabled": True, "top_n": 2, "rebalance_days": 10,
                     "weighting": "equal", "sell_buffer_rank": 0, "drift_trim_pct": 0.0},
        "instruments": {"default_asset_class": "equity"},
    }


CUTOFF = pd.Timestamp("2020-02-15")


def _legacy(gate):
    """The pre-#533 verdict, verbatim: ``bool()`` of the return, risk-on on any
    exception. A run gated by ``_legacy(g)`` is what ``g`` produced before."""
    def wrapped(d, dt):
        try:
            return bool(gate(d, dt))
        except Exception:
            return True
    return wrapped


def _scheduled(before, after):
    """A gate returning ``before`` on signal dates before CUTOFF and ``after``
    from CUTOFF on. Records each call so tests know how many returned what."""
    calls = []

    def gate(d, dt):
        late = pd.Timestamp(dt) >= CUTOFF
        calls.append(late)
        v = after if late else before
        if isinstance(v, Exception):
            raise v
        return v() if callable(v) else v
    gate.calls = calls
    return gate


def _assert_same_run(a, b):
    assert a["trade_log"] == b["trade_log"]
    pd.testing.assert_series_equal(a["portfolio_timeline"], b["portfolio_timeline"])
    assert a["pnl_percent"] == b["pnl_percent"]


# Bad returns: (label, value after CUTOFF, verdict the legacy code gave it).
_BAD = [
    ("nan", float("nan"), True),            # bool(nan) is True
    ("np_nan", np.float64("nan"), True),
    ("pd_na", pd.NA, True),                 # bool(pd.NA) raises -> risk-on
    ("none", None, False),                  # bool(None) is False -> risk-off
    ("nat", pd.NaT, True),
    ("series", lambda: pd.Series([False]), True),   # bool(Series) raises
    ("array1", lambda: np.array([False]), False),   # bool(1-elem array) is its value
    ("list", lambda: [False], True),                # non-empty list is truthy
    ("raises", RuntimeError("boom"), True),
]


class TestBadReturnsCountedVerdictUnchanged:
    @pytest.mark.parametrize("label,after,legacy_verdict", _BAD, ids=[b[0] for b in _BAD])
    def test_counted_and_run_matches_legacy(self, label, after, legacy_verdict, caplog):
        data = _universe()
        gate = _scheduled(True, after)
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank, _cfg(), regime_gate=gate)
        legacy = rotation.run_rotation(data, _rank, _cfg(), regime_gate=_legacy(_scheduled(True, after)))
        n_bad = sum(gate.calls)
        assert n_bad > 0
        assert res["regime_gate_errors"] == n_bad
        _assert_same_run(res, legacy)
        # One warning per counted error, no more.
        msgs = [r for r in caplog.records if "regime_gate" in r.getMessage()]
        assert len(msgs) == n_bad

    @pytest.mark.parametrize("label,after,legacy_verdict", _BAD, ids=[b[0] for b in _BAD])
    def test_legacy_verdict_is_what_the_run_does(self, label, after, legacy_verdict):
        # Pins the verdict itself: risk-off verdicts liquidate ("Regime Off").
        data = _universe()
        res = rotation.run_rotation(data, _rank, _cfg(), regime_gate=_scheduled(True, after))
        if res is None:
            assert legacy_verdict is False
            return
        regime_off = "Regime Off" in {t["ExitReason"] for t in res["trade_log"]}
        assert regime_off is (not legacy_verdict)


def _daily_cfg():
    cfg = _cfg()
    cfg["rotation"]["gate_cadence"] = "daily"
    return cfg


# Bad returns whose bool() raises (or that raise outright): these are also
# exceptions for #491's gate_exception_count.
_RAISING = {"pd_na", "series", "raises"}


class TestDailyCadenceCounting:
    """#533 x #491: under rotation.gate_cadence="daily" the gate is evaluated on
    every bar, so regime_gate_errors counts every erroring evaluation; verdicts
    are unchanged and warnings are bounded (first unusable return + first
    exception), matching #491's warn-once policy for daily gates."""

    @pytest.mark.parametrize("label,after,legacy_verdict", _BAD, ids=[b[0] for b in _BAD])
    def test_daily_counts_every_bad_evaluation_verdict_unchanged(self, label, after,
                                                                 legacy_verdict, caplog):
        data = _universe()
        gate = _scheduled(True, after)
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank, _daily_cfg(), regime_gate=gate)
        legacy = rotation.run_rotation(data, _rank, _daily_cfg(),
                                       regime_gate=_legacy(_scheduled(True, after)))
        n_bad = sum(gate.calls)
        assert n_bad > 10                            # daily: far more than the signal dates
        assert res["regime_gate_errors"] == n_bad
        assert res["gate_exception_count"] == (n_bad if label in _RAISING else 0)
        _assert_same_run(res, legacy)
        msgs = [r for r in caplog.records if "regime_gate" in r.getMessage()]
        assert len(msgs) == 1                        # one warning, not one per bar

    def test_daily_clean_gate_counts_zero(self):
        res = rotation.run_rotation(_universe(), _rank, _daily_cfg(),
                                    regime_gate=_scheduled(True, False))
        assert res["regime_gate_errors"] == 0
        assert res["gate_exception_count"] == 0


# Healthy returns: (label, before, after). Ints and other scalars are verdicts.
_GOOD = [
    ("bool", True, False),
    ("np_bool", np.bool_(True), np.bool_(False)),
    ("int", 1, 0),
    ("np_int", np.int64(1), np.int64(0)),
    ("float", 1.0, 0.0),
    ("always_true", True, True),
]


class TestHealthyReturnsNotErrors:
    @pytest.mark.parametrize("label,before,after", _GOOD, ids=[g[0] for g in _GOOD])
    def test_zero_errors_and_byte_identical_to_legacy(self, label, before, after, caplog):
        data = _universe()
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(data, _rank, _cfg(),
                                        regime_gate=_scheduled(before, after))
        legacy = rotation.run_rotation(data, _rank, _cfg(),
                                       regime_gate=_legacy(_scheduled(before, after)))
        assert res["regime_gate_errors"] == 0
        assert "regime_gate" not in caplog.text
        _assert_same_run(res, legacy)
        assert res.keys() == legacy.keys()

    def test_int_zero_still_closes(self):
        # The decision recorded in #533: 0 is a verdict (risk-off), not an error.
        res = rotation.run_rotation(_universe(), _rank, _cfg(), regime_gate=_scheduled(1, 0))
        assert "Regime Off" in {t["ExitReason"] for t in res["trade_log"]}
        assert res["regime_gate_errors"] == 0


class TestKeyPresence:
    def test_no_gate_key_absent_and_unchanged(self):
        data = _universe()
        a = rotation.run_rotation(data, _rank, _cfg())
        b = rotation.run_rotation(data, _rank, _cfg(), regime_gate=None)
        assert "regime_gate_errors" not in a
        assert a.keys() == b.keys()
        _assert_same_run(a, b)

    def test_entry_gate_only_has_no_regime_key(self):
        res = rotation.run_rotation(_universe(), _rank, _cfg(), entry_gate=lambda d, dt: True)
        assert "regime_gate_errors" not in res
        assert res["entry_gate_errors"] == 0

    def test_both_gates_carry_both_counters(self):
        res = rotation.run_rotation(_universe(), _rank, _cfg(),
                                    regime_gate=_scheduled(True, float("nan")),
                                    entry_gate=lambda d, dt: True)
        assert res["regime_gate_errors"] > 0
        assert res["entry_gate_errors"] == 0


def _counter_records(caplog):
    return [r for r in caplog.records if hasattr(r, "rotation_gate_counters")]


class TestZeroTradeGatedRun:
    """A gated run with no trade still returns ``None`` (contract kept); its
    gate counters are logged once at WARNING and attached to the record."""

    def test_regime_gate_always_off(self, caplog):
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, _cfg(),
                                        regime_gate=lambda d, dt: False)
        assert res is None
        recs = _counter_records(caplog)
        assert len(recs) == 1 and recs[0].levelno == logging.WARNING
        assert recs[0].rotation_gate_counters == {"regime_gate_errors": 0}
        assert "regime_gate_errors" in recs[0].getMessage()

    def test_regime_gate_none_everywhere_is_recoverable(self, caplog):
        # bool(None) is False -> risk-off on every rebalance -> no trades. The
        # errors that explain the empty run are recoverable from the log.
        gate = _scheduled(None, None)
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, _cfg(), regime_gate=gate)
        assert res is None
        recs = _counter_records(caplog)
        assert len(recs) == 1
        assert recs[0].rotation_gate_counters == {"regime_gate_errors": len(gate.calls)}
        assert len(gate.calls) > 0

    def test_entry_gate_always_closed(self, caplog):
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, _cfg(),
                                        entry_gate=lambda d, dt: False)
        assert res is None
        (rec,) = _counter_records(caplog)
        c = rec.rotation_gate_counters
        assert set(c) == {"entry_gate_closed_rebalances", "entry_gate_blocked_entries",
                          "entry_gate_errors"}
        assert c["entry_gate_closed_rebalances"] > 0
        assert c["entry_gate_blocked_entries"] > 0
        assert c["entry_gate_errors"] == 0

    def test_both_gates(self, caplog):
        with caplog.at_level(logging.WARNING, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, _cfg(),
                                        regime_gate=lambda d, dt: True,
                                        entry_gate=lambda d, dt: False)
        assert res is None
        (rec,) = _counter_records(caplog)
        assert set(rec.rotation_gate_counters) == {
            "regime_gate_errors", "entry_gate_closed_rebalances",
            "entry_gate_blocked_entries", "entry_gate_errors"}

    def test_ungated_zero_trade_run_logs_nothing(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), lambda d, dt, **k: [], _cfg())
        assert res is None
        assert _counter_records(caplog) == []

    def test_early_none_returns_log_nothing(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="helpers.rotation"):
            res = rotation.run_rotation({}, _rank, _cfg(), regime_gate=lambda d, dt: False)
        assert res is None
        assert _counter_records(caplog) == []

    def test_idle_cash_zero_trade_run_carries_counters_in_result(self, caplog):
        # With idle cash earning a return (#516) a no-trade run returns its
        # cash-only result instead of None, so the gate counters go in that
        # result like any other, and no counter log record is emitted.
        cfg = _cfg()
        cfg["rotation"]["cash_rate_annual"] = 0.05
        gate = _scheduled(None, None)
        with caplog.at_level(logging.DEBUG, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, cfg, regime_gate=gate,
                                        entry_gate=lambda d, dt: True)
        assert res is not None and res["Trades"] == 0
        assert res["cash_interest_total"] > 0
        assert res["regime_gate_errors"] == len(gate.calls) > 0
        assert res["entry_gate_errors"] == 0
        assert _counter_records(caplog) == []

    def test_traded_run_logs_no_counter_record(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="helpers.rotation"):
            res = rotation.run_rotation(_universe(), _rank, _cfg(), regime_gate=lambda d, dt: True)
        assert res is not None
        assert _counter_records(caplog) == []


class TestClassifier:
    @pytest.mark.parametrize("v", [float("nan"), np.float64("nan"), pd.NA, None, pd.NaT,
                                   pd.Series([True]), np.array(True), np.array([True]),
                                   [True], (True,)])
    def test_errors(self, v):
        assert rotation._regime_gate_error(v) is True

    @pytest.mark.parametrize("v", [True, False, np.bool_(True), np.bool_(False), 0, 1,
                                   np.int64(0), 1.0, 0.0, np.float32(1.0)])
    def test_not_errors(self, v):
        assert rotation._regime_gate_error(v) is False
