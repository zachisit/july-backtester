"""tests/test_report_benchmark_comparison.py -- the report's SPY comparison.

Three defects in ``report.py`` / ``trade_analyzer`` made the "Benchmark
Comparison" block of every tearsheet wrong or empty:

1. **N/A on every engine run.** ``report.py`` hands the analyzer the run's
   ``<stem>_equity.csv`` as ``PORTFOLIO_TIMELINE``. Every provider but Norgate
   stamps bars in UTC, so that curve is tz-aware, while the benchmark yfinance
   returns is tz-naive. ``benchmark_df.index.intersection(curve.index)`` is
   empty, so "SPY Buy & Hold Return", "Beta vs SPY" and "Alpha vs SPY" print
   ``N/A`` with no warning (the charts strip the tz themselves and still draw
   SPY, so the gap is easy to miss).
2. **Wrong window.** The benchmark was downloaded from the first trade's entry,
   not from the start of the curve the strategy return is measured over, so
   "SPY Buy & Hold Return (period)" covered a different period than the
   strategy return printed above it.
3. **Price basis.** ``download_benchmark_data`` asked yfinance for
   ``auto_adjust=False, back_adjust=True``, which returns the price-only close
   (no dividends) for every run. The benchmark must be on the run's own price
   basis: total return for Norgate/Yahoo runs, split-adjusted price only for
   Polygon runs (``adjusted=true`` is split-only), taken from the run's
   ``config_snapshot.json``.

And from the PR #563 reviews:

* An intraday curve (told apart by its bar spacing, not its time of day) is
  compared at each session's 16:00 New York close: the curve's last bar that
  opens before 16:00, with UTC stamps read in New York time, so extended-hours
  and 23-hour futures bars after the close are never used. Its beta and alpha
  are annualised on 252 sessions, not on the run's bars per year.
* Each point of a daily, weekly or monthly curve is priced with the
  benchmark's close at the end of its bar, looked up on the benchmark's own
  dates: a weekend or holiday date takes the last close before it, and a
  weekly bar stamped Monday (Yahoo) or Sunday (Polygon) takes its week's last
  close, the one the engine marked the curve at.
* A benchmark that covers only part of the curve, or that leaves fewer than
  two closes to compare, is reported in a WARNING instead of a silent N/A.
* A csv, parquet or merged run is as supplied whatever ``price_adjustment``
  says, since those providers never read it.

And from #629:

* A benchmark frame with a tz-aware index (a patched or replaced download) is
  read at its wall-time dates, like the equity curve, instead of stopping the
  report with ``Cannot compare tz-naive and tz-aware datetime-like objects``.
* ``BENCHMARK_CURVE`` in the report config hands the analyzer a benchmark price
  Series to use instead of the download. One it cannot use, or one that shares
  no dates with the equity curve, is named in a WARNING.

Synthetic data only, no network. The yfinance stand-in builds its frames with
yfinance's own ``utils.auto_adjust`` / ``utils.back_adjust``, the functions
``yf.download`` applies, so it cannot drift from the real column behaviour.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import numpy as np
import pandas as pd
import pytest
from yfinance import utils as yf_utils

from trade_analyzer import analyzer, calculations, data_handler, report_generator

INIT = 100_000.0
RF = 0.05
TD = 252
BETA = 0.5

WARMUP = 40          # curve bars before the first trade (engine warm-up / start_date)
N_BARS = 300         # curve length
PAD = 15             # extra benchmark bars on each side, like a real download

BH = "SPY Buy & Hold Return (period, total return):"
BH_PRICE_ONLY = "SPY Buy & Hold Return (period, price only, no dividends):"
BH_SUPPLIED = "SPY Buy & Hold Return (period, as supplied):"
BETA_LINE = "Beta vs SPY:"
ALPHA_LINE = "Alpha vs SPY (Ann., Rf=5.0%):"


# ---------------------------------------------------------------------------
# Fixtures: a benchmark, and a strategy curve that is exactly BETA x benchmark
# ---------------------------------------------------------------------------

def _bench_full() -> pd.Series:
    """Tz-naive daily SPY closes, as yfinance returns them. Rises 0.4%/day
    through the curve's warm-up so a benchmark measured from the first trade
    instead of the curve start is visibly different."""
    idx = pd.bdate_range("2020-12-01", periods=N_BARS + 2 * PAD)
    i = np.arange(len(idx))
    r = 0.0002 + 0.006 * np.sin(i / 3.0)
    warm = (i > PAD) & (i <= PAD + WARMUP)
    r[warm] = 0.004
    r[0] = 0.0
    return pd.Series(300.0 * np.cumprod(1.0 + r), index=idx, name="Benchmark_Price")


def _curve(bench: pd.Series, tz) -> pd.Series:
    """Strategy equity with daily return exactly BETA x the benchmark's, on the
    benchmark's dates PAD..PAD+N_BARS. ``tz="UTC"`` is what report.py loads
    from an engine-written ``_equity.csv`` (``2021-01-04 00:00:00+00:00``)."""
    window = bench.iloc[PAD:PAD + N_BARS]
    r = window.pct_change().fillna(0.0)
    curve = INIT * np.cumprod(1.0 + BETA * r)
    idx = window.index if tz is None else window.index.tz_localize(tz)
    return pd.Series(curve.values, index=idx, name="Equity")


def _trades(curve: pd.Series) -> pd.DataFrame:
    """Analyzer-format trades, all after the curve's warm-up."""
    dates = curve.index.tz_localize(None) if curve.index.tz is not None else curve.index
    rows = []
    for k in range(12):
        entry, exit_ = dates[WARMUP + k * 20 + 1], dates[WARMUP + k * 20 + 10]
        profit = 250.0 if k % 3 else -120.0
        rows.append({
            "Symbol": "AAA", "Date": entry, "Ex. date": exit_,
            "Price": 100.0, "Ex. Price": 100.0 + profit / 100.0,
            "Profit": profit, "% Profit": profit / 10_000.0 * 100.0,
            "Shares": 100.0, "Win": int(profit > 0), "# bars": 9.0,
            "MAE": -1.0, "MFE": 1.0,
        })
    return pd.DataFrame(rows)


def _capture_summary(monkeypatch) -> dict:
    """Record the overall-metrics text and the arguments it was built from."""
    seen = {}
    orig = report_generator.generate_overall_metrics_summary

    def _capture(*a, **k):
        title, text = orig(*a, **k)
        seen.update(text=text, args=a, kwargs=k)
        return title, text

    monkeypatch.setattr(report_generator, "generate_overall_metrics_summary", _capture)
    monkeypatch.setattr(report_generator, "generate_markdown_report", lambda *a, **k: None)
    return seen


def _run(tmp_path, monkeypatch, curve, bench, trades=None, pass_curve=True, price_basis=None,
         trading_days=TD, provider=None, bench_tz=None, bench_curve=None):
    """Run the analyzer end to end with a stubbed download that, like the
    real one, returns the benchmark from (start - 7d) to (end + 2d).
    ``pass_curve=False`` runs the trade-log-only path (no PORTFOLIO_TIMELINE).
    ``provider`` is the run's data_provider, as report.py reads it from the
    snapshot (``RUN_DATA_PROVIDER``). ``bench_tz`` stamps the stubbed
    download's index in that zone, as a replaced download can (#629).
    ``bench_curve`` is passed as ``BENCHMARK_CURVE``."""
    trades = _trades(curve) if trades is None else trades
    calls = []

    def _fake_download(ticker, start, end, price_only=False):
        calls.append((pd.Timestamp(start), pd.Timestamp(end)))
        lo, hi = pd.Timestamp(start) - pd.Timedelta(days=7), pd.Timestamp(end) + pd.Timedelta(days=2)
        if lo.tzinfo is not None:
            lo, hi = lo.tz_localize(None), hi.tz_localize(None)
        frame = bench.loc[lo:hi].to_frame()
        if bench_tz is not None:
            frame.index = frame.index.tz_localize(bench_tz)
        return frame

    seen = _capture_summary(monkeypatch)
    monkeypatch.setattr(data_handler, "download_benchmark_data", _fake_download)
    cfg = {"INITIAL_EQUITY": INIT, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": trading_days,
           "MC_SIMULATIONS": 20, "LAYOUT": "v3", "WFA_SPLIT_RATIO": None,
           "BENCHMARK_PRICE_BASIS": price_basis, "RUN_DATA_PROVIDER": provider}
    if pass_curve:
        cfg["PORTFOLIO_TIMELINE"] = curve
    if bench_curve is not None:
        cfg["BENCHMARK_CURVE"] = bench_curve
    analyzer.generate_trade_report(trades, str(tmp_path / "reports"), "Strat", cfg)
    seen["calls"] = calls
    return seen["text"], calls


def _line(text: str, label: str) -> str:
    for ln in text.splitlines():
        if ln.startswith(label):
            return ln[len(label):].strip()
    raise AssertionError(f"{label!r} not in report:\n{text}")


def _pct(s: str) -> float:
    assert s != "N/A", "benchmark metric was not computed (N/A)"
    return float(s.replace("%", "").replace(",", "")) / 100.0


def _beta_alpha(s_ret, b_ret, periods):
    """Beta and alpha as the report defines them (calculations.calculate_alpha_beta),
    written out: sample covariance over variance, and each side's geometric mean
    return per period annualised over ``periods`` periods a year."""
    s, b = np.asarray(s_ret, dtype=float), np.asarray(b_ret, dtype=float)
    beta = np.cov(s, b)[0, 1] / np.var(b, ddof=1)
    ann_s = np.prod(1 + s) ** (periods / len(s)) - 1
    ann_b = np.prod(1 + b) ** (periods / len(b)) - 1
    return beta, ann_s - RF - beta * (ann_b - RF)


def _few_trades(curve: pd.Series, n: int = 4) -> pd.DataFrame:
    """``n`` analyzer-format trades spread over a short curve (weekly, monthly)."""
    dates = curve.index.tz_localize(None) if curve.index.tz is not None else curve.index
    dates = dates.normalize()
    rows = []
    for k in range(n):
        i = 1 + k * (len(dates) - 3) // n
        profit = 200.0 if k % 2 else -80.0
        rows.append({
            "Symbol": "AAA", "Date": dates[i], "Ex. date": dates[i + 1],
            "Price": 100.0, "Ex. Price": 100.0 + profit / 100.0,
            "Profit": profit, "% Profit": profit / 10_000.0 * 100.0,
            "Shares": 100.0, "Win": int(profit > 0), "# bars": 1.0,
            "MAE": -1.0, "MFE": 1.0,
        })
    return pd.DataFrame(rows)


