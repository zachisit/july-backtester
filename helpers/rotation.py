"""helpers/rotation.py

Cross-sectional **rotation** mechanism (issue #294).

The per-symbol ``Signal`` plugin answers "am I long *this* symbol right now?"
independently for every ticker. A rotation strategy is a fundamentally different
shape: at each rebalance it looks at the *whole* universe at once, **ranks** the
symbols against each other, and holds only the best N. The legacy engine cannot
express that — it runs every symbol in isolation with no cross-sectional view.

This module is the framework-owned MECHANISM for that shape. A rotation strategy
becomes **"a ranking function + config"** instead of a bespoke standalone script:

* the ranking function (the *alpha*) is a small pure callable — public generic
  examples live in ``custom_strategies/``; proprietary ones stay private;
* everything else — top-N selection, weighting, rebalance / trim / add
  mechanics, sizing, and **all cost / cash / MTM accounting** — is owned here and
  delegated to the tested primitives in :mod:`helpers.instruments`.

Design contract
---------------
* **Pure / stateless** — no globals, no I/O, no randomness. Everything comes in
  through ``data`` + ``config`` + the ranking function.
* **Scale-invariant** (issue #293). Every sizing decision is a *fraction of
  current equity*; nothing is an absolute dollar amount. Running the same
  rotation at ``initial_capital`` 100k vs 1M produces the same percentage
  returns and proportional share counts. There is no absolute-dollar position
  cap — the only cap, ``max_position_pct``, is relative.
* **No new cost math.** Fills, commission, share rounding, market value and
  margin all route through :mod:`helpers.instruments`; this module never
  hand-rolls slippage / commission arithmetic.
* **Long-only** by default; no short overlay.

The result dict is the SAME shape :func:`helpers.portfolio_simulations.run_portfolio_simulation`
returns (``trade_log``, ``portfolio_timeline``, ``trade_pnl_list``,
``initial_capital``, ``pnl_percent``, ``Trades`` + advanced metrics), so the
existing summary / reporting / WFA / MC layers consume a rotation result with no
special-casing.

Public API
----------
run_rotation(data, rank_fn, config, *, regime_gate=None, params=None,
             entry_gate=None) -> dict | None
run_rotation_from_config(data, config) -> dict | None   (honors rotation.enabled)
build_rebalance_dates(data, rebalance_days, schedule=None) -> list[pd.Timestamp]
WEIGHTING_SCHEMES -> dict[str, Callable]     (pluggable weighting registry)

Deferred integration (finding F7)
---------------------------------
The ``main.py`` multiprocessing Pool / ``init_worker`` orchestration is
deliberately NOT wired to auto-run rotation strategies — that path is the
Do-Not-Touch engine architecture and is out of scope here. Consequently the
``rotation.enabled`` and ``rotation.rank_strategy`` config keys are not honored
by a bare ``python main.py`` run yet. They are NOT silently inert, though:
:func:`run_rotation_from_config` is the caller-facing, non-Pool entry point that
reads both keys, resolves the named ``@register_rotation`` plugin, and runs it —
so a script or notebook can drive the capability today with the config it
already declares. Full Pool wiring is a tracked follow-up.
"""

from __future__ import annotations

import inspect
import logging
import warnings
from typing import Callable

import numpy as np
import pandas as pd

from helpers import instruments as _inst

logger = logging.getLogger(__name__)

#: Per-bar excess-return std below which Sharpe is reported as 0 (review W5).
#: Float noise on a constant-return curve is ~1e-16; a real daily series, even a
#: T-bill fund's, is above 1e-7.
_SHARPE_MIN_STD = 1e-12


# ---------------------------------------------------------------------------
# Config defaults (mirrored in config.py SECTION 30). Only the top-level "rotation"
# key is in config_validator.KNOWN_KEYS; its sub-keys are checked against this dict
# by validate_rotation_config() (at config load and again in run_rotation).
# ---------------------------------------------------------------------------
_DEFAULT_ROTATION = {
    "enabled": False,
    "rank_strategy": None,   # name of a registered rotation plugin (used by callers)
    "top_n": 5,
    "rebalance_days": 21,    # forced rebalance interval, in trading days
    "rebalance_schedule": None,  # None = stride of rebalance_days (legacy) | "month_end" | "quarter_end" | [dates]
    "weighting": "equal",    # key into WEIGHTING_SCHEMES
    "sell_buffer_rank": 0,    # hysteresis: keep a holding while rank <= top_n + this
    "drift_trim_pct": 0.0,    # only trim/add when |weight - target| > this fraction
    "gate_cadence": None,     # None = regime_gate on signal dates only (legacy) | "daily" = every bar, act on changes
    # Idle-cash return (issue #516). Mutually exclusive; both off by default.
    "cash_rate_annual": 0.0,  # fixed annual rate on idle cash, compounded per trading day
    "cash_sweep_symbol": None,  # idle cash follows this instrument's close-to-close return
}
_GATE_CADENCES = (None, "daily")
_GATE_KEY = "rotation.gate_cadence"

# Trading days per year for the fixed cash rate — the same (1+annual)^(1/252)-1
# convention the engine uses for the short hard-to-borrow debit.
_CASH_DAYS_PER_YEAR = 252


def _resolve_cash_yield(rcfg: dict, data: dict):
    """Validate the idle-cash keys and split the sweep instrument out of *data*.

    Returns ``(mode, annual_rate, sweep_symbol, sweep_df, trade_data)`` where
    ``mode`` is ``None`` (disabled), ``"fixed"`` or ``"sweep"`` and ``trade_data``
    is *data* without the sweep instrument (identical object when not sweeping).
    """
    raw_rate = rcfg.get("cash_rate_annual", 0.0)
    try:
        rate = float(raw_rate or 0.0)
    except (TypeError, ValueError):
        raise ValueError(f"rotation.cash_rate_annual must be a number, got {raw_rate!r}")
    if not np.isfinite(rate) or rate <= -1.0:
        raise ValueError(f"rotation.cash_rate_annual must be finite and > -1, got {raw_rate!r}")
    sweep = rcfg.get("cash_sweep_symbol")
    if sweep is not None and not isinstance(sweep, str):
        raise ValueError(f"rotation.cash_sweep_symbol must be a string or None, got {sweep!r}")
    sweep = sweep or None
    if sweep and rate != 0.0:
        raise ValueError(
            "rotation.cash_rate_annual and rotation.cash_sweep_symbol are mutually "
            "exclusive — set one of them, not both."
        )
    if sweep:
        if sweep not in (data or {}) or data[sweep] is None or data[sweep].empty:
            raise ValueError(
                f"rotation.cash_sweep_symbol '{sweep}' is not present in data — pass its "
                "OHLCV frame in data (it is removed from the tradeable universe)."
            )
        trade_data = {k: v for k, v in data.items() if k != sweep}
        return "sweep", 0.0, sweep, data[sweep], trade_data
    if rate != 0.0:
        return "fixed", rate, None, None, data
    return None, 0.0, None, None, data


def _cash_daily_series(mode, annual_rate, sweep_sym, sweep_df, all_dates) -> np.ndarray:
    """Per-master-date input for the idle-cash accrual.

    * ``"fixed"``: the per-day rate ``(1 + annual) ** (1/252) - 1`` once per
      trading session — on the first bar of each calendar date after the
      first (``[0]`` is 0 — nothing elapses before the first bar). On daily
      bars that is every bar after the first; on intraday bars the other bars
      of a session carry 0, so a session earns one day's interest, not one
      day's per bar (review W3).
    * ``"sweep"``: the sweep instrument's Close on each master date, NaN where
      it has no valid (positive, finite) bar. Sweep bars on dates outside the
      master calendar are ignored; their move is still captured at the next
      master date the sweep trades on. Warns once when the series has no bar in
      the run or starts after the run's first bar.
    """
    n = len(all_dates)
    if mode == "fixed":
        rates = np.zeros(n, dtype=float)
        days = pd.DatetimeIndex(all_dates).normalize()
        new_session = np.asarray(days[1:] != days[:-1], dtype=bool)
        rates[1:][new_session] = (1.0 + annual_rate) ** (1.0 / _CASH_DAYS_PER_YEAR) - 1.0
        return rates
    closes = pd.to_numeric(sweep_df["Close"], errors="coerce")
    closes = closes[np.isfinite(closes) & (closes > 0)]
    closes = closes[~closes.index.duplicated(keep="last")]
    on_master = closes.reindex(pd.DatetimeIndex(all_dates)).to_numpy(dtype=float)
    valid = ~np.isnan(on_master)
    if not valid.any():
        logger.warning(
            "[WARNING] rotation.cash_sweep_symbol '%s' has no valid Close on any "
            "trading date of the run — idle cash earns 0.", sweep_sym,
        )
    elif not valid[0]:
        logger.warning(
            "[WARNING] rotation.cash_sweep_symbol '%s' starts on %s, after the run's "
            "first bar %s — idle cash earns 0 before it.",
            sweep_sym, all_dates[int(np.argmax(valid))], all_dates[0],
        )
    return on_master


