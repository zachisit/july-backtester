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
3. **Price-only SPY.** ``download_benchmark_data`` asked yfinance for
   ``auto_adjust=False, back_adjust=True``. With yfinance 0.2.65 that returns
   the raw close and no ``Adj Close`` column (measured: SPY 2015-01-23 Close
   204.97 vs dividend-adjusted 168.89), so dividends were dropped from the
   benchmark while the engine's own Yahoo data is total return
   (``services/yahoo_service.py``: ``auto_adjust=True``).

Synthetic data only, no network.
"""
from __future__ import annotations

import matplotlib
matplotlib.use("Agg")
import numpy as np
import pandas as pd
import pytest

from trade_analyzer import analyzer, data_handler, report_generator

INIT = 100_000.0
RF = 0.05
TD = 252
BETA = 0.5

WARMUP = 40          # curve bars before the first trade (engine warm-up / start_date)
N_BARS = 300         # curve length
PAD = 15             # extra benchmark bars on each side, like a real download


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


def _run(tmp_path, monkeypatch, curve, bench, trades=None, pass_curve=True):
    """Run the analyzer end to end with a stubbed download that, like the
    real one, returns the benchmark from (start - 7d) to (end + 2d).
    ``pass_curve=False`` runs the trade-log-only path (no PORTFOLIO_TIMELINE)."""
    trades = _trades(curve) if trades is None else trades
    calls = []

    def _fake_download(ticker, start, end):
        calls.append((pd.Timestamp(start), pd.Timestamp(end)))
        lo, hi = pd.Timestamp(start) - pd.Timedelta(days=7), pd.Timestamp(end) + pd.Timedelta(days=2)
        if lo.tzinfo is not None:
            lo, hi = lo.tz_localize(None), hi.tz_localize(None)
        return bench.loc[lo:hi].to_frame()

    seen = {}
    orig = report_generator.generate_overall_metrics_summary

    def _capture(*a, **k):
        title, text = orig(*a, **k)
        seen["text"] = text
        return title, text

    monkeypatch.setattr(data_handler, "download_benchmark_data", _fake_download)
    monkeypatch.setattr(report_generator, "generate_overall_metrics_summary", _capture)
    monkeypatch.setattr(report_generator, "generate_markdown_report", lambda *a, **k: None)
    cfg = {"INITIAL_EQUITY": INIT, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": TD,
           "MC_SIMULATIONS": 20, "LAYOUT": "v3", "WFA_SPLIT_RATIO": None}
    if pass_curve:
        cfg["PORTFOLIO_TIMELINE"] = curve
    analyzer.generate_trade_report(trades, str(tmp_path / "reports"), "Strat", cfg)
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
        assert _pct(_line(text, "SPY Buy & Hold Return (period):")) == pytest.approx(bh, abs=5e-5)

    def test_beta_and_alpha_computed(self, tmp_path, monkeypatch, tz):
        bench = _bench_full()
        curve = _curve(bench, tz)
        text, _ = _run(tmp_path, monkeypatch, curve, bench)
        _, alpha, _ = _expected(curve, bench)
        beta_txt = _line(text, "Beta vs SPY:")
        assert beta_txt != "N/A", "beta was not computed (N/A)"
        assert float(beta_txt) == pytest.approx(BETA, abs=0.005)
        assert _pct(_line(text, "Alpha vs SPY (Ann., Rf=5.0%):")) == pytest.approx(alpha, abs=5e-5)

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
    assert _line(text, "SPY Buy & Hold Return (period):") != "N/A"
    assert _line(text, "Beta vs SPY:") != "N/A"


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
    assert float(_line(text, "Beta vs SPY:")) == pytest.approx(BETA, abs=0.005)


# ---------------------------------------------------------------------------
# 3: the benchmark is total return, like the engine's Yahoo data
# ---------------------------------------------------------------------------

def _fake_yf_download(calls):
    """Mimic yfinance 0.2.65's ``download`` column behaviour (measured on SPY):

    * ``auto_adjust=True``                     -> Close is dividend-adjusted
    * ``auto_adjust=False, back_adjust=True``  -> Close is the RAW close, no Adj Close
    * ``auto_adjust=False, back_adjust=False`` -> raw Close plus Adj Close
    Columns are a (field, ticker) MultiIndex, as 0.2.65 returns for one ticker.
    """
    idx = pd.bdate_range("2023-01-02", periods=60)
    adjusted = pd.Series(np.linspace(380.0, 420.0, len(idx)), index=idx)
    # one $3 dividend on bar 30: before it, raw closes sit above the adjusted ones
    factor = np.where(np.arange(len(idx)) < 30, 1.0 + 3.0 / 400.0, 1.0)
    raw = adjusted * factor

    def download(ticker, start=None, end=None, progress=False, auto_adjust=False,
                 back_adjust=False, **kwargs):
        calls.append({"auto_adjust": auto_adjust, "back_adjust": back_adjust})
        if auto_adjust:
            fields = {"Close": adjusted}
        elif back_adjust:
            fields = {"Close": raw}
        else:
            fields = {"Close": raw, "Adj Close": adjusted}
        df = pd.DataFrame({(f, ticker): s for f, s in fields.items()})
        df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
        return df

    return download, adjusted, raw


def test_benchmark_prices_include_dividends(monkeypatch):
    calls = []
    fake, adjusted, raw = _fake_yf_download(calls)
    monkeypatch.setattr(data_handler.yf, "download", fake)
    out = data_handler.download_benchmark_data(
        "SPY", pd.Timestamp("2023-01-10"), pd.Timestamp("2023-03-20"))
    assert out is not None
    got = out["Benchmark_Price"]
    pd.testing.assert_series_equal(got, adjusted.loc[got.index], check_names=False,
                                   check_freq=False)
    # and therefore the buy-and-hold return is the total return
    assert got.iloc[-1] / got.iloc[0] == pytest.approx(adjusted.iloc[-1] / adjusted.iloc[0])
    assert got.iloc[-1] / got.iloc[0] != pytest.approx(raw.iloc[-1] / raw.iloc[0])


def test_benchmark_index_is_tz_naive(monkeypatch):
    """A tz-aware download (other yfinance versions / sources) is normalised to
    the tz-naive dates the rest of the report uses."""
    calls = []
    fake, _, _ = _fake_yf_download(calls)

    def tz_aware(*a, **k):
        df = fake(*a, **k)
        df.index = df.index.tz_localize("America/New_York")
        return df

    monkeypatch.setattr(data_handler.yf, "download", tz_aware)
    out = data_handler.download_benchmark_data(
        "SPY", pd.Timestamp("2023-01-10"), pd.Timestamp("2023-03-20"))
    assert out.index.tz is None
    assert out.index[0] == pd.Timestamp("2023-01-02")
