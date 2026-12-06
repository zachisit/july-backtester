import os
import platform
import subprocess
import traceback
from datetime import datetime
from typing import List, Dict, Any, Optional

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from . import default_config as config
from . import calculations
from . import data_handler
from . import plotting
from . import report_generator
from . import utils


def generate_trade_report(trades_df: pd.DataFrame, output_dir: str, report_name: str, config_params: dict = None):
    """Generates a full PDF + Markdown trade analysis report from a DataFrame.

    Args:
        trades_df: DataFrame with columns matching the analyzer's expected format
                   (Date, Ex. date, Profit, % Profit, Price, Ex. Price, etc.)
        output_dir: Directory where the report folder will be created. The
                    report goes to ``<output_dir>/<report_name>/``, so the
                    caller must make *output_dir* unique per portfolio when
                    strategy names can repeat (report.py passes
                    ``detailed_reports/<Portfolio>/``; see #479).
        report_name: Name for the report subfolder and output files.
        config_params: Optional dict of overrides for default_config values.
                       Keys should match the uppercase attribute names in default_config.
    """
    if config_params is None:
        config_params = {}

    # Apply config overrides onto the default_config module so all downstream
    # modules (plotting, report_generator, calculations, etc.) pick them up.
    _original_config_values = {}
    for key, value in config_params.items():
        if hasattr(config, key):
            _original_config_values[key] = getattr(config, key)
        setattr(config, key, value)

    try:
        _run_analysis(trades_df, output_dir, report_name, config_params)
    finally:
        # Restore original config values
        for key, value in _original_config_values.items():
            setattr(config, key, value)
        for key in config_params:
            if key not in _original_config_values:
                try:
                    delattr(config, key)
                except AttributeError:
                    pass


#: Label shown on the tearsheet and console when the WFA could not be computed
#: from the run's own inputs, so it may differ from what main.py printed (#477).
WFA_APPROX_LABEL = "closed-trade approximation"


def _import_wfa():
    import sys as _sys
    _proj_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if _proj_root not in _sys.path:
        _sys.path.insert(0, _proj_root)
    from helpers import wfa
    return wfa


def _raw_wfa_trades(trades_df_raw: pd.DataFrame) -> list:
    """``[{"ExitDate", "Profit"}]`` from the trades as main.py logged them.

    Must be taken *before* ``clean_trades_data``, which converts dates in place
    (tz-normalised, intraday offsets folded to UTC) and may drop/sort rows.
    """
    if trades_df_raw is None:
        return []
    exit_col = next((c for c in ('Ex. date', 'ExitDate') if c in trades_df_raw.columns), None)
    if exit_col is None or 'Profit' not in trades_df_raw.columns:
        return []
    raw = trades_df_raw[[exit_col, 'Profit']].dropna()
    profits = pd.to_numeric(raw['Profit'], errors='coerce')
    return [{"ExitDate": d, "Profit": float(p)}
            for d, p in zip(raw[exit_col], profits) if pd.notna(p)]


def _usable_curve(curve):
    """*curve* if it can be fed to helpers.wfa (dated, numeric, non-empty), else None."""
    if curve is None or not isinstance(curve, pd.Series) or curve.empty:
        return None
    if not isinstance(curve.index, pd.DatetimeIndex):
        return None
    if not pd.api.types.is_numeric_dtype(curve):
        return None
    if curve.dropna().empty:
        return None
    return curve


def _run_wfa_from_inputs(wfa, raw_trades, initial_equity, wfa_inputs, portfolio_timeline):
    """main.py's run-level WFA from ``wfa_inputs.json``.

    The result is labelled ``"run"`` only when every input really is the run's:
    its split/window, its initial capital and a usable equity curve. Anything
    short of that is computed as far as possible and labelled an approximation.
    """
    split_date = wfa_inputs['wfa_split_date']
    # The same trade log main.py evaluated: raw exit dates and profits.
    trade_dicts = list(raw_trades or [])
    reasons = []

    capital = wfa_inputs.get('initial_capital')
    if capital is None:
        capital = initial_equity
        reasons.append(f"the run's initial capital was not found (using {capital:,.0f})")

    curve = _usable_curve(portfolio_timeline)
    if curve is None:
        reasons.append("no usable equity curve was found, so OOS P&L uses "
                       "closed-trade profits only")
    result = None
    if curve is not None:
        try:
            result = wfa.evaluate_run_wfa(
                trade_dicts, capital, split_date,
                wfa_inputs['actual_start'], wfa_inputs['actual_end'],
                equity_curve=curve,
            )
        except Exception as curve_err:
            reasons.append(f"the equity curve could not be used ({curve_err}), so "
                           f"OOS P&L uses closed-trade profits only")
    if result is None:
        result = wfa.evaluate_run_wfa(
            trade_dicts, capital, split_date,
            wfa_inputs['actual_start'], wfa_inputs['actual_end'],
        )

    if reasons:
        result.update(wfa_basis="approximation", wfa_basis_note=(
            f"{WFA_APPROX_LABEL}: run split used, but " + "; ".join(reasons)))
    else:
        result.update(wfa_basis="run", wfa_basis_note=None)
    n_is, n_oos = (len(x) for x in wfa.split_trades(trade_dicts, split_date))
    return split_date, result, n_is, n_oos