# Cash-affordability comparisons must not trip on floating-point noise at the
# fully-invested boundary (weights summing to exactly 1.0). Without a tolerance a
# final buy can clamp at one capital scale but not another purely from FP
# rounding, breaking scale-invariance (issue #293). This tolerance is a tiny
# absolute floor plus a relative term, both far below any economically-meaningful
# shortfall and far above FP residue at any scale.
def _over_budget(cost: float, cash: float) -> bool:
    return cost - cash > 1e-6 + 1e-9 * abs(cash)


def validate_rotation_config(rotation_cfg) -> list[str]:
    """Static checks on a ``config["rotation"]`` sub-dict, needing no data.

    Returns warning strings for (a) sub-keys that are not in :data:`_DEFAULT_ROTATION`
    (a typo such as ``rebalance_shedule`` would otherwise silently fall back to the
    21-bar stride) and (b) a ``rebalance_schedule`` value that
    :func:`build_rebalance_dates` would reject. Used by
    ``helpers.config_validator.validate_config`` so these fail at config load,
    including under ``--dry-run``.
    """
    import difflib
    out: list[str] = []
    if not isinstance(rotation_cfg, dict):
        return out
    for key in rotation_cfg:
        if key not in _DEFAULT_ROTATION:
            close = difflib.get_close_matches(str(key), list(_DEFAULT_ROTATION), n=1, cutoff=0.6)
            hint = f" -- did you mean 'rotation.{close[0]}'?" if close else ""
            out.append(f"WARNING: unrecognised rotation sub-key 'rotation.{key}'{hint}")
    sched = rotation_cfg.get("rebalance_schedule")
    try:
        _check_schedule_spec(sched)
    except ValueError as exc:
        out.append(f"WARNING: {exc}")
    cadence = rotation_cfg.get("gate_cadence")
    if cadence not in _GATE_CADENCES:
        out.append(f"WARNING: {_GATE_KEY} {cadence!r} is not recognised; use None (signal dates only) or 'daily'")
    return out


def get_rotation_config(config: dict) -> dict:
    """Return the ``rotation`` sub-dict merged over :data:`_DEFAULT_ROTATION`."""
    user = dict(config.get("rotation", {}) or {})
    merged = {**_DEFAULT_ROTATION, **user}
    return merged


# ---------------------------------------------------------------------------
# Weighting schemes (pluggable). A scheme maps the selected symbols to target
# weights (fractions of equity). Callers may register more by mutating the dict.
# ---------------------------------------------------------------------------
def _equal_weights(selected: list[str], data: dict, rebalance_date, config: dict) -> dict:
    """Equal weight across the selected names: ``1 / top_n`` each."""
    top_n = int(get_rotation_config(config).get("top_n", 5)) or 1
    w = 1.0 / top_n
    return {sym: w for sym in selected}


def _fixed_alloc_weights(selected: list[str], data: dict, rebalance_date, config: dict) -> dict:
    """Each name gets ``allocation_per_trade`` of equity — reuses the existing
    fixed-allocation knob rather than reinventing a sizing layer."""
    alloc = float(config.get("allocation_per_trade", 0.10))
    return {sym: alloc for sym in selected}


WEIGHTING_SCHEMES: dict[str, Callable] = {
    "equal": _equal_weights,
    "fixed_alloc": _fixed_alloc_weights,
}


# ---------------------------------------------------------------------------
# Rebalance calendar
# ---------------------------------------------------------------------------
_CALENDAR_SCHEDULES = {"month_end": (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), "quarter_end": (3, 6, 9, 12)}
_KEY = "rotation.rebalance_schedule"


