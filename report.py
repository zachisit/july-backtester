"""
Command-line script to generate detailed PDF/Markdown reports from backtester CSVs.

Usage:
    python report.py path/to/strategy.csv
    python report.py output/runs/2026-03-02_14-00-00/analyzer_csvs/Nasdaq_100/EMA_Regime.csv
    python report.py --all output/runs/2026-03-02_14-00-00

Reports for CSVs under a run's analyzer_csvs/<Portfolio>/ are written to
detailed_reports/<Portfolio>/<Strategy>/, mirroring analyzer_csvs/, so a
strategy name shared by two portfolios keeps both reports (#479).
"""
import argparse
import json
import math
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

from helpers.timeframe_utils import get_bars_per_year
from trade_analyzer.default_config import (
    BASE_OUTPUT_DIRECTORY,
    INITIAL_EQUITY,
    BENCHMARK_TICKER,
    RISK_FREE_RATE,
    TRADING_DAYS_PER_YEAR,
    ROLLING_WINDOW,
    TOP_N_LOSING_SYMBOLS,
    PROFITABLE_PF_THRESHOLD,
    UNPROFITABLE_PF_THRESHOLD,
    TOP_N_TRADES_LIST,
    MC_SIMULATIONS,
    MC_USE_PERCENTAGE_RETURNS,
    MC_DRAWDOWN_AS_NEGATIVE,
    MC_PERCENTILES,
    MARKDOWN_IMAGE_SUBDIR,
    MARKDOWN_PLOT_FORMAT,
    LINES_PER_TEXT_PAGE,
    A4_LANDSCAPE,
    MAX_XTICKS_BEFORE_RESIZE,
    VERBOSE_DEBUG,
    CRITICAL_COLS,
    NUMERIC_COLS,
    WFA_SPLIT_RATIO,
)
from trade_analyzer.analyzer import generate_trade_report
from trade_analyzer.portfolio_report import generate_portfolio_report, is_portfolio_csv


def _load_equity_file(path: Path) -> "pd.Series | None":
    """Load a companion _equity.csv as a date-indexed Series, or return None.

    Rows are put in time order and a curve with the same instant on more than
    one row is not used (None, with a WARNING): its value at that instant, and
    so the headline, would depend on the file's row order (#545). Both are
    decided on the instant each stamp names. When the UTC offset changes
    partway through (a DST transition), the stamps are only reduced to wall
    time afterwards, so the hour a fall-back repeats is neither a duplicate
    nor reordered.
    """
    if not path.is_file():
        return None
    try:
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        if df.empty:
            return None
        series = df.iloc[:, 0].rename("Equity")
        in_utc = False                       # instants converted to UTC (offsets changed)
        if isinstance(series.index, pd.DatetimeIndex):
            # Naive stamps, or one offset for the whole file: comparing the
            # index compares instants.
            instants = series.index
        else:
            # Offsets that change mid-file (e.g. a DST transition, -05:00 then
            # -04:00) leave a text index. Parse each stamp and keep its wall
            # time -- what helpers.wfa does to the in-memory curve main.py
            # used (tz_localize(None)) -- so the WFA boundaries line up (#477).
            # main.py's curve is in time order, and its wall times repeat over
            # a fall-back, so order and duplicates go by the UTC instant. A
            # file mixing naive and offset stamps has no common instant, so it
            # falls back to wall time for both.
            stamps = [pd.Timestamp(v) if pd.notna(v) else pd.NaT for v in series.index]
            keep = [ts is not pd.NaT for ts in stamps]
            series = series[keep]
            stamps = [ts for ts in stamps if ts is not pd.NaT]
            if series.empty:
                return None
            wall = pd.DatetimeIndex([ts.tz_localize(None) if ts.tzinfo is not None else ts
                                     for ts in stamps])
            in_utc = all(ts.tzinfo is not None for ts in stamps)
            instants = (pd.DatetimeIndex([ts.tz_convert("UTC").tz_localize(None) for ts in stamps])
                        if in_utc else wall)
            series.index = wall
        stamped = instants[instants.notna()]
        if stamped.has_duplicates:
            repeated = stamped[stamped.duplicated()].unique().sort_values()
            first = repeated[0].isoformat() + (" UTC" if in_utc else "")
            print(f"WARNING: not using {path.name}: {len(repeated)} time stamp(s) appear more "
                  f"than once (first {first}), so the curve's value there depends on the row "
                  f"order. The report's dollar figures are computed from the trade log instead.")
            return None
        if not instants.is_monotonic_increasing:
            # Time order before anything reads its ends: the capital inference
            # and the scale checks below take values.iloc[0] as the opening
            # balance (#520 review, a reversed file was rejected as off-scale).
            series = series.iloc[instants.argsort(kind="mergesort")]
        return series
    except Exception:
        return None


def _load_bars_per_year(run_dir: Path) -> int | None:
    """Read timeframe/timeframe_multiplier from config_snapshot.json and return bars_per_year.

    Returns None if the snapshot is missing or the timeframe key is absent,
    so callers can fall back to the default 252.
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        if "timeframe" not in snapshot:
            return None
        return get_bars_per_year(snapshot)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None


def _load_risk_free_rate(run_dir: Path) -> float | None:
    """Read risk_free_rate from config_snapshot.json in a run directory.

    Returns the rate (float) if present and valid (>= 0),
    or None if the file is missing, the key is absent, or the value is invalid.
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        rate = snapshot.get("risk_free_rate")
        if rate is not None and float(rate) >= 0:
            return float(rate)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