def _expected(curve: pd.Series, bench: pd.Series):
    """Hand-computed figures over the curve's own dates."""
    naive = curve.copy()
    if naive.index.tz is not None:
        naive.index = naive.index.tz_localize(None)
    b = bench.loc[naive.index]
    bh = b.iloc[-1] / b.iloc[0] - 1.0
    s_ret = naive.pct_change().dropna()
    b_ret = b.pct_change().dropna()
    n = len(s_ret)
    ann_s = (1 + s_ret).prod() ** (TD / n) - 1
    ann_b = (1 + b_ret).prod() ** (TD / n) - 1
    alpha = ann_s - RF - BETA * (ann_b - RF)
    # what the old code measured: from the first trade's entry - 7 days
    first_entry = _trades(curve)["Date"].min()
    b_late = bench.loc[first_entry - pd.Timedelta(days=7):naive.index[-1]]
    bh_from_first_trade = b_late.iloc[-1] / b_late.iloc[0] - 1.0
    return bh, alpha, bh_from_first_trade


# ---------------------------------------------------------------------------
# 1 + 2: the comparison is computed, on the curve's dates and period
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tz", ["UTC", None], ids=["engine_curve_utc", "tz_naive_curve"])
class TestBenchmarkComparisonWithEquityCurve:

    def test_buy_and_hold_return_over_curve_period(self, tmp_path, monkeypatch, tz):
        bench = _bench_full()
        curve = _curve(bench, tz)
        text, _ = _run(tmp_path, monkeypatch, curve, bench)
        bh, _, bh_late = _expected(curve, bench)
        # The fixture must be able to tell the two periods apart.
        assert abs(bh - bh_late) > 0.05
        assert _pct(_line(text, BH)) == pytest.approx(bh, abs=5e-5)

    def test_beta_and_alpha_computed(self, tmp_path, monkeypatch, tz):
        bench = _bench_full()
        curve = _curve(bench, tz)
        text, _ = _run(tmp_path, monkeypatch, curve, bench)
        _, alpha, _ = _expected(curve, bench)
        beta_txt = _line(text, BETA_LINE)
        assert beta_txt != "N/A", "beta was not computed (N/A)"
        assert float(beta_txt) == pytest.approx(BETA, abs=0.005)
        assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)

    def test_benchmark_downloaded_for_curve_span(self, tmp_path, monkeypatch, tz):
        bench = _bench_full()
        curve = _curve(bench, tz)
        _, calls = _run(tmp_path, monkeypatch, curve, bench)
        start, end = calls[0]
        first = curve.index[0].tz_localize(None) if curve.index.tz is not None else curve.index[0]
        last = curve.index[-1].tz_localize(None) if curve.index.tz is not None else curve.index[-1]
        assert start.tzinfo is None and end.tzinfo is None
        assert start <= first and end >= last


def test_no_curve_keeps_trade_log_period(tmp_path, monkeypatch):
    """Without an equity curve the report is unchanged: the benchmark is
    downloaded for the trade span and the comparison is still computed."""
    bench = _bench_full()
    curve = _curve(bench, None)
    trades = _trades(curve)
    text, calls = _run(tmp_path, monkeypatch, curve, bench, trades=trades, pass_curve=False)
    assert calls[0] == (trades["Date"].min(), trades["Ex. date"].max())
    assert _line(text, BH) != "N/A"
    assert _line(text, BETA_LINE) != "N/A"


def test_curve_gap_pairs_returns_over_the_same_interval(tmp_path, monkeypatch):
    """A date missing from the equity curve must not pair the strategy's
    two-session return with the benchmark's one-session return: with the
    strategy exactly BETA x the benchmark, beta stays BETA only if both sides
    span the same interval."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    # 16 bars missing from the curve file (equity on the other bars unchanged).
    # Pairing each two-session strategy return with a one-session benchmark
    # return measures beta 0.526 here; matching intervals measure 0.500.
    curve = curve.drop(curve.index[list(range(60, 290, 15))])
    text, _ = _run(tmp_path, monkeypatch, curve, bench)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)


# ---------------------------------------------------------------------------
# Review: dates the benchmark lacks, bar ends, coverage, intraday curves
# ---------------------------------------------------------------------------

_NY = "America/New_York"


def test_curve_dates_the_benchmark_lacks_are_forward_filled(tmp_path, monkeypatch):
    """A curve with weekend bars (7-day calendar, as crypto feeds give) against
    a business-day benchmark. Each weekend date takes the benchmark's last
    close before it, so the strategy's weekend moves are paired with a 0%
    benchmark return, and Monday's return is Friday -> Monday on both sides.

    The strategy moves at weekends too (+0.3% Saturdays, -0.2% Sundays), so
    leaving the weekend dates out of the comparison, which is what the
    unfilled lookup does, gives a different alpha (review E)."""
    bench = _bench_full()
    days = pd.date_range(bench.index[PAD], bench.index[PAD + N_BARS - 1], freq="D")
    b7 = bench.reindex(days).ffill()            # last close on or before each day
    b7_ret = b7.pct_change().fillna(0.0)
    weekend = np.select([days.dayofweek == 5, days.dayofweek == 6], [0.003, -0.002], np.nan)
    s_ret = pd.Series(np.where(np.isnan(weekend), BETA * b7_ret, weekend), index=days)
    s_ret.iloc[0] = 0.0
    curve = pd.Series(INIT * np.cumprod(1.0 + s_ret.values), index=days.tz_localize("UTC"),
                      name="Equity")

    text, _ = _run(tmp_path, monkeypatch, curve, bench)

    exp_beta, exp_alpha = _beta_alpha(s_ret.iloc[1:], b7_ret.iloc[1:], TD)
    weekdays = days[1:].dayofweek < 5
    _, alpha_weekdays_only = _beta_alpha(s_ret.iloc[1:][weekdays], b7_ret.iloc[1:][weekdays], TD)
    assert abs(exp_alpha - alpha_weekdays_only) > 0.01    # the fixture separates the two
    assert float(_line(text, BETA_LINE)) == pytest.approx(exp_beta, abs=0.006)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)
    assert _pct(_line(text, BH)) == pytest.approx(b7.iloc[-1] / b7.iloc[0] - 1, abs=5e-5)


@pytest.mark.parametrize("side", ["starts_late", "ends_early"])
def test_partial_benchmark_coverage_warns(tmp_path, monkeypatch, side):
    """Benchmark data that starts after, or ends before, the curve is named in
    a WARNING with the window it actually covers, and every figure covers the
    overlap. A price carried flat past the benchmark's last date would pair the
    curve's later moves with 0% benchmark returns: B&H and beta barely move,
    alpha does, so alpha is checked too (review E)."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    partial = bench.iloc[PAD + 60:] if side == "starts_late" else bench.iloc[:PAD + N_BARS - 60]

    text, _ = _run(tmp_path, monkeypatch, curve, partial)

    naive = curve.index.tz_localize(None)
    overlap = partial.loc[naive[0]:naive[-1]]
    # what the (padded) download returned: it reaches 6 days past the last
    # bar, for the close of a bar of several sessions, plus the stub's 2
    got = partial.loc[naive[0] - pd.Timedelta(days=7):naive[-1] + pd.Timedelta(days=6 + 2)]
    warning = [ln for ln in text.splitlines() if ln.startswith("WARNING: SPY data covers only")]
    assert len(warning) == 1, text
    assert f"{got.index[0]:%Y-%m-%d} to {got.index[-1]:%Y-%m-%d}" in warning[0]
    assert f"{naive[0]:%Y-%m-%d} to {naive[-1]:%Y-%m-%d}" in warning[0]
    assert _pct(_line(text, BH)) == pytest.approx(overlap.iloc[-1] / overlap.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    s = curve.set_axis(naive).loc[overlap.index]
    _, exp_alpha = _beta_alpha(s.pct_change().iloc[1:], overlap.pct_change().iloc[1:], TD)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)


def test_full_coverage_does_not_warn(tmp_path, monkeypatch):
    bench = _bench_full()
    text, _ = _run(tmp_path, monkeypatch, _curve(bench, "UTC"), bench)
    assert "covers only" not in text


@pytest.mark.parametrize("case", ["one_close", "no_data"])
def test_too_few_benchmark_closes_warns(tmp_path, monkeypatch, case):
    """When the benchmark leaves fewer than two closes to compare, the lines
    are N/A and a WARNING says why, instead of a silent N/A (review B)."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    day = curve.index.tz_localize(None)[100]
    sparse = bench.loc[day:day] if case == "one_close" else bench.iloc[:0]

    text, _ = _run(tmp_path, monkeypatch, curve, sparse)

    assert _line(text, BH) == "N/A" and _line(text, BETA_LINE) == "N/A"
    reason = "fewer than two SPY closes line up" if case == "one_close" else "no SPY data for"
    assert any(ln.startswith("WARNING:") and reason in ln for ln in text.splitlines()), text


#: NYSE holidays inside the fixtures below, so the benchmark lacks those dates.
_HOLIDAYS = pd.to_datetime(["2020-05-25", "2020-07-03", "2020-09-07", "2020-11-26",
                            "2020-12-25", "2021-01-01", "2021-01-18", "2021-02-15",
                            "2021-04-02"])


def _bench_sessions() -> pd.Series:
    """Daily closes on NYSE sessions (business days less the holidays above),
    moving enough that a close a week early or late is visibly different."""
    idx = pd.bdate_range("2020-03-02", "2021-04-30").difference(_HOLIDAYS)
    i = np.arange(len(idx))
    r = 0.0004 + 0.012 * np.sin(i / 2.3) + 0.004 * np.cos(i / 7.0)
    r[0] = 0.0
    return pd.Series(300.0 * np.cumprod(1.0 + r), index=idx, name="Benchmark_Price")


def _last_close_before(bench: pd.Series, days, period) -> pd.Series:
    """By hand: the benchmark's last close in [day, day + period) for each bar."""
    return pd.Series([bench.loc[:d + period - pd.Timedelta(days=1)].iloc[-1] for d in days],
                     index=days)


