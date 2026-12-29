"""Borrow cost on a short must not depend on other symbols' calendars.

The loop runs over the union of every symbol's dates, and the debit was taken on
each of them, at a rate defined per bar of a 252-bar year.
"""
import pandas as pd
import pytest

from config import CONFIG
from helpers.portfolio_simulations import run_portfolio_simulation

SESSIONS = pd.bdate_range("2022-01-03", "2022-12-30")


def _flat(index, price=100.0):
    return pd.DataFrame(dict(Open=price, High=price, Low=price, Close=price, Volume=1e9),
                        index=index)


def _apply_cfg(monkeypatch, **overrides):
    cfg = dict(htb_rate_annual=0.10, slippage_pct=0.0, commission_per_share=0.0,
               max_pct_adv=0.0, volume_impact_coeff=0.0, execution_time="open")
    cfg.update(overrides)
    for key, value in cfg.items():
        monkeypatch.setitem(CONFIG, key, value)


def _run_borrow(monkeypatch, data, signals, **cfg_overrides):
    _apply_cfg(monkeypatch, **cfg_overrides)
    return run_portfolio_simulation(data, signals, 100_000.0, 1.0, None, None, None,
                                      {"type": "none"})


def _borrow_paid(monkeypatch, other_index=None, **cfg_overrides):
    short = _flat(SESSIONS)
    signal = pd.Series(0, index=SESSIONS)
    signal.iloc[0], signal.iloc[-3] = -2, -1
    data, signals = {"X": short}, {"X": signal}
    if other_index is not None:
        data["IDLE"] = _flat(other_index)
        signals["IDLE"] = pd.Series(0, index=other_index)
    result = _run_borrow(monkeypatch, data, signals, **cfg_overrides)
    return -result["trade_log"][0]["Profit"]


@pytest.mark.parametrize("other_index", [
    pd.date_range("2022-01-03", "2022-12-30", freq="D"),       # trades every day
    SESSIONS.union(pd.date_range("2022-01-02", "2022-12-25", freq="W-SUN")),  # Sunday bars
], ids=["daily", "sunday_bars"])
def test_idle_symbol_does_not_change_borrow_cost(monkeypatch, other_index):
    standalone = _borrow_paid(monkeypatch)
    # Positive control: solo run must charge the exact 257-bar compound borrow fee.
    expected = 257 * 100_000.0 * ((1.10 ** (1.0 / 252)) - 1.0)
    assert standalone == pytest.approx(expected)
    assert _borrow_paid(monkeypatch, other_index) == pytest.approx(standalone)


def test_idle_symbol_invariant_under_close_execution(monkeypatch):
    daily = pd.date_range("2022-01-03", "2022-12-30", freq="D")
    standalone = _borrow_paid(monkeypatch, execution_time="close")
    assert standalone > 0.0
    assert _borrow_paid(monkeypatch, daily, execution_time="close") == pytest.approx(standalone)


def test_idle_symbol_does_not_shrink_equity_or_next_trade(monkeypatch):
    sunday_union = SESSIONS.union(pd.date_range("2022-01-02", "2022-12-25", freq="W-SUN"))
    short_x = _flat(SESSIONS)
    short_y = _flat(SESSIONS)
    sig_x = pd.Series(0, index=SESSIONS)
    sig_x.iloc[0], sig_x.iloc[120] = -2, -1
    sig_y = pd.Series(0, index=SESSIONS)
    sig_y.iloc[125], sig_y.iloc[250] = -2, -1

    res_solo = _run_borrow(monkeypatch, {"X": short_x, "Y": short_y}, {"X": sig_x, "Y": sig_y})
    res_idle = _run_borrow(
        monkeypatch,
        {"X": short_x, "Y": short_y, "IDLE": _flat(sunday_union)},
        {"X": sig_x, "Y": sig_y, "IDLE": pd.Series(0, index=sunday_union)},
    )

    assert res_idle["trade_log"][1]["Shares"] == pytest.approx(res_solo["trade_log"][1]["Shares"])
    pd.testing.assert_series_equal(
        res_idle["portfolio_timeline"].loc[SESSIONS],
        res_solo["portfolio_timeline"],
        check_names=False,
    )


