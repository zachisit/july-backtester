"""tests/test_report_equity_curve_return.py -- #519.

The report's headline Net P&L / Total Return / CAGR (and everything derived
from them: Calmar, after-tax CAGR, Return/DD, Recovery Factor) used
``initial_equity + sum(trade Profit)`` while drawdown, Sharpe and the charts
used the run's equity curve (``PORTFOLIO_TIMELINE``). Any equity change that is
not booked into a trade's Profit -- cash interest on idle cash (#518), fees or
borrow booked to cash, open MTM on a realised-only log, end-of-run marking --
made the headline disagree with the curve it is printed next to.

With a usable curve the headline now comes from the curve end vs the starting
capital the report resolved, and the non-trade part is printed. Without a curve
nothing changes. Synthetic data only, no network.
"""
from __future__ import annotations

import json
import os
import re

import matplotlib
matplotlib.use("Agg")
import numpy as np
import pandas as pd
import pytest

from trade_analyzer import analyzer, calculations, data_handler, report_generator

INIT = 100_000.0
RF = 0.05
TD = 252
_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "engine_golden_master.json")


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def _trades(n: int = 40, seed: int = 7, start="2019-01-02") -> pd.DataFrame:
    """Analyzer-format trades (as summary.py writes them), alternating wins/losses."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, periods=n * 10)
    rows = []
    for i in range(n):
        entry, exit_ = dates[i * 10 + 1], dates[i * 10 + 6]
        profit = float(round(rng.normal(150.0, 600.0), 2))
        rows.append({
            "Symbol": "AAA", "Date": entry, "Ex. date": exit_,
            "Price": 100.0, "Ex. Price": 100.0 + profit / 100.0,
            "Profit": profit, "% Profit": profit / 10_000.0 * 100.0,
            "Shares": 100.0, "Win": int(profit > 0), "# bars": 5.0,
            "MAE": -1.0, "MFE": 1.0,
        })
    return pd.DataFrame(rows)


def _timeline(trades: pd.DataFrame, non_trade_total: float = 0.0) -> pd.Series:
    """Daily curve: INIT + cumulative realised Profit, plus a non-trade amount
    accruing linearly over the whole period (stands in for cash interest)."""
    idx = pd.bdate_range(trades["Date"].min() - pd.Timedelta(days=30),
                         trades["Ex. date"].max() + pd.Timedelta(days=3))
    realised = trades.groupby("Ex. date")["Profit"].sum().reindex(idx, fill_value=0.0).cumsum()
    accrual = pd.Series(np.linspace(0.0, non_trade_total, len(idx)), index=idx)
    return (INIT + realised + accrual).rename("Equity")


def _summary(trades, curve, *, pass_curve=True):
    cleaned, _ = data_handler.clean_trades_data(trades.copy(), INIT)
    returns = curve.pct_change().dropna()
    kwargs = {"portfolio_timeline": curve if pass_curve else None}
    _, text = report_generator.generate_overall_metrics_summary(
        cleaned, returns, pd.Series(dtype=float), None, curve,
        "SPY", INIT, RF, TD, **kwargs)
    return text


def _line(text: str, label: str) -> str | None:
    for ln in text.splitlines():
        if ln.startswith(label):
            return ln[len(label):].strip()
    return None


def _money(s: str) -> float:
    return float(s.replace("$", "").replace(",", ""))


def _pct(s: str) -> float:
    return float(s.replace("%", "")) / 100.0


def _curve_cagr(curve):
    years = (curve.index[-1] - curve.index[0]).days / 365.25
    return (curve.iloc[-1] / INIT) ** (1 / years) - 1


# ---------------------------------------------------------------------------
# resolve_headline_pnl
# ---------------------------------------------------------------------------

class TestResolveHeadlinePnl:
    def test_curve_end_is_headline(self):
        curve = pd.Series([INIT, 101_000.0, 108_000.0],
                          index=pd.bdate_range("2020-01-01", periods=3))
        h = calculations.resolve_headline_pnl(5_000.0, INIT, curve)
        assert h["source"] == "equity_curve"
        assert h["net_profit"] == pytest.approx(8_000.0)
        assert h["final_equity"] == pytest.approx(108_000.0)
        assert h["trade_profit"] == pytest.approx(5_000.0)
        assert h["non_trade_pnl"] == pytest.approx(3_000.0)

    def test_no_curve_is_trade_log_and_never_invents_a_gap(self):
        h = calculations.resolve_headline_pnl(5_000.0, INIT, None)
        assert h["source"] == "trade_log"
        assert h["net_profit"] == 5_000.0
        assert h["final_equity"] == INIT + 5_000.0
        assert h["non_trade_pnl"] is None

    def test_unusable_curve_falls_back(self):
        curve = pd.Series([np.nan, np.nan], index=pd.bdate_range("2020-01-01", periods=2))
        assert calculations.resolve_headline_pnl(5.0, INIT, curve)["source"] == "trade_log"
        assert calculations.resolve_headline_pnl(5.0, INIT, pd.Series(dtype=float))["source"] == "trade_log"

    def test_trailing_nan_uses_last_finite_point(self):
        curve = pd.Series([INIT, 104_000.0, np.nan], index=pd.bdate_range("2020-01-01", periods=3))
        assert calculations.resolve_headline_pnl(0.0, INIT, curve)["net_profit"] == pytest.approx(4_000.0)

    def test_reverse_ordered_curve_uses_latest_date(self):
        curve = pd.Series([INIT, 101_000.0, 108_000.0],
                          index=pd.bdate_range("2020-01-01", periods=3))[::-1]
        assert calculations.resolve_headline_pnl(0.0, INIT, curve)["net_profit"] == pytest.approx(8_000.0)

    def test_materiality(self):
        assert not calculations.non_trade_pnl_is_material(None, INIT)
        assert not calculations.non_trade_pnl_is_material(1e-6, INIT)
        assert calculations.non_trade_pnl_is_material(5.43, INIT)
        assert calculations.non_trade_pnl_is_material(-7_738.0, INIT)


# ---------------------------------------------------------------------------
# Text report (also the classic layout's metrics appendix + console key metrics)
# ---------------------------------------------------------------------------

class TestOverallSummaryText:
    def test_non_trade_gain_moves_headline_to_curve(self):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        text = _summary(trades, curve)

        curve_net = curve.iloc[-1] - INIT
        trade_net = trades["Profit"].sum()
        assert _money(_line(text, "Total Net Profit:")) == pytest.approx(curve_net, abs=0.01)
        assert _pct(_line(text, "Strategy Total Return:")) == pytest.approx(curve_net / INIT, abs=1e-4)
        assert _pct(_line(text, "CAGR:")) == pytest.approx(_curve_cagr(curve), abs=1e-4)
        # the gap line names the trade-log figure and the difference
        assert _money(_line(text, "Net Profit from Trade Log:")) == pytest.approx(trade_net, abs=0.01)
        assert _money(_line(text, "Equity Change Not in Trade Log:")) == pytest.approx(7_738.0, abs=0.01)
        # derived: after-tax CAGR taxes the curve's profit; Calmar uses the curve CAGR
        years = (curve.index[-1] - curve.index[0]).days / 365.25
        at = (1 + curve_net * 0.70 / INIT) ** (1 / years) - 1
        assert _pct(_line(text, "Estimated After-Tax CAGR (30% tax):")) == pytest.approx(at, abs=1e-4)
        _, _, _, mdd = calculations.calculate_equity_drawdown(curve)
        calmar = _curve_cagr(curve) / (mdd / 100.0)
        assert float(_line(text, "Calmar Ratio (CAGR / Max Equity DD%):")) == pytest.approx(calmar, abs=0.01)

    def test_no_curve_text_is_unchanged(self):
        """portfolio_timeline=None: headline = sum(Profit), no gap line."""
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        text = _summary(trades, curve, pass_curve=False)
        assert _money(_line(text, "Total Net Profit:")) == pytest.approx(trades["Profit"].sum(), abs=0.01)
        assert _line(text, "Equity Change Not in Trade Log:") is None
        assert _line(text, "Net Profit from Trade Log:") is None
        legacy_final = INIT + trades["Profit"].sum()
        years = (curve.index[-1] - curve.index[0]).days / 365.25
        assert _pct(_line(text, "CAGR:")) == pytest.approx(
            (legacy_final / INIT) ** (1 / years) - 1, abs=1e-4)


# ---------------------------------------------------------------------------
# Reconciling engine runs: numbers do not move
# ---------------------------------------------------------------------------

def _golden():
    with open(_FIXTURE) as fh:
        return json.load(fh)


def _golden_case(snap):
    log = pd.DataFrame(snap["trade_log"])
    trades = pd.DataFrame({
        "Date": pd.to_datetime(log["EntryDate"]),
        "Ex. date": pd.to_datetime(log["ExitDate"]),
        "Profit": log["Profit"].astype(float),
        "% Profit": log["ProfitPct"].astype(float) * 100.0,
        "Win": log["is_win"].astype(int),
    })
    eq = snap["equity_curve"]
    # The fixture stores curve values only; any index of the right length works
    # because both calls below read the same curve for duration.
    curve = pd.Series(eq, index=pd.bdate_range("2023-01-02", periods=len(eq)), dtype=float)
    return trades, curve


_HEADLINE_LABELS = ("Total Net Profit:", "Strategy Total Return:", "CAGR:",
                    "Estimated After-Tax CAGR (30% tax):",
                    "Calmar Ratio (CAGR / Max Equity DD%):")


def _reconciling_names():
    out = []
    for name, snap in _golden().items():
        gap = snap["equity_curve"][-1] - INIT - sum(t["Profit"] for t in snap["trade_log"])
        if abs(gap) < 1e-3 and len(snap["trade_log"]) >= 2:
            out.append(name)
    return out


class TestReconcilingEngineRunsUnchanged:
    @pytest.mark.parametrize("name", _reconciling_names())
    def test_headline_identical_to_trade_log_basis(self, name):
        """Golden-master engine runs whose curve end == INIT + sum(Profit):
        curve-based and trade-based headlines print the same strings."""
        trades, curve = _golden_case(_golden()[name])
        with_curve = _summary(trades, curve, pass_curve=True)
        trade_basis = _summary(trades, curve, pass_curve=False)
        for label in _HEADLINE_LABELS:
            assert _line(with_curve, label) == _line(trade_basis, label), (name, label)
        assert _line(with_curve, "Equity Change Not in Trade Log:") is None

    def test_there_are_reconciling_cases(self):
        assert len(_reconciling_names()) >= 3

    def test_end_of_backtest_marking_gap_is_disclosed(self):
        """long_basic: the curve's last point is the MTM mark (what the terminal's
        pnl_percent uses); the End-of-Backtest close in the log carries exit
        costs. The headline follows the curve and the difference is printed."""
        snap = _golden()["long_basic"]
        trades, curve = _golden_case(snap)
        text = _summary(trades, curve)
        assert _pct(_line(text, "Strategy Total Return:")) == pytest.approx(
            snap["scalars"]["pnl_percent"], abs=1e-4)
        gap = curve.iloc[-1] - INIT - trades["Profit"].sum()
        assert _money(_line(text, "Equity Change Not in Trade Log:")) == pytest.approx(gap, abs=0.01)

    def test_realised_only_log_reports_curve_and_names_open_mtm(self):
        """exclude_open: the trade log omits the open position, the curve keeps
        its MTM. The report follows the curve (the account's equity) and shows
        the open MTM as the non-trade line; the terminal's realised-only
        pnl_percent is the trade-log figure on that line."""
        snap = _golden()["exclude_open"]
        trades, curve = _golden_case(snap)
        text = _summary(trades, curve)
        assert _money(_line(text, "Total Net Profit:")) == pytest.approx(curve.iloc[-1] - INIT, abs=0.01)
        assert _money(_line(text, "Net Profit from Trade Log:")) / INIT == pytest.approx(
            snap["scalars"]["pnl_percent"], abs=1e-6)
        assert _money(_line(text, "Equity Change Not in Trade Log:")) == pytest.approx(
            curve.iloc[-1] - INIT - trades["Profit"].sum(), abs=0.01)


# ---------------------------------------------------------------------------
# End to end through the analyzer, both PDF layouts
# ---------------------------------------------------------------------------

def _run_report(tmp_path, monkeypatch, trades, curve, layout):
    monkeypatch.setattr(data_handler, "download_benchmark_data", lambda *a, **k: None)
    monkeypatch.setattr(report_generator, "generate_markdown_report", lambda *a, **k: None)
    cfg = {"INITIAL_EQUITY": INIT, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": TD,
           "MC_SIMULATIONS": 20, "LAYOUT": layout, "WFA_SPLIT_RATIO": None}
    if curve is not None:
        cfg["PORTFOLIO_TIMELINE"] = curve
    analyzer.generate_trade_report(trades.copy(), str(tmp_path / "reports"), "Strat", cfg)


def _fig_text(fig) -> str:
    texts = [t.get_text() for t in fig.texts]
    for ax in fig.axes:
        texts += [t.get_text() for t in ax.texts]
    return "\n".join(texts)


class TestV3Layout:
    def _capture(self, monkeypatch):
        from trade_analyzer import _pdf_v3
        seen = {}
        orig = _pdf_v3.build_v3_page1

        def _spy(meta, M):
            fig = orig(meta, M)
            seen["M"], seen["text"], seen["meta"] = dict(M), _fig_text(fig), dict(meta)
            return fig
        monkeypatch.setattr(_pdf_v3, "build_v3_page1", _spy)
        return seen

    def test_headline_from_curve_and_gap_shown(self, tmp_path, monkeypatch):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, curve, "v3")
        M = seen["M"]
        curve_net = curve.iloc[-1] - INIT
        assert M["total_profit"] == pytest.approx(curve_net, abs=1e-6)
        assert M["cagr"] == pytest.approx(_curve_cagr(curve), abs=1e-9)
        assert M["trade_profit"] == pytest.approx(trades["Profit"].sum(), abs=1e-6)
        assert M["non_trade_pnl"] == pytest.approx(7_738.0, abs=1e-6)
        # Codex r4: Gross P&L stays trade-based (trades before costs)
        assert M["gross_profit"] == pytest.approx(
            trades["Profit"].sum() + M["transaction_fees"], abs=1e-6)
        mdd = float((curve.cummax() - curve).max())
        assert M["ret_dd"] == pytest.approx(curve_net / mdd, rel=1e-9)
        assert M["recovery_factor"] == pytest.approx(curve_net / mdd, rel=1e-9)
        assert "Not in Trade Log" in seen["text"]
        assert "not in trades" in seen["text"]
        # header period = the span Net P&L / duration are measured over
        assert seen["meta"]["start_date"] == curve.index[0].strftime("%d %b %Y")
        assert seen["meta"]["end_date"] == curve.index[-1].strftime("%d %b %Y")

    def test_reverse_ordered_curve_uses_latest_date(self, tmp_path, monkeypatch):
        """Codex r2: an _equity.csv in reverse date order must still give the
        chronologically last value as the headline end (and a positive span)."""
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, curve.iloc[::-1], "v3")
        M = seen["M"]
        assert M["total_profit"] == pytest.approx(curve.iloc[-1] - INIT, abs=1e-6)
        assert M["cagr"] == pytest.approx(_curve_cagr(curve), abs=1e-9)
        assert seen["meta"]["start_date"] == curve.index[0].strftime("%d %b %Y")

    def test_trailing_missing_points_trim_value_and_period_together(self, tmp_path, monkeypatch):
        """Codex r3: a curve ending in missing values must not pair an earlier
        equity value with the later end date (CAGR span / displayed period)."""
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        extra = pd.bdate_range(curve.index[-1] + pd.Timedelta(days=1), periods=60)
        padded = pd.concat([curve, pd.Series(np.nan, index=extra)]).rename("Equity")
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, padded, "v3")
        M = seen["M"]
        assert M["total_profit"] == pytest.approx(curve.iloc[-1] - INIT, abs=1e-6)
        assert M["cagr"] == pytest.approx(_curve_cagr(curve), abs=1e-9)
        assert seen["meta"]["end_date"] == curve.index[-1].strftime("%d %b %Y")

    def test_no_curve_unchanged(self, tmp_path, monkeypatch):
        trades = _trades()
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, None, "v3")
        M = seen["M"]
        assert M["total_profit"] == pytest.approx(trades["Profit"].sum(), abs=1e-6)
        assert M["non_trade_pnl"] is None
        assert "Not in Trade Log" not in seen["text"]
        assert seen["meta"]["start_date"] == trades["Date"].min().strftime("%d %b %Y")
        assert seen["meta"]["end_date"] == trades["Ex. date"].max().strftime("%d %b %Y")


class TestClassicLayout:
    def _capture(self, monkeypatch):
        from trade_analyzer import _pdf_pages
        seen = {}
        orig_cover = _pdf_pages.build_cover_page
        orig_exec = _pdf_pages.build_executive_summary_page

        def _cover(meta):
            seen["cover"] = dict(meta)
            return orig_cover(meta)

        def _exec(*args, **kwargs):
            fig = orig_exec(*args, **kwargs)
            seen["exec_text"] = _fig_text(fig)
            return fig
        monkeypatch.setattr(_pdf_pages, "build_cover_page", _cover)
        monkeypatch.setattr(_pdf_pages, "build_executive_summary_page", _exec)
        return seen

    def test_cover_and_exec_summary_from_curve(self, tmp_path, monkeypatch):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, curve, "classic")
        curve_net = curve.iloc[-1] - INIT
        assert seen["cover"]["total_return"] == pytest.approx(curve_net / INIT, abs=1e-9)
        # cover CAGR uses the curve's span, the same as the executive summary
        assert seen["cover"]["cagr"] == pytest.approx(_curve_cagr(curve), abs=1e-9)
        assert f"${curve_net:,.0f}" in seen["exec_text"] or f"${curve_net:,.2f}" in seen["exec_text"]
        assert "not in trades" in seen["exec_text"]

    def test_cover_period_is_the_curve_span(self, tmp_path, monkeypatch):
        """Codex r1: the cover's 'Backtest period' must be the span its CAGR is
        measured over (the curve's), not first entry -> last exit."""
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        assert curve.index[0] < trades["Date"].min()  # curve starts before trading
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, curve, "classic")
        assert seen["cover"]["start_date"] == curve.index[0].strftime("%Y-%m-%d")
        assert seen["cover"]["end_date"] == curve.index[-1].strftime("%Y-%m-%d")

    def test_no_curve_cover_unchanged(self, tmp_path, monkeypatch):
        trades = _trades()
        seen = self._capture(monkeypatch)
        _run_report(tmp_path, monkeypatch, trades, None, "classic")
        net = trades["Profit"].sum()
        years = (trades["Ex. date"].max() - trades["Date"].min()).days / 365.25
        assert seen["cover"]["total_return"] == pytest.approx(net / INIT, abs=1e-9)
        assert seen["cover"]["cagr"] == pytest.approx((1 + net / INIT) ** (1 / years) - 1, abs=1e-9)
        assert "not in trades" not in seen["exec_text"]


# ---------------------------------------------------------------------------
# #520 review S1: a curve on another scale than the capital is not the headline
# ---------------------------------------------------------------------------

class TestCurveScaleMismatchKeepsTradeLogHeadline:
    """The headline is curve[-1] - initial_equity only when the curve starts at
    the report's capital. A normalised curve (starts at 1.0, the path #506 hands
    on when it cannot verify dollars) or a dollar curve on a different capital
    must not become a -100% / +93% headline; the trade log keeps it."""

    CAP = 50_000.0

    def _normalised(self, trades):
        c = _timeline(trades)
        return c / c.iloc[0]

    def test_normalised_curve_falls_back(self, capsys):
        trades = _trades()
        h = calculations.resolve_headline_pnl(trades["Profit"].sum(), self.CAP, self._normalised(trades))
        assert h["source"] == "trade_log"
        assert h["net_profit"] == pytest.approx(trades["Profit"].sum())
        assert h["non_trade_pnl"] is None
        out = capsys.readouterr().out
        assert "WARNING" in out and "1.00" in out and "50,000.00" in out

    def test_dollar_curve_on_other_capital_falls_back(self, capsys):
        trades = _trades()
        h = calculations.resolve_headline_pnl(trades["Profit"].sum(), self.CAP, _timeline(trades))
        assert h["source"] == "trade_log"
        assert h["net_profit"] == pytest.approx(trades["Profit"].sum())
        out = capsys.readouterr().out
        assert "100,000.00" in out and "50,000.00" in out

    def test_curve_within_band_is_still_used(self):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=1_000.0)
        h = calculations.resolve_headline_pnl(trades["Profit"].sum(), 90_000.0, curve)
        assert h["source"] == "equity_curve"

    def test_warn_false_is_silent(self, capsys):
        trades = _trades()
        calculations.resolve_headline_pnl(0.0, self.CAP, _timeline(trades), warn=False)
        assert "WARNING" not in capsys.readouterr().out

    @pytest.mark.parametrize("kind", ["normalised", "dollar"])
    def test_text_report_keeps_trade_log_headline(self, kind):
        trades = _trades()
        curve = self._normalised(trades) if kind == "normalised" else _timeline(trades)
        cleaned, _ = data_handler.clean_trades_data(trades.copy(), self.CAP)
        _, text = report_generator.generate_overall_metrics_summary(
            cleaned, curve.pct_change().dropna(), pd.Series(dtype=float), None, curve,
            "SPY", self.CAP, RF, TD, portfolio_timeline=curve)
        net = trades["Profit"].sum()
        assert _money(_line(text, "Total Net Profit:")) == pytest.approx(net, abs=0.01)
        assert _pct(_line(text, "Strategy Total Return:")) == pytest.approx(net / self.CAP, abs=1e-4)
        assert _line(text, "Equity Change Not in Trade Log:") is None
        assert "not used for Net Profit" in text

    @pytest.mark.parametrize("layout", ["v3", "classic"])
    def test_end_to_end_falls_back(self, tmp_path, monkeypatch, layout):
        from trade_analyzer import metrics_v3
        trades = _trades()
        curve = self._normalised(trades)
        seen = {}
        orig = metrics_v3.compute_v3_metrics

        def _spy(*a, **k):
            M = orig(*a, **k)
            seen["M"] = dict(M)
            return M
        monkeypatch.setattr(metrics_v3, "compute_v3_metrics", _spy)
        from trade_analyzer import _pdf_pages, _pdf_v3
        if hasattr(_pdf_v3, "compute_v3_metrics"):
            monkeypatch.setattr(_pdf_v3, "compute_v3_metrics", _spy)
        orig_cover = _pdf_pages.build_cover_page

        def _cover(meta):
            seen["cover"] = dict(meta)
            return orig_cover(meta)
        monkeypatch.setattr(_pdf_pages, "build_cover_page", _cover)

        monkeypatch.setattr(data_handler, "download_benchmark_data", lambda *a, **k: None)
        monkeypatch.setattr(report_generator, "generate_markdown_report", lambda *a, **k: None)
        cfg = {"INITIAL_EQUITY": self.CAP, "RISK_FREE_RATE": RF, "TRADING_DAYS_PER_YEAR": TD,
               "MC_SIMULATIONS": 20, "LAYOUT": layout, "WFA_SPLIT_RATIO": None,
               "PORTFOLIO_TIMELINE": curve}
        analyzer.generate_trade_report(trades.copy(), str(tmp_path / "reports"), "Strat", cfg)
        net = trades["Profit"].sum()
        if layout == "v3":
            assert seen["M"]["total_profit"] == pytest.approx(net, abs=1e-6)
            assert not seen["M"]["non_trade_material"]
        else:
            assert seen["cover"]["total_return"] == pytest.approx(net / self.CAP, abs=1e-9)
            assert seen["cover"]["start_date"] == trades["Date"].min().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# #520 review N1: rows dropped by data cleaning are named as a cause