def _close_on_or_before(bench: pd.Series, days) -> pd.Series:
    """By hand: the benchmark's last close on or before each day."""
    return pd.Series([bench.loc[:d].iloc[-1] for d in days], index=days)


def _stamped(stamps, provider):
    """Bar stamps as the run's _equity.csv holds them: yfinance and Polygon at
    00:00 New York time, stored in UTC (Monday 04:00/05:00); csv files at UTC
    midnight (services/csv_service.py); Norgate tz-naive."""
    if provider in ("yahoo", "polygon"):
        return stamps.tz_localize(_NY).tz_convert("UTC")
    return stamps.tz_localize("UTC") if provider == "csv" else stamps


def _bars_curve(closes: pd.Series, provider) -> pd.Series:
    """A curve that is exactly BETA x the benchmark at each bar's close."""
    s_ret = (BETA * closes.pct_change()).fillna(0.0)
    return pd.Series(INIT * np.cumprod(1.0 + s_ret.values),
                     index=_stamped(closes.index, provider), name="Equity")


def _check_bars(text, closes, other):
    """B&H, beta and alpha by hand at ``closes``; ``other`` is the pricing a
    wrong convention or bar length would give, which must differ."""
    exp_bh = closes.iloc[-1] / closes.iloc[0] - 1
    assert abs(exp_bh - (other.iloc[-1] / other.iloc[0] - 1)) > 0.003        # separates
    s_ret = (BETA * closes.pct_change()).iloc[1:]
    _, exp_alpha = _beta_alpha(s_ret, closes.pct_change().iloc[1:], TD)
    assert _pct(_line(text, BH)) == pytest.approx(exp_bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)
    assert "Intraday" not in text


@pytest.mark.parametrize(
    "freq, first, last, provider, convention, unclear",
    [
        ("W-MON", "2020-06-01", "2021-02-15", "yahoo", "start", False),
        ("W-SUN", "2020-05-31", "2021-02-14", "polygon", "start", False),
        ("MS", "2020-04-01", "2021-02-01", "yahoo", "start", False),
        ("MS", "2020-04-01", "2021-02-01", "csv", "start", False),
        ("W-FRI", "2020-06-05", "2021-02-19", "csv", "end", False),
        ("ME", "2020-04-30", "2021-02-28", "norgate", "end", False),
        ("W-SUN", "2020-05-31", "2021-02-14", "csv", "end", True),
    ],
    ids=["yahoo_weekly_monday", "polygon_weekly_sunday", "yahoo_monthly_first",
         "csv_monthly_first", "csv_weekly_friday", "norgate_month_end",
         "csv_weekly_sunday_unclear"],
)
def test_bars_priced_at_the_benchmarks_close_for_their_period(tmp_path, monkeypatch, freq,
                                                              first, last, provider,
                                                              convention, unclear):
    """Weekly and monthly bars, each priced with the benchmark's close at the
    end of its bar, looked up on the benchmark's own dates (review B).

    yfinance and Polygon stamp a bar at the start of its period (Monday or
    Sunday, the 1st), and the engine marks the curve at the bar's close, the
    period's last session: that close is the next period's start, less a day.
    For any other provider the stamps decide (review H): a month stamped on
    the 1st is stamped at its start, a week stamped on Friday (pandas
    resample("W-FRI")) or a month on its last day (resample("ME")) at its end,
    priced at the stamp. A Sunday stamp from a csv file could be either
    (pandas' default resample("W") ends a week on Sunday), so it is priced at
    the stamp, right for pandas, with a WARNING.

    The Monday curve skips four sessions each week and ends on Presidents'
    Day 2021-02-15, a date the benchmark lacks; the start-stamped monthly
    curve has a bar stamped 2021-01-01, the month-end one bars on Sundays.
    Pricing with the other convention pairs every strategy period with a
    neighbouring one: B&H and beta move."""
    bench = _bench_sessions()
    stamps = pd.date_range(first, last, freq=freq)
    period = pd.DateOffset(months=1) if freq in ("MS", "ME") else pd.DateOffset(weeks=1)
    at_end = _last_close_before(bench, stamps, period)
    at_stamp = _close_on_or_before(bench, stamps)
    closes, other = (at_end, at_stamp) if convention == "start" else (at_stamp, at_end)
    curve = _bars_curve(closes, provider)

    text, _ = _run(tmp_path, monkeypatch, curve, bench, trades=_few_trades(curve),
                   provider=provider)

    _check_bars(text, closes, other)
    note = [ln for ln in text.splitlines() if "can't tell whether" in ln]
    if unclear:
        assert len(note) == 1 and note[0].startswith("WARNING:") and "Sundays" in note[0], text
    else:
        assert note == [], text


#: Calendar bars of several periods: (pandas frequency, first stamp, last stamp,
#: bar length, the length a wrong count gives: one period, or for 3 and 4 weeks
#: the calendar month round 3 took them for).
_MULTI_CALENDAR = {
    "two_weeks": ("2W-SUN", "2020-05-31", "2021-02-14", pd.DateOffset(weeks=2),
                  pd.DateOffset(weeks=1)),
    "three_weeks": ("3W-SUN", "2020-05-31", "2021-03-28", pd.DateOffset(weeks=3),
                    pd.DateOffset(months=1)),
    "four_weeks": ("4W-SUN", "2020-05-31", "2021-03-28", pd.DateOffset(weeks=4),
                   pd.DateOffset(months=1)),
    "two_months": ("2MS", "2020-04-01", "2021-01-01", pd.DateOffset(months=2),
                   pd.DateOffset(months=1)),
}


@pytest.mark.parametrize("kind", ["two_sessions", "three_sessions", "four_sessions",
                                  "two_sessions_last_in_progress", "three_sessions_csv",
                                  *_MULTI_CALENDAR])