def _legacy_wfa(wfa, trades_df, start_dt, end_dt, initial_equity, wfa_split_ratio,
                inputs_ratio=None, inputs_found=False):
    """Pre-#477 trade-span split on closed-trade profits, always labelled."""
    ratio = inputs_ratio or wfa_split_ratio
    if not (ratio and 0 < float(ratio) < 1 and pd.notna(start_dt) and pd.notna(end_dt)):
        return None
    actual_start = start_dt.strftime("%Y-%m-%d")
    actual_end = end_dt.strftime("%Y-%m-%d")
    split_date = wfa.get_split_date(actual_start, actual_end, float(ratio))
    trade_dicts = [
        {"ExitDate": row["Ex. date"].strftime("%Y-%m-%d"), "Profit": row["Profit"]}
        for _, row in trades_df.iterrows()
        if pd.notna(row.get("Ex. date")) and pd.notna(row.get("Profit"))
    ]
    is_trades, oos_trades = wfa.split_trades(trade_dicts, split_date)
    result = wfa.evaluate_wfa(
        is_trades, oos_trades, initial_equity,
        is_window=(actual_start, split_date),
        oos_window=(split_date, actual_end),
    )
    why = ("could not be used" if inputs_found else "not found")
    result.update(wfa_basis="approximation", wfa_basis_note=(
        f"{WFA_APPROX_LABEL}: run WFA inputs ({wfa.WFA_INPUTS_FILENAME}) {why}, "
        f"so the split is taken over the trade span (first entry to last exit) "
        f"and OOS P&L uses closed-trade profits only; may differ from main.py"))
    return split_date, result, len(is_trades), len(oos_trades)


def _compute_wfa(raw_trades, trades_df, start_dt, end_dt, initial_equity,
                 wfa_split_ratio, wfa_inputs=None, portfolio_timeline=None):
    """Return ``(wfa_split_date, wfa_result)`` for the tearsheet.

    With *wfa_inputs* (``wfa_inputs.json`` written by main.py) this reproduces
    main.py's result: same split date, same data window, same trades and --
    when the run exported it -- the same mark-to-market *portfolio_timeline*.
    Without them it falls back to the legacy trade-span split on closed-trade
    profits, and labels the result as a ``WFA_APPROX_LABEL``.

    ``wfa_result`` carries the ``evaluate_wfa`` keys plus ``wfa_basis``
    (``"run"`` or ``"approximation"``) and ``wfa_basis_note`` (None when the
    result matches main.py, else a human-readable reason).
    """
    try:
        wfa = _import_wfa()
        outcome = None
        if wfa_inputs:
            try:
                outcome = _run_wfa_from_inputs(wfa, raw_trades, initial_equity,
                                               wfa_inputs, portfolio_timeline)
            except Exception as run_err:
                print(f"WFA Warning: run WFA inputs could not be used ({run_err}); "
                      f"falling back to the {WFA_APPROX_LABEL}.")
                outcome = None
        if outcome is None:
            outcome = _legacy_wfa(wfa, trades_df, start_dt, end_dt, initial_equity,
                                  wfa_split_ratio,
                                  wfa_inputs.get('wfa_split_ratio') if wfa_inputs else None,
                                  inputs_found=bool(wfa_inputs))
            if outcome is None:
                return None, {}
        split_date, result, n_is, n_oos = outcome

        print(f"WFA: split_date={split_date}  IS={n_is} trades  OOS={n_oos} trades  "
              f"verdict={result.get('wfa_verdict')}")
        if result.get('wfa_basis_note'):
            print(f"WFA basis: {result['wfa_basis_note']}")
        return split_date, result
    except Exception as wfa_err:
        print(f"WFA Warning: could not compute WFA metrics: {wfa_err}")
        return None, {}


#: Sessions the benchmark's data may start after, or end before, the equity
#: curve before the report warns that it covers only part of the period.
_BENCHMARK_COVERAGE_TOL_SESSIONS = 3


def _sessions_between(earlier, later) -> int:
    """Business days after ``earlier`` up to and including ``later`` (0 if not later)."""
    if later <= earlier:
        return 0
    return len(pd.bdate_range(earlier, later)) - 1