# ---------------------------------------------------------------------------

class TestDataCleaningDropIsNamed:
    def test_note_names_data_cleaning(self):
        trades = _trades()
        curve = _timeline(trades)
        dropped = trades.copy()
        dropped.loc[3, "Ex. date"] = pd.NaT
        text = _summary(dropped, curve)
        assert _money(_line(text, "Total Net Profit:")) == pytest.approx(curve.iloc[-1] - INIT, abs=0.01)
        assert _line(text, "Equity Change Not in Trade Log:") is not None
        assert "rows removed in Data Cleaning" in text


# ---------------------------------------------------------------------------
# Whiz's #520 review: both cases through report.py, the way a user runs it
# ---------------------------------------------------------------------------

class TestReportPyEquityFileEdges:
    """A reversed _equity.csv must give the same headline as the same file in
    date order, and a file with only an opening balance must not produce a
    curve-based $0 headline with a non-trade gain."""

    def _run(self, tmp_path, monkeypatch, trades, curve_rows, *extra):
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import report
        from trade_analyzer import _pdf_v3
        d = tmp_path / "run"
        d.mkdir(parents=True)
        trades.to_csv(d / "S.csv", index=False)
        curve_rows.to_frame("Equity").to_csv(d / "S_equity.csv")
        monkeypatch.setattr(data_handler, "download_benchmark_data", lambda *a, **k: None)
        monkeypatch.setattr(report_generator, "generate_markdown_report", lambda *a, **k: None)
        seen = {}
        orig = _pdf_v3.build_v3_page1

        def _spy(meta, M):
            seen["M"] = dict(M)
            return orig(meta, M)
        monkeypatch.setattr(_pdf_v3, "build_v3_page1", _spy)
        monkeypatch.setattr(sys, "argv", ["report.py", str(d / "S.csv"),
                                          "--output-dir", str(tmp_path / "rep"), *extra])
        report.main()
        return seen["M"]

    def test_reversed_file_matches_date_order(self, tmp_path, monkeypatch):
        trades = _trades()
        # Ends more than 25% above capital, so the unsorted "first" point is
        # off-scale: the reversed file used to be rejected (headline = trade log).
        curve = _timeline(trades, non_trade_total=50_000.0)
        assert curve.iloc[-1] > INIT * 1.25
        fwd = self._run(tmp_path / "f", monkeypatch, trades, curve, "--equity", str(INIT))
        rev = self._run(tmp_path / "r", monkeypatch, trades, curve.iloc[::-1], "--equity", str(INIT))
        assert fwd["total_profit"] == pytest.approx(curve.iloc[-1] - INIT, abs=1e-6)
        assert rev["total_profit"] == pytest.approx(fwd["total_profit"], abs=1e-6)
        assert rev["cagr"] == pytest.approx(fwd["cagr"], abs=1e-12)

    def test_reversed_file_infers_the_opening_balance(self, tmp_path, monkeypatch, capsys):
        # A curve that reconciles with the trades, so capital is inferred from
        # its opening balance; reversed, the old loader read the ending
        # balance as the opening one and the change had the wrong sign.
        trades = _trades()
        curve = _timeline(trades)
        self._run(tmp_path, monkeypatch, trades, curve.iloc[::-1])
        assert f"Initial capital inferred from the first point of S_equity.csv: {curve.iloc[0]:,.2f}" \
            in capsys.readouterr().out

    @pytest.mark.parametrize("rows", ["opening_only", "opening_then_blank"])
    def test_opening_balance_only_keeps_trade_log_headline(self, tmp_path, monkeypatch, capsys, rows):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=7_738.0)
        c = curve.iloc[:1] if rows == "opening_only" else pd.Series(
            [INIT, np.nan], index=curve.index[[0, -1]], name="Equity")
        M = self._run(tmp_path, monkeypatch, trades, c, "--equity", str(INIT))
        assert M["total_profit"] == pytest.approx(trades["Profit"].sum(), abs=1e-6)
        assert M["non_trade_pnl"] is None
        assert not M["non_trade_material"]
        assert "no ending balance" in capsys.readouterr().out

    def test_blank_rows_that_cut_off_the_last_exit_fall_back(self, tmp_path, monkeypatch, capsys):
        # Shardul's #520 re-review: with the last session blanked, the curve
        # ends before the last exit, and that session's trading was shown as
        # non-trade change. The curve must not be used for the headline.
        trades = _trades()
        curve = _timeline(trades, non_trade_total=50_000.0)
        last_exit = pd.Timestamp(trades["Ex. date"].max())
        cut = curve.copy()
        cut[cut.index >= last_exit] = np.nan
        M = self._run(tmp_path, monkeypatch, trades, cut, "--equity", str(INIT))
        assert M["total_profit"] == pytest.approx(trades["Profit"].sum(), abs=1e-6)
        assert M["non_trade_pnl"] is None
        out = capsys.readouterr().out
        assert f"is before the last trade exit ({last_exit.date()})" in out

    def test_blank_rows_after_the_last_exit_keep_the_curve(self, tmp_path, monkeypatch):
        trades = _trades()
        curve = _timeline(trades, non_trade_total=50_000.0)
        last_exit = pd.Timestamp(trades["Ex. date"].max())
        trimmed = curve.copy()
        trimmed[trimmed.index > last_exit] = np.nan  # the curve still reaches the last exit
        M = self._run(tmp_path, monkeypatch, trades, trimmed, "--equity", str(INIT))
        assert M["total_profit"] == pytest.approx(trimmed.dropna().iloc[-1] - INIT, abs=1e-6)
        assert M["non_trade_pnl"] is not None

    def test_last_exit_date_reads_both_column_names_and_offsets(self):
        import report
        assert report._last_exit_date(None) is None
        assert report._last_exit_date(pd.DataFrame({"Profit": [1.0]})) is None
        df = pd.DataFrame({"ExitDate": ["2024-01-15T15:30:00-05:00", "2024-01-12", None]})
        assert report._last_exit_date(df) == pd.Timestamp("2024-01-15")
        df = pd.DataFrame({"Ex. date": [pd.Timestamp("2024-03-01"), pd.Timestamp("2023-12-29")]})
        assert report._last_exit_date(df) == pd.Timestamp("2024-03-01")

    def test_load_equity_file_sorts(self, tmp_path):
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import report
        curve = _timeline(_trades())
        p = tmp_path / "x_equity.csv"
        curve.iloc[::-1].to_frame("Equity").to_csv(p)
        got = report._load_equity_file(p)
        assert got.index.is_monotonic_increasing
        assert got.iloc[0] == pytest.approx(curve.iloc[0]) and got.iloc[-1] == pytest.approx(curve.iloc[-1])