#: Providers whose fetchers never read ``price_adjustment`` (services/csv_service.py,
#: services/parquet_service.py, src/data/unified_market_data_provider.py): their
#: files are used as supplied, so the key cannot make such a run price-only.
_AS_SUPPLIED_PROVIDERS = frozenset({"csv", "parquet", "merged"})

#: Yahoo sends no adjusted close for intraday intervals, so yfinance's
#: ``auto_adjust=True`` leaves dividends out of H and MIN bars (on 2025-06-02
#: SPY's last hourly close is 592.62 against a raw daily close of 592.71 and an
#: adjusted one of 583.04): such a run trades on price-only data.
_YAHOO_INTRADAY_TIMEFRAMES = frozenset({"H", "MIN"})


def _load_price_basis(run_dir: Path) -> "tuple[str, str] | None":
    """The run's price basis, ``(basis, description)``, from config_snapshot.json.

    Classified by ``helpers.target_weight_runner.price_basis`` from the run's
    ``data_provider`` and ``price_adjustment``, so the report's benchmark is
    taken on the same basis as the prices the run traded on: total return for
    Norgate/Yahoo, split-adjusted price only for Polygon. A csv, parquet or
    merged run is as supplied whatever ``price_adjustment`` says, since those
    providers never read it (PR #563 review D). A Yahoo intraday run is price
    only, since Yahoo sends no dividend-adjusted close for intraday bars. None
    when there is no readable snapshot.
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
    except (json.JSONDecodeError, ValueError, TypeError, OSError):
        return None
    if not isinstance(snapshot, dict):
        return None
    from helpers.target_weight_runner import PRICE_ONLY, price_basis
    provider = str(snapshot.get("data_provider") or "").lower()
    if provider in _AS_SUPPLIED_PROVIDERS:
        snapshot = {**snapshot, "price_adjustment": "total_return"}
    elif (provider == "yahoo"
          and str(snapshot.get("timeframe") or "D").upper() in _YAHOO_INTRADAY_TIMEFRAMES):
        return PRICE_ONLY, ("Yahoo Finance intraday bars are not adjusted for dividends: Yahoo "
                            "sends no adjusted close for intraday intervals, so dividends are "
                            "excluded")
    return price_basis(snapshot)


#: main.py names a run folder ``[<name>_]YYYY-MM-DD_HH-MM-SS``, in the local
#: time the run was made.
_RUN_FOLDER_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


def _run_folder_date(run_dir: Path) -> "pd.Timestamp | None":
    """The New York date a run was made, from its folder's timestamp, or None.

    main.py stamps the folder with the local time of the machine it ran on.
    The stamp is read in this machine's time zone, which is that zone when the
    report is made where the run was.
    """
    match = _RUN_FOLDER_STAMP.search(Path(run_dir).name)
    if not match:
        return None
    try:
        made = datetime.strptime(match.group(0), "%Y-%m-%d_%H-%M-%S").astimezone()
        return pd.Timestamp(made).tz_convert("America/New_York").tz_localize(None).normalize()
    except (ValueError, OverflowError, OSError):
        return None


def _load_end_date(run_dir: Path) -> "pd.Timestamp | None":
    """The last day the run's bars can include, or None.

    The earlier of the snapshot's ``end_date`` and the day the run was made
    (``_run_folder_date``). config.py ships a future ``end_date``, and with
    ``end_date: None`` the data runs to the day of the run, so a weekly or
    monthly run's last bar is still in progress, marked at that day's close.
    The benchmark's price for that bar is capped here (PR #563 review B and I).
    None when neither date is known.
    """
    dates = [_run_folder_date(run_dir)]
    snapshot_path = run_dir / "config_snapshot.json"
    if snapshot_path.is_file():
        try:
            with open(snapshot_path, "r", encoding="utf-8") as fh:
                value = json.load(fh).get("end_date")
            if value:
                dates.append(pd.Timestamp(value).normalize())
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError, OSError):
            pass
    dates = [d for d in dates if d is not None and not pd.isna(d)]
    return min(dates) if dates else None


def _load_data_provider(run_dir: Path) -> "str | None":
    """The run's ``data_provider`` from config_snapshot.json, lower case, or None.

    yfinance and Polygon stamp a weekly or monthly bar at the start of its
    period; for any other provider the report reads the convention from the
    stamps (PR #563 review H).
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            value = json.load(fh).get("data_provider")
        return str(value).lower() if value else None
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError, OSError):
        return None


