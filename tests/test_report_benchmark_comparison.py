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

Synthetic data only, no network. The yfinance stand-in builds its frames with
yfinance's own ``utils.auto_adjust`` / ``utils.back_adjust``, the functions
``yf.download`` applies, so it cannot drift from the real column behaviour.
"""
from __future__ import annotations

import json
import sys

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
         trading_days=TD):
    """Run the analyzer end to end with a stubbed download that, like the
    real one, returns the benchmark from (start - 7d) to (end + 2d).
    ``pass_curve=False`` runs the trade-log-only path (no PORTFOLIO_TIMELINE)."""
    trades = _trades(curve) if trades is None else trades
    calls = []

    def _fake_download(ticker, start, end, price_only=False):
        calls.append((pd.Timestamp(start), pd.Timestamp(end)))
        lo, hi = pd.Timestamp(start) - pd.Timedelta(days=7), pd.Timestamp(end) + pd.Timedelta(days=2)
        if lo.tzinfo is not None:
            lo, hi = lo.tz_localize(None), hi.tz_localize(None)
        return bench.loc[lo:hi].to_frame()

    seen = _capture_summary(monkeypatch)
    monkeypatch.setattr(data_handler, "download_benchmark_data", _fake_download)
    cfg = {"INITIAL_EQUITY": INIT, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": trading_days,
           "MC_SIMULATIONS": 20, "LAYOUT": "v3", "WFA_SPLIT_RATIO": None,
           "BENCHMARK_PRICE_BASIS": price_basis}
    if pass_curve:
        cfg["PORTFOLIO_TIMELINE"] = curve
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
    # what the (padded) download returned
    got = partial.loc[naive[0] - pd.Timedelta(days=7):naive[-1] + pd.Timedelta(days=2)]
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


@pytest.mark.parametrize(
    "freq, first, last, period",
    [
        ("W-MON", "2020-06-01", "2021-02-15", pd.DateOffset(weeks=1)),
        ("W-SUN", "2020-05-31", "2021-02-14", pd.DateOffset(weeks=1)),
        ("MS", "2020-04-01", "2021-02-01", pd.DateOffset(months=1)),
    ],
    ids=["yahoo_weekly_monday", "polygon_weekly_sunday", "monthly_first"],
)
def test_bars_priced_at_the_benchmarks_close_for_their_period(tmp_path, monkeypatch, freq,
                                                              first, last, period):
    """Weekly and monthly bars, stamped at the start of their period the way
    the providers stamp them (yfinance: Monday 00:00 New York, the 1st for a
    month; Polygon: Sunday) and stored in UTC (Monday 04:00/05:00), as an
    engine run writes them. The engine marks the curve at each bar's close, the
    period's last session, so each point is priced with the benchmark's last
    close before the next period starts, looked up on the benchmark's own
    dates (review B). The Monday curve skips four sessions each week and ends
    on Presidents' Day 2021-02-15, a date the benchmark lacks; the monthly
    curve has a bar stamped 2021-01-01.

    Pricing at the stamps instead (the close on or before each Monday, Sunday
    or 1st) pairs every strategy period with the period before
    it: B&H and beta both move. The stamps also carry a time of day, which
    the previous code took for intraday bars."""
    bench = _bench_sessions()
    stamps = pd.date_range(first, last, freq=freq)
    closes = _last_close_before(bench, stamps, period)        # c_k: close the bar is marked at
    s_ret = (BETA * closes.pct_change()).fillna(0.0)
    curve = pd.Series(INIT * np.cumprod(1.0 + s_ret.values),
                      index=stamps.tz_localize(_NY).tz_convert("UTC"), name="Equity")

    text, _ = _run(tmp_path, monkeypatch, curve, bench, trades=_few_trades(curve))

    at_stamps = pd.Series([bench.loc[:d].iloc[-1] for d in stamps], index=stamps)
    exp_bh = closes.iloc[-1] / closes.iloc[0] - 1
    assert abs(exp_bh - (at_stamps.iloc[-1] / at_stamps.iloc[0] - 1)) > 0.003   # separates
    _, exp_alpha = _beta_alpha(s_ret.iloc[1:], closes.pct_change().iloc[1:], TD)
    assert _pct(_line(text, BH)) == pytest.approx(exp_bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(exp_alpha, abs=5e-5)
    assert "Intraday" not in text


def test_last_weekly_bar_priced_at_the_runs_end_date(tmp_path, monkeypatch):
    """A run that ends mid-week stops its last weekly bar there, so the last
    point is priced at the end_date's close, not the week's Friday: through
    report.py --all with the run's config_snapshot.json. On a live weekly
    Yahoo run (AAPL/MSFT/NVDA, 2015-2024) this is what makes the report's SPY
    buy-and-hold equal the terminal's (241.54% on both)."""
    bench = _bench_sessions()
    end = pd.Timestamp("2021-02-17")                      # a Wednesday
    stamps = pd.date_range("2020-06-01", "2021-02-15", freq="W-MON")
    ends = [min(d + pd.Timedelta(days=6), end) for d in stamps]
    closes = pd.Series([bench.loc[:e].iloc[-1] for e in ends], index=stamps)
    s_ret = (BETA * closes.pct_change()).fillna(0.0)
    curve = pd.Series(INIT * np.cumprod(1.0 + s_ret.values),
                      index=stamps.tz_localize(_NY).tz_convert("UTC"), name="Equity")
    snapshot = {"data_provider": "yahoo", "price_adjustment": "total_return",
                "end_date": f"{end:%Y-%m-%d}"}

    text, _, _ = _report_run(tmp_path, monkeypatch, curve, bench, snapshot,
                             trades=_few_trades(curve))

    friday = bench.loc[:pd.Timestamp("2021-02-19")].iloc[-1]
    assert abs(friday / closes.iloc[0] - closes.iloc[-1] / closes.iloc[0]) > 0.003  # separates
    assert _pct(_line(text, BH)) == pytest.approx(closes.iloc[-1] / closes.iloc[0] - 1, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)