def test_futures_sunday_bars_do_not_inflate_equity_borrow(monkeypatch):
    # Reproduces #617-style Sunday bars on a futures symbol (borrow_applies=False)
    # alongside an equity short paying HTB borrow.
    futures_idx = SESSIONS[SESSIONS.weekday != 4].union(
        pd.date_range("2022-01-02", "2022-12-25", freq="W-SUN")
    )
    short = _flat(SESSIONS)
    sig = pd.Series(0, index=SESSIONS)
    sig.iloc[0], sig.iloc[-3] = -2, -1

    standalone = _borrow_paid(monkeypatch)
    res_mixed = _run_borrow(
        monkeypatch,
        {"X": short, "ESZ6": _flat(futures_idx, price=4000.0)},
        {"X": sig, "ESZ6": pd.Series(0, index=futures_idx)},
    )
    assert -res_mixed["trade_log"][0]["Profit"] == pytest.approx(standalone)


def test_intraday_24h_symbol_does_not_inflate_rth_borrow(monkeypatch):
    rth_idx = pd.date_range("2022-01-03 09:30", "2022-01-03 15:55", freq="5min").union(
        pd.date_range("2022-01-04 09:30", "2022-01-04 15:55", freq="5min")
    )
    c24_idx = pd.date_range("2022-01-03 00:00", "2022-01-04 23:55", freq="5min")
    sig = pd.Series(0, index=rth_idx)
    sig.iloc[0], sig.iloc[-1] = -2, -1

    res_solo = _run_borrow(
        monkeypatch, {"X": _flat(rth_idx)}, {"X": sig}, timeframe="MIN", timeframe_multiplier=5
    )
    res_mixed = _run_borrow(
        monkeypatch,
        {"X": _flat(rth_idx), "CRYPTO": _flat(c24_idx)},
        {"X": sig, "CRYPTO": pd.Series(0, index=c24_idx)},
        timeframe="MIN", timeframe_multiplier=5,
    )
    assert -res_solo["trade_log"][0]["Profit"] > 0.0
    assert -res_mixed["trade_log"][0]["Profit"] == pytest.approx(-res_solo["trade_log"][0]["Profit"])


def test_cross_timezone_same_instant_invariant(monkeypatch):
    idx_utc = pd.date_range("2022-01-03 21:00", periods=10, freq="B", tz="UTC")
    idx_ny = idx_utc.tz_convert("America/New_York")
    sig = pd.Series(0, index=idx_utc)
    sig.iloc[0], sig.iloc[-2] = -2, -1

    res_solo = _run_borrow(monkeypatch, {"X": _flat(idx_utc)}, {"X": sig})
    res_mixed = _run_borrow(
        monkeypatch,
        {"X": _flat(idx_utc), "IDLE": _flat(idx_ny)},
        {"X": sig, "IDLE": pd.Series(0, index=idx_ny)},
    )
    assert -res_solo["trade_log"][0]["Profit"] > 0.0
    assert -res_mixed["trade_log"][0]["Profit"] == pytest.approx(-res_solo["trade_log"][0]["Profit"])


def test_delisting_on_idle_only_day_stops_borrow_before_debit(monkeypatch):
    x_idx = pd.bdate_range("2022-01-03", "2022-01-31")
    idle_idx = pd.bdate_range("2022-01-03", "2022-03-31")
    sig_x = pd.Series(0, index=x_idx)
    sig_x.iloc[0] = -2

    _apply_cfg(monkeypatch, include_delisted=True)
    res_solo = run_portfolio_simulation(
        {"X": _flat(x_idx)}, {"X": sig_x}, 100_000.0, 1.0, None, None, None,
        {"type": "none"}, delisting_dates={"X": "2022-02-01"},
    )
    res_mixed = run_portfolio_simulation(
        {"X": _flat(x_idx), "IDLE": _flat(idle_idx)},
        {"X": sig_x, "IDLE": pd.Series(0, index=idle_idx)},
        100_000.0, 1.0, None, None, None, {"type": "none"},
        delisting_dates={"X": "2022-02-01"},
    )
    assert -res_mixed["trade_log"][0]["Profit"] == pytest.approx(-res_solo["trade_log"][0]["Profit"])