def _load_initial_capital(run_dir: Path) -> float | None:
    """Read initial_capital from config_snapshot.json in a run directory.

    Returns the value (float) if present and valid (> 0), or None if the file
    is missing, the key is absent, or the value is invalid. Without this, the
    analyzer silently falls back to trade_analyzer.default_config.INITIAL_EQUITY
    ($50,000), which corrupts every dollar/percentage figure derived from it
    (cover-page Total Return, CAGR, and the Monte Carlo fan chart / percentile
    table) whenever the real backtest used a different initial_capital.
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        capital = snapshot.get("initial_capital")
        if capital is not None and float(capital) > 0:
            return float(capital)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


#: Tolerances for the curve-vs-trades scale check in :func:`_curve_is_in_dollars`.
#: A dollar curve's total change matches the trade log's total Profit closely
#: (exactly when open positions are marked out at the end); a normalised curve
#: (starting at 1.0 or 100) misses by orders of magnitude.
_CURVE_PROFIT_REL_TOL = 0.5      # of the larger of |sum(Profit)| and |curve change|
_CURVE_LEVEL_REL_TOL = 0.25      # of the curve's first point
#: An exact match is accepted even inside the level slack: the change matches
#: Profit to within _CURVE_EXACT_REL_TOL of Profit, and Profit is at least
#: _CURVE_EXACT_MIN_REL of the first point. The minimum excludes break-even
#: matches that give no evidence of scale.
_CURVE_EXACT_REL_TOL = 0.01      # of |sum(Profit)|
_CURVE_EXACT_MIN_REL = 0.01      # of the curve's first point
#: The relative checks can both accept normalised curves whose change happens
#: to match dollar Profit. Require a minimum first point for inference only.
_CURVE_INFER_MIN_FIRST = 1_000.0

#: Verdicts returned by :func:`_curve_is_in_dollars`.
CURVE_DOLLARS = "dollars"
CURVE_INCONCLUSIVE = "inconclusive"
CURVE_MISMATCH = "mismatch"


def _all_finite(values: "pd.Series") -> bool:
    return bool(pd.Series(values, dtype=float).map(math.isfinite).all())


def _curve_is_in_dollars(values: "pd.Series", trades_df: "pd.DataFrame | None") -> str:
    """Whether an equity curve is on the same dollar scale as the trade log.

    Compares the curve's total change (last - first) with ``sum(Profit)``.
    Position-size bounds don't work here: a compounding strategy's later
    positions exceed its starting capital, and rotation lots keep their first
    ``EntryDate`` while top-ups are folded in at an average cost. The mismatch
    allowed is the larger of half the profit/change and a quarter of the
    curve's level, so realised-only logs (open positions excluded) still pass.

    Returns one of:

    * ``CURVE_DOLLARS`` -- with a first point of at least $1,000, the change
      reconciles with Profit exactly or within the tolerances above, or the
      trade log has no usable Profit to check against;
    * ``CURVE_INCONCLUSIVE`` -- the curve or the Profit total is not finite
      (``inf - inf`` would otherwise compare as a match), the first point
      is below the inference floor, or the change and Profit are both within
      the level slack (a quarter of the first point) without matching exactly.
      Inside the slack a curve of any scale reconciles,
      e.g. break-even trades net to zero against both a $100,000 -> $100,000
      curve and a 1.00 -> 1.00 one, so the scale can't be verified;
    * ``CURVE_MISMATCH`` -- the change does not match Profit: the curve may be
      normalised, or the trade log may exclude open-position P&L.
    """
    if values.empty or not _all_finite(values):
        return CURVE_INCONCLUSIVE
    first = abs(float(values.iloc[0]))
    if first < _CURVE_INFER_MIN_FIRST:
        return CURVE_INCONCLUSIVE
    if trades_df is None or trades_df.empty or "Profit" not in trades_df.columns:
        return CURVE_DOLLARS
    profit = pd.to_numeric(trades_df["Profit"], errors="coerce").dropna()
    if profit.empty:
        return CURVE_DOLLARS
    total_profit = float(profit.sum())
    if not math.isfinite(total_profit):
        return CURVE_INCONCLUSIVE
    change = float(values.iloc[-1] - values.iloc[0])
    mismatch = abs(change - total_profit)
    if (abs(total_profit) >= _CURVE_EXACT_MIN_REL * first
            and mismatch <= _CURVE_EXACT_REL_TOL * abs(total_profit)):
        return CURVE_DOLLARS
    evidence = max(abs(total_profit), abs(change))
    level_slack = _CURVE_LEVEL_REL_TOL * first
    if evidence <= level_slack:
        return CURVE_INCONCLUSIVE
    if mismatch <= max(_CURVE_PROFIT_REL_TOL * evidence, level_slack):
        return CURVE_DOLLARS
    return CURVE_MISMATCH


def _fallback_initial_capital(timeline: "pd.Series | None", equity_path: Path,
                              trades_df: "pd.DataFrame | None" = None) -> float | None:
    """Initial capital when neither --equity nor config_snapshot.json gives one.

    Uses the first point of the companion ``<stem>_equity.csv``: the engine's
    ``portfolio_timeline`` starts at the first bar of the run, so that value is
    the end-of-first-bar equity: the starting capital plus only that bar's P&L
    and costs (zero when nothing is held on the first bar) -- far closer than a
    fixed default.

    The curve is used only when its scale is verified against the trades'
    total Profit (see :func:`_curve_is_in_dollars`). When the check is
    inconclusive or fails, a WARNING says starting capital could not be
    verified and the default is assumed.

    Returns None, after printing a WARNING that the analyzer default is being
    assumed, when there is no usable curve; every %-based figure then depends
    on that guess.
    """
    if timeline is not None:
        values = pd.to_numeric(timeline, errors="coerce").dropna()
        if not values.empty and float(values.iloc[0]) > 0:
            capital = float(values.iloc[0])
            verdict = _curve_is_in_dollars(values, trades_df)
            if verdict == CURVE_DOLLARS:
                print(f"Initial capital inferred from the first point of {equity_path.name}: "
                      f"{capital:,.2f} (end-of-first-bar equity; pass --equity to override)")
                return capital
            if not _all_finite(values):
                reason = "it contains values that are not finite (inf)"
            elif capital < _CURVE_INFER_MIN_FIRST:
                reason = (f"its first point ({capital:,.2f}) is below ${_CURVE_INFER_MIN_FIRST:,.0f}, "
                          "the minimum for inferring capital from a curve")
            else:
                change = float(values.iloc[-1] - values.iloc[0])
                total_profit = float(pd.to_numeric(trades_df["Profit"], errors="coerce").sum())
                if not math.isfinite(total_profit):
                    reason = "the trades' total Profit is not finite"
                elif verdict == CURVE_INCONCLUSIVE:
                    reason = (f"its change ({change:,.2f}) and the trades' total Profit "
                              f"({total_profit:,.2f}) are both small next to its first point "
                              f"({capital:,.2f}), so a dollar curve and a normalised one "
                              f"(e.g. starting at 1.0 or 100) would reconcile alike")
                else:
                    reason = (f"its change ({change:,.2f}) does not match the trades' total "
                              f"Profit ({total_profit:,.2f}). The curve may be normalised, or "
                              f"the trade log may exclude open-position P&L")
            print(f"WARNING: could not verify starting capital from {equity_path.name}: "
                  f"{reason}. Pass --equity <capital> to set it.")
    print(f"WARNING: no initial capital found (no --equity, no config_snapshot.json "
          f"initial_capital, no usable {equity_path.name}); assuming "
          f"${INITIAL_EQUITY:,.0f}. Total return, CAGR, Calmar, drawdown %, turnover "
          f"and Monte Carlo figures all depend on it -- pass --equity <capital> "
          f"if the backtest used a different starting capital.")
    return None


def _wfa_inputs_capital(wfa_inputs: "dict | None") -> float | None:
    """The run's capital as main.py recorded it in ``wfa_inputs.json``.

    Used when ``config_snapshot.json`` has none, ahead of the curve's first
    point: the headline and the curve check then use the same capital the
    WFA already uses (Codex C2 on #506).
    """
    if not wfa_inputs:
        return None
    try:
        capital = float(wfa_inputs.get("initial_capital"))
    except (TypeError, ValueError):
        return None
    if math.isfinite(capital) and capital > 0:
        print(f"Initial capital loaded from wfa_inputs.json: {capital}")
        return capital
    return None


def _last_exit_date(trades_df: "pd.DataFrame | None") -> "pd.Timestamp | None":
    """The last trade exit date (day precision, wall time), or None if unknown."""
    if trades_df is None:
        return None
    col = next((c for c in ('Ex. date', 'ExitDate') if c in trades_df.columns), None)
    if col is None:
        return None
    stamps = []
    for v in trades_df[col].dropna():
        try:
            ts = pd.Timestamp(v)
        except (TypeError, ValueError):
            continue
        if pd.isna(ts):
            continue
        stamps.append(ts.tz_localize(None) if ts.tzinfo is not None else ts)
    return max(stamps).normalize() if stamps else None


def _curve_for_report(timeline: "pd.Series | None", capital: float | None,
                      equity_path: Path, *, warn: bool = True,
                      last_exit: "pd.Timestamp | None" = None) -> "pd.Series | None":
    """The equity curve to hand the report, or None when its scale is unknown.

    The report reads the curve as dollar balances (equity chart, drawdown $,
    P&L strip), so a curve on another scale -- e.g. normalised to 1.0 -- gives
    wrong dollar figures even when the starting capital is right (#506 review,
    W4). The curve is kept when it is finite and its first point is within the
    level tolerance of ``capital``: the capital from ``--equity``,
    ``config_snapshot.json`` or ``wfa_inputs.json``, or the curve's own first point once
    :func:`_fallback_initial_capital` has verified it. With no known capital
    (the default is being assumed) the scale is unverified, so the curve is
    left out and the dollar figures come from the trade log.

    A curve whose last valid point falls before ``last_exit`` (the last trade
    exit date) is also left out: the curve and the trade log then cover
    different periods, and the trades after the curve's end would be shown as
    "not in the trade log" (#520 review). Trailing blank rows are fine as long
    as the remaining curve still covers every exit.
    """
    if timeline is None:
        return None
    values = pd.to_numeric(timeline, errors="coerce").dropna()
    if values.empty:
        return timeline
    first = float(values.iloc[0])
    if len(values) < 2:
        why = ("it has no ending balance (fewer than two valid points), so it cannot "
               "give a period's change")
    elif last_exit is not None and _wall_date(values.index[-1]) < last_exit:
        why = (f"its last valid point ({_wall_date(values.index[-1]).date()}) is before "
               f"the last trade exit ({last_exit.date()}), so it does not cover every trade")
    elif capital is None:
        why = "its scale could not be verified"
    elif not _all_finite(values):
        why = "it contains values that are not finite (inf)"
    elif abs(first - capital) <= _CURVE_LEVEL_REL_TOL * abs(capital):
        return timeline
    else:
        why = (f"its first point ({first:,.2f}) is not on the scale of the "
               f"starting capital ({capital:,.2f})")
    if warn:
        print(f"WARNING: not using {equity_path.name} for the report's dollar figures: "
              f"{why}. They are computed from the trade log instead.")
    return None


def _wall_date(ts) -> "pd.Timestamp":
    ts = pd.Timestamp(ts)
    return (ts.tz_localize(None) if ts.tzinfo is not None else ts).normalize()


def _configure_report_curves(config: dict, timeline: "pd.Series | None",
                             capital: float | None, equity_path: Path,
                             trades_df: "pd.DataFrame | None" = None) -> None:
    """Validate the report and WFA equity curves on their own capital bases."""
    last_exit = _last_exit_date(trades_df)
    report_curve = _curve_for_report(timeline, capital, equity_path, last_exit=last_exit)
    if report_curve is not None:
        config['PORTFOLIO_TIMELINE'] = report_curve

    wfa_capital = (config.get('WFA_INPUTS') or {}).get('initial_capital')
    if wfa_capital is not None and wfa_capital != capital:
        # A missing WFA curve triggers its own closed-trade basis message.
        config['WFA_PORTFOLIO_TIMELINE'] = _curve_for_report(
            timeline, wfa_capital, equity_path, warn=False, last_exit=last_exit)


def _load_strategy_verdicts(run_dir: Path) -> list[dict]:
    """Load llm_verdict.json from a run directory if present.

    Returns the ``strategies`` list (one entry per strategy). Empty list on
    missing file or parse error.
    """
    import json as _json
    path = run_dir / "llm_verdict.json"
    if not path.is_file():
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        return data.get("strategies", []) or []
    except Exception:
        return []


def _sanitize_for_filename(name: str) -> str:
    """The analyzer-csv file stem the engine writes for strategy *name*.

    Delegates to the writer's own helper rather than mirroring it: the hand-kept
    copy that lived here drifted from the writer twice (it never handled ``/``,
    and #403 taught the writer ``>``/``<``), and each drift silently dropped the
    verdict section in ``--all`` mode for the affected strategies.
    """
    from helpers.summary import _safe_strategy_name
    return _safe_strategy_name(name) if name else ""


def _portfolio_dir_for(name: str) -> str:
    """The analyzer-csv folder name the engine writes for portfolio *name*."""
    from helpers.summary import safe_path_component
    return safe_path_component(name) if name else ""


#: Files main.py writes at the top of a run folder; used to tell the run's
#: ``analyzer_csvs/`` from a portfolio or parent folder with the same name.
_RUN_MARKERS = ("config_snapshot.json", "wfa_inputs.json", "llm_verdict.json",
                "overall_portfolio_summary.csv")

#: Windows paths are case-insensitive, so ``Analyzer_CSVs`` is the same folder
#: there; POSIX keeps an exact match.
_FOLD_CASE = os.name == "nt"


def _run_layout(csv_path) -> "tuple[Path | None, Path]":
    """``(run_dir, portfolio_subdir)`` for a CSV inside a run's ``analyzer_csvs/``.

    ``run/analyzer_csvs/Nasdaq_100/Strat.csv`` -> ``(<abs>/run,
    Path("Nasdaq_100"))``, so reports go to
    ``run/detailed_reports/Nasdaq_100/<strategy>/``, where ``--all`` writes
    them (#479). A CSV directly under ``analyzer_csvs/`` gives ``Path()`` for
    the subdir; a CSV outside any run gives ``(None, Path())``.

    The run is the innermost ``analyzer_csvs`` whose parent holds a run file,
    else the innermost ``analyzer_csvs``. Two spellings of the CSV's path are
    searched, in order: the path as given (``abspath``), which keeps the name
    of a symlinked or junctioned ``analyzer_csvs/``, but only if it still
    names the file actually read (POSIX resolves ``link/..`` through the
    link, so a lexically collapsed path can point at another run); then the
    ``realpath``, which follows every link and junction.
    """
    as_given = os.path.abspath(csv_path)
    try:
        paths = [as_given] if os.path.samefile(as_given, csv_path) else []
    except OSError:
        paths = []
    paths.append(os.path.realpath(csv_path))
    # Every (run_dir, portfolio_subdir) split, innermost first, as-given first.
    layouts = [(Path(*parts[:i]), Path(*parts[i + 1:-1]))
               for parts in (Path(p).parts for p in paths)
               for i in reversed(range(len(parts) - 1))
               if (parts[i].lower() if _FOLD_CASE else parts[i]) == "analyzer_csvs"]
    # Stop at the first marked split: a later candidate (e.g. the archive a
    # linked CSV points into) may hold a run file this user cannot stat.
    marked = next((lay for lay in layouts
                   if any((lay[0] / m).is_file() for m in _RUN_MARKERS)), None)
    return marked or (layouts or [(None, Path())])[0]


def _portfolio_subdir(csv_path) -> Path:
    """The folder(s) between the run's ``analyzer_csvs/`` and *csv_path* (#479)."""
    return _run_layout(csv_path)[1]


def _match_strategy_verdict(verdicts: list[dict], strategy_stem: str,
                            portfolio_dir: str) -> dict | None:
    """Find the llm_verdict entry matching a per-strategy CSV file.

    Accept current names and names written before #403. Only use the
    strategy-only fallback when it identifies a single verdict; otherwise a
    report can inherit another portfolio's performance assessment.
    """
    strategy_matches, exact_matches = [], []
    for v in verdicts:
        strategy = v.get("strategy") or ""
        portfolio = v.get("portfolio") or ""
        # Historical writer rules are retained only for reading saved runs.
        legacy_stem = (strategy.replace('/', '_').replace(' ', '_')
                       .replace('(', '').replace(')', '').replace(':', ''))
        stems = {_sanitize_for_filename(strategy), legacy_stem}
        if strategy_stem not in stems:
            continue
        strategy_matches.append(v)
        folders = {_portfolio_dir_for(portfolio), portfolio.replace(" ", "_")}
        if portfolio_dir in folders:
            exact_matches.append(v)
    if exact_matches:
        return exact_matches[0] if len(exact_matches) == 1 else None
    return strategy_matches[0] if len(strategy_matches) == 1 else None


def _load_wfa_split_ratio(run_dir: Path) -> float | None:
    """Read wfa_split_ratio from config_snapshot.json in a run directory.

    Returns the ratio (float) if present and valid (0 < ratio < 1),
    or None if the file is missing, the key is absent, or the value is invalid.
    """
    snapshot_path = run_dir / "config_snapshot.json"
    if not snapshot_path.is_file():
        return None
    try:
        with open(snapshot_path, "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        ratio = snapshot.get("wfa_split_ratio")
        if ratio is not None and 0 < float(ratio) < 1:
            return float(ratio)
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


def _load_wfa_inputs(run_dir: Path) -> dict | None:
    """Read the WFA inputs main.py used (``wfa_inputs.json``) from a run directory.

    Returns ``{wfa_split_ratio, wfa_split_date, actual_start, actual_end}``, or
    None for runs written before #477 (the analyzer then falls back to a
    labelled closed-trade approximation).
    """
    from helpers.wfa import load_wfa_inputs
    inputs = load_wfa_inputs(run_dir)
    if inputs is not None and inputs.get("initial_capital") is None:
        # The run's own capital, never --equity or the analyzer default: the
        # analyzer only claims parity with main.py when this is set.
        inputs["initial_capital"] = _load_initial_capital(run_dir)
    return inputs


def main():
    parser = argparse.ArgumentParser(
        description="Generate a detailed PDF/Markdown trade analysis report from a CSV file."
    )

    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument(
        "csv_path",
        nargs="?",
        help="Path to a single backtester-generated CSV file.",
    )
    input_group.add_argument(
        "--all",
        type=str,
        metavar="RUN_DIR",
        help="Path to a run directory (e.g. output/runs/2026-03-02_15-12-32). Generates reports for all CSVs found under analyzer_csvs/, "
             "written to detailed_reports/<Portfolio>/<Strategy>/ (mirroring analyzer_csvs/<Portfolio>/).",
    )

    parser.add_argument(
        "--output-dir",
        default=None,
        help="Root directory for report output. Auto-detected from the CSV path when inside "
             "output/runs/<run_id>/analyzer_csvs/<Portfolio>/ (-> <run_id>/detailed_reports/<Portfolio>/). "
             "When given, the report goes to <output-dir>/<report-name>/ exactly. "
             "Single-file mode only: ignored (with a warning) with --all.",
    )
    parser.add_argument(
        "--equity",
        type=float,
        default=None,
        help=f"Initial equity for the analysis. If omitted, auto-loaded from "
             f"config_snapshot.json's initial_capital when available, else the "
             f"first value of the companion <stem>_equity.csv, else falls back to "
             f"{INITIAL_EQUITY} with a WARNING. The walk-forward (WFA) section "
             f"ignores this when the run has wfa_inputs.json: it always uses the "
             f"run's own initial capital so it matches main.py.",
    )
    parser.add_argument(
        "--report-name",
        type=str,
        default=None,
        help="Custom name for the generated PDF/Markdown report and its parent folder. If not provided, the CSV filename will be used.",
    )
    parser.add_argument(
        "--layout",
        choices=["v3", "classic"],
        default="v3",
        help="PDF tearsheet layout. 'v3' (default) = dense 2-page institutional "
             "report; 'classic' = the legacy multi-page tearsheet.",
    )
    args = parser.parse_args()

    # Base config shared across both modes (BASE_OUTPUT_DIRECTORY set per mode below)
    base_config = {
        'INITIAL_EQUITY': args.equity if args.equity is not None else INITIAL_EQUITY,
        'BENCHMARK_TICKER': BENCHMARK_TICKER,
        'RISK_FREE_RATE': RISK_FREE_RATE,
        'TRADING_DAYS_PER_YEAR': TRADING_DAYS_PER_YEAR,
        'ROLLING_WINDOW': ROLLING_WINDOW,
        'TOP_N_LOSING_SYMBOLS': TOP_N_LOSING_SYMBOLS,
        'PROFITABLE_PF_THRESHOLD': PROFITABLE_PF_THRESHOLD,
        'UNPROFITABLE_PF_THRESHOLD': UNPROFITABLE_PF_THRESHOLD,
        'TOP_N_TRADES_LIST': TOP_N_TRADES_LIST,
        'MC_SIMULATIONS': MC_SIMULATIONS,
        'MC_USE_PERCENTAGE_RETURNS': MC_USE_PERCENTAGE_RETURNS,
        'MC_DRAWDOWN_AS_NEGATIVE': MC_DRAWDOWN_AS_NEGATIVE,
        'MC_PERCENTILES': MC_PERCENTILES,
        'MARKDOWN_IMAGE_SUBDIR': MARKDOWN_IMAGE_SUBDIR,
        'MARKDOWN_PLOT_FORMAT': MARKDOWN_PLOT_FORMAT,
        'LINES_PER_TEXT_PAGE': LINES_PER_TEXT_PAGE,
        'A4_LANDSCAPE': A4_LANDSCAPE,
        'MAX_XTICKS_BEFORE_RESIZE': MAX_XTICKS_BEFORE_RESIZE,
        'VERBOSE_DEBUG': VERBOSE_DEBUG,
        'CRITICAL_COLS': CRITICAL_COLS,
        'NUMERIC_COLS': NUMERIC_COLS,
        'WFA_SPLIT_RATIO': WFA_SPLIT_RATIO,
        'LAYOUT': args.layout,
    }

    if args.all:
        # --- Batch mode ---
        run_dir = Path(args.all)
        if args.output_dir is not None:
            print(f"WARNING: --output-dir is ignored with --all; reports are written to "
                  f"{run_dir / 'detailed_reports'}/<Portfolio>/<Strategy>/. "
                  f"--output-dir applies to single-file mode only.")
        analyzer_csvs_dir = run_dir / "analyzer_csvs"
        if not analyzer_csvs_dir.is_dir():
            print(f"ERROR: analyzer_csvs/ not found under: {args.all}")
            sys.exit(1)

        csv_files = sorted(
            f for f in analyzer_csvs_dir.rglob("*.csv") if not f.stem.endswith("_equity")
        )
        if not csv_files:
            print(f"ERROR: No CSV files found under: {analyzer_csvs_dir}")
            sys.exit(1)

        # Load timeframe-aware annualization factor from config_snapshot.json (if present)
        bars_per_year = _load_bars_per_year(run_dir)
        if bars_per_year is not None:
            print(f"Bars per year loaded from config_snapshot.json: {bars_per_year}")

        # Load WFA split ratio from this run's config_snapshot.json (if present)
        wfa_ratio = _load_wfa_split_ratio(run_dir)
        if wfa_ratio is not None:
            print(f"WFA split ratio loaded from config_snapshot.json: {wfa_ratio}")
        wfa_inputs = _load_wfa_inputs(run_dir)
        if wfa_inputs is not None:
            print(f"WFA inputs loaded from wfa_inputs.json: split {wfa_inputs['wfa_split_date']} "
                  f"({wfa_inputs['actual_start']} -> {wfa_inputs['actual_end']})")

        # Load risk-free rate from this run's config_snapshot.json (if present)
        risk_free_rate = _load_risk_free_rate(run_dir)
        if risk_free_rate is not None:
            print(f"Risk-free rate loaded from config_snapshot.json: {risk_free_rate}")

        # Load initial capital from this run's config_snapshot.json (if present
        # and the user did not explicitly override it via --equity)
        initial_capital = None
        if args.equity is None:
            initial_capital = _load_initial_capital(run_dir)
            if initial_capital is not None:
                print(f"Initial capital loaded from config_snapshot.json: {initial_capital}")
            else:
                initial_capital = _wfa_inputs_capital(wfa_inputs)

        output_dir = str(run_dir / "detailed_reports")
        _noise_csv = run_dir / "noise_sample_data.csv"
        config_params = {
            **base_config,
            'BASE_OUTPUT_DIRECTORY': output_dir,
            'WFA_SPLIT_RATIO': wfa_ratio,
            'WFA_INPUTS': wfa_inputs,
            'NOISE_CSV_PATH': str(_noise_csv) if _noise_csv.is_file() else None,
        }
        if bars_per_year is not None:
            config_params['TRADING_DAYS_PER_YEAR'] = bars_per_year
        if risk_free_rate is not None:
            config_params['RISK_FREE_RATE'] = risk_free_rate
        if initial_capital is not None:
            config_params['INITIAL_EQUITY'] = initial_capital
        _price_basis = _load_price_basis(run_dir)
        if _price_basis is not None:
            print(f"Price basis loaded from config_snapshot.json: {_price_basis[0]}")
        config_params['BENCHMARK_PRICE_BASIS'] = _price_basis
        config_params['RUN_END_DATE'] = _load_end_date(run_dir)
        config_params['RUN_DATA_PROVIDER'] = _load_data_provider(run_dir)
        _strategy_verdicts = _load_strategy_verdicts(run_dir)
        if _strategy_verdicts:
            print(f"Loaded {len(_strategy_verdicts)} strategy verdicts from llm_verdict.json")

        count = 0
        for csv_file in csv_files:
            report_name = csv_file.stem
            print(f"Processing: {csv_file}")
            # Mirror analyzer_csvs/<Portfolio>/ so a strategy name shared by two
            # portfolios does not overwrite the other's report (#479).
            report_dir = str(Path(output_dir) / csv_file.parent.relative_to(analyzer_csvs_dir))
            if is_portfolio_csv(csv_file):
                # Target-weight basket (#487): the report is built from the
                # portfolio NAV ledger, never from per-fill "trade" profits.
                generate_portfolio_report(csv_file, report_dir, report_name)
                count += 1
                continue
            trades_df = pd.read_csv(csv_file)
            _batch_equity_path = csv_file.parent / f"{csv_file.stem}_equity.csv"
            portfolio_timeline = _load_equity_file(_batch_equity_path)
            this_config = {**config_params}
            _capital = args.equity if args.equity is not None else initial_capital
            if args.equity is None and initial_capital is None:
                _capital = _fallback_initial_capital(
                    portfolio_timeline, _batch_equity_path, trades_df)
                if _capital is not None:
                    this_config['INITIAL_EQUITY'] = _capital
            _configure_report_curves(this_config, portfolio_timeline, _capital, _batch_equity_path,
                                     trades_df)
            _verdict_match = _match_strategy_verdict(_strategy_verdicts, csv_file.stem,
                                                    csv_file.parent.name)
            if _verdict_match is not None:
                this_config['STRATEGY_VERDICT'] = _verdict_match
            this_config['BASE_OUTPUT_DIRECTORY'] = report_dir
            generate_trade_report(trades_df, report_dir, report_name, this_config)
            count += 1

        print(f"Generated {count} reports in {output_dir}")

    else:
        # --- Single-file mode ---
        csv_path = args.csv_path
        if not os.path.isfile(csv_path):
            print(f"ERROR: File not found: {csv_path}")
            sys.exit(1)

        # Dynamically determine output directory based on the CSV path.
        # If the CSV lives inside a run's analyzer_csvs/<Portfolio>/ folder,
        # route the report to detailed_reports/<Portfolio>/ inside the same run
        # directory -- the same place --all writes it (#479). An explicit
        # --output-dir is used exactly as given.
        _run_dir, _portfolio = _run_layout(csv_path)
        if args.output_dir is not None:
            output_dir = args.output_dir
        elif _run_dir is not None:
            output_dir = str(_run_dir / "detailed_reports" / _portfolio)
        else:
            output_dir = "detailed_reports"

        # Load timeframe-aware annualization factor, WFA split ratio, and risk-free rate
        # from config_snapshot.json if the CSV is inside a run dir
        wfa_ratio = None
        wfa_inputs = None
        bars_per_year = None
        risk_free_rate = None
        initial_capital = None
        if _run_dir is not None:
            bars_per_year = _load_bars_per_year(_run_dir)
            if bars_per_year is not None:
                print(f"Bars per year loaded from config_snapshot.json: {bars_per_year}")
            wfa_ratio = _load_wfa_split_ratio(_run_dir)
            if wfa_ratio is not None:
                print(f"WFA split ratio loaded from config_snapshot.json: {wfa_ratio}")
            wfa_inputs = _load_wfa_inputs(_run_dir)
            if wfa_inputs is not None:
                print(f"WFA inputs loaded from wfa_inputs.json: split {wfa_inputs['wfa_split_date']} "
                      f"({wfa_inputs['actual_start']} -> {wfa_inputs['actual_end']})")
            risk_free_rate = _load_risk_free_rate(_run_dir)
            if risk_free_rate is not None:
                print(f"Risk-free rate loaded from config_snapshot.json: {risk_free_rate}")
            if args.equity is None:
                initial_capital = _load_initial_capital(_run_dir)
                if initial_capital is not None:
                    print(f"Initial capital loaded from config_snapshot.json: {initial_capital}")
                else:
                    initial_capital = _wfa_inputs_capital(wfa_inputs)

        if args.report_name:
            report_name = args.report_name
        else:
            report_name = os.path.splitext(os.path.basename(csv_path))[0]

        if is_portfolio_csv(csv_path):
            # Target-weight basket (#487): NAV-ledger tearsheet, not the trade analyzer.
            generate_portfolio_report(csv_path, output_dir, report_name)
            return

        print(f"Loading trades from: {csv_path}")
        trades_df = pd.read_csv(csv_path)
        print(f"Loaded {len(trades_df)} trades.")

        _noise_csv_single = None
        if _run_dir is not None:
            _candidate = _run_dir / "noise_sample_data.csv"
            if _candidate.is_file():
                _noise_csv_single = str(_candidate)
        # Pair the curve with the trades CSV it was written beside, never with
        # --report-name: that would score this CSV's trades on another
        # strategy's curve (#477).
        _equity_path = Path(csv_path).parent / f"{Path(csv_path).stem}_equity.csv"
        portfolio_timeline = _load_equity_file(_equity_path)
        if args.equity is None and initial_capital is None:
            initial_capital = _fallback_initial_capital(portfolio_timeline, _equity_path, trades_df)
        config_params = {
            **base_config,
            'BASE_OUTPUT_DIRECTORY': output_dir,
            'WFA_SPLIT_RATIO': wfa_ratio,
            'WFA_INPUTS': wfa_inputs,
            'NOISE_CSV_PATH': _noise_csv_single,
        }
        _capital = args.equity if args.equity is not None else initial_capital
        _configure_report_curves(config_params, portfolio_timeline, _capital, _equity_path,
                                 trades_df)
        if bars_per_year is not None:
            config_params['TRADING_DAYS_PER_YEAR'] = bars_per_year
        if risk_free_rate is not None:
            config_params['RISK_FREE_RATE'] = risk_free_rate
        if initial_capital is not None:
            config_params['INITIAL_EQUITY'] = initial_capital
        _price_basis = _load_price_basis(_run_dir) if _run_dir is not None else None
        if _price_basis is not None:
            print(f"Price basis loaded from config_snapshot.json: {_price_basis[0]}")
        config_params['BENCHMARK_PRICE_BASIS'] = _price_basis
        config_params['RUN_END_DATE'] = _load_end_date(_run_dir) if _run_dir is not None else None
        config_params['RUN_DATA_PROVIDER'] = (_load_data_provider(_run_dir)
                                              if _run_dir is not None else None)
        generate_trade_report(trades_df, output_dir, report_name, config_params)


if __name__ == "__main__":
    main()