def _rth_hourly(daily: pd.Series) -> pd.Series:
    """An engine-written hourly curve on regular hours: Yahoo bars opening at
    09:30-15:30 New York time (the last one runs 15:30-16:00), stored in UTC
    across the DST changes. The engine marks each bar at its close, so the
    15:30 bar carries the day's closing equity (``daily``); the others wander."""
    stamps, values = [], []
    prev = INIT
    for day, close in daily.items():
        for k, hhmm in enumerate(["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"]):
            stamps.append(pd.Timestamp(f"{day:%Y-%m-%d} {hhmm}", tz=_NY).tz_convert("UTC"))
            values.append(close if hhmm == "15:30" else prev * (1 + 0.004 * np.sin(k + len(stamps))))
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
    assert "16:00 New York close" in text and "252 sessions" in text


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
    it. Between two session closes there are 23 hourly bars: the one opening
    at 16:00 New York time (closing 17:00), then 18:00 the evening before the
    next session through 15:00 (closing at its 16:00 close). The curve makes
    an equal share of each close-to-close move in every bar, so part of the
    move happens in the evening, as it does for futures. The bar opening at
    15:00 carries the session's closing equity (``daily``). The last bars of
    the UTC day, 16:00 and 18:00 New York time (19:00 in summer), already hold
    part of the next session's move."""
    stamps, values = [], []
    dates = daily.index
    for j, day in enumerate(dates):
        start = daily.iloc[j - 1] if j else daily.iloc[0]
        growth = daily.iloc[j] / start
        opens = ([dates[j - 1] + pd.Timedelta(hours=16)] if j else []) + list(
            pd.date_range(day - pd.Timedelta(hours=6), day + pd.Timedelta(hours=15), freq="h"))
        for m, t in enumerate(opens, start=1):
            stamps.append(t.tz_localize(_NY).tz_convert("UTC"))
            values.append(start * growth ** (m / len(opens)))
    return pd.Series(values, index=pd.DatetimeIndex(stamps), name="Equity")


def test_extended_hours_curve_sampled_at_the_new_york_close(tmp_path, monkeypatch):
    """A 23-hour curve (bars every hour from 18:00 to 16:00 New York time) is
    read in New York time and taken at the bar that closes at SPY's 16:00
    close, not at the UTC calendar day's last bar, which is an evening bar of
    the next session (review C). Run with the run's 1,638 bars per year, as an
    H report gets them."""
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


def _report_run(tmp_path, monkeypatch, curve, bench, snapshot, trades=None, mode="all"):
    """``report.py`` end to end on a run folder: ``analyzer_csvs/Port/Strat.csv``
    and its ``Strat_equity.csv`` beside a ``config_snapshot.json`` built from
    ``snapshot``. yfinance is the stand-in above, serving ``bench`` as the
    total-return (Adj Close) side of a raw frame with dividends. ``mode`` is
    ``"all"`` (``report.py --all <run>``) or ``"single"`` (``report.py <csv>``).
    Returns the overall-metrics text, the yfinance calls and the raw frame."""
    import report as report_cli

    raw = _yf_raw_frame(bench)
    run_dir = tmp_path / "run"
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
    ],
    ids=["polygon", "yahoo", "norgate", "price_adjustment_none", "csv_as_supplied",
         "parquet_none_as_supplied"],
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