@pytest.mark.parametrize("deleted_positions", [[8], [8, 9]], ids=["single_halt", "two_day_gap"])
def test_halt_or_gap_stays_invariant_to_other_symbols(monkeypatch, deleted_positions):
    window = pd.bdate_range("2022-01-03", periods=20)
    entry, cover = window[0], window[-3]
    full_sig = pd.Series(0, index=window, dtype=int)
    full_sig.loc[entry], full_sig.loc[cover] = -2, -1
    full_borrow = -_run_borrow(monkeypatch, {"X": _flat(window)}, {"X": full_sig})["trade_log"][0]["Profit"]

    gapped_idx = window.delete(deleted_positions)
    gapped_sig = pd.Series(0, index=gapped_idx, dtype=int)
    gapped_sig.loc[entry], gapped_sig.loc[cover] = -2, -1

    solo = -_run_borrow(monkeypatch, {"X": _flat(gapped_idx)}, {"X": gapped_sig})["trade_log"][0]["Profit"]
    with_idle = -_run_borrow(
        monkeypatch,
        {"X": _flat(gapped_idx), "IDLE": _flat(window)},
        {"X": gapped_sig, "IDLE": pd.Series(0, index=window)},
    )["trade_log"][0]["Profit"]

    per_bar = 100_000.0 * ((1.10 ** (1.0 / 252)) - 1.0)
    assert with_idle == pytest.approx(solo)
    assert solo == pytest.approx(full_borrow - len(deleted_positions) * per_bar)


def test_intraday_scaled_config_matches_daily_rate_order(monkeypatch):
    # With timeframe='H' and trading_hours_per_day=2.0 (2 bars/day = 504 bars/yr),
    # holding from bar 1 (day 0 16:00) to bar 11 (day 5 16:00) = 10 bars = 5 days,
    # matching the 5-bar daily hold without multiplying borrow by bar count.
    days = pd.bdate_range("2022-01-03", periods=8)
    daily_sig = pd.Series(0, index=days, dtype=int)
    daily_sig.iloc[0], daily_sig.iloc[-3] = -2, -1
    daily_cost = -_run_borrow(monkeypatch, {"X": _flat(days)}, {"X": daily_sig})["trade_log"][0]["Profit"]

    intra_idx = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in days for h in (9, 16)])
    intra_sig = pd.Series(0, index=intra_idx, dtype=int)
    intra_sig.iloc[0] = -2
    intra_sig.iloc[2 * (len(days) - 3)] = -1
    intra_cost = -_run_borrow(
        monkeypatch,
        {"X": _flat(intra_idx)},
        {"X": intra_sig},
        timeframe="H", timeframe_multiplier=1, trading_hours_per_day=2.0,
    )["trade_log"][0]["Profit"]

    assert intra_cost == pytest.approx(daily_cost, rel=1e-3)


def test_duplicate_timestamps_are_rejected_not_double_charged(monkeypatch):
    window = pd.bdate_range("2022-01-03", periods=20)
    dup_idx = window.insert(10, window[10])
    sig = pd.Series(0, index=dup_idx, dtype=int)
    sig.iloc[0], sig.iloc[-3] = -2, -1

    with pytest.raises(ValueError, match="ambiguous"):
        _run_borrow(monkeypatch, {"X": _flat(dup_idx)}, {"X": sig})


def test_naive_and_aware_indexes_are_rejected(monkeypatch):
    aware_idx = pd.bdate_range("2022-01-03", periods=20, tz="UTC")
    naive_idx = pd.bdate_range("2022-01-03", periods=20)
    sig = pd.Series(0, index=aware_idx, dtype=int)
    sig.iloc[0], sig.iloc[-3] = -2, -1

    with pytest.raises(TypeError, match=r"(?i)(tz|naive|aware)"):
        _run_borrow(
            monkeypatch,
            {"X": _flat(aware_idx), "IDLE": _flat(naive_idx)},
            {"X": sig, "IDLE": pd.Series(0, index=naive_idx)},
        )


def test_pit_force_exit_with_gap_stays_invariant_to_other_symbols(monkeypatch):
    window = pd.bdate_range("2022-01-03", periods=10)
    entry_sig_bar, entry_fill_bar, pit_bar = window[0], window[1], window[-2]
    sparse_idx = pd.DatetimeIndex([entry_sig_bar, entry_fill_bar, pit_bar])
    sparse = _flat(sparse_idx)
    sparse["_pit_force_exit"] = False
    sparse.loc[pit_bar, "_pit_force_exit"] = True
    sparse_sig = pd.Series([-2, 0, 0], index=sparse_idx, dtype=int)

    solo = -_run_borrow(monkeypatch, {"X": sparse}, {"X": sparse_sig})["trade_log"][0]["Profit"]
    with_idle = -_run_borrow(
        monkeypatch,
        {"X": sparse, "IDLE": _flat(window)},
        {"X": sparse_sig, "IDLE": pd.Series(0, index=window)},
    )["trade_log"][0]["Profit"]

    expected_one_bar = 100_000.0 * ((1.10 ** (1.0 / 252)) - 1.0)
    assert solo == pytest.approx(expected_one_bar)
    assert with_idle == pytest.approx(solo)
