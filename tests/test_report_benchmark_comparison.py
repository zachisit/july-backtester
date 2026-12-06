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

And from the PR #563 review: an intraday curve is compared on its daily
closes; a benchmark that covers only part of the curve is reported; a curve
date the benchmark lacks (a weekend bar) is forward-filled rather than
dropping the next session's return.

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


def _run(tmp_path, monkeypatch, curve, bench, trades=None, pass_curve=True, price_basis=None):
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
    cfg = {"INITIAL_EQUITY": INIT, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": TD,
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
# Review: dates the benchmark lacks, partial coverage, intraday curves
# ---------------------------------------------------------------------------

def test_curve_dates_the_benchmark_lacks_are_forward_filled(tmp_path, monkeypatch):
    """A curve with weekend bars (7-day calendar) against a business-day
    benchmark. The benchmark is forward-filled over the weekend, so Monday's
    return is Friday -> Monday and is paired, instead of every Monday dropping
    out because Sunday has no benchmark price.

    The strategy moves only on Mondays (BETA x the weekend's benchmark move),
    so dropping Mondays leaves beta 0.00; pairing them gives the beta of the
    forward-filled series, computed here by the report's own formula."""
    bench = _bench_full()
    days = pd.date_range(bench.index[PAD], bench.index[PAD + N_BARS - 1], freq="D")
    b7 = bench.reindex(days).ffill()
    b7_ret = b7.pct_change().fillna(0.0)
    s_ret = pd.Series(np.where(days.dayofweek == 0, BETA * b7_ret, 0.0), index=days)
    curve = pd.Series(INIT * np.cumprod(1.0 + s_ret.values), index=days.tz_localize("UTC"),
                      name="Equity")

    text, _ = _run(tmp_path, monkeypatch, curve, bench)

    _, exp_beta = calculations.calculate_alpha_beta(
        s_ret.iloc[1:], b7_ret.iloc[1:], RF, TD)
    assert exp_beta > 0.05          # the fixture separates the two behaviours
    assert float(_line(text, BETA_LINE)) == pytest.approx(exp_beta, abs=0.006)
    assert _pct(_line(text, BH)) == pytest.approx(b7.iloc[-1] / b7.iloc[0] - 1, abs=5e-5)


@pytest.mark.parametrize("side", ["starts_late", "ends_early"])
def test_partial_benchmark_coverage_warns(tmp_path, monkeypatch, side):
    """Benchmark data that starts after, or ends before, the curve is named in
    a WARNING with the window it actually covers, and the figures cover the
    overlap (never a price carried flat past the benchmark's last date)."""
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


def test_full_coverage_does_not_warn(tmp_path, monkeypatch):
    bench = _bench_full()
    text, _ = _run(tmp_path, monkeypatch, _curve(bench, "UTC"), bench)
    assert "covers only" not in text


def test_intraday_curve_compared_on_daily_closes(tmp_path, monkeypatch):
    """An hourly UTC curve (14:30-20:30, as the engine writes H bars) has no
    bar at the daily benchmark's midnight dates. The comparison uses each
    day's last bar: the daily closes are exactly BETA x the benchmark, so beta
    is BETA, and the bars in between (which wander) do not enter it."""
    bench = _bench_full()
    daily = _curve(bench, None)
    stamps, values = [], []
    prev = INIT
    for day, close in daily.items():
        for k, hhmm in enumerate(["14:30", "15:30", "16:30", "17:30", "18:30", "19:30", "20:30"]):
            stamps.append(pd.Timestamp(f"{day:%Y-%m-%d} {hhmm}", tz="UTC"))
            values.append(close if hhmm == "20:30" else prev * (1 + 0.004 * np.sin(k + len(stamps))))
        prev = close
    hourly = pd.Series(values, index=pd.DatetimeIndex(stamps), name="Equity")

    text, calls = _run(tmp_path, monkeypatch, hourly, bench, trades=_trades(daily))

    bh, alpha, _ = _expected(daily, bench)
    assert _pct(_line(text, BH)) == pytest.approx(bh, abs=5e-5)
    assert float(_line(text, BETA_LINE)) == pytest.approx(BETA, abs=0.005)
    assert _pct(_line(text, ALPHA_LINE)) == pytest.approx(alpha, abs=5e-5)
    assert "compared on the curve's daily closes" in text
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


@pytest.mark.parametrize(
    "provider, adjustment, price_only, basis_warning",
    [
        ("polygon", "total_return", True, "price-only data"),
        ("yahoo", "total_return", False, None),
        ("norgate", "total_return", False, None),
        ("yahoo", "none", True, "price-only data"),
        ("csv", "total_return", False, "may not be the run's basis"),
    ],
    ids=["polygon", "yahoo", "norgate", "price_adjustment_none", "csv_as_supplied"],
)
def test_benchmark_basis_follows_the_runs_snapshot(tmp_path, monkeypatch, provider,
                                                   adjustment, price_only, basis_warning):
    """End to end through ``report.py --all`` on a run folder: the run's
    config_snapshot.json picks the benchmark's price basis. A Polygon run
    (split-only ``adjusted=true`` bars) is compared with SPY's price return,
    a Yahoo/Norgate run with its total return, and the line says which."""
    import report as report_cli

    bench = _bench_full()                       # total-return (Adj Close) path
    raw = _yf_raw_frame(bench)
    curve = _curve(bench, "UTC")

    run_dir = tmp_path / "run"
    csv_dir = run_dir / "analyzer_csvs" / "Port"
    csv_dir.mkdir(parents=True)
    (run_dir / "config_snapshot.json").write_text(json.dumps({
        "data_provider": provider, "price_adjustment": adjustment,
        "initial_capital": INIT, "risk_free_rate": RF,
    }))
    _trades(curve).to_csv(csv_dir / "Strat.csv", index=False)
    curve.rename_axis("Date").to_csv(csv_dir / "Strat_equity.csv")

    yf_calls = []
    monkeypatch.setattr(data_handler.yf, "download", _fake_yf_download(raw, yf_calls))
    seen = _capture_summary(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["report.py", "--all", str(run_dir)])
    report_cli.main()
    text = seen["text"]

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


def test_no_snapshot_says_basis_is_unknown(tmp_path, monkeypatch):
    bench = _bench_full()
    text, _ = _run(tmp_path, monkeypatch, _curve(bench, "UTC"), bench)
    assert "price basis is unknown" in text
    assert _line(text, BH) != "N/A"