def test_multi_period_bars_priced_at_their_last_session(tmp_path, monkeypatch, kind):
    """Bars of several periods from Polygon (a timeframe_multiplier above 1),
    stamped at their start: each is priced at the close of its last session,
    not of its first period (review J).

    Bars of 2 to 4 sessions are told from daily ones, and 2-week bars counted,
    by the benchmark's sessions between stamps (review P, R7). 3- and 4-week
    bars are weeks because their gaps are whole weeks: 4 weeks and a month
    both span about 20 sessions, so Polygon's 3- and 4-week aggregates were
    priced a calendar month on (review N). 2-month bars are counted by their
    calendar spacing. A last bar still in progress (the run was made after
    its first session) is priced at the benchmark's last close (review P,
    R12). On csv data the stamp of a bar of sessions says nothing, so it is
    priced at the stamp with a WARNING (review P, R10)."""
    bench = _bench_sessions()
    provider = "csv" if kind.endswith("_csv") else "polygon"
    if kind in _MULTI_CALENDAR:
        freq, first, last, length, wrong = _MULTI_CALENDAR[kind]
        stamps = pd.date_range(first, last, freq=freq)
        closes = _last_close_before(bench, stamps, length)
        other = _last_close_before(bench, stamps, wrong)
    else:
        k = {"two": 2, "three": 3, "four": 4}[kind.split("_")[0]]
        sessions = bench.loc["2020-06-01":"2021-02-26"].index
        sessions = sessions[:len(sessions) // k * k]
        stamps = sessions[0::k]
        at_last = pd.Series(bench.loc[sessions[k - 1::k]].to_numpy(), index=stamps)
        at_stamp = pd.Series(bench.loc[stamps].to_numpy(), index=stamps)
        closes, other = (at_stamp, at_last) if provider == "csv" else (at_last, at_stamp)
        if kind == "two_sessions_last_in_progress":
            bench = bench.loc[:stamps[-1]]               # the report has the first session only
            closes = closes.copy()
            closes.iloc[-1] = bench.iloc[-1]
            other = closes.iloc[:-1]                     # the last bar left out
    curve = _bars_curve(closes, provider)
    if kind not in _MULTI_CALENDAR:
        curve.index = stamps.tz_localize("UTC")          # Polygon and csv daily bars: UTC midnight

    text, _ = _run(tmp_path, monkeypatch, curve, bench, trades=_few_trades(curve),
                   provider=provider)

    _check_bars(text, closes, other)
    note = [ln for ln in text.splitlines() if "can't tell whether" in ln]
    if provider == "csv":
        assert len(note) == 1 and note[0].startswith("WARNING:") and "bars of 3 sessions" in note[0]
    else:
        assert note == [], text
    assert "before the close of the equity curve's last bar" not in text


def _weekly_sessions(which: str) -> pd.DatetimeIndex:
    """Each week's first or last session in the benchmark fixture: Mondays,
    with Tuesdays after Monday holidays; Fridays, with Thursdays before Friday
    holidays."""
    idx = _bench_sessions().index
    by_week = idx.to_series().groupby(idx.to_period("W"))
    return pd.DatetimeIndex(by_week.min() if which == "first" else by_week.max())


def _monthly_sessions(which: str) -> pd.DatetimeIndex:
    """Each month's first or last session in the benchmark fixture."""
    idx = _bench_sessions().index
    by_month = idx.to_series().groupby(idx.to_period("M"))
    return pd.DatetimeIndex(by_month.min() if which == "first" else by_month.max())


def _mixed_weekdays(share_fridays: float, other_weekday: int) -> pd.DatetimeIndex:
    """39 weekly stamps, about ``share_fridays`` of them on Fridays and the
    rest, spread through the series, on ``other_weekday`` of the same week:
    33 Fridays (85%) for 0.85, 23 (59%) for 0.6."""
    fridays = pd.date_range("2020-06-05", "2021-02-26", freq="W-FRI")
    n_moved = round(len(fridays) * (1 - share_fridays))
    moved = np.zeros(len(fridays), dtype=bool)
    moved[np.linspace(0, len(fridays) - 1, n_moved).round().astype(int)] = True
    return pd.DatetimeIndex(np.where(moved, fridays - pd.Timedelta(days=4 - other_weekday),
                                     fridays))


_STAMPS = {
    "mondays": ("week", lambda: pd.date_range("2020-06-01", "2021-02-22", freq="W-MON"), "start"),
    "first_trading_days": ("week", lambda: _weekly_sessions("first"), "start"),
    "tuesdays": ("week", lambda: pd.date_range("2020-06-02", "2021-02-23", freq="W-TUE"), None),
    "wednesdays": ("week", lambda: pd.date_range("2020-06-03", "2021-02-24", freq="W-WED"), None),
    "thursdays": ("week", lambda: pd.date_range("2020-06-04", "2021-02-25", freq="W-THU"), "end"),
    "last_trading_days": ("week", lambda: _weekly_sessions("last"), "end"),
    "saturdays": ("week", lambda: pd.date_range("2020-06-06", "2021-02-27", freq="W-SAT"), "end"),
    "sundays": ("week", lambda: pd.date_range("2020-06-07", "2021-02-28", freq="W-SUN"), None),
    "fridays_85_wednesdays_15": ("week", lambda: _mixed_weekdays(0.85, 2), "end"),
    "fridays_60_mondays_40": ("week", lambda: _mixed_weekdays(0.60, 0), None),
    "month_day_1": ("month", lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS"), "start"),
    "month_first_trading_days": ("month", lambda: _monthly_sessions("first"), "start"),
    "month_day_7": ("month", lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS")
                    + pd.Timedelta(days=6), "start"),
    "month_day_8": ("month", lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS")
                    + pd.Timedelta(days=7), None),
    "month_day_24": ("month", lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS")
                     + pd.Timedelta(days=23), None),
    "month_day_25": ("month", lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS")
                     + pd.Timedelta(days=24), "end"),
    "month_last_trading_days": ("month", lambda: _monthly_sessions("last"), "end"),
    "month_end": ("month", lambda: pd.date_range("2020-04-30", "2021-03-31", freq="ME"), "end"),
}


@pytest.mark.parametrize("case", list(_STAMPS))
def test_stamp_convention_read_from_the_stamps(case):
    """For a provider that isn't known to stamp at the start (csv here), at
    least 80% of the stamps must agree (review H, P). Weekly: Mondays are
    starts, and a first-trading-day series is still one when Monday holidays
    move some stamps to Tuesday. Thursdays to Saturdays are ends: pandas'
    resample("W-THU") and "W-SAT", or a last-trading-day series with Thursdays
    before Friday holidays. A Tuesday on its own can't be told: pandas'
    resample("W-TUE") labels a week by its closing Tuesday. Wednesdays and
    Sundays can't be told either, nor a 60/40 mix. Monthly: the 1st to the 7th
    are starts (a first trading day is the 4th at the latest), the 25th or
    later ends (a last trading day is the 26th at the earliest), and the 8th
    to the 24th can't be told."""
    unit, make, expected = _STAMPS[case]
    stamps = make()

    assert analyzer._stamp_convention(unit, 1, stamps, "csv") == expected


@pytest.mark.parametrize("provider", ["yahoo", "polygon"])
def test_stamp_convention_known_providers_stamp_at_the_start(provider):
    """yfinance and Polygon stamp a longer bar at its start, whatever its
    weekday; a daily bar's stamp is its session; a bar of several sessions
    from a provider that isn't known to stamp at the start can't be told."""
    fridays = pd.date_range("2020-06-05", "2021-02-26", freq="W-FRI")
    sessions = _bench_sessions().index[::3]

    assert analyzer._stamp_convention("week", 1, fridays, provider) == "start"
    assert analyzer._stamp_convention("session", 3, sessions, provider) == "start"
    assert analyzer._stamp_convention("session", 3, sessions, "csv") is None
    assert analyzer._stamp_convention("session", 1, sessions, "csv") == "end"


def _ny_midnights_in_utc(stamps: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Stamps at New York midnight stored in UTC, as Polygon stamps a bar and
    the analyzer reads it (UTC wall time): an hour off whole days on the far
    side of a DST change."""
    return stamps.tz_localize(_NY).tz_convert("UTC").tz_localize(None)


def _on_first_sessions(stamps: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Each stamp moved to the benchmark fixture's first session on or after it."""
    idx = _bench_sessions().index
    return pd.DatetimeIndex(idx[idx.searchsorted(stamps)])


#: Bar stamps, and the bar length _bar_period must read from them.
_PERIODS = {
    "three_weeks_across_autumn_dst": (
        lambda: _ny_midnights_in_utc(pd.date_range("2020-09-27", "2020-12-20", freq="3W-SUN")),
        ("week", 3)),
    "three_weeks_across_spring_dst": (
        lambda: _ny_midnights_in_utc(pd.date_range("2021-01-03", "2021-03-28", freq="3W-SUN")),
        ("week", 3)),
    "four_weeks": (
        lambda: _ny_midnights_in_utc(pd.date_range("2020-05-31", "2021-03-28", freq="4W-SUN")),
        ("week", 4)),
    "four_weeks_on_first_trading_days": (
        lambda: _ny_midnights_in_utc(_on_first_sessions(
            pd.date_range("2020-03-02", "2021-03-29", freq="4W-MON"))),
        ("week", 4)),
    "three_weeks_fridays": (
        lambda: pd.date_range("2020-06-05", "2021-02-26", freq="3W-FRI"), ("week", 3)),
    "months": (lambda: pd.date_range("2020-04-01", "2021-03-01", freq="MS"), ("month", 1)),
    "months_from_february": (
        lambda: pd.date_range("2021-02-01", "2021-04-01", freq="MS"), ("month", 1)),
    "month_ends": (lambda: pd.date_range("2020-04-30", "2021-03-31", freq="ME"), ("month", 1)),
    "month_ends_from_january": (
        lambda: pd.date_range("2021-01-31", "2021-03-31", freq="ME"), ("month", 1)),
    "two_months": (lambda: pd.date_range("2020-04-01", "2021-03-01", freq="2MS"), ("month", 2)),
    "quarters": (lambda: pd.date_range("2020-04-01", "2021-04-01", freq="QS"), ("month", 3)),
}


@pytest.mark.parametrize("case", list(_PERIODS))
def test_bar_period_weeks_or_months(case):
    """Bars 20 days or more apart are weeks when at least 80% of the gaps are
    whole weeks, and months otherwise (review N): monthly gaps run 28 to 31
    days, quarterly 90 to 92.

    * Polygon stamps a week at New York midnight, stored in UTC, so a gap
      across a DST change is an hour off whole days: 21 days 1 hour across
      the autumn change, 20 days 23 hours across the spring one. Each is a
      whole number of weeks only once rounded to the day; flooring breaks
      the spring gap and ceiling the autumn one, and in these 3-week curves
      one gap in four is enough to fall below 80% (review R).
    * The 80% leaves room for a stamp a holiday moves: 4-week bars stamped on
      each block's first trading day have a Tuesday after Memorial Day 2020,
      so 2 of their 14 gaps (29 and 27 days) aren't whole weeks (review R).
    * A short monthly curve that starts in February has one 28-day gap in
      two, which isn't 80% (review R)."""
    make, expected = _PERIODS[case]

    assert analyzer._bar_period(make()) == expected


@pytest.mark.parametrize("mode", ["all", "single"])
def test_report_passes_the_runs_data_provider(tmp_path, monkeypatch, mode):
    """report.py reads data_provider from the run's snapshot and passes it on,
    in both modes (review H). A Polygon run's Sunday-stamped weeks are then
    known to be stamped at their start, so each is priced at its week's last
    close, with no WARNING. Without the provider a Sunday stamp can't be
    told, and the bar would be priced at its stamp. A Polygon run is
    compared on price only, so the closes are the raw frame's Close."""
    bench = _bench_sessions()
    px = _yf_raw_frame(bench)["Close"]           # the frame _report_run serves
    stamps = pd.date_range("2020-05-31", "2021-02-14", freq="W-SUN")
    closes = _last_close_before(px, stamps, pd.DateOffset(weeks=1))
    at_stamp = _close_on_or_before(px, stamps)
    curve = _bars_curve(closes, "polygon")

    text, _, _ = _report_run(tmp_path, monkeypatch, curve, bench,
                             {"data_provider": "polygon", "price_adjustment": "total_return"},
                             trades=_few_trades(curve), mode=mode)

    exp_bh = closes.iloc[-1] / closes.iloc[0] - 1
    assert abs(exp_bh - (at_stamp.iloc[-1] / at_stamp.iloc[0] - 1)) > 0.003    # separates
    assert _pct(_line(text, BH_PRICE_ONLY)) == pytest.approx(exp_bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert "can't tell whether" not in text


def _run_folder(run_made) -> str:
    """A run folder named as main.py names it on this machine: its local time
    (``datetime.now()``) at ``run_made``, a New York time. "run" (no
    timestamp, as a renamed folder) when ``run_made`` is None."""
    if run_made is None:
        return "run"
    made = datetime.fromtimestamp(pd.Timestamp(run_made, tz=_NY).timestamp())
    return f"r_{made:%Y-%m-%d_%H-%M-%S}"


@pytest.mark.parametrize(
    "end_date, run_made, mode",
    [
        ("2021-02-17", None, "all"),
        ("2026-12-31", "2021-02-17 12:00", "all"),
        (None, "2021-02-17 12:00", "single"),
        ("2021-02-17", "2026-12-07 10:00", "all"),
    ],
    ids=["end_date", "run_date_with_default_end_date", "run_date_single_file",
         "end_date_before_run_date"],
)
def test_last_bar_priced_where_the_runs_data_stops(tmp_path, monkeypatch, end_date, run_made,
                                                   mode):
    """A weekly run whose data stops on a Wednesday has its last bar marked at
    that day's close, so the last point is priced there, not at the week's
    Friday: through report.py on the run folder (review B and I).

    The data stops at the earlier of the snapshot's end_date and the day the
    run was made, which main.py puts in the run folder's name. config.py ships
    end_date 2026-12-31, and end_date None runs to the day of the run, so for
    those the folder's date is the cap; a folder made after a past end_date
    leaves end_date the cap (review P, R8). main.py stamps the folder with its
    local time, so the folder is named with the moment the run was made
    (``run_made``, New York time) in this machine's zone, as main.py would
    name it here. On a live weekly Yahoo run (AAPL/MSFT/NVDA, 2015-2024) this
    cap makes the report's SPY buy-and-hold equal the terminal's (241.54%)."""
    run_name = _run_folder(run_made)
    bench = _bench_sessions()
    stop = pd.Timestamp("2021-02-17")                     # a Wednesday
    stamps = pd.date_range("2020-06-01", "2021-02-15", freq="W-MON")
    closes = pd.Series([bench.loc[:min(d + pd.Timedelta(days=6), stop)].iloc[-1] for d in stamps],
                       index=stamps)
    curve = _bars_curve(closes, "yahoo")
    snapshot = {"data_provider": "yahoo", "price_adjustment": "total_return",
                "end_date": end_date}

    text, _, _ = _report_run(tmp_path, monkeypatch, curve, bench, snapshot,
                             trades=_few_trades(curve), mode=mode, run_name=run_name)

    friday = bench.loc[:pd.Timestamp("2021-02-19")].iloc[-1]
    assert abs(friday / closes.iloc[0] - closes.iloc[-1] / closes.iloc[0]) > 0.003  # separates
    assert _pct(_line(text, BH)) == pytest.approx(closes.iloc[-1] / closes.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)


_LAST_BAR_LEFT_OUT = "before the close of the equity curve's last bar"


@pytest.mark.parametrize(
    "stop, run_made, kept",
    [
        ("2021-02-17", "2021-02-17 18:00", True),
        ("2021-02-22", "2021-02-22 18:00", True),
        ("2021-02-17", None, False),
        ("2021-04-01", None, True),
        ("2020-12-31", None, True),
    ],
    ids=["wednesday_stop", "monday_stop", "no_run_date", "good_friday_label",
         "new_years_day_label"],
)
def test_partial_last_week_labelled_with_its_coming_friday(tmp_path, monkeypatch, stop,
                                                           run_made, kept):
    """CSV data resampled with resample("W-FRI") whose data stops on ``stop``:
    pandas labels the unfinished week with the coming Friday and marks it at
    ``stop``'s close, as the run's terminal does. The report is made the same
    day, so SPY's data stops there too (review M).

    * The run folder's date caps the last bar below its Friday stamp, and the
      bar is kept and priced at ``stop``'s close, not left out with the B&H a
      week short. A Monday stop is 4 sessions before the label, and raises
      no coverage WARNING.
    * With no date in the folder name (a renamed folder) and config.py's
      future end_date, nothing caps the bar: it is left out, and a WARNING
      says where the SPY figures stop.
    * A week labelled Good Friday (2021-04-02) whose data stops on Thursday
      is complete: SPY has no session between, so the bar is kept and priced
      at Thursday's close, with no cap and no WARNING. So is a week labelled
      New Year's Day 2021-01-01 whose data stops on Thursday 2020-12-31, where
      SPY's next session is in the next year (review R)."""
    bench = _bench_sessions()
    stop = pd.Timestamp(stop)
    stamps = pd.date_range("2020-06-05", stop + pd.offsets.Week(weekday=4), freq="W-FRI")
    closes = pd.Series([bench.loc[:min(d, stop)].iloc[-1] for d in stamps], index=stamps)
    curve = _bars_curve(closes, "csv")
    snapshot = {"data_provider": "csv", "price_adjustment": "total_return",
                "end_date": "2026-12-31"}

    text, _, _ = _report_run(tmp_path, monkeypatch, curve, bench.loc[:stop], snapshot,
                             trades=_few_trades(curve), run_name=_run_folder(run_made))

    priced = closes if kept else closes.iloc[:-1]
    assert abs(closes.iloc[-1] / closes.iloc[-2] - 1) > 0.003                 # separates
    assert _pct(_line(text, BH)) == pytest.approx(priced.iloc[-1] / priced.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert "covers only" not in text
    left_out = [ln for ln in text.splitlines() if _LAST_BAR_LEFT_OUT in ln]
    if kept:
        assert left_out == [], text
    else:
        assert len(left_out) == 1 and left_out[0].startswith("WARNING:"), text
        assert f"{stop:%Y-%m-%d}, before" in left_out[0] and f"({stamps[-1]:%Y-%m-%d})" in left_out[0]
        assert left_out[0].endswith(f"stop at the bar of {stamps[-2]:%Y-%m-%d}.")


def test_start_stamped_week_after_the_benchmarks_last_close_is_left_out(tmp_path, monkeypatch):
    """A bar stamped at its period's start has begun on its stamp, so the
    benchmark needs a close on or after the stamp (review M). SPY's data ends
    Friday 2021-01-08 here, while Polygon's Sunday-stamped curve runs on to
    2021-02-14. The week stamped Sunday 01-10 starts two days after SPY's last
    close and before its next session; priced at that Friday's close, it would
    pair the week's strategy return with no benchmark move. It is left out,
    with the later weeks: the coverage WARNING names SPY's window, and the
    figures cover the weeks stamped on or before 01-08."""
    bench = _bench_sessions()
    stamps = pd.date_range("2020-05-31", "2021-02-14", freq="W-SUN")
    closes = _last_close_before(bench, stamps, pd.DateOffset(weeks=1))
    curve = _bars_curve(closes, "polygon")
    stop = pd.Timestamp("2021-01-08")

    text, _ = _run(tmp_path, monkeypatch, curve, bench.loc[:stop], trades=_few_trades(curve),
                   provider="polygon")

    kept = closes.loc[:stop]
    s_ret = (BETA * kept.pct_change()).iloc[1:]
    b_ret = kept.pct_change().iloc[1:]
    _, exp_alpha = _beta_alpha(s_ret, b_ret, TD)
    after = closes.index[closes.index > stop][0]                 # Sunday 2021-01-10
    wrong_s = pd.concat([s_ret, pd.Series([BETA * (closes[after] / kept.iloc[-1] - 1)], [after])])
    wrong_b = pd.concat([b_ret, pd.Series([0.0], [after])])
    _, wrong_alpha = _beta_alpha(wrong_s, wrong_b, TD)
    assert abs(exp_alpha - wrong_alpha) > 1e-3                   # separates
    assert _pct(_line(text, BH)) == pytest.approx(kept.iloc[-1] / kept.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)
    assert any(ln.startswith("WARNING:") and "covers only" in ln for ln in text.splitlines())
    assert _LAST_BAR_LEFT_OUT not in text


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_run_date_never_caps_a_bar_before_its_own_stamp(tmp_path, monkeypatch, kind):
    """The run folder's date can be a day off: main.py names the folder with
    its machine's local time, and report.py reads it in its own. A run made in
    Los Angeles at 13:30 on 2021-02-17 has that day's close, and its folder
    read in Tokyo gives 2021-02-16. The cap never moves a daily bar, or a bar
    stamped at its week's start, before its own stamp, so the report is the
    same in every zone (review O). The folders here are named for a day
    before the last bar: 2021-02-16 for a daily run whose data ends 02-17,
    and Sunday 2021-01-10 for a weekly run made during Monday 01-11's
    session."""
    bench = _bench_sessions()
    if kind == "daily":
        closes = bench.loc["2020-06-01":"2021-02-17"]
        early = bench.loc[:"2021-02-16"].iloc[-1]           # what a cap at 02-16 would give
        run_made = "2021-02-16 20:00"
    else:
        stop = pd.Timestamp("2021-01-11")
        stamps = pd.date_range("2020-06-01", stop, freq="W-MON")
        closes = pd.Series([bench.loc[:min(d + pd.Timedelta(days=6), stop)].iloc[-1]
                            for d in stamps], index=stamps)
        early = bench.loc[:"2021-01-10"].iloc[-1]           # Friday 01-08
        run_made = "2021-01-10 20:00"
    curve = _bars_curve(closes, "yahoo")
    snapshot = {"data_provider": "yahoo", "price_adjustment": "total_return",
                "end_date": "2026-12-31"}

    text, _, _ = _report_run(tmp_path, monkeypatch, curve, bench, snapshot,
                             trades=_few_trades(curve), run_name=_run_folder(run_made))

    assert abs(early / closes.iloc[-1] - 1) > 0.003                             # separates
    assert _pct(_line(text, BH)) == pytest.approx(closes.iloc[-1] / closes.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)


@pytest.mark.parametrize(
    "tz, folder_stamp, ny_date",
    [("XYZ-14", "2021-02-17_10-00-00", "2021-02-16"),
     ("XYZ+12", "2021-02-17_22-00-00", "2021-02-18")],
    ids=["utc_plus_14", "utc_minus_12"],
)
def test_run_folder_date_read_in_the_machines_zone(tz, folder_stamp, ny_date):
    """main.py names a run folder with datetime.now(), its machine's local
    time, so report.py reads the stamp in its own machine's zone and converts
    it to a New York date (review I). The zone is the process's, so this runs
    report._run_folder_date in a child process with TZ set (honoured on
    Windows, Linux and macOS): 10:00 at UTC+14 is 15:00 the day before in New
    York, and 22:00 at UTC-12 is 05:00 the next day. Reading the stamp as UTC
    gives 2021-02-17 in both (review P, R9)."""
    import os
    import subprocess

    repo = Path(__file__).resolve().parents[1]
    code = ("import pathlib, report; "
            f"print(report._run_folder_date(pathlib.Path('r_{folder_stamp}')).date())")
    out = subprocess.run([sys.executable, "-c", code], cwd=repo, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", env={**os.environ, "TZ": tz},
                         timeout=300)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == ny_date


#: NYSE early closes (13:00) in the intraday fixtures' window.
_EARLY_CLOSES = pd.to_datetime(["2020-11-27", "2020-12-24", "2021-11-26", "2022-11-25"])


def _rth_hourly(daily: pd.Series) -> pd.Series:
    """An engine-written hourly curve on regular hours: Yahoo bars opening at
    09:30-15:30 New York time (the last one runs 15:30-16:00), or 09:30-12:30
    on an early-close day, stored in UTC across the DST changes. The engine
    marks each bar at its close, so the last bar of each day carries the day's
    closing equity (``daily``); the others wander."""
    stamps, values = [], []
    prev = INIT
    for day, close in daily.items():
        opens = ["09:30", "10:30", "11:30", "12:30"]
        if day not in _EARLY_CLOSES:
            opens += ["13:30", "14:30", "15:30"]
        for k, hhmm in enumerate(opens):
            stamps.append(pd.Timestamp(f"{day:%Y-%m-%d} {hhmm}", tz=_NY).tz_convert("UTC"))
            values.append(close if hhmm == opens[-1]
                          else prev * (1 + 0.004 * np.sin(k + len(stamps))))
        prev = close
    return pd.Series(values, index=pd.DatetimeIndex(stamps), name="Equity")


def test_intraday_curve_compared_at_the_session_close(tmp_path, monkeypatch):
    """report.py --all on an "H" run, where TRADING_DAYS_PER_YEAR is the run's
    1,638 bars per year. Beta and alpha come from the session closes, so they
    are annualised on 252 sessions, not on 1,638 bars (review A): that put
    alpha at a large wrong figure for this curve, whose closes are exactly
    BETA x the benchmark."""
    from helpers.timeframe_utils import get_bars_per_year

    bench = _bench_full()
    daily = _curve(bench, None)
    # csv: an as-supplied run is compared on total return, the series the
    # curve is BETA x of. (A Yahoo H run is price-only: see the next test.)
    snapshot = {"data_provider": "csv", "price_adjustment": "total_return",
                "timeframe": "H", "timeframe_multiplier": 1}

    text, _, _ = _report_run(tmp_path, monkeypatch, _rth_hourly(daily), bench, snapshot,
                             trades=_trades(daily))

    bh, alpha, _ = _expected(daily, bench)
    assert get_bars_per_year(snapshot) == 1638
    s_ret = daily.pct_change().iloc[1:]
    b_ret = bench.loc[daily.index].pct_change().iloc[1:]
    assert abs(_beta_alpha(s_ret, b_ret, 1638)[1] - alpha) > 0.2      # separates
    assert _pct(_line(text, BH)) == pytest.approx(bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert "New York close (16:00, or 13:00 on an early-close day" in text
    assert "252 sessions" in text


@pytest.mark.parametrize("timeframe", ["H", "MIN"])
def test_yahoo_intraday_run_is_price_only(tmp_path, monkeypatch, timeframe):
    """Yahoo sends no adjusted close for intraday bars, so a Yahoo H/MIN run
    trades on price-only data even with price_adjustment "total_return", and
    the terminal's SPY B&H (from the run's own SPY bars) is price-only too.
    The report compares on that basis: SPY's split-adjusted close without
    dividends, at the session closes, with the price-only WARNING."""
    bench = _bench_full()
    daily = _curve(bench, None)
    snapshot = {"data_provider": "yahoo", "price_adjustment": "total_return",
                "timeframe": timeframe, "timeframe_multiplier": 1 if timeframe == "H" else 30}

    text, yf_calls, raw = _report_run(tmp_path, monkeypatch, _rth_hourly(daily), bench,
                                      snapshot, trades=_trades(daily))

    assert yf_calls and all(c["auto_adjust"] is False for c in yf_calls)
    close = raw.loc[daily.index, "Close"]
    assert _pct(_line(text, BH_PRICE_ONLY)) == pytest.approx(
        close.iloc[-1] / close.iloc[0] - 1, abs=5e-5)
    warnings = [ln for ln in text.splitlines() if ln.startswith("WARNING:")]
    assert len(warnings) == 1 and "intraday bars are not adjusted for dividends" in warnings[0]


def _bench_random() -> pd.Series:
    """Like ``_bench_full``, but with independent daily returns (seeded), as a
    real index has: a sample that holds part of the next session's move then
    cannot pass for the session's own close."""
    idx = pd.bdate_range("2020-12-01", periods=N_BARS + 2 * PAD)
    r = np.random.default_rng(563).normal(0.0003, 0.01, len(idx))
    r[0] = 0.0
    return pd.Series(300.0 * np.cumprod(1.0 + r), index=idx, name="Benchmark_Price")


def _session_hours_curve(daily: pd.Series) -> pd.Series:
    """A 23-hour futures-style hourly curve, stored in UTC as the engine writes
    it. Between two session closes the hourly bars run from the previous
    close to 16:00 (the 16:00 bar closes at 17:00, CME's daily break), then
    from 18:00 the evening before the session to the bar that closes at its
    close (15:00, or 12:00 on an early-close day). The curve makes an equal
    share of each close-to-close move in every bar, so part of the move
    happens in the evening, as it does for futures, and the last bar before
    each close carries the session's closing equity (``daily``). The last
    bars of the UTC day, 16:00 and 18:00 New York time (19:00 in summer),
    already hold part of the next session's move."""
    stamps, values = [], []
    dates = daily.index

    def close_hour(day):
        return 13 if day in _EARLY_CLOSES else 16

    for j, day in enumerate(dates):
        start = daily.iloc[j - 1] if j else daily.iloc[0]
        growth = daily.iloc[j] / start
        tail = (list(pd.date_range(dates[j - 1] + pd.Timedelta(hours=close_hour(dates[j - 1])),
                                   dates[j - 1] + pd.Timedelta(hours=16), freq="h"))
                if j else [])
        opens = tail + list(pd.date_range(day - pd.Timedelta(hours=6),
                                          day + pd.Timedelta(hours=close_hour(day) - 1), freq="h"))
        for m, t in enumerate(opens, start=1):
            stamps.append(t.tz_localize(_NY).tz_convert("UTC"))
            values.append(start * growth ** (m / len(opens)))
    return pd.Series(values, index=pd.DatetimeIndex(stamps), name="Equity")


def test_extended_hours_curve_sampled_at_the_new_york_close(tmp_path, monkeypatch):
    """A 23-hour curve (bars every hour from 18:00 to 16:00 New York time) is
    read in New York time and taken at the bar that closes at SPY's close, not
    at the UTC calendar day's last bar, which is an evening bar of the next
    session (review C). Run with the run's 1,638 bars per year, as an H
    report gets them."""
    bench = _bench_random()
    daily = _curve(bench, None)
    hourly = _session_hours_curve(daily)

    text, calls = _run(tmp_path, monkeypatch, hourly, bench, trades=_trades(daily),
                       trading_days=1638)

    bh, alpha, _ = _expected(daily, bench)
    utc_day_last = hourly.groupby(hourly.index.tz_localize(None).normalize()).last()
    utc_day_last = utc_day_last.loc[utc_day_last.index.intersection(daily.index)]
    old_beta, _ = _beta_alpha(utc_day_last.pct_change().iloc[1:],
                              bench.loc[utc_day_last.index].pct_change().iloc[1:], TD)
    assert abs(old_beta - BETA) > 0.02                                  # separates
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert _pct(_line(text, BH)) == pytest.approx(bh, abs=5e-5)
    assert calls[0] == (daily.index[0], daily.index[-1])


def _extended_hours_curve(daily: pd.Series, after_early_close: float) -> pd.Series:
    """An extended-hours hourly curve (Polygon's aggregates include pre- and
    post-market): bars opening 04:00-19:00 New York time, stored in UTC. The
    bar that closes at the session's close (15:00, or 12:00 on an early-close
    day) carries the closing equity (``daily``). After an early close the
    curve moves by ``after_early_close`` until the next session, as a futures
    position can; other bars wander."""
    stamps, values = [], []
    prev = INIT
    for day, close in daily.items():
        close_bar = 12 if day in _EARLY_CLOSES else 15
        for hour in range(4, 20):
            stamps.append((day + pd.Timedelta(hours=hour)).tz_localize(_NY).tz_convert("UTC"))
            if hour == close_bar:
                values.append(close)
            elif hour > close_bar:
                values.append(close * (after_early_close if close_bar == 12
                                       else 1 + 0.003 * np.sin(hour)))
            else:
                values.append(prev * (1 + 0.003 * np.cos(hour + len(stamps))))
        prev = close
    return pd.Series(values, index=pd.DatetimeIndex(stamps), name="Equity")


def test_early_close_sessions_sampled_at_13_00(tmp_path, monkeypatch):
    """On an NYSE early-close day (2020-12-24, 2021-11-26 here) SPY's daily
    close is the 13:00 close, so an extended-hours curve is taken at its bar
    that closes at 13:00, not at the one that closes at 16:00, three hours
    of after-hours moves later (review K). The closes come from
    exchange_calendars' XNYS schedule."""
    bench = _bench_random()
    daily = _curve(bench, None)
    assert daily.index.isin(_EARLY_CLOSES).sum() == 2
    hourly = _extended_hours_curve(daily, after_early_close=1.10)

    text, _ = _run(tmp_path, monkeypatch, hourly, bench, trades=_trades(daily),
                   trading_days=1638)

    bh, alpha, _ = _expected(daily, bench)
    ny = hourly.copy()
    ny.index = ny.index.tz_convert(_NY).tz_localize(None)
    at_16 = ny[ny.index.hour < 16].groupby(ny[ny.index.hour < 16].index.normalize()).last()
    at_16 = at_16.loc[daily.index]
    old_beta, _ = _beta_alpha(at_16.pct_change().iloc[1:],
                              bench.loc[daily.index].pct_change().iloc[1:], TD)
    assert abs(old_beta - BETA) > 0.01                                  # separates
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert _pct(_line(text, BH)) == pytest.approx(bh, abs=5e-5)


def test_intraday_curve_closes_on_benchmark_holidays_are_left_out(tmp_path, monkeypatch):
    """CME equity futures trade until 13:00 on some exchange holidays (MLK
    Day, Presidents' Day), so a futures curve has a close on dates SPY lacks.
    Both return series are taken on SPY's sessions only, so the strategy's
    return across a holiday pairs with SPY's (review L). Here the curve moves
    3% on each holiday and is back on its BETA x SPY path at the next close."""
    holidays = pd.to_datetime(["2021-01-18", "2021-02-15", "2021-05-31", "2021-07-05",
                               "2021-09-06"])
    full = _bench_random()
    spy = full.drop(holidays)
    window = full.iloc[PAD:PAD + N_BARS].index
    sessions = window.difference(holidays)
    closes = pd.Series(INIT * np.cumprod(1.0 + BETA * spy.loc[sessions].pct_change().fillna(0.0)),
                       index=sessions)
    on_days = closes.reindex(window).ffill() * np.where(window.isin(holidays), 1.03, 1.0)
    hourly = _rth_hourly(pd.Series(on_days.to_numpy(), index=window))

    text, _ = _run(tmp_path, monkeypatch, hourly, spy, trades=_trades(closes))

    s_ret = closes.pct_change().iloc[1:]
    b_ret = spy.loc[sessions].pct_change().iloc[1:]
    _, exp_alpha = _beta_alpha(s_ret, b_ret, TD)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)
    assert _pct(_line(text, BH)) == pytest.approx(
        spy.loc[sessions[-1]] / spy.loc[sessions[0]] - 1, abs=5e-5)


# ---------------------------------------------------------------------------
# 3: the benchmark is on the run's price basis
# ---------------------------------------------------------------------------

DIV_EVERY = 63       # a dividend roughly once a quarter
DIV_YIELD = 0.004    # 0.4% each


def _yf_raw_frame(adjusted: pd.Series) -> pd.DataFrame:
    """What Yahoo stores: the as-traded (split-adjusted) Close, and an Adj
    Close that also takes dividends out. Before each ex-date the Close sits
    above Adj Close by the dividends still to come."""
    i = np.arange(len(adjusted))
    later_divs = (len(adjusted) - 1) // DIV_EVERY - i // DIV_EVERY
    close = adjusted.values * (1.0 + DIV_YIELD) ** later_divs
    return pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                         "Close": close, "Adj Close": adjusted.values,
                         "Volume": 1_000_000}, index=adjusted.index)


def _fake_yf_download(raw: pd.DataFrame, calls: list):
    """``yf.download`` for one ticker: the [start, end) slice of ``raw``, put
    through yfinance's own adjustment step (``history.py``: ``auto_adjust`` ->
    ``utils.auto_adjust``, elif ``back_adjust`` -> ``utils.back_adjust``), with
    the (field, ticker) MultiIndex 0.2.65 returns."""
    def download(ticker, start=None, end=None, progress=False, auto_adjust=None,
                 back_adjust=False, **kwargs):
        calls.append({"auto_adjust": auto_adjust, "back_adjust": back_adjust})
        df = raw.loc[(raw.index >= pd.Timestamp(start)) & (raw.index < pd.Timestamp(end))]
        if auto_adjust:
            df = yf_utils.auto_adjust(df)
        elif back_adjust:
            df = yf_utils.back_adjust(df)
        df = df.copy()
        df.columns = pd.MultiIndex.from_tuples([(c, ticker) for c in df.columns],
                                               names=["Price", "Ticker"])
        return df

    return download


def _short_raw():
    idx = pd.bdate_range("2023-01-02", periods=200)
    adjusted = pd.Series(np.linspace(380.0, 420.0, len(idx)), index=idx)
    return _yf_raw_frame(adjusted)


def test_old_download_options_dropped_dividends():
    """Why the old call was wrong for a total-return run: back_adjust leaves
    the dividend-bearing Close in place and drops Adj Close."""
    raw = _short_raw()
    back = yf_utils.back_adjust(raw)
    assert "Adj Close" not in back.columns
    np.testing.assert_allclose(back["Close"].values, raw["Close"].values)
    assert not np.allclose(raw["Close"].values, raw["Adj Close"].values)


def test_total_return_download_is_dividend_adjusted(monkeypatch):
    calls = []
    raw = _short_raw()
    monkeypatch.setattr(data_handler.yf, "download", _fake_yf_download(raw, calls))
    out = data_handler.download_benchmark_data(
        "SPY", pd.Timestamp("2023-01-10"), pd.Timestamp("2023-09-20"))
    assert calls == [{"auto_adjust": True, "back_adjust": False}]
    got = out["Benchmark_Price"]
    np.testing.assert_allclose(got.values, raw.loc[got.index, "Adj Close"].values)
    assert got.iloc[-1] / got.iloc[0] != pytest.approx(
        raw.loc[got.index[-1], "Close"] / raw.loc[got.index[0], "Close"])


def test_price_only_download_excludes_dividends(monkeypatch):
    calls = []
    raw = _short_raw()
    monkeypatch.setattr(data_handler.yf, "download", _fake_yf_download(raw, calls))
    out = data_handler.download_benchmark_data(
        "SPY", pd.Timestamp("2023-01-10"), pd.Timestamp("2023-09-20"), price_only=True)
    assert calls == [{"auto_adjust": False, "back_adjust": False}]
    got = out["Benchmark_Price"]
    np.testing.assert_allclose(got.values, raw.loc[got.index, "Close"].values)


def test_benchmark_index_is_tz_naive(monkeypatch):
    """A tz-aware download (other yfinance versions / sources) is normalised to
    the tz-naive dates the rest of the report uses."""
    calls = []
    fake = _fake_yf_download(_short_raw(), calls)

    def tz_aware(*a, **k):
        df = fake(*a, **k)
        df.index = df.index.tz_localize("America/New_York")
        return df

    monkeypatch.setattr(data_handler.yf, "download", tz_aware)
    out = data_handler.download_benchmark_data(
        "SPY", pd.Timestamp("2023-01-10"), pd.Timestamp("2023-03-20"))
    assert out.index.tz is None
    assert out.index[0] == pd.Timestamp("2023-01-03")


def _report_run(tmp_path, monkeypatch, curve, bench, snapshot, trades=None, mode="all",
                run_name="run"):
    """``report.py`` end to end on a run folder: ``analyzer_csvs/Port/Strat.csv``
    and its ``Strat_equity.csv`` beside a ``config_snapshot.json`` built from
    ``snapshot``. yfinance is the stand-in above, serving ``bench`` as the
    total-return (Adj Close) side of a raw frame with dividends. ``mode`` is
    ``"all"`` (``report.py --all <run>``) or ``"single"`` (``report.py <csv>``).
    ``run_name`` is the run folder's name; main.py's are ``<name>_<timestamp>``.
    Returns the overall-metrics text, the yfinance calls and the raw frame."""
    import report as report_cli

    raw = _yf_raw_frame(bench)
    run_dir = tmp_path / run_name
    csv_dir = run_dir / "analyzer_csvs" / "Port"
    csv_dir.mkdir(parents=True)
    (run_dir / "config_snapshot.json").write_text(json.dumps(
        {"initial_capital": INIT, "risk_free_rate": RF, **snapshot}))
    (_trades(curve) if trades is None else trades).to_csv(csv_dir / "Strat.csv", index=False)
    curve.rename_axis("Date").to_csv(csv_dir / "Strat_equity.csv")

    yf_calls = []
    monkeypatch.setattr(data_handler.yf, "download", _fake_yf_download(raw, yf_calls))
    seen = _capture_summary(monkeypatch)
    target = ["--all", str(run_dir)] if mode == "all" else [str(csv_dir / "Strat.csv")]
    monkeypatch.setattr(sys, "argv", ["report.py", *target])
    report_cli.main()
    return seen["text"], yf_calls, raw


@pytest.mark.parametrize(
    "provider, adjustment, price_only, basis_warning",
    [
        ("polygon", "total_return", True, "price-only data"),
        ("yahoo", "total_return", False, None),
        ("norgate", "total_return", False, None),
        ("yahoo", "none", True, "price-only data"),
        ("csv", "total_return", False, "may not be the run's basis"),
        ("parquet", "none", False, "may not be the run's basis"),
        ("merged", "none", False, "may not be the run's basis"),
    ],
    ids=["polygon", "yahoo", "norgate", "price_adjustment_none", "csv_as_supplied",
         "parquet_none_as_supplied", "merged_none_as_supplied"],
)
def test_benchmark_basis_follows_the_runs_snapshot(tmp_path, monkeypatch, provider,
                                                   adjustment, price_only, basis_warning):
    """End to end through ``report.py --all`` on a run folder: the run's
    config_snapshot.json picks the benchmark's price basis. A Polygon run
    (split-only ``adjusted=true`` bars) is compared with SPY's price return,
    a Yahoo/Norgate run with its total return, and the line says which. A
    csv/parquet run is as supplied even with ``price_adjustment: "none"``,
    which those providers never read (review D)."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")

    text, yf_calls, raw = _report_run(tmp_path, monkeypatch, curve, bench,
                                      {"data_provider": provider, "price_adjustment": adjustment})

    assert yf_calls and all(c["auto_adjust"] is (not price_only) for c in yf_calls)
    naive = curve.index.tz_localize(None)
    column = "Close" if price_only else "Adj Close"
    prices = raw.loc[naive, column]
    expected_bh = prices.iloc[-1] / prices.iloc[0] - 1
    other = raw.loc[naive, "Adj Close" if price_only else "Close"]
    assert abs(expected_bh - (other.iloc[-1] / other.iloc[0] - 1)) > 0.005
    assert _pct(_line(text, BH_PRICE_ONLY if price_only else BH)) == pytest.approx(
        expected_bh, abs=5e-5)
    basis_lines = [ln for ln in text.splitlines()
                   if ln.startswith("WARNING:") and "covers only" not in ln]
    if basis_warning is None:
        assert basis_lines == []
    else:
        assert len(basis_lines) == 1 and basis_warning in basis_lines[0]


def test_single_file_mode_reads_the_runs_basis(tmp_path, monkeypatch):
    """``report.py <csv>`` on a CSV inside a run folder takes the price basis
    from that run's snapshot, as ``--all`` does (review F)."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")

    text, yf_calls, raw = _report_run(tmp_path, monkeypatch, curve, bench,
                                      {"data_provider": "polygon",
                                       "price_adjustment": "total_return"},
                                      mode="single")

    assert yf_calls and all(c["auto_adjust"] is False for c in yf_calls)
    prices = raw.loc[curve.index.tz_localize(None), "Close"]
    assert _pct(_line(text, BH_PRICE_ONLY)) == pytest.approx(
        prices.iloc[-1] / prices.iloc[0] - 1, abs=5e-5)
    assert any(ln.startswith("WARNING:") and "price-only data" in ln for ln in text.splitlines())


def test_no_snapshot_says_basis_is_unknown(tmp_path, monkeypatch):
    """No config_snapshot.json, or one that cannot be read, leaves the basis
    unknown: total return, with a WARNING that says so (review G)."""
    import report as report_cli

    bench = _bench_full()
    text, _ = _run(tmp_path, monkeypatch, _curve(bench, "UTC"), bench)
    assert "price basis is unknown (no readable config_snapshot.json)" in text
    assert _line(text, BH) != "N/A"
    (tmp_path / "config_snapshot.json").write_text("{not json")
    assert report_cli._load_price_basis(tmp_path) is None


# ---------------------------------------------------------------------------
# #629: tz-aware benchmark frames, and a supplied benchmark curve
# ---------------------------------------------------------------------------

def _figures(text: str, bh_label: str = BH):
    """The three benchmark lines as printed."""
    return _line(text, bh_label), _line(text, BETA_LINE), _line(text, ALPHA_LINE)


def _warnings(text: str) -> list:
    return [ln for ln in text.splitlines() if ln.startswith("WARNING:")]


@pytest.mark.parametrize("curve_tz", ["UTC", None], ids=["engine_curve_utc", "tz_naive_curve"])
@pytest.mark.parametrize("bench_tz", ["UTC", _NY])
def test_tz_aware_benchmark_frame_gives_the_tz_naive_figures(tmp_path, monkeypatch, curve_tz,
                                                              bench_tz):
    """A download replaced with one that returns tz-aware dates (run_rotation's
    UTC-stamped SPY timeline, #629) gives the figures the tz-naive frame gives.
    On main the report stopped with ``TypeError: Cannot compare tz-naive and
    tz-aware datetime-like objects`` and wrote no PDF."""
    bench = _bench_full()
    curve = _curve(bench, curve_tz)

    naive_text, _ = _run(tmp_path / "naive", monkeypatch, curve, bench)
    aware_text, calls = _run(tmp_path / "aware", monkeypatch, curve, bench, bench_tz=bench_tz)

    assert len(calls) == 1
    assert _figures(aware_text) == _figures(naive_text)
    bh, alpha, _ = _expected(curve, bench)
    assert _pct(_line(aware_text, BH)) == pytest.approx(bh, abs=5e-5)
    assert float(_line(aware_text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(aware_text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert _warnings(aware_text) == _warnings(naive_text)
    assert (tmp_path / "aware" / "reports" / "Strat" / "Strat.pdf").exists()


def test_tz_aware_benchmark_frame_is_returned_on_wall_time_dates(monkeypatch):
    """Everything after ``_benchmark_inputs`` (the summary, the charts, the PDF's
    report data) gets tz-naive benchmark dates, and the frame the download
    returned is not changed in place."""
    bench = _bench_full()
    curve = _curve(bench, None)
    downloaded = bench.to_frame()
    downloaded.index = downloaded.index.tz_localize("UTC")
    monkeypatch.setattr(data_handler, "download_benchmark_data", lambda *a, **k: downloaded)

    frame, b_ret, s_ret, prices, *_ = analyzer._benchmark_inputs(
        "SPY", curve, curve.pct_change().dropna(), curve, curve.index[0], curve.index[-1],
        ("total_return", "test"))

    assert frame.index.tz is None and prices.index.tz is None and b_ret.index.tz is None
    assert frame.index.equals(bench.index)
    assert downloaded.index.tz is not None
    assert len(b_ret) == len(s_ret) == len(curve) - 1


@pytest.mark.parametrize("curve_tz", ["UTC", None], ids=["engine_curve_utc", "tz_naive_curve"])
def test_supplied_benchmark_curve_is_used_instead_of_the_download(tmp_path, monkeypatch,
                                                                  curve_tz):
    """``BENCHMARK_CURVE`` replaces the download: nothing is downloaded, the
    figures are those of the same prices downloaded, and the report says where
    the benchmark came from (its price basis is the caller's, so the line reads
    "as supplied")."""
    bench = _bench_full()
    curve = _curve(bench, curve_tz)

    down_text, down_calls = _run(tmp_path / "download", monkeypatch, curve, bench)
    text, calls = _run(tmp_path / "supplied", monkeypatch, curve, bench, bench_curve=bench,
                       price_basis=("price_only", "polygon adjusted=true"))

    assert len(down_calls) == 1 and calls == []
    assert _figures(text, BH_SUPPLIED) == _figures(down_text)
    bh, alpha, _ = _expected(curve, bench)
    assert _pct(_line(text, BH_SUPPLIED)) == pytest.approx(bh, abs=5e-5)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert "BENCHMARK_CURVE" in text and "BENCHMARK_CURVE" not in down_text
    assert _warnings(text) == []
    assert (tmp_path / "supplied" / "reports" / "Strat" / "Strat.pdf").exists()


@pytest.mark.parametrize("stamps", ["utc_midnight", "new_york_midnight",
                                    "new_york_midnight_in_utc", "name_and_order"])
def test_supplied_benchmark_curve_is_read_at_its_wall_time_dates(tmp_path, monkeypatch, stamps):
    """A tz-aware ``BENCHMARK_CURVE`` (run_rotation's SPY ``portfolio_timeline``
    is UTC-stamped) is read at its dates, whatever the zone, the time of day,
    the Series' name or its order."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    if stamps == "utc_midnight":
        supplied = bench.set_axis(bench.index.tz_localize("UTC"))
    elif stamps == "new_york_midnight":
        supplied = bench.set_axis(bench.index.tz_localize(_NY))
    elif stamps == "new_york_midnight_in_utc":        # 04:00 / 05:00 UTC
        supplied = bench.set_axis(bench.index.tz_localize(_NY).tz_convert("UTC"))
    else:
        supplied = bench.set_axis(bench.index.tz_localize("UTC")).rename("Equity").iloc[::-1]

    text, calls = _run(tmp_path, monkeypatch, curve, bench.iloc[:0], bench_curve=supplied)

    assert calls == []
    bh, alpha, _ = _expected(curve, bench)
    assert _pct(_line(text, BH_SUPPLIED)) == pytest.approx(bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert _warnings(text) == []


def test_supplied_benchmark_curve_stamped_at_the_session_close(tmp_path, monkeypatch):
    """Daily closes stamped at 21:00 UTC (a csv or parquet file's session
    close) are that session's close."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    supplied = bench.set_axis(bench.index.tz_localize("UTC") + pd.Timedelta(hours=21))

    text, _ = _run(tmp_path, monkeypatch, curve, bench.iloc[:0], bench_curve=supplied)

    bh, alpha, _ = _expected(curve, bench)
    assert _pct(_line(text, BH_SUPPLIED)) == pytest.approx(bh, abs=5e-5)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)


@pytest.mark.parametrize("where", ["before_the_curve", "after_the_curve"])
@pytest.mark.parametrize("bench_tz", ["UTC", None])
def test_supplied_benchmark_curve_with_no_overlap_warns(tmp_path, monkeypatch, where, bench_tz):
    """A supplied curve that shares no dates with the equity curve leaves the
    lines N/A, and a WARNING names both spans instead of a silent N/A."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    naive = curve.index.tz_localize(None)
    shift = pd.DateOffset(years=3)
    supplied = bench.set_axis(bench.index - shift if where == "before_the_curve"
                              else bench.index + shift)
    if bench_tz is not None:
        supplied = supplied.set_axis(supplied.index.tz_localize(bench_tz))

    text, calls = _run(tmp_path, monkeypatch, curve, bench, bench_curve=supplied)

    assert calls == []
    assert _figures(text, BH_SUPPLIED) == ("N/A", "N/A", "N/A")
    reasons = [ln for ln in _warnings(text) if "comparison is N/A" in ln]
    assert len(reasons) == 1, text
    assert "fewer than two SPY closes line up with the equity curve" in reasons[0]
    assert f"{naive[0]:%Y-%m-%d} to {naive[-1]:%Y-%m-%d}" in reasons[0]
    first, last = supplied.index[0], supplied.index[-1]
    assert f"{first:%Y-%m-%d} to {last:%Y-%m-%d}" in reasons[0]


@pytest.mark.parametrize("case, reason", [
    ("empty", "has no prices"),
    ("all_nan", "has no prices"),
    ("frame", "must be a pandas Series"),
    ("list", "must be a pandas Series"),
    ("integer_index", "is not indexed by date"),
    ("text_index", "is not indexed by date"),
    ("repeated_dates", "has more than one price for"),
])
def test_unusable_supplied_benchmark_curve_warns(tmp_path, monkeypatch, case, reason):
    """A ``BENCHMARK_CURVE`` the report cannot read leaves the lines N/A with a
    WARNING that says what is wrong. Nothing is downloaded in its place: the
    caller asked for their own benchmark."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    supplied = {
        "empty": bench.iloc[:0],
        "all_nan": bench * np.nan,
        "frame": bench.to_frame(),
        "list": list(bench.values),
        "integer_index": bench.reset_index(drop=True),
        "text_index": bench.set_axis([f"bar {i}" for i in range(len(bench))]),
        "repeated_dates": pd.concat([bench, bench.iloc[5:6] * 1.01]),
    }[case]

    text, calls = _run(tmp_path, monkeypatch, curve, bench, bench_curve=supplied)

    assert calls == []
    assert _figures(text, BH_SUPPLIED) == ("N/A", "N/A", "N/A")
    reasons = [ln for ln in _warnings(text) if "comparison is N/A" in ln]
    assert len(reasons) == 1 and "BENCHMARK_CURVE" in reasons[0] and reason in reasons[0], text
    assert (tmp_path / "reports" / "Strat" / "Strat.pdf").exists()


def test_unusable_supplied_benchmark_curve_warns_without_a_dated_equity_curve(monkeypatch):
    """The WARNING does not depend on the equity curve: with a single equity
    point there is nothing to compare, and the unusable curve is still named."""
    monkeypatch.setattr(data_handler, "download_benchmark_data",
                        lambda *a, **k: pytest.fail("the download was called"))
    day = pd.Timestamp("2021-01-04")
    equity = pd.Series([INIT], index=pd.DatetimeIndex([day]))

    frame, b_ret, _, prices, label, notes, _ = analyzer._benchmark_inputs(
        "SPY", equity, equity.pct_change().dropna(), None, day, day,
        ("total_return", "test"), benchmark_curve=[300.0, 301.0])

    assert frame is None and prices is None and b_ret.empty and label == "as supplied"
    reasons = [n for n in notes if n.startswith("WARNING:")]
    assert len(reasons) == 1 and "must be a pandas Series" in reasons[0], notes


def test_supplied_benchmark_curve_is_not_changed(tmp_path, monkeypatch):
    """The caller's Series keeps its tz-aware index and its values."""
    bench = _bench_full()
    curve = _curve(bench, "UTC")
    supplied = bench.set_axis(bench.index.tz_localize("UTC"))
    before = supplied.copy()

    _run(tmp_path, monkeypatch, curve, bench, bench_curve=supplied)

    pd.testing.assert_series_equal(supplied, before)
    assert supplied.index.tz is not None