def _benchmark_inputs(benchmark_ticker, daily_equity, daily_returns, headline_curve,
                      start_dt, end_dt, price_basis):
    """Benchmark data and the series it is compared on.

    Returns ``(benchmark_df, benchmark_returns, strategy_returns, prices,
    basis_label, notes)``:

    * Price basis: ``price_basis`` is the run's ``(basis, description)`` from
      config_snapshot.json (report.py). A price-only run (Polygon's split-only
      ``adjusted=true`` bars, or ``price_adjustment != "total_return"``) is
      compared with the benchmark's split-adjusted price without dividends;
      every other run with its total return. Anything but a known
      total-return run adds a WARNING note, printed and shown in the report.
    * Daily closes: an intraday curve (bars with a time of day) is compared on
      each day's last bar, since the benchmark is daily. ``strategy_returns``
      are then that daily curve's returns, used for beta and alpha only.
    * Period and dates: the curve's span (it starts at the run's start_date,
      before the first trade), else the trade span. Benchmark prices are put
      on the strategy's dates, forward-filling a date the benchmark lacks
      (e.g. a weekend bar) and never past its last date, then turned into
      returns, so each benchmark return spans the same interval as the
      strategy return it is paired with.
    * Coverage: a WARNING note when the benchmark's data starts or ends more
      than _BENCHMARK_COVERAGE_TOL_SESSIONS sessions inside the curve, naming
      the window the figures actually cover.
    """
    notes = []
    empty = pd.Series(dtype=float)

    basis, basis_desc = price_basis if price_basis else (None, None)
    price_only = basis == "price_only"
    if price_only:
        basis_label = "price only, no dividends"
        notes.append(f"WARNING: this run traded on price-only data ({basis_desc}). "
                     f"{benchmark_ticker} is compared on the same basis: split-adjusted "
                     f"price, dividends excluded on both sides.")
    else:
        basis_label = "total return"
        if basis is None:
            notes.append(f"WARNING: the run's price basis is unknown (no config_snapshot.json); "
                         f"{benchmark_ticker} is compared on total return.")
        elif basis != "total_return":
            notes.append(f"WARNING: the run's prices are {basis_desc}. {benchmark_ticker} is "
                         f"compared on total return, which may not be the run's basis.")

    bench_equity = daily_equity
    strategy_returns = daily_returns
    is_dated = isinstance(bench_equity.index, pd.DatetimeIndex) and len(bench_equity) > 0
    if is_dated:
        days = bench_equity.index.normalize()
        if not (bench_equity.index == days).all():
            bench_equity = bench_equity.groupby(days).last()
            strategy_returns = bench_equity.pct_change().dropna()
            notes.append(f"Intraday equity curve: {benchmark_ticker} is compared on the "
                         f"curve's daily closes (last bar of each day).")

    if headline_curve is not None and is_dated:
        bench_start, bench_end = bench_equity.index[0], bench_equity.index[-1]
    else:
        bench_start, bench_end = start_dt, end_dt
    benchmark_df = data_handler.download_benchmark_data(
        benchmark_ticker, bench_start, bench_end, price_only=price_only)

    benchmark_returns, prices = empty, None
    if (benchmark_df is not None and not benchmark_df.empty and is_dated
            and not strategy_returns.empty):
        px = benchmark_df['Benchmark_Price'].sort_index()
        px_first, px_last = px.index[0], px.index[-1]
        curve_first, curve_last = bench_equity.index[0], bench_equity.index[-1]
        if (_sessions_between(curve_first, px_first) > _BENCHMARK_COVERAGE_TOL_SESSIONS
                or _sessions_between(px_last, curve_last) > _BENCHMARK_COVERAGE_TOL_SESSIONS):
            notes.append(
                f"WARNING: {benchmark_ticker} data covers only {px_first:%Y-%m-%d} to "
                f"{px_last:%Y-%m-%d}, but the equity curve runs {curve_first:%Y-%m-%d} to "
                f"{curve_last:%Y-%m-%d}. The benchmark figures cover the overlap only.")
        aligned = px.reindex(bench_equity.index).ffill()
        aligned = aligned[aligned.index <= px_last].dropna()
        if len(aligned) > 1:
            prices = aligned
            benchmark_returns = (aligned.pct_change()
                                 .reindex(strategy_returns.index).dropna())
            if benchmark_returns.empty:
                benchmark_returns = empty

    for note in notes:
        print(note)
    return benchmark_df, benchmark_returns, strategy_returns, prices, basis_label, notes