class TestDuplicateStamps:
    """#545: a curve with two rows for the same time used to give a headline
    that depended on the file's row order. A true duplicate (the same instant
    twice) now drops the curve with one WARNING whatever the order; the
    repeated wall-clock hour of a DST fall-back is not a duplicate, and the
    curve keeps its true time order."""

    _run = TestReportPyEquityFileEdges._run

    @staticmethod
    def _load(path):
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import report
        return report._load_equity_file(path)

    @staticmethod
    def _daily_with_duplicate():
        trades = _trades()
        curve = _timeline(trades, non_trade_total=50_000.0)
        last = curve.index[-1]
        orig = curve.iloc[-1:]
        dup = pd.Series([curve.iloc[-1] - 10_000.0], index=[last], name="Equity")
        body = curve.iloc[:-1]
        orders = {
            "file_order": pd.concat([body, orig, dup]),
            "pair_swapped": pd.concat([body, dup, orig]),   # still in date order
            "reversed": pd.concat([body, orig, dup]).iloc[::-1],
        }
        return trades, orders

    def test_every_row_order_gives_the_same_fallback(self, tmp_path, monkeypatch, capsys):
        trades, orders = self._daily_with_duplicate()
        warnings = set()
        for name, rows in orders.items():
            M = self._run(tmp_path / name, monkeypatch, trades, rows, "--equity", str(INIT))
            assert M["total_profit"] == pytest.approx(trades["Profit"].sum(), abs=1e-6), name
            assert M["non_trade_pnl"] is None, name
            out = [ln for ln in capsys.readouterr().out.splitlines() if "appear more than once" in ln]
            assert len(out) == 1, name
            warnings.add(out[0])
        assert len(warnings) == 1  # word for word the same in every order

    @staticmethod
    def _dst_case():
        """An engine-written 5-minute curve across the 2024-11-03 fall-back:
        main.py's timeline is tz-aware, so summary.py writes each stamp with its
        offset and the 01:00-01:55 wall-clock hour appears twice (-04:00, then
        -05:00) while every instant is distinct."""
        idx = pd.date_range("2024-11-01 00:00", "2024-11-05 23:55", freq="5min",
                            tz="America/New_York")
        exits = [pd.Timestamp(f"2024-11-0{d} 15:00") for d in (1, 2, 3, 4, 5)]
        profits = [120.0, -80.0, 210.0, -40.0, 95.0]
        trades = pd.DataFrame([{
            "Symbol": "NQ", "Date": x - pd.Timedelta(hours=2), "Ex. date": x,
            "Price": 100.0, "Ex. Price": 100.0 + p / 100.0, "Profit": p,
            "% Profit": p / 10_000.0 * 100.0, "Shares": 100.0, "Win": int(p > 0),
            "# bars": 24.0, "MAE": -1.0, "MFE": 1.0,
        } for x, p in zip(exits, profits)])
        wall = idx.tz_localize(None)
        realised = sum(np.where(wall >= x, p, 0.0) for x, p in zip(exits, profits))
        accrual = np.linspace(0.0, 2_000.0, len(idx))       # non-trade change
        # A distinct step in each 5-minute bar, so any reordering is visible.
        curve = pd.Series(INIT + realised + accrual + np.arange(len(idx)) * 0.01,
                          index=idx, name="Equity")
        return trades, curve

    def _write(self, tmp_path, curve, name="x"):
        p = tmp_path / f"{name}_equity.csv"
        curve.rename("Equity").rename_axis("Date").to_csv(p)   # as helpers/summary.py writes it
        return p

    def test_dst_fall_back_curve_keeps_true_time_order(self, tmp_path):
        _, curve = self._dst_case()
        p = self._write(tmp_path, curve)
        raw = p.read_text()
        assert "2024-11-03 01:00:00-04:00" in raw and "2024-11-03 01:00:00-05:00" in raw
        got = self._load(p)
        assert got is not None
        assert len(got) == len(curve)
        # read_csv's float parser can differ from the written value in the last
        # ulp; a reordered bar is off by ~1e-4 relative, far outside this.
        np.testing.assert_allclose(got.to_numpy(), curve.to_numpy(), rtol=1e-12, atol=0)
        # wall time, as helpers.wfa sees main.py's in-memory curve (#477)
        assert got.index.equals(curve.index.tz_localize(None))

    def test_dst_fall_back_curve_any_row_order_loads_the_same(self, tmp_path):
        _, curve = self._dst_case()
        fwd = self._load(self._write(tmp_path, curve, "f"))
        shuffled = curve.sample(frac=1.0, random_state=3)
        for name, rows in (("r", curve.iloc[::-1]), ("s", shuffled)):
            got = self._load(self._write(tmp_path, rows, name))
            np.testing.assert_array_equal(got.to_numpy(), fwd.to_numpy())
            assert got.index.equals(fwd.index)

    def test_dst_fall_back_curve_is_used_by_report(self, tmp_path, monkeypatch, capsys):
        trades, curve = self._dst_case()
        M = self._run(tmp_path, monkeypatch, trades, curve, "--equity", str(INIT))
        assert M["total_profit"] == pytest.approx(curve.iloc[-1] - INIT, abs=1e-6)
        assert M["non_trade_pnl"] is not None
        assert "appear more than once" not in capsys.readouterr().out

    def test_same_instant_twice_with_offsets_is_a_duplicate(self, tmp_path, capsys):
        _, curve = self._dst_case()
        i = len(curve) // 2
        dup = pd.Series([curve.iloc[i] + 500.0], index=[curve.index[i]])
        for name, rows in (("a", pd.concat([curve.iloc[:i + 1], dup, curve.iloc[i + 1:]])),
                           ("b", pd.concat([curve, dup]))):
            assert self._load(self._write(tmp_path, rows, name)) is None
            assert "appear more than once" in capsys.readouterr().out

    def test_single_offset_and_naive_files_reject_duplicates(self, tmp_path, capsys):
        days = pd.bdate_range("2024-01-02", periods=10)
        vals = INIT + np.arange(10.0)
        for name, idx in (("naive", days), ("utc", days.tz_localize("UTC"))):
            s = pd.Series(vals, index=idx)
            ok = self._load(self._write(tmp_path, s, name))
            assert ok is not None and len(ok) == 10
            dup = pd.concat([s, s.iloc[[4]] + 1.0])
            assert self._load(self._write(tmp_path, dup, name + "_dup")) is None
            assert "appear more than once" in capsys.readouterr().out


class TestSinglePointCurve:
    def test_resolve_headline_needs_two_points(self):
        one = pd.Series([INIT], index=pd.bdate_range("2020-01-01", periods=1))
        out = calculations.resolve_headline_pnl(-50.0, INIT, one)
        assert out["source"] == "trade_log" and out["non_trade_pnl"] is None
        nan_end = pd.Series([INIT, np.nan], index=pd.bdate_range("2020-01-01", periods=2))
        assert calculations.resolve_headline_pnl(-50.0, INIT, nan_end)["source"] == "trade_log"
