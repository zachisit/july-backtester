import functools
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
                       ``BENCHMARK_CURVE`` (optional, #629): a pandas Series of
                       benchmark prices indexed by date, used instead of the
                       benchmark download (see ``_supplied_benchmark``).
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

#: The benchmark is a daily series of New York regular-session closes, about
#: 252 sessions a year. An intraday curve is taken at each session's close
#: (16:00, or 13:00 on an NYSE early-close day), and its beta and alpha are
#: annualised on those sessions, not on the run's bars per year (PR #563
#: review, A, C and K).
_BENCHMARK_TZ = "America/New_York"
_BENCHMARK_CLOSE = pd.Timedelta(hours=16)
_BENCHMARK_SESSIONS_PER_YEAR = 252

#: Providers that stamp a bar longer than a session (weekly, monthly, several
#: days) at the start of its period: yfinance (Monday, the 1st) and Polygon
#: (an aggregate's ``t``: Sunday, the 1st). For any other provider the stamps
#: decide (``_stamp_convention``, PR #563 review H).
_START_STAMPED_PROVIDERS = frozenset({"yahoo", "polygon"})


def _sessions_between(earlier, later) -> int:
    """Business days after ``earlier`` up to and including ``later`` (0 if not later)."""
    earlier, later = pd.Timestamp(earlier).normalize(), pd.Timestamp(later).normalize()
    if later <= earlier:
        return 0
    return len(pd.bdate_range(earlier, later)) - 1


def _bar_period(index):
    """The curve's bar length on the calendar, from the median spacing of its bars.

    ``None`` for an intraday curve (bars less than 20 hours apart); otherwise
    ``("day", 1)``, ``("week", n)`` or ``("month", n)``. A "day" curve can hold
    bars of a few sessions, and ``_bar_length`` tells those from daily and
    weekly bars on the benchmark's sessions. Bars 20 days or more apart are
    weeks when at least 80% of the gaps are whole weeks (Polygon's 3- and
    4-week aggregates, ``resample("3W-FRI")``), and months otherwise: monthly
    gaps run 28 to 31 days, so few are whole weeks, while a session count
    can't tell 4 weeks (about 20 sessions) from a month (19 to 23) (PR #563
    review N). Read from the spacing, never from the time of day: a Yahoo
    weekly bar is stamped Monday 04:00/05:00 UTC and is not intraday (review
    B). Nor from the snapshot's ``timeframe_multiplier``:
    ``services/yahoo_service.py`` falls back to the base interval for a
    multiplier on D/W/M, so the data's spacing is what the bars are.
    """
    gaps = pd.Series(index).diff().dropna()
    gaps = gaps[gaps > pd.Timedelta(0)]
    if gaps.empty:
        return "day", 1
    days = gaps.median() / pd.Timedelta(days=1)
    if days < 20 / 24:
        return None
    if days < 4.5:
        return "day", 1
    if days < 20:
        return "week", max(1, round(days / 7))
    # Whole days first: a stamp at New York midnight stored in UTC moves by
    # the DST hour, so a 3-week gap can be 20 days 23 hours.
    if ((gaps.dt.round("1D") % pd.Timedelta(weeks=1)) == pd.Timedelta(0)).mean() >= 0.8:
        return "week", max(1, round(days / 7))
    return "month", max(1, round(days / 30.44))


def _bar_length(period, px, days):
    """The curve's bar as ``("session", n)``, ``("week", n)`` or ``("month", n)``.

    Daily and weekly bars, and bars of several sessions (Polygon's
    ``timeframe_multiplier`` on ``"D"``), are told apart on the benchmark's
    sessions: the median number of them in [stamp, next stamp), over the
    stretch the benchmark covers. That is 1 for daily bars (a weekend or
    holiday bar of a 7-day curve holds none), n for bars of n sessions, and
    about 5 a week. Up to 4 sessions is a bar of sessions; more is weekly
    (PR #563 review J). Monthly bars keep their calendar length.
    """
    unit, n = period
    if unit == "month":
        return unit, n
    inside = days[(days >= px.index[0]) & (days <= px.index[-1])]
    if len(inside) < 2:
        return ("week", n) if unit == "week" else ("session", 1)
    sessions = int(round(float(np.median(np.diff(px.index.searchsorted(inside, side="left"))))))
    if sessions <= 4:
        return "session", max(1, sessions)
    return "week", max(1, round(sessions / 5))


def _stamp_convention(unit, n, days, provider):
    """Whether a bar's stamp is the ``"start"`` or the ``"end"`` of its period,
    or None when that can't be told (PR #563 review H).

    A daily bar's stamp is its session, and yfinance and Polygon stamp a
    longer bar at its start. For any other provider (csv, parquet, merged,
    norgate, or a report with no snapshot) the stamps decide, when at least
    80% of them agree. Weekly bars on Mondays are stamped at the start, and on
    Thursdays to Saturdays (pandas ``resample("W-FRI")``, a week's last
    trading day) at the end. Monthly bars on the 1st to the 7th are stamped at
    the start, and on the 25th or later (``resample("ME")``, a last business
    day) at the end. A Sunday is either (Polygon's week start, the week end of
    pandas' default ``resample("W")``), and so is a Tuesday (a week's first
    trading day after a Monday holiday, the week end of ``resample("W-TUE")``;
    a first-trading-day series is still mostly Mondays). The stamp of a bar of
    several sessions says nothing. Those give None.
    """
    if unit == "session" and n == 1:
        return "end"
    if provider in _START_STAMPED_PROVIDERS:
        return "start"
    if unit == "week":
        weekday = np.asarray(days.dayofweek)
        starts, ends = (weekday == 0).mean(), np.isin(weekday, (3, 4, 5)).mean()
    elif unit == "month":
        day = np.asarray(days.day)
        starts, ends = (day <= 7).mean(), (day >= 25).mean()
    else:
        return None
    if starts >= 0.8:
        return "start"
    if ends >= 0.8:
        return "end"
    return None


def _unclear_stamps_note(unit, n, days, provider, benchmark_ticker):
    """The WARNING for bars whose stamp convention can't be told."""
    if unit == "week":
        what = f"weekly bars (stamped mostly on {pd.Series(days.day_name()).mode()[0]}s)"
    elif unit == "month":
        what = f"monthly bars (stamped mostly on day {int(pd.Series(days.day).mode()[0])})"
    else:
        what = f"bars of {n} sessions"
    source = (f"{provider} data" if provider
              else "data from a run with no readable config_snapshot.json")
    return (f"WARNING: for {source}, the report can't tell whether the curve's {what} are "
            f"stamped at the start or the end of their period. {benchmark_ticker} is taken at "
            f"each stamp, which is right for bars stamped at the end.")


def _bar_ends(px, days, unit, n, convention, run_end=None):
    """When each bar closes: it is priced with the benchmark's last close before then.

    A daily bar, a bar stamped at the end of its period, and one whose
    convention can't be told close on the stamp's date. One stamped at the
    start closes with its period: n weeks or months on, or after its n-th
    session. ``run_end``, the last day the run's data can include (report.py:
    the earlier of its end_date and the day it was made), caps that, since a
    run's last bar stops where its data stops (PR #563 review B and I).

    The cap never moves a bar's end before its own stamp when the stamp is a
    date the data holds: a daily bar's session, a bar of sessions, a period's
    start. The run's date can be a day off (a report made in another time
    zone), and a daily bar must not depend on it (review O). A weekly or
    monthly bar priced at its stamp can be capped before the stamp: pandas
    labels an unfinished period with its coming end (``resample("W-FRI")``
    stamps a week whose data stops on Wednesday with that Friday), a date the
    data never reached (review M).
    """
    if convention != "start":
        ends = days + pd.Timedelta(days=1)
    elif unit == "session":
        after = px.index.searchsorted(days, side="left") + n
        beyond = px.index[-1] + pd.Timedelta(days=1)
        ends = pd.DatetimeIndex([px.index[k] if k < len(px) else beyond for k in after])
    else:
        ends = days + (pd.DateOffset(weeks=n) if unit == "week" else pd.DateOffset(months=n))
    if run_end is not None:
        cap = pd.Timestamp(run_end).normalize() + pd.Timedelta(days=1)
        ends = ends.where(ends <= cap, cap)
        if unit == "session" or convention == "start":
            floor = days + pd.Timedelta(days=1)
            ends = ends.where(ends >= floor, floor)
    return ends


def _reached(days, ends):
    """The last day each bar's data surely reached: its stamp, or the capped
    end's day when that is earlier (a period pandas labelled with its coming
    end, ``_bar_ends``)."""
    last_day = ends - pd.Timedelta(days=1)
    return last_day.where(last_day < days, days)


def _next_session(day):
    """The first NYSE session after ``day`` (``exchange_calendars``), or the
    next business day when the calendar can't say."""
    day = pd.Timestamp(day).normalize()
    closes = _exchange_closes(f"{day.year}-01-01", f"{day.year + 1}-01-31")   # one span a year
    if not closes.empty:
        later = closes.index[closes.index > day]
        if len(later):
            return later[0]
    return day + pd.offsets.BDay(1)


def _at_bar_ends(px, stamps, ends, start_stamped=False):
    """The benchmark's last close before each bar's end (PR #563 review B).

    Looked up on the benchmark's own dates, so a curve date it lacks (a
    weekend or holiday bar) takes its last close before that date, never the
    previous curve date's price. A bar that ends before the benchmark's first
    close is left out, and so is one the benchmark's data stops short of
    (review M):

    * stamped at its period's start: its period has begun, so the benchmark
      needs a close on or after the stamp (a Sunday or holiday-Monday stamp
      needs the week's first session);
    * priced at its stamp, or at the capped day of a period pandas labelled
      with its coming end (``_reached``): the benchmark needs every NYSE
      session up to that day, which can be a weekend or a holiday (pandas
      labels a week with Good Friday; a run made on a Saturday).
    """
    days = stamps.normalize()
    pos = px.index.searchsorted(ends, side="left") - 1
    if start_stamped:
        inside = days <= px.index[-1]
    else:
        inside = _reached(days, ends) < _next_session(px.index[-1])
    keep = (pos >= 0) & inside
    return pd.Series(px.to_numpy()[pos[keep]], index=stamps[keep])


@functools.lru_cache(maxsize=8)
def _exchange_closes(first: str, last: str) -> pd.Series:
    """Each NYSE session's close from ``first`` to ``last``, as a New York time
    of day: 16:00, or 13:00 on an early-close day (PR #563 review K).

    From ``exchange_calendars``, already a pinned dependency (the target-weight
    engine's sessions). Empty when the calendar can't cover the span, and the
    caller then takes 16:00 for every session.
    """
    try:
        import exchange_calendars as xcals
        closes = xcals.get_calendar("XNYS", start=first, end=last).closes
    except Exception:  # noqa: BLE001 - a calendar outside its bounds falls back to 16:00
        return pd.Series(dtype="timedelta64[ns]")
    wall = closes.dt.tz_convert(_BENCHMARK_TZ).dt.tz_localize(None)
    sessions = pd.DatetimeIndex(closes.index)
    if sessions.tz is not None:
        sessions = sessions.tz_localize(None)
    return pd.Series((wall - wall.dt.normalize()).to_numpy(), index=sessions)


def _session_closes(curve, curve_tz):
    """The curve's value at each New York session's close (PR #563 review C and K).

    Bars are stamped at their open (Polygon's aggregate ``t``, the yfinance
    index) and the engine marks each one at its close, so the value at a
    session's close is the last bar that opens before it: 15:00 for hourly
    bars, 15:30 for Yahoo's last (half-hour) bar, 15:55 for 5-minute bars. The
    close is 16:00, or 13:00 on an NYSE early-close day (``_exchange_closes``).
    The stamps are read in New York time (``curve_tz`` is the zone the curve
    was stamped in; a tz-naive curve is taken to be in New York time already),
    so the later bars of the same UTC day (extended hours, a 23-hour futures
    session) are never taken as its close. A day with no bar before its close,
    such as the Sunday evening open of a futures week, has no close.
    """
    idx = curve.index
    if curve_tz is not None:
        idx = (idx.tz_localize(curve_tz, ambiguous="NaT", nonexistent="NaT")
               .tz_convert(_BENCHMARK_TZ).tz_localize(None))
    ny = pd.Series(curve.to_numpy(), index=idx)
    ny = ny[ny.index.notna()]
    if ny.empty:
        return ny
    dates = ny.index.normalize()
    closes = _exchange_closes(f"{dates[0]:%Y-%m-%d}", f"{dates[-1]:%Y-%m-%d}")
    cutoff = closes.reindex(dates).fillna(_BENCHMARK_CLOSE).to_numpy()
    ny = ny[(ny.index - dates).to_numpy() < cutoff]
    return ny.groupby(ny.index.normalize()).last()


def _supplied_benchmark(benchmark_curve):
    """A caller's ``BENCHMARK_CURVE`` in the shape of a benchmark download (#629).

    ``benchmark_curve`` is a pandas Series of benchmark prices indexed by date,
    one per session, in any order and under any name: run_rotation's SPY
    ``portfolio_timeline``, for example. Returns ``(frame, problem)``. ``frame``
    is a new DataFrame with a ``Benchmark_Price`` column on tz-naive dates, like
    ``data_handler.download_benchmark_data``'s: a tz-aware index is read at its
    wall-time dates, as the equity curve is, and a time of day is dropped (a
    close stamped 21:00 UTC is that date's close). Non-numeric and non-finite
    prices are left out. ``problem`` says what is wrong with a curve that cannot
    be used (not a Series, not indexed by date, no prices, two prices for one
    date), and ``frame`` is then None. The caller's Series is not changed.
    """
    if not isinstance(benchmark_curve, pd.Series):
        return None, f"must be a pandas Series of prices, not {type(benchmark_curve).__name__}"
    index = benchmark_curve.index
    if not isinstance(index, pd.DatetimeIndex):
        return None, f"is not indexed by date (its index is {type(index).__name__})"
    if index.tz is not None:
        index = index.tz_localize(None)
    prices = pd.to_numeric(pd.Series(benchmark_curve.to_numpy(), index=index.normalize()),
                           errors='coerce')
    prices = prices[np.isfinite(prices) & prices.index.notna()].sort_index()
    if prices.empty:
        return None, "has no prices"
    repeated = prices.index[prices.index.duplicated()]
    if len(repeated):
        return None, (f"has more than one price for {repeated[0]:%Y-%m-%d} "
                      f"(it needs one close per date)")
    return prices.rename_axis('Date').to_frame('Benchmark_Price'), None


def _benchmark_inputs(benchmark_ticker, daily_equity, daily_returns, headline_curve,
                      start_dt, end_dt, price_basis, curve_tz=None, periods_per_year=None,
                      run_end=None, provider=None, benchmark_curve=None):
    """Benchmark data and the series it is compared on.

    Returns ``(benchmark_df, benchmark_returns, strategy_returns, prices,
    basis_label, notes, periods_per_year)``:

    * Price basis: ``price_basis`` is the run's ``(basis, description)`` from
      config_snapshot.json (report.py). A price-only run (Polygon's split-only
      ``adjusted=true`` bars, or a ``price_adjustment`` other than
      ``"total_return"`` on a provider that reads it) is compared with the
      benchmark's split-adjusted price without dividends; every other run with
      its total return. Anything but a known total-return run adds a WARNING
      note, printed and shown in the report.
    * Daily, weekly, monthly and multi-session curves: each point is priced
      with the benchmark's close at the end of its bar (``_bar_length``,
      ``_stamp_convention``, ``_bar_ends``, ``_at_bar_ends``), capped at
      ``run_end``, so each benchmark return spans the same interval as the
      strategy return it is paired with. ``provider`` is the run's
      data_provider: yfinance and Polygon stamp a bar at the start of its
      period, and for other providers the stamps decide, with a WARNING when
      they can't. ``periods_per_year`` (the run's bars per year) is returned
      unchanged.
    * Intraday curves (told apart by their bar spacing, ``_bar_period``): the
      curve is taken at each benchmark session's New York close
      (``_session_closes``), on the sessions the benchmark traded.
      ``strategy_returns`` are those session-close returns, and
      ``periods_per_year`` is 252 sessions, for beta and alpha.
    * Period: the curve's span (it starts at the run's start_date, before the
      first trade), else the trade span.
    * WARNING notes when the benchmark's data starts or ends more than
      _BENCHMARK_COVERAGE_TOL_SESSIONS sessions inside the curve (naming the
      window the figures cover; the curve's data ends where its last bar's
      did, ``_reached``), when it stops short of the curve's last bar (naming
      where the figures stop), and when there is no benchmark data or fewer
      than two of its closes line up with the curve, so the lines are N/A.
    * ``benchmark_curve`` (the report config's ``BENCHMARK_CURVE``, #629): a
      Series of benchmark prices used instead of the download
      (``_supplied_benchmark``); nothing is downloaded, even when the curve
      cannot be used. Its price basis is the caller's, so ``basis_label`` is
      "as supplied" and a note says so in place of the price-basis notes.
      None (default) downloads as before.
    * A benchmark frame with a tz-aware index (a replaced download) is read at
      its wall-time dates, on a copy, so the returned ``benchmark_df`` and
      everything computed from it are tz-naive like the curve (#629).
    """
    notes = []
    empty = pd.Series(dtype=float)

    basis, basis_desc = price_basis if price_basis else (None, None)
    price_only = basis == "price_only"
    supplied = benchmark_curve is not None
    if supplied:
        basis_label = "as supplied"
        notes.append(f"{benchmark_ticker} is the supplied BENCHMARK_CURVE, not a download. Its "
                     f"price basis is as supplied and is not checked against the run's.")
    elif price_only:
        basis_label = "price only, no dividends"
        notes.append(f"WARNING: this run traded on price-only data ({basis_desc}). "
                     f"{benchmark_ticker} is compared on the same basis: split-adjusted "
                     f"price, dividends excluded on both sides.")
    else:
        basis_label = "total return"
        if basis is None:
            notes.append(f"WARNING: the run's price basis is unknown (no readable "
                         f"config_snapshot.json); {benchmark_ticker} is compared on total return.")
        elif basis != "total_return":
            notes.append(f"WARNING: the run's prices are {basis_desc}. {benchmark_ticker} is "
                         f"compared on total return, which may not be the run's basis.")

    curve, strategy_returns = daily_equity, daily_returns
    is_dated = isinstance(curve.index, pd.DatetimeIndex) and len(curve) > 1
    period = _bar_period(curve.index) if is_dated else None
    intraday = is_dated and period is None
    if intraday:
        curve = _session_closes(curve, curve_tz)
        strategy_returns = curve.pct_change().dropna()
        periods_per_year = _BENCHMARK_SESSIONS_PER_YEAR
        notes.append(f"Intraday equity curve: compared at each session's New York close (16:00, "
                     f"or 13:00 on an early-close day; the curve's last bar that opens before "
                     f"it), against {benchmark_ticker}'s daily closes. Beta and alpha are "
                     f"annualised on {_BENCHMARK_SESSIONS_PER_YEAR} sessions a year.")

    days = curve.index.normalize() if is_dated and not curve.empty else None
    if headline_curve is not None and days is not None:
        bench_start, bench_end = days[0], days[-1]
        if not intraday:
            # Far enough for the last bar's close: its month, or up to a week
            # (weekly bars, and bars of up to 4 sessions, _bar_length).
            unit, n = period
            reach = pd.DateOffset(months=n) if unit == "month" else pd.DateOffset(weeks=n)
            bench_end = days[-1] + reach - pd.Timedelta(days=1)
            if run_end is not None:
                bench_end = max(days[-1], min(bench_end, pd.Timestamp(run_end).normalize()))
    else:
        bench_start, bench_end = start_dt, end_dt
    curve_problem = None
    if supplied:
        benchmark_df, curve_problem = _supplied_benchmark(benchmark_curve)
    else:
        benchmark_df = data_handler.download_benchmark_data(
            benchmark_ticker, bench_start, bench_end, price_only=price_only)
    # Wall-time dates, like the curve (_run_analysis). A replaced download can
    # return tz-aware dates, which cannot be compared with the curve's (#629).
    if (benchmark_df is not None and isinstance(benchmark_df.index, pd.DatetimeIndex)
            and benchmark_df.index.tz is not None):
        benchmark_df = benchmark_df.copy()
        benchmark_df.index = benchmark_df.index.tz_localize(None)

    benchmark_returns, prices = empty, None
    px = (benchmark_df['Benchmark_Price'].dropna().sort_index()
          if benchmark_df is not None and not benchmark_df.empty else empty)
    if curve_problem is not None:
        notes.append(f"WARNING: the supplied BENCHMARK_CURVE {curve_problem}; "
                     f"the {benchmark_ticker} comparison is N/A.")
    elif days is None:
        if intraday:
            notes.append(f"WARNING: no bar of the intraday equity curve opens before a New York "
                         f"session close; the {benchmark_ticker} comparison is N/A.")
    elif px.empty:
        notes.append(f"WARNING: no {benchmark_ticker} data for {bench_start:%Y-%m-%d} to "
                     f"{bench_end:%Y-%m-%d}; the {benchmark_ticker} comparison is N/A.")
    else:
        px_first, px_last = px.index[0], px.index[-1]
        curve_first, curve_last = days[0], days[-1]
        data_last = curve_last
        if not intraday:
            unit, n = _bar_length(period, px, days)
            convention = _stamp_convention(unit, n, days, provider)
            ends = _bar_ends(px, days, unit, n, convention, run_end)
            # Where the last bar's data stops: its stamp, or the capped day for
            # a period labelled with its coming end (review M).
            data_last = _reached(days[-1:], ends[-1:])[0]
        covered = not (
            _sessions_between(curve_first, px_first) > _BENCHMARK_COVERAGE_TOL_SESSIONS
            or _sessions_between(px_last, data_last) > _BENCHMARK_COVERAGE_TOL_SESSIONS)
        if not covered:
            notes.append(
                f"WARNING: {benchmark_ticker} data covers only {px_first:%Y-%m-%d} to "
                f"{px_last:%Y-%m-%d}, but the equity curve runs {curve_first:%Y-%m-%d} to "
                f"{curve_last:%Y-%m-%d}. The benchmark figures cover the overlap only.")
        if intraday:
            # Only the sessions the benchmark traded, on both sides: a futures
            # curve also closes on some exchange holidays (MLK Day, Presidents'
            # Day), and its return across one must pair with the benchmark's.
            sessions = curve.index.intersection(px.index)
            aligned = px.loc[sessions]
            strategy_returns = curve.loc[sessions].pct_change().dropna()
        else:
            if convention is None:
                notes.append(_unclear_stamps_note(unit, n, days, provider, benchmark_ticker))
            aligned = _at_bar_ends(px, curve.index, ends, start_stamped=convention == "start")
            # A last bar the benchmark has no close for yet is left out; say
            # so unless the coverage WARNING already has (review M).
            if covered and len(aligned) > 1 and aligned.index[-1] != curve.index[-1]:
                notes.append(
                    f"WARNING: {benchmark_ticker} data ends {px_last:%Y-%m-%d}, before the "
                    f"close of the equity curve's last bar ({curve_last:%Y-%m-%d}), so the "
                    f"{benchmark_ticker} figures stop at the bar of "
                    f"{aligned.index[-1]:%Y-%m-%d}.")
        if len(aligned) > 1:
            prices = aligned
            benchmark_returns = (aligned.pct_change()
                                 .reindex(strategy_returns.index).dropna())
            if benchmark_returns.empty:
                benchmark_returns = empty
        else:
            notes.append(
                f"WARNING: fewer than two {benchmark_ticker} closes line up with the equity "
                f"curve ({curve_first:%Y-%m-%d} to {curve_last:%Y-%m-%d}; {benchmark_ticker} "
                f"data {px_first:%Y-%m-%d} to {px_last:%Y-%m-%d}); the {benchmark_ticker} "
                f"comparison is N/A.")

    for note in notes:
        print(note)
    return (benchmark_df, benchmark_returns, strategy_returns, prices, basis_label, notes,
            periods_per_year)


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
        _curve_tz = None   # the zone the curve was stamped in, for intraday session closes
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
                _curve_tz = _portfolio_timeline.index.tz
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
         bench_prices, bench_label, bench_notes, bench_periods) = _benchmark_inputs(
            benchmark_ticker, daily_equity, daily_returns, _headline_curve,
            start_dt, end_dt, config_params.get('BENCHMARK_PRICE_BASIS'),
            curve_tz=_curve_tz, periods_per_year=trading_days,
            run_end=config_params.get('RUN_END_DATE'),
            provider=config_params.get('RUN_DATA_PROVIDER'),
            benchmark_curve=config_params.get('BENCHMARK_CURVE'))

        print("\n--- Generating Report Sections ---")
        title, summary = report_generator.generate_overall_metrics_summary(
            trades_df, daily_returns, benchmark_returns, benchmark_df, equity_for_dd_calc,
            benchmark_ticker, initial_equity, risk_free_rate, trading_days,
            portfolio_timeline=_headline_curve,
            benchmark_strategy_returns=bench_strategy_returns,
            benchmark_prices=bench_prices,
            benchmark_basis_label=bench_label,
            benchmark_notes=bench_notes,
            benchmark_periods_per_year=bench_periods,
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