def _run_analysis(trades_df_raw: pd.DataFrame, output_dir: str, report_name: str, config_params: dict):
    """Internal analysis runner — assumes config has already been patched."""

    timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")

    initial_equity = config_params.get('INITIAL_EQUITY', config.INITIAL_EQUITY)
    benchmark_ticker = config_params.get('BENCHMARK_TICKER', config.BENCHMARK_TICKER)
    risk_free_rate = config_params.get('RISK_FREE_RATE', config.RISK_FREE_RATE)
    trading_days = config_params.get('TRADING_DAYS_PER_YEAR', config.TRADING_DAYS_PER_YEAR)
    rolling_window = config_params.get('ROLLING_WINDOW', config.ROLLING_WINDOW)
    mc_use_pct = config_params.get('MC_USE_PERCENTAGE_RETURNS', config.MC_USE_PERCENTAGE_RETURNS)
    mc_simulations = config_params.get('MC_SIMULATIONS', config.MC_SIMULATIONS)
    mc_dd_neg = config_params.get('MC_DRAWDOWN_AS_NEGATIVE', config.MC_DRAWDOWN_AS_NEGATIVE)
    wfa_split_ratio = config_params.get('WFA_SPLIT_RATIO', getattr(config, 'WFA_SPLIT_RATIO', None))
    unprofitable_pf = config_params.get('UNPROFITABLE_PF_THRESHOLD', config.UNPROFITABLE_PF_THRESHOLD)
    profitable_pf = config_params.get('PROFITABLE_PF_THRESHOLD', config.PROFITABLE_PF_THRESHOLD)
    top_n_losing = config_params.get('TOP_N_LOSING_SYMBOLS', config.TOP_N_LOSING_SYMBOLS)
    top_n_trades = config_params.get('TOP_N_TRADES_LIST', config.TOP_N_TRADES_LIST)
    md_image_subdir = config_params.get('MARKDOWN_IMAGE_SUBDIR', config.MARKDOWN_IMAGE_SUBDIR)

    # --- Build output paths ---
    try:
        os.makedirs(output_dir, exist_ok=True)
        output_run_directory = os.path.join(output_dir, report_name)
        os.makedirs(output_run_directory, exist_ok=True)
        print(f"Report directory: {output_run_directory}")

        output_pdf_path = os.path.join(output_run_directory, f"{report_name}.pdf")
        output_md_path = os.path.join(output_run_directory, f"{report_name}.md")
        output_image_directory = os.path.join(output_run_directory, md_image_subdir)
    except OSError as oe:
        print(f"FATAL ERROR: Could not create output directory. Error: {oe}")
        return
    except Exception as path_e:
        print(f"FATAL ERROR: Unexpected error setting up output paths. Error: {path_e}")
        traceback.print_exc()
        return

    print(f"\n--- Starting Analysis Run ({timestamp_str}) ---")
    report_sections: List[Dict[str, Any]] = []
    trades_df: Optional[pd.DataFrame] = None
    daily_equity: pd.Series = pd.Series(dtype=float)
    daily_returns: pd.Series = pd.Series(dtype=float)
    benchmark_df: Optional[pd.DataFrame] = None
    benchmark_returns: pd.Series = pd.Series(dtype=float)
    monthly_perf: pd.DataFrame = pd.DataFrame()
    symbol_perf: pd.DataFrame = pd.DataFrame()
    total_duration_years: float = 0.0
    pdf_save_attempted = False
    md_save_attempted = False
    _temp_noise_img_path = None

    try:
        # --- Clean the provided DataFrame (no CSV loading) ---
        # Snapshot exit dates/profits before cleaning mutates them in place (#477).
        _raw_trades_for_wfa = _raw_wfa_trades(trades_df_raw)
        print("\n--- Attempting Data Cleaning ---")
        trades_df, cleaning_summary = data_handler.clean_trades_data(trades_df_raw, initial_equity)
        report_sections.append({'type': 'text', 'title': "Data Cleaning Summary", 'data': cleaning_summary})

        if trades_df is None or trades_df.empty or len(trades_df) < 2:
            print("Exiting: Not enough valid trade data after cleaning.")
            report_sections.append({'type': 'text', 'title': "Analysis Halted", 'data': "Not enough valid trade data after cleaning (< 2 trades)."})
            raise StopIteration("Not enough valid trade data after cleaning.")

        start_dt = trades_df['Date'].min()
        end_dt = trades_df['Ex. date'].max()
        if pd.notna(start_dt) and pd.notna(end_dt) and end_dt > start_dt:
            total_duration_years = (end_dt - start_dt).days / 365.25
        else:
            print("Warning: Cannot accurately calculate strategy duration for CAGR.")
            total_duration_years = 0.0

        # --- WFA ---
        wfa_inputs = config_params.get('WFA_INPUTS')
        if wfa_inputs:
            wfa_split_ratio = wfa_inputs.get('wfa_split_ratio', wfa_split_ratio)
        wfa_split_date, wfa_result = _compute_wfa(
            _raw_trades_for_wfa, trades_df, start_dt, end_dt, initial_equity,
            wfa_split_ratio, wfa_inputs,
            config_params.get('WFA_PORTFOLIO_TIMELINE', config_params.get('PORTFOLIO_TIMELINE')),
        )

        daily_equity, daily_returns = data_handler.calculate_daily_returns(trades_df, initial_equity)

        # Resolve equity series — prefer the backtester's daily MTM portfolio_timeline
        # (passed via PORTFOLIO_TIMELINE) so that CAGR duration, Sharpe, Sortino, and
        # drawdown all derive from the same data as the terminal.
        #
        # Without this, CAGR duration is measured from first-trade-entry to last-trade-exit
        # (excluding the warmup period), Sharpe/Sortino start from the first trade rather
        # than the configured start_date, and drawdown misses intra-trade mark-to-market.
        _portfolio_timeline = config_params.get('PORTFOLIO_TIMELINE')
        _headline_curve = None
        if _portfolio_timeline is not None and not _portfolio_timeline.empty:
            # One clean curve for the headline, the span and the PDF period
            # (#519 review): date order, and no non-finite points, so the
            # end value and the end date are the same row. Engine-written
            # curves are already both; this leaves them untouched.
            if (isinstance(_portfolio_timeline.index, pd.DatetimeIndex)
                    and not _portfolio_timeline.index.is_monotonic_increasing):
                _portfolio_timeline = _portfolio_timeline.sort_index()
            # Wall-time dates, like the trades (data_handler.clean_trades_data)
            # and the benchmark. An engine-written _equity.csv is UTC-stamped
            # for every provider but Norgate, and a tz-aware index shares no
            # dates with the tz-naive benchmark: SPY return, beta and alpha
            # all came out N/A. The charts and metrics_v3 already do this.
            if (isinstance(_portfolio_timeline.index, pd.DatetimeIndex)
                    and _portfolio_timeline.index.tz is not None):
                _portfolio_timeline = _portfolio_timeline.copy()
                _portfolio_timeline.index = _portfolio_timeline.index.tz_localize(None)
            _vals = pd.to_numeric(_portfolio_timeline, errors='coerce')
            _finite = np.isfinite(_vals)
            if not _finite.all():
                _portfolio_timeline = _vals[_finite]
            if len(_portfolio_timeline) < 2:
                # An opening balance with no ending balance (#520 review): no
                # change, span or returns to take from it, so every figure stays
                # on the trade-log basis.
                print("WARNING: equity curve has fewer than two valid points (no ending "
                      "balance); the report uses the trade log instead.")
                _portfolio_timeline = None
        if _portfolio_timeline is not None and not _portfolio_timeline.empty:
            # Headline Net P&L / CAGR come from this curve too (#519), so they
            # agree with the drawdown/Sharpe below and include equity changes
            # that never enter a trade's Profit (e.g. cash interest).
            _headline_curve = _portfolio_timeline
            equity_for_dd_calc = _portfolio_timeline
            daily_equity = _portfolio_timeline
            daily_returns = _portfolio_timeline.pct_change().dropna()
            total_duration_years = (
                (_portfolio_timeline.index[-1] - _portfolio_timeline.index[0]).days / 365.25
            )
        elif not daily_equity.empty:
            equity_for_dd_calc = daily_equity
        else:
            equity_for_dd_calc = pd.Series(dtype=float)

        # Benchmark over the same period, dates and price basis as the
        # strategy figures (see _benchmark_inputs).
        (benchmark_df, benchmark_returns, bench_strategy_returns,
         bench_prices, bench_label, bench_notes) = _benchmark_inputs(
            benchmark_ticker, daily_equity, daily_returns, _headline_curve,
            start_dt, end_dt, config_params.get('BENCHMARK_PRICE_BASIS'))

        print("\n--- Generating Report Sections ---")
        title, summary = report_generator.generate_overall_metrics_summary(
            trades_df, daily_returns, benchmark_returns, benchmark_df, equity_for_dd_calc,
            benchmark_ticker, initial_equity, risk_free_rate, trading_days,
            portfolio_timeline=_headline_curve,
            benchmark_strategy_returns=bench_strategy_returns,
            benchmark_prices=bench_prices,
            benchmark_basis_label=bench_label,
            benchmark_notes=bench_notes,
        )
        report_sections.append({'type': 'text', 'title': title, 'data': summary})

        # WFA section — immediately after overall metrics
        wfa_title, wfa_summary = report_generator.generate_wfa_summary(
            wfa_result, wfa_split_date, wfa_split_ratio
        )
        report_sections.append({'type': 'text', 'title': wfa_title, 'data': wfa_summary})

        # Strategy Verdict section — surfaces the per-strategy llm_verdict.json
        # entry (benchmark + MC + WFA + smoothness) when caller passes one via
        # config_params['STRATEGY_VERDICT']. See report.py for the matching logic.
        _verdict_dict = config_params.get('STRATEGY_VERDICT')
        _verdict_title, _verdict_text = report_generator.generate_strategy_verdict_summary(_verdict_dict)
        report_sections.append({'type': 'text', 'title': _verdict_title, 'data': _verdict_text})

        # --- Stress Test Analysis — Noise Injection Overlay ---
        _noise_csv_path = config_params.get('NOISE_CSV_PATH')
        if _noise_csv_path and os.path.isfile(_noise_csv_path):
            try:
                import sys as _sys
                _proj_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
                if _proj_root not in _sys.path:
                    _sys.path.insert(0, _proj_root)
                from helpers.noise import generate_noise_chart_from_csv

                _temp_noise_img_path = os.path.join(os.path.dirname(_noise_csv_path), "temp_noise_overlay.png")
                generate_noise_chart_from_csv(_noise_csv_path, _temp_noise_img_path)

                # Load PNG back as a matplotlib figure for embedding in the PDF.
                # Use the same (12, 4) banner dimensions as the saved chart so the
                # PDF page respects the natural 3:1 aspect ratio without distortion.
                _img = plt.imread(_temp_noise_img_path)
                _fig_noise = plt.figure(figsize=(12, 4))
                _ax_noise = _fig_noise.add_subplot(111)
                _ax_noise.imshow(_img)
                _ax_noise.axis('off')
                _fig_noise.tight_layout(pad=0)
                report_sections.append({
                    'type': 'plot',
                    'title': 'Stress Test Analysis — Noise Injection Overlay',
                    'data': _fig_noise,
                })
                print("Noise overlay chart embedded in report.")
            except Exception as _noise_err:
                print(f"Noise overlay warning: {_noise_err}")
                report_sections.append({
                    'type': 'text',
                    'title': 'Stress Test Analysis — Noise Injection Overlay',
                    'data': f"Skipped: {_noise_err}",
                })

        equity_for_dd_plot = trades_df.get('Equity')
        equity_dd_amount, equity_dd_percent, max_equity_dd_amt, max_equity_dd_pct = calculations.calculate_equity_drawdown(equity_for_dd_calc)

        dd_cum_profit = trades_df.get('Cumulative_Profit')
        dd_dates = trades_df.get('Ex. date')
        max_dd_profit_amt, max_dd_profit_pct, dd_periods_df = np.nan, np.nan, pd.DataFrame()
        if dd_cum_profit is not None and dd_dates is not None and not dd_cum_profit.empty and not dd_dates.empty:
            dd_amount_profit, dd_percent_profit, max_dd_profit_amt, max_dd_profit_pct, dd_periods_df = calculations.calculate_drawdown_details(dd_cum_profit, dd_dates)
        else:
            print("Warning: Could not calculate detailed profit-based drawdown.")

        title, summary = report_generator.generate_drawdown_summary(dd_periods_df, max_dd_profit_pct, max_equity_dd_pct, mc_dd_neg)
        report_sections.append({'type': 'text', 'title': title, 'data': summary})

        title, summary, symbol_perf = report_generator.generate_symbol_performance_summary(trades_df, unprofitable_pf)
        report_sections.append({'type': 'text', 'title': title, 'data': summary})

        title, summary = report_generator.generate_prof_unprof_comparison(trades_df, symbol_perf, profitable_pf, unprofitable_pf)
        report_sections.append({'type': 'text', 'title': title, 'data': summary})

        monthly_perf = pd.DataFrame()
        if 'Entry YrMo' in trades_df.columns and trades_df['Entry YrMo'].notna().any():
            try:
                monthly_grouped = trades_df.dropna(subset=['Entry YrMo']).groupby('Entry YrMo').agg(
                    Monthly_Profit=('Profit', 'sum'), Num_Trades=('Profit', 'size')
                )
                monthly_grouped.index.name = 'Entry YrMo_Period'
                monthly_perf = monthly_grouped.reset_index()
                monthly_perf['Entry YrMo'] = monthly_perf['Entry YrMo_Period'].astype(str)
                if not monthly_perf.empty:
                    fig_monthly = plotting.plot_monthly_performance(monthly_perf)
                    report_sections.append({'type': 'plot', 'title': 'Monthly Net Profit Plot', 'data': fig_monthly})
                else:
                    report_sections.append({'type': 'text', 'title': 'Monthly Net Profit Plot', 'data': "Skipped: No monthly data."})
            except Exception as e:
                report_sections.append({'type': 'text', 'title': 'Monthly Net Profit Plot', 'data': f"Error: {e}"})
        else:
            report_sections.append({'type': 'text', 'title': 'Monthly Net Profit Plot', 'data': "Skipped: 'Entry YrMo' data not available."})

        title, summary = report_generator.generate_losing_month_summary(trades_df, monthly_perf, top_n_losing)
        report_sections.append({'type': 'text', 'title': title, 'data': summary})
        results_wl = report_generator.generate_wins_losses_summary(trades_df, top_n_trades)
        for section in results_wl:
            report_sections.append(section)

        if '# bars' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['# bars']):
            fig_dur_hist = plotting.plot_duration_histogram(trades_df)
            report_sections.append({'type': 'plot', 'title': 'Trade Duration Histogram', 'data': fig_dur_hist})
            fig_dur_scatter = plotting.plot_duration_scatter(trades_df)
            report_sections.append({'type': 'plot', 'title': 'Profit % vs. Duration Scatter Plot', 'data': fig_dur_scatter})
            title, summary = report_generator.generate_duration_summary(trades_df)
            report_sections.append({'type': 'text', 'title': title, 'data': summary})
        else:
            report_sections.append({'type': 'text', 'title': 'Trade Duration Analysis', 'data': "Skipped: '# bars' missing."})

        mae_valid = 'MAE' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['MAE'])
        mfe_valid = 'MFE' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['MFE'])
        profit_pct_valid = '% Profit' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['% Profit'])
        win_valid = 'Win' in trades_df.columns
        if mae_valid and mfe_valid and profit_pct_valid and win_valid:
            fig_mae_mfe = plotting.plot_mae_mfe(trades_df)
            report_sections.append({'type': 'plot', 'title': 'MAE/MFE Analysis Plot', 'data': fig_mae_mfe})
            title, summary = report_generator.generate_mae_mfe_summary(trades_df)
            report_sections.append({'type': 'text', 'title': title, 'data': summary})
        else:
            report_sections.append({'type': 'text', 'title': 'MAE/MFE Analysis', 'data': "Skipped: MAE/MFE data missing."})

        if '% Profit' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['% Profit']):
            fig_profit_dist = plotting.plot_profit_distribution(trades_df)
            report_sections.append({'type': 'plot', 'title': 'Profit Distribution Plot', 'data': fig_profit_dist})
            title, summary = report_generator.generate_profit_dist_stats(trades_df)
            report_sections.append({'type': 'text', 'title': title, 'data': summary})
        else:
            report_sections.append({'type': 'text', 'title': 'Profit Distribution Analysis', 'data': "Skipped: '% Profit' missing."})

        # --- R-Multiple Histogram ---
        if 'RMultiple' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['RMultiple']):
            _r_vals = trades_df['RMultiple'].dropna()
            if len(_r_vals) >= 2:
                try:
                    _expectancy = float(_r_vals.mean())
                    _sqn_n = len(_r_vals)
                    _sqn_std = float(_r_vals.std(ddof=1))
                    _sqn = (_expectancy / _sqn_std) * np.sqrt(_sqn_n) if _sqn_std > 0 else 0.0
                    fig_r, ax_r = plt.subplots(figsize=(10, 4), dpi=150)
                    ax_r.hist(_r_vals, bins=30, color='purple', alpha=0.7, edgecolor='black')
                    ax_r.axvline(0, color='red', linestyle='--', linewidth=1.5, label='Breakeven (0R)')
                    ax_r.axvline(_expectancy, color='limegreen', linestyle='--', linewidth=1.5,
                                 label=f'Expectancy: {_expectancy:.3f}R  |  SQN: {_sqn:.2f}  |  n={_sqn_n}')
                    ax_r.set_xlabel('R-Multiple')
                    ax_r.set_ylabel('Number of Trades')
                    ax_r.set_title('Risk Profile — R-Multiple Distribution')
                    ax_r.legend()
                    fig_r.tight_layout()
                    report_sections.append({'type': 'plot', 'title': 'Risk Profile — R-Multiple Distribution', 'data': fig_r})
                except Exception as _r_err:
                    report_sections.append({'type': 'text', 'title': 'Risk Profile — R-Multiple Distribution', 'data': f"Error: {_r_err}"})
            else:
                report_sections.append({'type': 'text', 'title': 'Risk Profile — R-Multiple Distribution', 'data': "Skipped: fewer than 2 R-Multiple values."})
        else:
            report_sections.append({'type': 'text', 'title': 'Risk Profile — R-Multiple Distribution', 'data': "Skipped: 'RMultiple' column not present in trade data."})

        fig_bench = plotting.plot_benchmark_comparison(daily_equity, benchmark_df, benchmark_ticker)
        report_sections.append({'type': 'plot', 'title': f"Strategy Equity vs {benchmark_ticker}", 'data': fig_bench})

        fig_eq_dd = plotting.plot_equity_and_drawdown(trades_df, equity_dd_percent, wfa_split_date)
        report_sections.append({'type': 'plot', 'title': 'Equity Curve and Drawdown Plot', 'data': fig_eq_dd})

        fig_underwater = plotting.plot_underwater(trades_df, equity_dd_percent)
        report_sections.append({'type': 'plot', 'title': 'Underwater Plot (Drawdown & Duration)', 'data': fig_underwater})

        trades_per_year_rolling = 0
        if total_duration_years > 1e-6:
            trades_per_year_rolling = len(trades_df) / total_duration_years
        trades_df_for_rolling = calculations.calculate_rolling_metrics(
            trades_df.copy(), rolling_window, trades_per_year_rolling, risk_free_rate
        )
        fig_rolling = plotting.plot_rolling_metrics(trades_df_for_rolling, rolling_window, risk_free_rate)
        report_sections.append({'type': 'plot', 'title': f"Rolling {rolling_window}-Trade Metrics", 'data': fig_rolling})

        # --- Monte Carlo ---
        print("\n--- Running Monte Carlo Simulation ---")
        mc_results = {}
        try:
            trade_data_for_mc = pd.Series(dtype=float)
            data_source_used = "None"

            if mc_use_pct:
                if '% Profit' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['% Profit']):
                    trade_data_for_mc = trades_df['% Profit'].copy()
                    data_source_used = "'% Profit'"
                else:
                    print("MC Warning: '% Profit' column missing or invalid.")
            else:
                if 'Profit' in trades_df.columns and pd.api.types.is_numeric_dtype(trades_df['Profit']):
                    trade_data_for_mc = trades_df['Profit'].copy()
                    data_source_used = "'Profit ($)'"
                else:
                    print("MC Warning: 'Profit' column missing or invalid.")

            if not trade_data_for_mc.empty and trade_data_for_mc.notna().any():
                mc_results = calculations.run_monte_carlo_simulation(
                    trade_data=trade_data_for_mc,
                    num_simulations=mc_simulations,
                    num_trades_per_sim=len(trades_df),
                    initial_equity=initial_equity,
                    duration_years=total_duration_years,
                    use_percentage_returns=mc_use_pct,
                    drawdown_as_negative=mc_dd_neg
                )
            else:
                print(f"MC Skipping: No valid trade data found in source: {data_source_used}")

            if mc_results:
                mc_table_title, mc_table_summary = report_generator.generate_mc_percentile_table(mc_results, mc_dd_neg)
                report_sections.append({'type': 'text', 'title': mc_table_title, 'data': mc_table_summary})
                mc_title, mc_summary = report_generator.generate_mc_summary(mc_results, initial_equity, mc_dd_neg)
                report_sections.append({'type': 'text', 'title': mc_title, 'data': mc_summary})

                mc_plots_to_generate = [
                    ('simulated_equity_paths', lambda data: plotting.plot_mc_min_max_equity(data, initial_equity), 'MC Simulated Equity Paths'),
                    ('max_drawdown_percentages', plotting.plot_mc_drawdown_pct, 'MC Max Drawdown % Distribution'),
                    ('lowest_equities', plotting.plot_mc_lowest_equity, 'MC Lowest Equity Distribution'),
                    ('final_equities', plotting.plot_mc_final_equity, 'MC Final Equity Distribution'),
                    ('cagrs', plotting.plot_mc_cagr, 'MC CAGR Distribution')
                ]
                for data_key, plot_func_or_lambda, default_title in mc_plots_to_generate:
                    plot_data = mc_results.get(data_key)
                    is_empty_or_invalid = plot_data is None or \
                                          (isinstance(plot_data, (pd.DataFrame, pd.Series)) and plot_data.empty) or \
                                          (isinstance(plot_data, pd.Series) and not plot_data.notna().any())
                    if not is_empty_or_invalid:
                        try:
                            fig = plot_func_or_lambda(plot_data)
                            if isinstance(fig, plt.Figure):
                                report_sections.append({'type': 'plot', 'title': default_title, 'data': fig})
                            else:
                                report_sections.append({'type': 'text', 'title': default_title, 'data': 'Plotting failed.'})
                        except Exception as plot_err:
                            report_sections.append({'type': 'text', 'title': default_title, 'data': f'Error: {plot_err}'})
                    else:
                        report_sections.append({'type': 'text', 'title': default_title, 'data': 'Data not available.'})
            else:
                report_sections.append({'type': 'text', 'title': "Monte Carlo Simulation Skipped", 'data': f"No results generated. Source: {data_source_used}"})

        except Exception as mc_err:
            print(f"ERROR during Monte Carlo Simulation section: {mc_err}")
            traceback.print_exc()
            report_sections.append({'type': 'text', 'title': "Monte Carlo Simulation Error", 'data': f"Error: {mc_err}\n{traceback.format_exc()}"})

        # --- Generate outputs ---
        print("\n--- Generating Markdown Report ---")
        try:
            report_generator.generate_markdown_report(report_sections, output_md_path, output_image_directory)
            md_save_attempted = True
        except Exception as md_gen_err:
            print(f"ERROR during Markdown report generation: {md_gen_err}")
            traceback.print_exc()
            md_save_attempted = True

        print("\n--- Generating PDF Report (Tearsheet) ---")
        try:
            # Build rolling metrics so page builders can use Rolling_PF / Rolling_Sharpe
            trades_per_year_for_rolling = (len(trades_df) / total_duration_years
                                           if total_duration_years > 1e-6 else 0)
            _trades_df_rolling = calculations.calculate_rolling_metrics(
                trades_df.copy(), rolling_window, trades_per_year_for_rolling, risk_free_rate
            )

            # Core scalars for KPI tiles
            _core_raw = calculations.calculate_core_metrics(trades_df)
            _sharpe_val = calculations.calculate_sharpe_ratio(
                daily_returns, risk_free_rate, trading_days)
            _sortino_val = calculations.calculate_sortino_ratio(
                daily_returns, risk_free_rate, trading_days)
            _core_for_pdf = dict(_core_raw)
            _core_for_pdf['sharpe'] = _sharpe_val
            _core_for_pdf['sortino'] = _sortino_val
            _core_for_pdf['duration_years'] = total_duration_years
            # Headline Net P&L for both layouts (#519): the equity curve's when
            # one was supplied, else sum(Profit) unchanged. Every tile derived
            # from total_profit (Total Return, CAGR, Return/DD, Recovery Factor,
            # Calmar, Serenity) follows it.
            _headline = calculations.resolve_headline_pnl(
                _core_raw.get('total_profit'), initial_equity, _headline_curve,
                warn=False)  # the text report above already warned
            _core_for_pdf['total_profit'] = _headline['net_profit']
            _core_for_pdf['trade_total_profit'] = _headline['trade_profit']
            _core_for_pdf['non_trade_pnl'] = _headline['non_trade_pnl']
            _core_for_pdf['headline_source'] = _headline['source']

            # Overall metrics text for appendix (re-use from report_sections)
            _overall_text = next(
                (s['data'] for s in report_sections if s.get('title') == 'Overall Performance Metrics'),
                ''
            )

            _report_data = {
                'name':                report_name,
                'run_date':            timestamp_str,
                'trades_df':           _trades_df_rolling,
                'initial_equity':      initial_equity,
                'daily_equity':        equity_for_dd_calc,
                'daily_returns':       daily_returns,
                'trading_days':        trading_days,
                'benchmark_df':        benchmark_df,
                'benchmark_returns':   benchmark_returns,
                'benchmark_ticker':    benchmark_ticker,
                'monthly_perf':        monthly_perf,
                'symbol_perf':         symbol_perf,
                'mc_results':          mc_results,
                'mc_dd_neg':           mc_dd_neg,
                'wfa_result':          wfa_result,
                'wfa_split_date':      wfa_split_date,
                'wfa_split_ratio':     wfa_split_ratio,
                'equity_dd_percent':   equity_dd_percent,
                'dd_periods_df':       dd_periods_df,
                'max_equity_dd_pct':   max_equity_dd_pct,
                'core_metrics':        _core_for_pdf,
                'risk_free_rate':      risk_free_rate,
                'rolling_window':      rolling_window,
                'cleaning_summary':    cleaning_summary if isinstance(cleaning_summary, str) else str(cleaning_summary),
                'overall_metrics_text': _overall_text,
                'top_n_trades':        top_n_trades,
                # Strategy verdict (benchmark + MC + WFA + smoothness) — issue #158.
                # Populated by report.py from output/runs/<id>/llm_verdict.json;
                # absent when called from contexts that lack the JSON (e.g. unit
                # tests). build_strategy_verdict_page() skips when None/missing.
                'strategy_verdict':    config_params.get('STRATEGY_VERDICT'),
            }
            # Layout selection: 'v3' (default, dense 2-page institutional) or
            # 'classic' (the legacy multi-page navy-banner tearsheet).
            _layout = config_params.get('LAYOUT', getattr(config, 'LAYOUT', 'v3'))
            if str(_layout).lower() == 'classic':
                from ._pdf_pages import generate_tearsheet_pdf
                generate_tearsheet_pdf(_report_data, output_pdf_path)
            else:
                from ._pdf_v3 import generate_tearsheet_v3
                generate_tearsheet_v3(_report_data, output_pdf_path)
            pdf_save_attempted = True
        except Exception as pdf_gen_err:
            print(f"ERROR during PDF report generation: {pdf_gen_err}")
            traceback.print_exc()
            pdf_save_attempted = True
        finally:
            # Remove the temporary noise overlay PNG immediately after the PDF is saved
            if _temp_noise_img_path and os.path.isfile(_temp_noise_img_path):
                try:
                    os.remove(_temp_noise_img_path)
                except OSError:
                    pass

        try:
            key_metrics = report_generator.extract_key_metrics_for_console(report_sections)
            print("\n--- Key Metrics ---")
            for label, value in key_metrics.items():
                print(f"{label:<45} {value}")
        except Exception as print_err:
            print(f"Error extracting/printing key metrics: {print_err}")

    except StopIteration as si:
        print(f"Analysis stopped early: {si}")
    except ValueError as ve:
        print(f"\n--- Data Error Occurred ---\n{ve}\n{traceback.format_exc()}")
    except ImportError as ie:
        print(f"Import Error: {ie}.")
    except Exception as e:
        print(f"\n--- An Unhandled Error Occurred ---\n{e}\n{type(e).__name__}\n{traceback.format_exc()}")
        plt.close('all')

    finally:
        pdf_exists = os.path.exists(output_pdf_path)
        md_exists = os.path.exists(output_md_path)

        print("\n--- Report Generation Summary ---")
        if pdf_exists:
            print(f"PDF report successfully created: {output_pdf_path}")
        elif pdf_save_attempted:
            print(f"PDF report generation FAILED. Path: {output_pdf_path}")
        else:
            print("PDF report generation was not attempted.")

        if md_exists:
            print(f"Markdown report successfully created: {output_md_path}")
        elif md_save_attempted:
            print(f"Markdown report generation FAILED. Path: {output_md_path}")
        else:
            print("Markdown report generation was not attempted.")

        print(f"\n--- Analysis Run Finished ({timestamp_str}) ---")