def _check_schedule_spec(schedule) -> None:
    """Raise ``ValueError`` for a schedule that can never be valid, whatever the data:
    an unknown name, a scalar date (must be a list), an empty list, or a None/NaT/
    unparseable entry. Data-dependent problems (dates outside the data) are handled
    in :func:`build_rebalance_dates`."""
    if schedule is None:
        return
    if isinstance(schedule, str):
        if schedule not in _CALENDAR_SCHEDULES:
            raise ValueError(
                f"{_KEY} {schedule!r} is not recognised; use None, "
                f"{sorted(_CALENDAR_SCHEDULES)} or a list of dates"
            )
        return
    if isinstance(schedule, (pd.Timestamp, np.datetime64)) or hasattr(schedule, "year") \
            or not hasattr(schedule, "__iter__"):
        raise ValueError(
            f"{_KEY} got a single {type(schedule).__name__} ({schedule!r}); an explicit "
            f"schedule must be a list of dates, e.g. [{str(schedule)!r}]"
        )
    entries = list(schedule)
    if not entries:
        raise ValueError(f"{_KEY} is an empty list: no rebalance would ever run (use None for the default stride)")
    for raw in entries:
        if raw is None:
            raise ValueError(f"{_KEY} contains None; every entry must be a date")
        try:
            d = pd.Timestamp(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{_KEY} entry {raw!r} is not a date") from exc
        if pd.isna(d):
            raise ValueError(f"{_KEY} contains a missing date (NaT); every entry must be a date")


def build_rebalance_dates(data: dict, rebalance_days: int, schedule=None) -> list:
    """Rebalance (signal) dates on the master trading calendar.

    The union of per-symbol indices is the master trading calendar.

    * ``schedule=None`` (default, legacy): every ``rebalance_days``-th trading
      date, sampled at a fixed stride so the cadence is deterministic and
      provider-agnostic. The final date is always included so the last window
      is not silently dropped.
    * ``schedule="month_end"`` / ``"quarter_end"``: the last trading date of each
      calendar month / of Mar, Jun, Sep, Dec. Calendar rules suit strategies
      whose holdings are re-formed on a calendar (index-style quarterly
      reconstitution); a trading-day stride drifts against the calendar.
    * ``schedule=[dates]``: explicit signal dates. An entry with no time
      component (``"2020-03-31"``, or a Timestamp at exactly midnight) means that
      whole calendar day and snaps to the **last bar on or before the end of that
      day**, so on intraday data it lands on that day's final bar, matching the
      calendar modes. An entry with a time snaps to the last bar at or before that
      instant. Dates before the first bar are dropped and dates after the last bar
      collapse onto the terminal bar; both are logged at WARNING. Duplicates
      collapse and the result is sorted. ``rebalance_days`` is ignored by both
      non-stride modes.

    Return contract
        A sorted list of calendar timestamps. **The final element may be the
        data's terminal bar rather than a calendar period end.** If the data ends
        mid-period, the calendar modes return that partial period's last bar (data
        ending 2020-12-15 -> ``[..., 2020-09-30, 2020-12-15]``). Inside
        :func:`run_rotation` a signal on the terminal bar executes nothing (there is
        no next bar), so it is a harmless no-op there. Other consumers should drop
        an element equal to the last bar if they need true period ends.

    Calendar caveat
        The calendar is the *union* of every symbol's index, so a single stray
        non-session bar (e.g. a Sunday print on one symbol) becomes a trading date.
        Calendar modes take each period's *maximum* date, so such a bar defines the
        period end, and ``rank_fn`` is called on a date most symbols lack. Clean or
        session-align mixed books (e.g. futures + equities) before using a calendar
        schedule.

    Raises
        ``ValueError`` for an unknown name, a scalar date, an empty list, a
        None/NaT/unparseable entry, or a tz-aware date on a tz-naive calendar.
    """
    _check_schedule_spec(schedule)
    all_dates: set = set()
    for df in data.values():
        if df is not None and not df.empty:
            all_dates.update(df.index.tolist())
    trading_dates = sorted(all_dates)
    if not trading_dates:
        return []

    if schedule is None:
        stride = max(1, int(rebalance_days))
        dates = trading_dates[::stride]
        if trading_dates[-1] not in dates:
            dates.append(trading_dates[-1])
        return dates

    cal = pd.DatetimeIndex(trading_dates)
    if isinstance(schedule, str):
        months = _CALENDAR_SCHEDULES[schedule]
        last_of_month = pd.Series(cal, index=cal).groupby([cal.year, cal.month]).max()
        return [d for d in last_of_month.tolist() if d.month in months]

    last = cal[-1]
    out: set = set()
    before, after = [], []
    for raw in schedule:
        d = pd.Timestamp(raw)
        if d.tz is not None and cal.tz is None:
            raise ValueError(
                f"{_KEY} entry {raw!r} is tz-aware but the data calendar is tz-naive; "
                f"pass naive dates (they are read in the data's own clock)"
            )
        if cal.tz is not None:
            d = d.tz_localize(cal.tz) if d.tz is None else d.tz_convert(cal.tz)
        whole_day = d == d.normalize()
        if whole_day:
            # The day ends at the NEXT LOCAL MIDNIGHT. DateOffset(days=1) is calendar
            # arithmetic, so on a tz-aware calendar it is 23 h on a spring-forward day and
            # 25 h on a fall-back day; a fixed Timedelta(days=1) (24 h) would land on the next
            # day's first bar or miss this day's last one (#491 re-review, C2).
            next_midnight = d.normalize() + pd.DateOffset(days=1)
            i = cal.searchsorted(next_midnight, side="left") - 1
            beyond = d.normalize() > last.normalize()   # local calendar days, so DST-safe too
        else:
            i = cal.searchsorted(d, side="right") - 1
            beyond = d > last
        if i < 0:
            before.append(str(raw))
            continue
        if beyond:
            after.append(str(raw))
        out.add(cal[i])
    if before:
        logger.warning("[WARNING] %s: %d date(s) before the first bar were dropped: %s", _KEY, len(before), before)
    if after:
        logger.warning(
            "[WARNING] %s: %d date(s) after the last bar (%s) collapse onto the terminal bar, "
            "where a signal executes nothing: %s", _KEY, len(after), last, after)
    return sorted(out)


# ---------------------------------------------------------------------------
# Ranking normalisation
# ---------------------------------------------------------------------------
def _normalise_ranking(raw) -> list:
    """Coerce a ranking function's output into an ordered list of symbols.

    Accepts either an already-ordered ``list``/``tuple`` (best first) or a
    ``dict``/``pd.Series`` of ``symbol -> score`` (sorted descending here).
    ``None`` / empty -> ``[]``.
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        return [k for k, _ in sorted(raw.items(), key=lambda kv: kv[1], reverse=True)]
    if isinstance(raw, pd.Series):
        return list(raw.sort_values(ascending=False).index)
    return list(raw)


def _price(df: pd.DataFrame, date, col: str = "Close"):
    """Return the price on *date*, or NaN for a missing bar or quote."""
    if df is None or date not in df.index:
        return np.nan
    value = df.at[date, col]
    return _as_float(value)


def _as_float(value) -> float:
    """``float(value)``, with any missing scalar (float NaN, ``pd.NA``,
    ``None``, ``NaT``) mapped to NaN so nullable dtypes cannot crash ``float()``."""
    return np.nan if pd.isna(value) else float(value)


def _gate_verdict(value) -> bool | None:
    """An ``entry_gate`` result as a bool, or ``None`` when it is not a real
    bool (``bool`` / ``numpy.bool_``). NaN, ``pd.NA``, ``None``, a Series or an
    int is a gate error, not a verdict (PR #517 review)."""
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    return None


def _regime_gate_error(value) -> bool:
    """True when a ``regime_gate`` return is a counted gate error (issue #533):
    a missing scalar (float NaN, ``pd.NA``, ``None``, ``NaT``) or a non-scalar
    (a Series, an ndarray -- including a 0-d one -- a list, ...). Ints and other
    non-missing scalars are NOT errors: ``bool()`` of them is the verdict, as it
    always was. Classification only -- it never changes the verdict."""
    if not pd.api.types.is_scalar(value):
        return True
    return bool(pd.isna(value))


def _carry_forward_close(df: pd.DataFrame, date) -> float:
    """Close on *date* when *date* has a bar; otherwise (calendar gap) the Close
    of the most recent prior bar. Returns NaN when *date* precedes the symbol's
    first bar, when *date* has a bar whose Close is missing (that bar's missing
    Close is returned as NaN — it is NOT replaced by an earlier Close), or when
    the most recent prior bar's Close is missing. A missing Close is any of
    float NaN, ``pd.NA`` (nullable ``Float64``) or ``None`` (``object``); all
    three yield NaN, so nullable dtypes behave exactly like float NaN.

    This is the single carry-forward rule shared by the intraday MTM (`_mtm`),
    the daily equity curve (`_build_daily_timeline`), the `_do_sell` Open->Close
    fallback and the end-of-backtest close, so the equity paths never disagree
    (finding F3). Falling back to the entry price — as an earlier draft did —
    made the two equity computations diverge on a missing bar.
    """
    if df is None:
        return np.nan
    if date in df.index:
        return _as_float(df.at[date, "Close"])
    prior = df.index[df.index <= date]
    return _as_float(df.at[prior[-1], "Close"]) if len(prior) else np.nan


# ---------------------------------------------------------------------------
# Core rotation loop
# ---------------------------------------------------------------------------
def _call_build_rebalance_dates(data: dict, rebalance_days: int, rebalance_schedule):
    """Call the module-level rebalance-date hook, tolerating two-argument overrides.

    Before #491 the hook took ``(data, rebalance_days)``, and external drivers
    replaced ``rotation.build_rebalance_dates`` with a two-argument callable.
    Such overrides still run; a DeprecationWarning points to
    ``rotation.rebalance_schedule`` (issue #622).
    """
    fn = build_rebalance_dates
    try:
        inspect.signature(fn).bind(data, rebalance_days, rebalance_schedule)
    except (TypeError, ValueError):
        msg = ("Overriding rotation.build_rebalance_dates with a two-argument callable is "
               "deprecated; supply decision dates with rotation.rebalance_schedule=[...] instead.")
        if rebalance_schedule is not None:
            msg += " The configured rotation.rebalance_schedule is ignored by this override."
        warnings.warn(msg, DeprecationWarning, stacklevel=2)
        return fn(data, rebalance_days)
    return fn(data, rebalance_days, rebalance_schedule)


def run_rotation(
    data: dict,
    rank_fn: Callable,
    config: dict,
    *,
    regime_gate: Callable | None = None,
    params: dict | None = None,
    entry_gate: Callable | None = None,
) -> dict | None:
    """Run a cross-sectional rotation backtest.

    Parameters
    ----------
    data : dict[str, pd.DataFrame]
        Per-symbol OHLCV frames (``Open/High/Low/Close`` required), each indexed
        by a ``DatetimeIndex``.
    rank_fn : Callable
        ``rank_fn(data, rebalance_date, **params) -> ranking``. ``ranking`` is an
        ordered list (best first) or a ``{symbol: score}`` dict / Series. Only
        symbols present in ``data`` are honoured. The function must decide using
        data **up to and including** ``rebalance_date`` only — it must not read
        any bar after it. The framework enforces the fill side: decisions made on
        the signal bar are executed at the **next** trading bar's Open (no
        same-bar look-ahead — finding F1), mirroring the engine's
        ``execution_time="open"`` convention.
    config : dict
        The CONFIG dict. Read keys: ``rotation`` (see :data:`_DEFAULT_ROTATION`),
        ``max_position_pct``, ``initial_capital``, ``allocation_per_trade``, plus
        whatever :func:`helpers.instruments.resolve_instrument` consumes.
    regime_gate : Callable, optional
        ``regime_gate(data, date) -> bool``, reading bars up to and including
        ``date`` only. ``False`` means risk-off: the book is fully liquidated to
        cash, filled at the next bar's Open. A gate that raises is logged and
        counts as risk-on. Under the default cadence each exception is logged; under
        ``"daily"`` the first one is logged as a warning and the rest are counted
        (``gate_exception_count`` in the result, plus one summary line at the end).
        When it is evaluated is set by ``rotation.gate_cadence``:

        * ``None`` (default, legacy): **only on signal dates**, so
          ``rotation.rebalance_schedule`` also sets the risk-off cadence. Under
          ``"quarter_end"`` a gate that turns off in early April is first acted on
          at the June quarter-end signal.
        * ``"daily"``: on **every bar that has a next bar**, acting only on a
          *change* of state between signal dates. On -> off: liquidate at the next
          bar's Open (``ExitReason="Regime Off"``). Off -> on: call ``rank_fn`` on
          the bar where the gate turned back on and re-form the book at the next
          bar's Open (re-entry acts on the change; it does not wait for the next
          scheduled date). No change: nothing happens, so a daily gate causes no
          daily rebalancing or drift trims. Signal dates behave as in the default.
          Before the first signal there is no book: state is tracked, nothing trades.
          There is no hysteresis: a gate that flips every bar trades on every flip, so
          the gate should debounce itself if it can flap.
          With no ``regime_gate`` the setting has no effect.

        An unknown ``gate_cadence`` raises ``ValueError`` (and warns at config load).

        Gate errors (issue #533). The verdict is ``bool()`` of the return value,
        and an exception (from the call or from ``bool()``) fails open
        (risk-on). Ints and other non-missing scalars are verdicts, not errors
        (``0`` closes, ``1`` opens), so existing gates keep their results. When
        a gate is supplied the result carries ``regime_gate_errors``: the number
        of gate evaluations (signal dates under the default cadence; every
        evaluated bar under ``"daily"``) on which the gate raised or returned a
        missing scalar (NaN, ``pd.NA``, ``None``, ``NaT``) or a non-scalar (a
        Series, an ndarray, a list...). Counting never changes the verdict: NaN
        stays risk-on (``bool(nan)``), ``None`` stays risk-off (``bool(None)``),
        ``pd.NA`` and a Series stay risk-on (``bool()`` raises). Under the
        default cadence each counted error logs one warning; under ``"daily"``
        the first unusable return and the first exception each log one warning
        (one in all when they are the same evaluation, e.g. a Series whose
        ``bool()`` raises) and the rest are only counted
        (``gate_exception_count`` still counts exceptions alone). With
        ``regime_gate=None`` (default) the key is absent and the result is
        unchanged.
    params : dict, optional
        Static kwargs forwarded to ``rank_fn``.
    entry_gate : Callable, optional
        ``entry_gate(data, rebalance_date) -> bool`` — same contract as
        ``regime_gate`` (called with the **signal** date; must read data only up
        to and including it). When it returns ``False`` the rebalance runs with
        **no new capital committed** (issue #515):

        * sells execute as normal (names leaving the keep band are sold);
        * held names stay, with the SAME target weights they would get un-gated
          (weights are computed over the would-be book, so the empty slots are
          left in cash rather than re-spread over the held names);
        * no new names are bought — their slots stay in cash;
        * drift **top-ups** of held names are blocked (an add is new capital,
          the thing the gate exists to stop); over-weight **trims** still run,
          since they only reduce exposure.

        ``regime_gate`` takes precedence: on a rebalance where it returns
        ``False`` the book is liquidated and ``entry_gate`` is not consulted.

        **When it is consulted:** once per re-formation of the book, i.e. on every
        scheduled signal date where ``regime_gate`` is on and, under
        ``rotation.gate_cadence="daily"``, also on the bar where ``regime_gate``
        turns back on (off -> on), called with that bar as the date. That re-form
        is a rebalance like any other: a closed gate blocks its new buys and
        top-ups exactly as above. It is **not** consulted on daily monitoring
        bars where nothing is re-formed, nor on bars where ``regime_gate`` is off.
        ``entry_gate`` must return a real bool (``bool`` or ``numpy.bool_``).
        An exception, or any other return value (NaN, ``pd.NA``, ``None``, a
        Series, an int), is a **gate error**: it logs a warning and fails open
        (entries allowed), like ``regime_gate``, and is counted in
        ``entry_gate_errors``, so a broken gate is visible in the result rather
        than looking like a healthy always-open one. When a gate is supplied the
        result carries ``entry_gate_closed_rebalances`` (rebalances on which it
        returned ``False``), ``entry_gate_blocked_entries`` and
        ``entry_gate_errors``; with ``entry_gate=None`` (default) behaviour and
        the result dict are unchanged.

        ``entry_gate_blocked_entries`` counts new-name buys withheld by a closed
        gate that pass ``_do_buy``'s per-asset checks: a valid exec-bar Open
        (not NaN, > 0), a positive target weight, and a positive quantity after
        rounding. Candidates that would have been skipped anyway (e.g. no Open
        on the exec bar) are not counted. Cash is not simulated, so a counted
        buy that available cash would have shrunk or blocked is still counted.
        Blocked drift top-ups are not counted. A name withheld on several closed
        rebalances counts once per rebalance.

    Idle cash (issue #516)
    ----------------------
    By default uninvested cash earns 0%. Two mutually exclusive ``rotation``
    keys make it earn a return (setting both raises ``ValueError``):

    * ``cash_rate_annual`` — fixed annual rate, compounded once per trading
      session (calendar date) of the master calendar at
      ``(1 + annual) ** (1/252) - 1`` (the engine's short-borrow convention),
      credited on the session's first bar — so intraday bars earn one day's
      interest per session, not per bar.
    * ``cash_sweep_symbol`` — idle cash earns the close-to-close return of that
      instrument, whose OHLCV frame MUST be supplied in ``data`` (else
      ``ValueError``). It is removed from the tradeable universe before anything
      else runs: ``rank_fn`` / ``regime_gate`` never see it, it is never bought,
      and it does not contribute dates to the master calendar or the rebalance
      schedule. A master date it has no bar for earns 0 on the day; the next
      valid bar's span return is spread geometrically over the gap and applied
      to the balance actually held on each gap day, credited on that bar (so a
      rebalance inside a gap is attributed correctly and the move is not lost).
      Dates before its first bar earn 0 with a one-time warning; dates after
      its last bar earn 0. If cash spent inside a gap had already lost value,
      the catch-up loss can leave cash negative: the loss is kept (not
      clamped), one warning is logged and the result records
      ``cash_shortfall_max`` / ``cash_shortfall_first_date``.

    Interest for master date *i* is earned on the cash balance held over it —
    on an execution day, the cash left after that day's Open fills — and is
    credited into ``cash`` itself, so it compounds and funds later buys and the
    daily equity curve rises every day. It is not trade P&L: ``trade_log``
    Profit is unaffected and the total is reported as ``cash_interest_total``
    (plus ``cash_yield_mode``: ``"fixed"`` / ``"sweep"``). Both keys absent
    or ``0`` / ``None`` is byte-for-byte the legacy behaviour (and the
    idle-cash result keys are omitted). Drift trims are unchanged: a trim is
    still driven only by ``drift_trim_pct``; interest simply raises equity and
    therefore every target dollar amount at the next rebalance.

    Returns
    -------
    dict | None
        Pipeline-shaped result dict, or ``None`` when no trade ever closed
        (unless idle cash earns a return — then a cash-only run still returns
        its equity curve and ``cash_interest_total``, with ``Trades == 0``).

        Without idle cash, a gate closed for the whole run (or one whose errors
        leave no trade) still returns ``None``: callers test ``is None`` for
        "nothing to report", so the contract is kept (issue #533). Instead, when
        a gate was supplied and the run reached the end with no trade, the gate
        counters that would have gone in the result (``regime_gate_errors``
        and/or the three ``entry_gate_*`` keys) are logged once at WARNING, and
        the same dict is attached to that log record as
        ``rotation_gate_counters`` so a logging handler can read it without
        parsing text. With idle cash earning a return (issue #516) a no-trade
        run returns its cash-only result, and the gate counters are in that
        result like any other. The early ``None`` returns (empty ``data``, no
        rebalance dates) never call a gate and log nothing.

    Notes
    -----
    Cash before the first signal: the book is formed at the first signal's fill.
    Under the default stride the first signal is the first bar, so the book is
    invested from bar 2. Under a calendar or explicit schedule the run **holds
    cash until the first scheduled fill** (e.g. a ``quarter_end`` run starting
    1 Jan is flat until the first bar after 31 Mar). That cash is
    ``initial_capital``, plus any idle-cash return when ``cash_rate_annual`` /
    ``cash_sweep_symbol`` is set (issue #516).
    That flat stretch is part of the returned timeline, so it feeds CAGR, Sharpe,
    benchmark comparisons and any WFA in-sample window. This is the intended
    index-style semantics.

    A non-default schedule that resolves to **no executable signal** (every
    date before the first bar or on/after the final bar) logs a WARNING and
    returns ``None``. A malformed schedule raises ``ValueError`` (see
    :func:`build_rebalance_dates`). ``rebalance_days`` is read only by the
    default stride; calendar and explicit schedules ignore it.
    """
    params = dict(params or {})
    rcfg = get_rotation_config(config)
    top_n = max(1, int(rcfg.get("top_n", 5)))
    sell_buffer = max(0, int(rcfg.get("sell_buffer_rank", 0)))
    drift_trim = max(0.0, float(rcfg.get("drift_trim_pct", 0.0)))
    weighting = rcfg.get("weighting", "equal")
    rebalance_schedule = rcfg.get("rebalance_schedule")
    # rebalance_days is read only in stride mode: the calendar and explicit modes ignore
    # it, so a placeholder value there (e.g. None) must not raise (#491 re-review, C1).
    rebalance_days = int(rcfg.get("rebalance_days", 21)) if rebalance_schedule is None else None
    gate_cadence = rcfg.get("gate_cadence")
    if gate_cadence not in _GATE_CADENCES:
        raise ValueError(f"{_GATE_KEY} {gate_cadence!r} is not recognised; use None (signal dates only) or 'daily'")
    # Scale-invariant relative cap only (issue #293) — NO absolute-dollar cap.
    max_pos_pct = float(config.get("max_position_pct", 1.0))
    initial_capital = float(config.get("initial_capital", 100_000.0))

    weight_fn = WEIGHTING_SCHEMES.get(weighting)
    if weight_fn is None:
        logger.warning(
            "[WARNING] Unknown rotation weighting '%s' — falling back to 'equal'.",
            weighting,
        )
        weight_fn = _equal_weights

    # Idle-cash return (issue #516). The sweep instrument, if any, is removed
    # from the tradeable universe here — never ranked, never bought, and it does
    # not shape the master calendar or the rebalance dates.
    cash_mode, cash_rate, sweep_sym, sweep_df, data = _resolve_cash_yield(rcfg, data)

    if not data:
        return None

    # Per-symbol instrument metadata (tested cost/accounting primitives).
    insts = {sym: _inst.resolve_instrument(sym, config) for sym in data}

    for msg in validate_rotation_config(config.get("rotation") or {}):
        logger.warning("[WARNING] %s", msg.removeprefix("WARNING: "))

    rebalance_dates = _call_build_rebalance_dates(data, rebalance_days, rebalance_schedule)
    if rebalance_schedule is not None:
        # Checked before the empty-list return so that a schedule whose dates all fall
        # before the first bar (build_rebalance_dates -> []) gets the same warning as an
        # all-future one (#491 re-review, C3).
        bars = [d for df in data.values() if df is not None and not df.empty for d in df.index]
        last_bar = max(bars) if bars else None
        if last_bar is not None and not any(d < last_bar for d in rebalance_dates):
            logger.warning(
                "[WARNING] %s=%r resolves to no executable signal: every date is before the "
                "first bar or on/after the final bar (%s), so the run cannot trade. Returning "
                "None; this is a schedule/config problem, not a strategy with no trades.",
                _KEY, rebalance_schedule, last_bar)
            return None
    if not rebalance_dates:
        return None

    # Master daily calendar for the equity curve.
    all_dates = sorted({d for df in data.values()
                        if df is not None and not df.empty
                        for d in df.index.tolist()})

    cash = initial_capital
    positions: dict = {}   # sym -> {shares, entry_price, entry_date, cost_basis}
    trade_log: list = []
    trade_counter = 0
    # (date, cash, {sym: shares}) after each rebalance — the daily equity curve is
    # reconstructed from these: cash + live MTM changes only at rebalance dates.
    snapshots: list = []
    gate_closed_rebalances = 0
    gate_blocked_entries = 0
    regime_gate_errors = 0   # regime_gate errors (#533), counted in _gate_on
    entry_gate_errors_n = 0   # entry_gate errors (#517); regime_gate's are counted in regime_gate_errors

    # Idle-cash accrual state (issue #516). ``cash_path[i]`` is the cash balance
    # at the close of master date i, including that day's interest; it replaces
    # the snapshot cash in the daily curve so accrual shows every day.
    cash_series = (_cash_daily_series(cash_mode, cash_rate, sweep_sym, sweep_df, all_dates)
                   if cash_mode else None)
    cash_path = np.full(len(all_dates), np.nan) if cash_mode else None
    date_index = {d: i for i, d in enumerate(all_dates)} if cash_mode else None
    accrued_upto = 0          # next master-date index still to accrue
    cash_interest_total = 0.0
    sweep_last_close = None   # last valid sweep Close already accrued through
    sweep_gap_balances: list = []  # balances held over sweep-gap days, pending
    # Funding shortfall (review W1): a sweep loss credited after a gap applies to
    # balances held on the gap days; if that cash was spent inside the gap (at
    # the then-unknown, lower value), cash goes negative. The loss is real, so it
    # is kept — never clamped — but warned about once and recorded in the result.
    cash_shortfall_max = 0.0
    cash_shortfall_first_date = None

    def _sweep_interest(i: int) -> float:
        """Interest for master date *i* in sweep mode. A gap day (no valid
        sweep Close) earns 0 now and its balance is remembered; the next valid
        bar's span return ``close / last_close - 1`` is spread geometrically
        over the span's days and applied to the balance actually held on each
        of them (compounding within the span), then credited on that bar. So a
        cash flow inside a gap never earns, or loses, return for days before it
        happened — and nothing reads a price after the bar it is credited on.
        A negative balance (a W1 shortfall) holds no sweep shares, so it earns
        and loses nothing: the debt is fixed in dollars until a sale repays it,
        whatever the sweep does later (review W4)."""
        nonlocal sweep_last_close
        c = cash_series[i]
        if np.isnan(c):
            if sweep_last_close is not None:
                sweep_gap_balances.append(cash)
            return 0.0
        if sweep_last_close is None:   # first valid bar: nothing to measure from
            sweep_last_close = c
            return 0.0
        balances = sweep_gap_balances + [cash]
        g = (c / sweep_last_close) ** (1.0 / len(balances)) - 1.0
        pending = 0.0
        for b in balances:
            pending += max(b + pending, 0.0) * g
        sweep_gap_balances.clear()
        sweep_last_close = c
        return pending

    def _accrue_until(stop: int) -> None:
        """Credit interest for master dates ``[accrued_upto, stop)`` on the cash
        balance held over each of them. Called just before the fills on master
        date ``stop`` (so interest earned through the prior close funds those
        fills) and once at the end. No trades happen on the dates it covers, so
        the balance it applies to is the post-trade cash of the latest
        execution — i.e. interest for an execution day is earned on the cash
        left idle after that day's Open fills."""
        nonlocal cash, accrued_upto, cash_interest_total
        nonlocal cash_shortfall_max, cash_shortfall_first_date
        for i in range(accrued_upto, stop):
            if cash_mode == "fixed":
                interest = cash * cash_series[i]
            else:
                interest = _sweep_interest(i)
            cash += interest
            cash_interest_total += interest
            cash_path[i] = cash
            if interest < 0 and cash < -(1e-6 + 1e-9 * initial_capital):
                if cash_shortfall_first_date is None:
                    cash_shortfall_first_date = all_dates[i]
                    logger.warning(
                        "[WARNING] rotation.cash_sweep_symbol '%s': a sweep loss "
                        "credited on %s left cash at %.2f — cash spent during a "
                        "sweep-price gap had already lost value. The loss is kept "
                        "(cash is negative until the next sale); see "
                        "cash_shortfall_max in the result.",
                        sweep_sym, all_dates[i], cash,
                    )
                cash_shortfall_max = max(cash_shortfall_max, float(-cash))
        accrued_upto = max(accrued_upto, stop)

    def _mtm(date, col: str = "Close") -> float:
        """Equity = cash + live position value at *date*. ``col`` selects the
        mark price: ``"Close"`` (curve MTM) or ``"Open"`` (execution-bar mark).
        Missing bars carry the last known Close forward — the same rule the daily
        equity curve uses — so the two never disagree (finding F3)."""
        total = cash
        for sym, pos in positions.items():
            p = _price(data[sym], date, col) if col != "Close" else np.nan
            if np.isnan(p):
                p = _carry_forward_close(data[sym], date)
            if np.isnan(p):
                p = pos["entry_price"]
            total += _inst.market_value(insts[sym], pos["shares"], p)
        return total

    def _do_sell(sym, exec_date, reason):
        nonlocal cash, trade_counter
        pos = positions[sym]
        inst = insts[sym]
        raw = _price(data[sym], exec_date, "Open")
        if np.isnan(raw) or raw <= 0:
            # No usable Open at exec_date: either the symbol has no bar there
            # (its data ended mid-backtest — delisting / provider dropout) or the
            # bar exists but its Open is missing (NaN / pd.NA / None) or <= 0.
            # Falling back to the same carry-forward Close that _mtm /
            # _do_close_mtm already use still liquidates the position now,
            # instead of leaving it an unkillable zombie that free-rides on a
            # frozen mark until End of Backtest. If that Close is also missing
            # or <= 0 the sell is skipped for this rebalance.
            raw = _carry_forward_close(data[sym], exec_date)
            if np.isnan(raw) or raw <= 0:
                return
        exit_price = _inst.apply_slippage(inst, raw, "sell")
        shares = pos["shares"]
        commission = _inst.commission(inst, shares)
        proceeds = _inst.market_value(inst, shares, exit_price) - commission
        pv = inst.point_value
        net_pnl = (exit_price - pos["entry_price"]) * shares * pv - 2 * commission

        # MAE / MFE over the hold window (parallel to the engine's logic).
        window = data[sym].loc[pos["entry_date"]:exec_date]
        ep = pos["entry_price"]
        mae_pct = (window["Low"].min() - ep) / ep if not window.empty else 0.0
        mfe_pct = (window["High"].max() - ep) / ep if not window.empty else 0.0

        # No stop in a rotation -> 1% initial-risk proxy (engine convention).
        initial_risk = ep * 0.01
        r_multiple = (net_pnl / (initial_risk * shares * pv)
                      if initial_risk > 0 and shares > 0 else None)

        trade_counter += 1
        notional = _inst.notional(inst, shares, ep)
        trade_log.append({
            "Symbol": sym, "Trade": f"Long {trade_counter}",
            "EntryDate": pos["entry_date"].isoformat(), "EntryPrice": ep,
            "ExitDate": exec_date.isoformat(), "ExitPrice": exit_price,
            "Profit": net_pnl,
            "ProfitPct": net_pnl / notional if notional > 0 else 0.0,
            "Shares": shares, "is_win": 1 if net_pnl > 0 else 0,
            "HoldDuration": (exec_date - pos["entry_date"]).days,
            "MAE_pct": mae_pct, "MFE_pct": mfe_pct, "ExitReason": reason,
            "InitialRisk": initial_risk, "RMultiple": r_multiple,
        })
        cash += proceeds
        del positions[sym]

    def _do_buy(sym, exec_date, target_dollars):
        nonlocal cash
        inst = insts[sym]
        raw = _price(data[sym], exec_date, "Open")
        if np.isnan(raw) or raw <= 0 or target_dollars <= 0:
            return
        entry_price = _inst.apply_slippage(inst, raw, "buy")
        pv = inst.point_value
        raw_shares = target_dollars / (entry_price * pv)
        shares = _inst.round_units(inst, raw_shares)
        if shares <= 0:
            return
        commission = _inst.commission(inst, shares)
        total_cost = _inst.market_value(inst, shares, entry_price) + commission
        if _over_budget(total_cost, cash):
            # Trim to what cash allows (still scale-invariant).
            affordable = (cash - commission) / (entry_price * pv)
            shares = _inst.round_units(inst, affordable)
            if shares <= 0:
                return
            commission = _inst.commission(inst, shares)
            total_cost = _inst.market_value(inst, shares, entry_price) + commission
            if _over_budget(total_cost, cash):
                return
        cash -= total_cost
        positions[sym] = {
            "shares": shares, "entry_price": entry_price,
            "entry_date": exec_date, "cost_basis": total_cost,
        }

    def _buy_executable(sym, exec_date, target_dollars) -> bool:
        """True when ``_do_buy`` would pass its per-asset checks for this order:
        a valid exec-bar Open (not NaN, > 0), a positive target, and a positive
        quantity after rounding at the full target. Cash is deliberately NOT checked
        (it depends on the other buys of the same rebalance). Used only to count
        ``entry_gate_blocked_entries`` (PR #517 review, W1)."""
        inst = insts[sym]
        raw = _price(data[sym], exec_date, "Open")
        if np.isnan(raw) or raw <= 0 or target_dollars <= 0:
            return False
        entry_price = _inst.apply_slippage(inst, raw, "buy")
        units = _inst.round_units(inst, target_dollars / (entry_price * inst.point_value))
        return units > 0

    def _do_add(sym, exec_date, target_dollars):
        """Top up an UNDER-weight holding back toward its target (drift add — the
        add side of trim/add, finding F5). Buys the share deficit at the exec bar's
        Open, subject to cash; blends the entry price share-weighted so the
        eventual close's PnL stays honest. No trade_log entry — an add is an entry,
        not a realised round trip; it folds into the position's eventual sale."""
        nonlocal cash
        pos = positions[sym]
        inst = insts[sym]
        raw = _price(data[sym], exec_date, "Open")
        if np.isnan(raw) or raw <= 0:
            return
        entry_price = _inst.apply_slippage(inst, raw, "buy")
        pv = inst.point_value
        cur_val = _inst.market_value(inst, pos["shares"], entry_price)
        deficit = target_dollars - cur_val
        if deficit <= 0:
            return
        add_shares = _inst.round_units(inst, deficit / (entry_price * pv))
        if add_shares <= 0:
            return
        commission = _inst.commission(inst, add_shares)
        add_cost = _inst.market_value(inst, add_shares, entry_price) + commission
        if _over_budget(add_cost, cash):
            affordable = (cash - commission) / (entry_price * pv)
            add_shares = _inst.round_units(inst, affordable)
            if add_shares <= 0:
                return
            commission = _inst.commission(inst, add_shares)
            add_cost = _inst.market_value(inst, add_shares, entry_price) + commission
            if _over_budget(add_cost, cash):
                return
        cash -= add_cost
        new_shares = pos["shares"] + add_shares
        pos["entry_price"] = (
            (pos["entry_price"] * pos["shares"] + entry_price * add_shares) / new_shares
        )
        pos["shares"] = new_shares
        pos["cost_basis"] += add_cost
        # entry_date stays the original (earliest) fill.

    def _do_trim(sym, exec_date, target_dollars):
        """Reduce an over-weight position back toward its target (partial sell)."""
        nonlocal cash, trade_counter
        pos = positions[sym]
        inst = insts[sym]
        raw = _price(data[sym], exec_date, "Open")
        if np.isnan(raw) or raw <= 0:
            return
        exit_price = _inst.apply_slippage(inst, raw, "sell")
        pv = inst.point_value
        current_val = _inst.market_value(inst, pos["shares"], exit_price)
        excess = current_val - target_dollars
        if excess <= 0:
            return
        sell_shares = _inst.round_units(inst, excess / (exit_price * pv))
        if sell_shares <= 0 or sell_shares >= pos["shares"]:
            return
        commission = _inst.commission(inst, sell_shares)
        proceeds = _inst.market_value(inst, sell_shares, exit_price) - commission
        # Reduce cost basis proportionally so the remaining position's PnL is honest.
        frac = sell_shares / pos["shares"]
        realized_basis = pos["cost_basis"] * frac
        net_pnl = proceeds - realized_basis
        ep = pos["entry_price"]
        initial_risk = ep * 0.01
        r_multiple = (net_pnl / (initial_risk * sell_shares * pv)
                      if initial_risk > 0 and sell_shares > 0 else None)
        trade_counter += 1
        notional = _inst.notional(inst, sell_shares, ep)
        trade_log.append({
            "Symbol": sym, "Trade": f"Trim {trade_counter}",
            "EntryDate": pos["entry_date"].isoformat(), "EntryPrice": ep,
            "ExitDate": exec_date.isoformat(), "ExitPrice": exit_price,
            "Profit": net_pnl,
            "ProfitPct": net_pnl / notional if notional > 0 else 0.0,
            "Shares": sell_shares, "is_win": 1 if net_pnl > 0 else 0,
            "HoldDuration": (exec_date - pos["entry_date"]).days,
            "MAE_pct": 0.0, "MFE_pct": 0.0, "ExitReason": "Rebalance Trim",
            "InitialRisk": initial_risk, "RMultiple": r_multiple,
        })
        cash += proceeds
        pos["shares"] -= sell_shares
        pos["cost_basis"] -= realized_basis

    def _do_close_mtm(sym, close_date, reason="End of Backtest"):
        """End-of-backtest mark-to-market close at the last Close — NOT a same-bar
        buy+sell round trip (finding F2). Parallel to the engine's EoB MTM: it
        records a trade for the log/metrics but does NOT touch cash (the daily
        equity curve already carries the open position's value to the last bar)."""
        nonlocal trade_counter
        pos = positions[sym]
        inst = insts[sym]
        last_close = _carry_forward_close(data[sym], close_date)
        if np.isnan(last_close) or last_close <= 0:
            del positions[sym]
            return
        exit_price = _inst.apply_slippage(inst, last_close, "sell")
        shares = pos["shares"]
        pv = inst.point_value
        commission = _inst.commission(inst, shares)
        net_pnl = (exit_price - pos["entry_price"]) * shares * pv - 2 * commission
        window = data[sym].loc[pos["entry_date"]:close_date]
        ep = pos["entry_price"]
        mae_pct = (window["Low"].min() - ep) / ep if not window.empty else 0.0
        mfe_pct = (window["High"].max() - ep) / ep if not window.empty else 0.0
        initial_risk = ep * 0.01
        r_multiple = (net_pnl / (initial_risk * shares * pv)
                      if initial_risk > 0 and shares > 0 else None)
        trade_counter += 1
        notional = _inst.notional(inst, shares, ep)
        trade_log.append({
            "Symbol": sym, "Trade": f"Long {trade_counter}",
            "EntryDate": pos["entry_date"].isoformat(), "EntryPrice": ep,
            "ExitDate": close_date.isoformat(), "ExitPrice": exit_price,
            "Profit": net_pnl,
            "ProfitPct": net_pnl / notional if notional > 0 else 0.0,
            "Shares": shares, "is_win": 1 if net_pnl > 0 else 0,
            "HoldDuration": (close_date - pos["entry_date"]).days,
            "MAE_pct": mae_pct, "MFE_pct": mfe_pct, "ExitReason": reason,
            "InitialRisk": initial_risk, "RMultiple": r_multiple,
        })
        del positions[sym]

    # Next-bar execution map (finding F1): a decision made on the signal bar is
    # filled at the FOLLOWING trading bar's Open, mirroring the engine's
    # execution_time="open" one-day lag. The terminal master bar has no next bar,
    # so a signal there executes nothing (and thus can create no zero-duration
    # round trip — finding F2).
    date_to_next = {all_dates[i]: all_dates[i + 1] for i in range(len(all_dates) - 1)}
    terminal_date = all_dates[-1]

    # Seed the equity curve before the first fill (fully in cash).
    snapshots.append((all_dates[0], cash, {}))

    gate_errors = {"n": 0, "first": None}   # regime_gate EXCEPTIONS (#491, gate_exception_count)
    bad_return_warned = False                # daily cadence: first unusable return logged (#533)

    def _gate_on(date) -> bool:
        """Evaluate ``regime_gate`` on ``date``; no gate, or a gate that raises, means risk-on.

        The verdict is ``bool()`` of the return, risk-on if the call or ``bool()``
        raises (issue #533, Option 1: errors are counted, verdicts unchanged). An
        evaluation that raised or returned a missing scalar / non-scalar adds one
        to ``regime_gate_errors``.

        Default cadence: every counted error is logged once (once per signal date).
        ``"daily"``: only the first exception and the first unusable return are
        logged as warnings (one warning when they are the same evaluation); every
        exception is also counted in ``gate_exception_count`` and reported at the
        end of the run."""
        nonlocal regime_gate_errors, bad_return_warned
        if regime_gate is None:
            return True
        regime_error = False
        warned = False   # one warning per evaluation at most
        try:
            raw = regime_gate(data, date)
            regime_error = _regime_gate_error(raw)
            if regime_error and (gate_cadence is None or not bad_return_warned):
                warned = True
                if gate_cadence is None:
                    logger.warning("[WARNING] rotation regime_gate returned %s (%r), not a "
                                   "usable verdict; counted as a gate error, verdict "
                                   "unchanged", type(raw).__name__, raw)
                else:
                    bad_return_warned = True
                    logger.warning("[WARNING] rotation regime_gate returned %s (%r) on %s, not a "
                                   "usable verdict; counted as a gate error, verdict unchanged "
                                   "(gate_cadence='daily': further unusable returns in this run "
                                   "are counted, not logged)", type(raw).__name__, raw, date)
            verdict = bool(raw)
        except Exception as exc:  # a bad gate must not corrupt the whole run
            gate_errors["n"] += 1
            if gate_cadence is None:
                if not regime_error:  # one warning per error (a Series lands here too)
                    logger.warning("[WARNING] rotation regime_gate raised: %s", exc)
            elif gate_errors["n"] == 1:
                gate_errors["first"] = (date, exc)
                if not warned:  # a Series' bool() raising was already warned above
                    logger.warning("[WARNING] rotation regime_gate raised: %s (on %s; gate_cadence='daily': "
                                   "further exceptions in this run are counted, not logged; each counts as "
                                   "risk-on)", exc, date)
            regime_error = True
            verdict = True
        if regime_error:
            regime_gate_errors += 1
        return verdict

    def _go_flat(exec_date):
        """Risk-off: liquidate everything to cash at the execution bar's Open."""
        if cash_mode:
            # Interest through the prior close lands in cash before the fills (#516).
            _accrue_until(date_index[exec_date])
        for sym in list(positions.keys()):
            _do_sell(sym, exec_date, "Regime Off")
        snapshots.append((exec_date, cash, {}))

    def _rebalance(signal_date, exec_date):
        """Rank on ``signal_date`` and re-form the book at ``exec_date`` (the next bar)."""
        if cash_mode:
            # Interest through the prior close lands in cash before the fills (#516).
            _accrue_until(date_index[exec_date])

        # Decisions read data strictly up to and including signal_date; fills land
        # on exec_date (the next bar). rank_fn is contractually bound to the
        # signal bar, so there is no look-ahead into the execution bar.
        # Entry gate (#517 / issue #515), consulted once per re-formation: on every
        # scheduled signal date where regime_gate is on and, under gate_cadence="daily",
        # on the bar where regime_gate turns back on. Never on plain monitoring bars,
        # and never when regime_gate is off (regime_gate takes precedence).
        nonlocal gate_closed_rebalances, gate_blocked_entries, entry_gate_errors_n
        entries_open = True
        if entry_gate is not None:
            verdict = None
            try:
                raw = entry_gate(data, signal_date)
                verdict = _gate_verdict(raw)
                if verdict is None:
                    logger.warning("[WARNING] rotation entry_gate returned %s (%r), not a bool; "
                                   "counted as a gate error, entries allowed",
                                   type(raw).__name__, raw)
            except Exception as exc:  # fail open, same as regime_gate
                logger.warning("[WARNING] rotation entry_gate raised: %s", exc)
            if verdict is None:
                # Fail open, but counted (PR #517 review): a broken gate must not
                # look like a healthy always-open one in the result.
                entry_gate_errors_n += 1
                entries_open = True
            else:
                entries_open = verdict
            if not entries_open:
                gate_closed_rebalances += 1

        raw_ranking = rank_fn(data, signal_date, **params)
        ranking = [s for s in _normalise_ranking(raw_ranking) if s in data]
        target = ranking[:top_n]
        keep_set = set(ranking[:top_n + sell_buffer])  # hysteresis band

        # 1. Sell holdings that fell out of the keep band (or vanished from rank).
        for sym in list(positions.keys()):
            if sym not in keep_set:
                _do_sell(sym, exec_date, "Rank Drop")

        # 2. Final desired book = kept holdings (all now within the keep band) plus
        #    new top-ranked names filling the remaining slots up to top_n. This set
        #    is EXACTLY what will be held, so every kept name is weighted and
        #    drift-controlled, and target weights cannot silently exceed 1 (F4).
        kept = list(positions.keys())
        slots = max(0, top_n - len(kept))
        new_names = [s for s in target if s not in positions][:slots]
        selected = kept + new_names

        # 3. Coherent target weights: cap each at max_position_pct, then normalise
        #    so the book sums to <= 1 (no silent cash-clamp underweighting — F4).
        weights = weight_fn(selected, data, signal_date, config)
        weights = {s: min(w, max_pos_pct) for s, w in weights.items()}
        total_w = sum(weights.values())
        if total_w > 1.0:
            weights = {s: w / total_w for s, w in weights.items()}

        # New positions cannot be opened on the terminal bar — they could not be
        # held for even one bar and would be immediate friction (finding F2).
        allow_new = exec_date != terminal_date
        # Entry gate closed (issue #515): no new capital this rebalance — blocks
        # new-name buys (step 5) and drift top-ups (step 4); trims still run.
        allow_entries = allow_new and entries_open

        # Mark equity at the EXECUTION bar (not a future bar) for sizing (F1).
        equity_now = _mtm(exec_date, "Open")

        # 4. Drift control on existing holdings: trim over-weight, top up under-weight.
        # Trims run to completion before any add is attempted. Trims and adds
        # were previously interleaved in ranking-order, so an add early in the
        # pass could be starved of cash that a same-cycle trim later in the
        # pass would have freed — an add's fill (and thus the strategy's
        # realised weights) depended on the arbitrary order rank_fn returned
        # names in, with nothing logged. Two-pass ordering removes that
        # path-dependence: every trim's freed cash is available to every add.
        pending_adds = []
        for sym in list(positions.keys()):
            w = weights.get(sym)
            if w is None:
                continue
            target_dollars = equity_now * w
            cur_price = _price(data[sym], exec_date, "Open")
            if np.isnan(cur_price) or cur_price <= 0:
                continue
            cur_val = _inst.market_value(insts[sym], positions[sym]["shares"], cur_price)
            if cur_val <= 0:
                continue
            drift = (cur_val - target_dollars) / target_dollars if target_dollars > 0 else 0.0
            if drift > drift_trim:
                # A trim only sells shares already held for a real (non-zero)
                # duration, so it's fine on the terminal bar too.
                _do_trim(sym, exec_date, target_dollars)
            elif drift < -drift_trim and allow_entries:
                # Same "no new capital commitment on the terminal bar" rule
                # that gates _do_buy (finding F2) — without it, an add here
                # buys shares that the End-of-Backtest MTM immediately closes
                # on that same bar: a same-day buy+sell hidden inside a
                # longer-duration trade.
                pending_adds.append((sym, target_dollars))

        for sym, target_dollars in pending_adds:
            _do_add(sym, exec_date, target_dollars)

        # 5. Buy new names to fill the target, from the top of the ranking.
        if allow_new:
            for sym in new_names:
                w = weights.get(sym, 0.0)
                if w <= 0:
                    continue
                if not entries_open:
                    # Count only buys that could have filled (W1): a candidate
                    # _do_buy would skip anyway (e.g. no exec-bar Open) is not
                    # an entry the gate blocked.
                    if _buy_executable(sym, exec_date, equity_now * w):
                        gate_blocked_entries += 1
                    continue
                _do_buy(sym, exec_date, equity_now * w)

        snapshots.append((exec_date, cash, {s: p["shares"] for s, p in positions.items()}))

    # --- Rebalance loop -----------------------------------------------------
    if gate_cadence is None or regime_gate is None:
        # Default: the gate is evaluated only on signal dates (unchanged behaviour).
        for signal_date in rebalance_dates:
            exec_date = date_to_next.get(signal_date)
            if exec_date is None:
                # Signal on the last bar -> nothing to execute. The end-of-backtest
                # MTM close below marks any open book to that bar's Close.
                continue
            if not _gate_on(signal_date):
                _go_flat(exec_date)
                continue
            _rebalance(signal_date, exec_date)
    else:
        # gate_cadence="daily": evaluate the gate on every bar that has a next bar and act
        # only on a CHANGE of state between signal dates. Off -> liquidate at the next
        # Open; back on -> rank on the bar it turned on and re-form at the next Open.
        # Scheduled signal dates behave exactly as in the default. Before the first
        # signal there is no book, so state is tracked but nothing trades.
        signal_set = set(rebalance_dates)
        armed, prev_on = False, None
        for bar in all_dates:
            exec_date = date_to_next.get(bar)
            if exec_date is None:
                continue
            on = _gate_on(bar)
            if bar in signal_set:
                if on:
                    _rebalance(bar, exec_date)
                else:
                    _go_flat(exec_date)
                armed = True
            elif armed and on != prev_on:
                if on:
                    _rebalance(bar, exec_date)
                else:
                    _go_flat(exec_date)
            prev_on = on

    # --- End of backtest: mark any remaining book to the last Close ----------
    # A close-at-last-Close MTM, NOT a same-bar buy+sell round trip (finding F2).
    # No terminal empty snapshot: the last rebalance snapshot's holdings are marked
    # to each day's Close by _build_daily_timeline, so the terminal equity already
    # includes open-position value (parallel to the engine's EoB mark-to-market).
    if cash_mode:
        _accrue_until(len(all_dates))

    for sym in list(positions.keys()):
        _do_close_mtm(sym, terminal_date)

    if gate_cadence == "daily" and gate_errors["n"]:
        logger.info("rotation regime_gate raised on %d bar(s) in this run (gate_cadence='daily'; first on %s: %s); "
                    "each was treated as risk-on", gate_errors["n"], gate_errors["first"][0], gate_errors["first"][1])

    gate_counters = {}
    if regime_gate is not None:
        gate_counters["regime_gate_errors"] = regime_gate_errors
    if entry_gate is not None:
        gate_counters["entry_gate_closed_rebalances"] = gate_closed_rebalances
        gate_counters["entry_gate_blocked_entries"] = gate_blocked_entries
        gate_counters["entry_gate_errors"] = entry_gate_errors_n

    pnl_list = [t["Profit"] for t in trade_log]
    if not pnl_list and not cash_mode:
        if gate_counters:
            # The None contract is kept (issue #533); the gate counters that
            # would explain an empty run go to the log instead, also attached
            # to the record as ``rotation_gate_counters`` for handlers.
            logger.warning("[WARNING] rotation produced no trades; gate counters: %s",
                           gate_counters, extra={"rotation_gate_counters": dict(gate_counters)})
        return None
    # With idle cash earning a return (review W2), a run that never trades still
    # has a result: the cash-only equity curve and the interest it earned. Trade
    # statistics keep calculate_advanced_metrics' no-trade defaults.

    # --- Daily mark-to-market equity curve ----------------------------------
    # cash + live position MTM only change at rebalance dates, so each daily
    # equity value is the most-recent snapshot's cash plus its held shares priced
    # at that day's close. Scale-invariant: every term is linear in share counts.
    timeline = _build_daily_timeline(data, insts, snapshots, all_dates,
                                     cash_path=cash_path)

    from helpers.simulations import calculate_advanced_metrics  # lazy (CONFIG import)
    duration_list = [t["HoldDuration"] for t in trade_log]
    if pnl_list:
        metrics = calculate_advanced_metrics(pnl_list, timeline.dropna(), duration_list)
    else:
        # Cash-only run (idle-cash mode, review W2 / codex C1): the helper returns
        # its defaults outright for an empty pnl_list, so feed it a neutral
        # placeholder to get the equity-curve metrics (drawdown, Sharpe, Calmar,
        # recovery), then restore the no-trade defaults for trade statistics.
        metrics = calculate_advanced_metrics([0.0], timeline.dropna(), duration_list)
        metrics.update({"win_rate": 0, "profit_factor": 0, "avg_trade_duration": 0})
    # Review W5: a curve whose per-bar returns are constant up to float rounding
    # (cash-only at a fixed rate, or a sweep that rises at a constant rate) has
    # an excess-return std of ~1e-16, not 0, so mean/std explodes (a Sharpe of
    # -4e12 for a 4% sweep against a 5% risk-free rate). Treat a std below
    # _SHARPE_MIN_STD as zero, as calculate_advanced_metrics does for exactly 0
    # (helpers/simulations.py is Do Not Touch, so the guard lives here).
    _rets = timeline.dropna().pct_change().dropna()
    if len(_rets) > 1:
        from config import CONFIG as _GCFG   # the same CONFIG the Sharpe above read
        from helpers.timeframe_utils import get_bars_per_year
        _rf = (1 + _GCFG.get("risk_free_rate", 0.05)) ** (1 / get_bars_per_year(_GCFG)) - 1
        if (_rets - _rf).std() < _SHARPE_MIN_STD:
            metrics["sharpe_ratio"] = 0
    final_pnl_percent = (timeline.dropna().iloc[-1] / initial_capital) - 1

    extra = {}
    if cash_mode:
        # Interest is NOT trade P&L: it is in cash / the equity curve / pnl_percent,
        # never in trade_log Profit or trade_pnl_list.
        extra = {"cash_interest_total": cash_interest_total,
                 "cash_yield_mode": cash_mode,
                 "cash_shortfall_max": cash_shortfall_max,
                 "cash_shortfall_first_date": (cash_shortfall_first_date.isoformat()
                                               if cash_shortfall_first_date is not None
                                               else None)}

    result = {
        **extra,
        **metrics,
        "pnl_percent": final_pnl_percent,
        "Trades": len(pnl_list),
        "trade_pnl_list": pnl_list,
        "trade_log": trade_log,
        "initial_capital": initial_capital,
        "portfolio_timeline": timeline.dropna(),
        **({"gate_exception_count": gate_errors["n"]} if gate_cadence == "daily" else {}),
    }
    result.update(gate_counters)
    return result


def _build_daily_timeline(data, insts, snapshots, all_dates, cash_path=None) -> pd.Series:
    """Daily equity curve from per-rebalance ``(date, cash, {sym: shares})``
    snapshots.

    For each trading day, the effective book is the latest snapshot at or before
    that day; equity is that snapshot's cash plus its held shares priced at the
    day's close. cash and holdings only change at rebalance dates, so this is
    exact. Scale-invariant: every term is linear in share counts, which are
    themselves proportional to initial capital.

    ``cash_path`` (issue #516, idle-cash return): when given, an array aligned
    to the sorted ``all_dates`` holding each day's closing cash balance including
    accrued interest. It replaces the snapshot's cash so the accrual shows on
    every day instead of jumping at rebalance dates. Holdings still come from
    the snapshots. ``None`` (default) is the unchanged legacy path."""
    if not all_dates or not snapshots:
        return pd.Series(dtype=float)

    dates = pd.DatetimeIndex(sorted(all_dates))
    snap_dates = pd.DatetimeIndex([s[0] for s in snapshots])
    # For each day, index of the most recent snapshot at/before it.
    pos = snap_dates.searchsorted(dates, side="right") - 1

    equity = pd.Series(np.nan, index=dates, dtype=float)
    for i, d in enumerate(dates):
        si = pos[i]
        if si < 0:
            continue  # unreachable: the seed snapshot at all_dates[0] covers days before the first fill (calendar/explicit schedules start in cash)
        _, cash, holdings = snapshots[si]
        if cash_path is not None:
            cash = cash_path[i]
        val = cash
        for sym, shares in holdings.items():
            # Same carry-forward rule as _mtm so the two equity paths agree (F3).
            close = _carry_forward_close(data[sym], d)
            if not np.isnan(close):
                val += _inst.market_value(insts[sym], shares, close)
        equity.loc[d] = val
    return equity


# ---------------------------------------------------------------------------
# Config-driven entry point (finding F7): the non-Pool integration that lets a
# caller honor rotation.enabled / rotation.rank_strategy today.
# ---------------------------------------------------------------------------
def run_rotation_from_config(data: dict, config: dict, fetcher=None) -> dict | None:
    """Run the rotation named by ``config["rotation"]["rank_strategy"]``, honoring
    ``config["rotation"]["enabled"]``.

    Returns ``None`` (and logs) when rotation is disabled, no ``rank_strategy`` is
    set, or the named plugin is not registered. This is the caller-facing bridge
    that makes the ``rotation.enabled`` / ``rotation.rank_strategy`` config keys
    active without touching main.py's Do-Not-Touch multiprocessing Pool
    (see the module docstring's deferral note).

    Extra symbols (#569): when the plugin declares ``extra_symbols``, each is
    fetched (``fetcher(symbol, start, end, config)``, default
    :func:`services.get_data_service`; same spelling and warm-up start as
    ``comparison_tickers`` dependencies) and passed to the ranking function as
    the keyword ``<key>_df`` (the full fetched frame). They are not part of
    ``data``, so they are never ranked or traded. A symbol that cannot be
    fetched logs a warning and the rotation is not run (returns ``None``),
    rather than ranking without its input.
    """
    rcfg = get_rotation_config(config)
    if not rcfg.get("enabled"):
        logger.info("rotation disabled (rotation.enabled is False) — nothing to run.")
        return None
    name = rcfg.get("rank_strategy")
    if not name:
        logger.warning("[WARNING] rotation.enabled but rotation.rank_strategy is unset.")
        return None

    from helpers.registry import get_rotation_strategies  # lazy: avoid import cycle
    rots = get_rotation_strategies()
    entry = rots.get(name)
    if entry is None:
        logger.warning(
            "[WARNING] rotation.rank_strategy '%s' is not a registered @register_rotation "
            "plugin. Available: %s", name, sorted(rots.keys()),
        )
        return None

    params = dict(entry.get("params") or {})
    extras = entry.get("extra_symbols") or {}
    if extras:
        from helpers.extra_symbols import failed_fetch_warning, fetch_extra_symbols
        if fetcher is None:
            from services import get_data_service  # lazy: services imports config
            fetcher = get_data_service()
        requests = {name: dict(extras)}
        dfs, failed = fetch_extra_symbols(requests, config, fetcher)
        if failed:
            for sym in failed:
                logger.warning("[WARNING] Failed to fetch extra symbol '%s' for rotation '%s'.", sym, name)
                logger.warning(failed_fetch_warning(sym, requests))
            return None
        for key, sym in extras.items():
            params[f"{key}_df"] = dfs[sym]

    return run_rotation(
        data,
        entry["logic"],
        config,
        regime_gate=entry.get("regime_gate"),
        params=params,
        entry_gate=entry.get("entry_gate"),
    )
