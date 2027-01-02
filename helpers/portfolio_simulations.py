import logging
import random as _random

import pandas as pd
import numpy as np
from config import CONFIG
from .simulations import calculate_advanced_metrics
from helpers.position_sizing import calculate_position_size, check_portfolio_heat
from helpers.sizing_diagnostics import SizingDiagnostics as _SizingDiagnostics
from helpers import instruments as _inst
from helpers import intrabar as _intrabar

logger = logging.getLogger(__name__)


def _hold_duration_days(entry_dt, exit_dt):
    """Hold duration in days, preserving sub-day precision for intraday trades.

    Returns an ``int`` when the span is a whole number of days — daily and
    midnight-normalized timestamps reproduce the previous
    ``(exit - entry).days`` value byte-for-byte — and a rounded ``float``
    fraction otherwise (e.g. 45-minute bars), so ``HoldDuration`` /
    ``Avg. Hold`` / ``# bars`` are meaningful for sub-daily strategies instead
    of truncating to ``0``.
    """
    total_days = (exit_dt - entry_dt).total_seconds() / 86400.0
    return int(total_days) if float(total_days).is_integer() else round(total_days, 4)


def _whole_units(inst, sizing_method):
    """True when a cash clamp must land on whole units (#507).

    Mirrors how the sized path decides it: integer-unit instruments go
    through ``round_units`` and ``fixed_risk`` floors in the sizer (#501).
    Every other equity method returns a fractional count by design.
    """
    return bool(inst.integer_units) or sizing_method == "fixed_risk"


def _clamp_units(units, whole, scale=None):
    """Floor a cash-clamped count to whole units when ``whole``. The 1e-9
    matches ``_fixed_risk``'s tolerance so ``3 * p / p`` stays 3; any float
    overshoot is removed by the caller's one-unit step-down.

    ``scale`` is as-traded units per adjusted unit at the fill (#509; ``None``
    or 1.0 = the adjusted scale). Whole means whole AS-TRADED shares: a name
    that later reverse-split 900:1 holds 166 real shares in 0.184 adjusted ones.
    """
    if not whole:
        return units
    if scale is not None and scale > 0 and scale != 1.0:
        return float(max(0.0, np.floor(units * scale + 1e-9))) / scale
    return float(max(0.0, np.floor(units + 1e-9)))


def _unit_step(scale=None):
    """One whole as-traded unit, in adjusted units (the whole-unit step-down, #509)."""
    return 1.0 / scale if (scale is not None and scale > 0 and scale != 1.0) else 1.0


def _round_units_traded(inst, units, scale=None):
    """``instruments.round_units`` (integer-unit floor, #530/#525) on the
    as-traded scale (#509). Identity for fractional-unit instruments."""
    if inst.integer_units and scale is not None and scale > 0 and scale != 1.0:
        # The same 1e-9 tolerance as _clamp_units / _fixed_risk: a count that is
        # already whole on the as-traded scale (k / s) can come back as
        # k - 1e-13 after * s, and a bare floor would drop a real share.
        sign = 1.0 if units >= 0 else -1.0
        return sign * float(np.floor(abs(units) * scale + 1e-9)) / scale
    return _inst.round_units(inst, units)


def _splits_apply(inst):
    """Where the as-traded scale applies (#509): a cash-funded equity. Futures
    -- whatever their margin mode -- never split. An equity overridden onto
    ``initial_margin`` sizes through the margin branch, which works in whole
    adjusted units and never sees the scale, so it is left out too (neither
    rescaled nor counted as an adjusted-scale refusal)."""
    return inst.asset_class == _inst.EQUITY and inst.margin_mode == _inst.CASH_FULL


def _as_traded_scale(events_entry, fill_day, raw_scale_at_signal=None, signal_day=None,
                     intraday=False):
    """As-traded units per adjusted unit at ``fill_day`` (#509), or ``None``.

    ``events_entry`` = ``{"events": [(ex, ratio), ...], "from": day | None}``
    (``helpers.split_events``): usable for a fill on/after ``from``. The
    adjusted price of a bar times the product of the split ratios executed
    AFTER it is the as-traded price, so the share scale is its inverse -- taken
    at the FILL bar, so a split between the signal and the fill is included.
    ``raw_scale_at_signal`` (adjusted / raw Low of an observed bar, given as
    ``signal_day``: the fill bar's ``Low_raw`` column when it has one, else the
    signal bar's ``raw_low`` / ``Low_raw``) is an observed print: the
    exact share ratio, dividend adjustment included, which the events (splits
    only) cannot give. When present it is used, bridged to the fill by any
    events between the two bars; the events only cross-check it. ``conflict``
    flags a disagreement no dividend factor explains (outside [1/4, 1.03]: a
    total-return series can sit well below its as-traded price after decades of
    dividends, never above it).
    Returns ``(scale, conflict)``.
    """
    from helpers.corporate_actions import ADJUSTED_TO_TODAY, split_adjustment_factor

    def _day(ts):
        # Split dates are exchange (New York) calendar days. A daily bar is a
        # date label: use its date. An INTRADAY bar (decided by the run's
        # timeframe, not the timestamp -- a 19:00 ET bar is 00:00 UTC in
        # winter) is compared in New York time, so a post-market bar the
        # evening before a split is still before it.
        ts = pd.Timestamp(ts)
        if ts.tzinfo is None:
            return ts
        if intraday:
            return ts.tz_convert("America/New_York").tz_localize(None)
        return ts.tz_localize(None)
    fill_day = _day(fill_day)
    if signal_day is not None:
        signal_day = _day(signal_day)

    def _f(day):
        return split_adjustment_factor(events_entry["events"], day,
                                       price_adjustment=ADJUSTED_TO_TODAY)
    usable = (events_entry is not None
              and (events_entry.get("from") is None or fill_day >= pd.Timestamp(events_entry["from"])))
    conflict = False
    if raw_scale_at_signal is not None and raw_scale_at_signal > 0:
        scale = raw_scale_at_signal
        if events_entry is not None and signal_day is not None:
            # Events between the signal and the fill (none -> 1.0): the scale is
            # 1 / factor, so it moves by factor(signal) / factor(fill).
            scale = scale * _f(signal_day) / _f(fill_day)
            if usable:
                # raw / events = 1 / dividend factor on a total-return corpus:
                # (0, 1], ~1/3 after decades of a high yield. Above 1.03, or
                # below 1/4, is a conflict; a missing 2:1 / 3:2 split inside the
                # band is not flagged. Either way the print wins.
                r = raw_scale_at_signal * _f(signal_day)
                conflict = not (1 / 4 <= r <= 1.03)
        return scale, conflict
    if usable:
        f = _f(fill_day)
        return (1.0 / f if f > 0 else None), False
    return None, False


def _equity_contribution(inst, pos, close, side="long"):
    """A position's contribution to account equity, honouring its margin mode.

    - ``cash_full`` (equities): mark-to-market value — cash was reduced by the full
      notional at entry, so the position contributes its market value.
    - ``initial_margin`` (futures): unrealized P&L — only margin was reserved (not
      spent), so the position contributes its open profit/loss on top of cash.
    """
    if inst.margin_mode == _inst.INITIAL_MARGIN:
        return _inst.unrealized_pnl(inst, pos['shares'], pos['entry_price'], close, side=side)
    return _inst.market_value(inst, pos['shares'], close)


def _update_trailing_atr_stop(pos, sym_df, date, stop_config, side="long"):
    """Trailing-ATR-with-breakeven-floor update for one position (`trailing_atr`).

    ``side="long"`` rides the running-max High and ratchets the stop UP (floored at
    breakeven); ``side="short"`` rides the running-min Low and ratchets the stop DOWN
    (capped at breakeven). Symmetric mechanic.

    Two-phase exit (Sleeve A mechanic):
      1. Pre-arm: the stop stays at its initial point-capped ATR level until the bar's
         High reaches the arm target (a reward:risk ratio off the capped stop, computed
         at entry).
      2. Armed: ratchet a ``high - trail_mult * atr_locked`` trail (never loosening),
         clamped to a ``floor`` — ``"breakeven"`` (literal entry, no offset) or a numeric
         price. The ATR is the value LOCKED at the breakout bar (never recomputed live).
    Next-bar-activation model: the level set this bar becomes active next bar.

    The trail rides the running-max **High**, not the close (Sleeve A reference). Using
    the current bar's High with the ``max(prev, candidate)`` ratchet is provably identical
    to tracking a running peak explicitly: ``max_k(high[k] - c)`` telescopes into
    ``running_extreme - c``.
    """
    atr_locked = pos.get('atr_locked')
    if atr_locked is None:
        return
    row = sym_df.loc[date]
    trail_mult = stop_config.get("trail_mult", 1.0)
    # Breakeven floor anchors to the pre-slippage price for margined instruments
    # (futures) and to the slipped fill for cash-full instruments (equities).
    # The correct anchor is stored explicitly as 'trail_anchor' at entry time,
    # gated on margin_mode (mirrors the percentage/points _stop_anchor pattern).
    # Fall back to raw_entry_price for positions created before this key existed.
    entry = pos.get('trail_anchor', pos.get('raw_entry_price', pos['entry_price']))
    floor = stop_config.get("floor")

    if side == "long":
        # ride the running-max High; ratchet the stop up, floored at breakeven/entry
        extreme = row.get('High')
        if not pos.get('trail_armed', False):
            target = pos.get('trail_target')
            if target is not None and pd.notna(extreme) and extreme >= target:
                pos['trail_armed'] = True
            else:
                return
        if pd.isna(extreme):
            return
        candidate = extreme - trail_mult * atr_locked
        if floor == "breakeven":
            candidate = max(candidate, entry)
        elif isinstance(floor, (int, float)):
            candidate = max(candidate, float(floor))
        prev = pos.get('stop_loss_level')
        pos['stop_loss_level'] = candidate if pd.isna(prev) else max(prev, candidate)
    else:
        # short: ride the running-min Low; ratchet the stop DOWN, capped at breakeven/entry
        extreme = row.get('Low')
        if not pos.get('trail_armed', False):
            target = pos.get('trail_target')
            if target is not None and pd.notna(extreme) and extreme <= target:
                pos['trail_armed'] = True
            else:
                return
        if pd.isna(extreme):
            return
        candidate = extreme + trail_mult * atr_locked
        if floor == "breakeven":
            candidate = min(candidate, entry)
        elif isinstance(floor, (int, float)):
            candidate = min(candidate, float(floor))
        prev = pos.get('stop_loss_level')
        pos['stop_loss_level'] = candidate if pd.isna(prev) else min(prev, candidate)


def _coarse_stop_fill(stop_level, bar_open, side="long", gap_mode="open"):
    """Fill price for a coarse-bar stop hit (issue #425).

    ``gap_mode="open"``: a bar that OPENS beyond the stop (gap-through) fills at
    the worse open, not the unreachable stop level -- ``min(Open, stop)`` long,
    ``max(Open, stop)`` short. A bar that opens inside the stop and trades
    through it still fills at the stop. NaN/missing Open falls back to the stop.
    ``gap_mode="level"`` always returns the stop level (legacy behaviour).
    """
    if gap_mode != "open" or bar_open is None or pd.isna(bar_open):
        return stop_level
    return min(bar_open, stop_level) if side == "long" else max(bar_open, stop_level)


def _stop_gap_mode(stop_config, pos):
    """Resolve the gap-fill mode for a position's stop hit.

    ``CONFIG["stop_gap_fill"]`` ("open" default | "level") is the global switch.
    Sleeve A parity exception: once a ``trailing_atr`` trail has ARMED, the
    reference fills at the exact trail level, so that case stays "level" unless
    ``stop_gap_fill_armed_trail`` is explicitly set to "open".
    """
    if str(CONFIG.get("stop_gap_fill", "open")).lower() != "open":
        return "level"
    if (stop_config.get("type") == "trailing_atr" and pos.get('trail_armed', False)
            and str(CONFIG.get("stop_gap_fill_armed_trail", "level")).lower() != "open"):
        return "level"
    return "open"


# Every gap-through stop label starts with this prefix (#511). Count gap exits
# with ``is_gap_stop_reason`` / ``startswith(GAP_STOP_PREFIX)``, never by an
# exact string: the label carries the stop type after the prefix.
GAP_STOP_PREFIX = "Stop Loss (gap, "


def _stop_type_label(stop_config, pos=None):
    """The ``<type>`` part of a stop exit label (#511).

    The configured stop type, except a ``signal_bar_low`` stop that its ATR
    trail has moved off the initial level, which reads
    ``"signal_bar_low trail"``.
    """
    stype = stop_config.get('type')
    if stype == "signal_bar_low" and pos is not None and pos.get('sbl_trail_raised'):
        return "signal_bar_low trail"
    return f"{stype}"


def _gap_stop_reason(stop_config, pos=None):
    """``"Stop Loss (gap, <type>)"`` -- a stop filled worse than its level (#511)."""
    return f"{GAP_STOP_PREFIX}{_stop_type_label(stop_config, pos)})"


def is_gap_stop_reason(reason):
    """True for any gap-through stop exit label (#499/#511)."""
    return isinstance(reason, str) and reason.startswith(GAP_STOP_PREFIX)


def _stop_exit_reason(stop_config, fill, stop_level, side="long", pos=None):
    """Exit reason for a stop fill (#499, #511).

    A fill strictly WORSE than the stop level -- the bar opened beyond it, or
    sub-bar data showed a gap through it -- is tagged
    ``"Stop Loss (gap, <type>)"`` so gap-throughs can be counted in the trade
    log. A fill at the level keeps ``"Stop Loss (<type>)"``. ``<type>`` is the
    same in both (see ``_stop_type_label``).
    """
    if fill is not None and pd.notna(fill) and pd.notna(stop_level):
        if (side == "long" and fill < stop_level) or (side == "short" and fill > stop_level):
            return _gap_stop_reason(stop_config, pos)
    return f"Stop Loss ({_stop_type_label(stop_config, pos)})"


# Stop types whose level is fixed before the fill (not anchored to it), so the
# fill can already be through them on the entry bar (#499).
_STRUCTURAL_STOP_TYPES = frozenset({"atr", "signal_bar", "signal_bar_low", "signal_column"})

# Sizing methods whose share count is a risk budget at point_value 1 (one ATR
# or the stop distance costs target_risk_per_trade of equity), not a dollar
# allocation. When they size off that budget (sizing_info["risk_budget"]) they
# convert to instrument units by point_value only, never via margin_required(),
# which would scale their risk by 1/initial_margin_pct. When they fall back to
# fixed allocation (no ATR / no stop) the flag is unset and the fallback, a
# dollar amount like fixed's, still converts through margin: the flag is what
# tells the two apart, so it is not redundant with this set.
_RISK_BUDGET_SIZING_METHODS = frozenset({"vol_parity", "risk_parity"})


def _signal_column_name(stop_config):
    """The strategy column a ``{"type": "signal_column", "column": ...}`` stop
    reads (#548). Raises ValueError when it is missing or blank: there is no
    sensible default, and silently reading nothing would take no trades."""
    col = stop_config.get("column")
    if not isinstance(col, str) or not col.strip():
        raise ValueError(
            "stop type 'signal_column' needs a 'column' key naming the strategy "
            "column that holds the stop level, e.g. "
            '{"type": "signal_column", "column": "StopPrice"} (#548)')
    return col


def _simple_atr(df, period):
    """Mean true range over ``period`` bars, expanding at the series start.

    The first bar's TR is High - Low (no prior close). A simple mean, not
    Wilder's smoothing, used by the ``signal_bar_low`` trail (#501). Scale-invariant, so it is computed on the engine's adjusted
    bars and applied to an adjusted stop.
    """
    h, l, c = df['High'], df['Low'], df['Close']
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    tr.iloc[:1] = (h - l).iloc[:1]
    return tr.rolling(int(period), min_periods=1).mean()


def _time_stop_cfg(stop_config):
    """Resolve the session-count time stop (#501) -> (N, mode) or None.

    Read from the stop config first (so one run can sweep stop configs with and
    without it) and from CONFIG["time_stop"] otherwise.
    ``{"sessions": N, "exit": "next_open" | "close"}``.
    """
    ts = stop_config.get("time_stop") if isinstance(stop_config, dict) else None
    if ts is None:
        ts = CONFIG.get("time_stop")
    if not ts:
        return None
    n = int(ts.get("sessions", 0) or 0)
    if n < 1:
        return None
    mode = str(ts.get("exit", "next_open")).strip().lower()
    return n, ("close" if mode == "close" else "next_open")


TIME_STOP_REASON = "Time Stop"


def _entry_gap_mode():
    """``gap_below_stop_on_entry`` (#499): "skip" (default) | "exit_at_open" |
    "ignore" (legacy, pre-#499: enter anyway -- a signal_bar stop above the fill
    is simply not armed, an atr stop above it fires on the fill bar)."""
    mode = str(CONFIG.get("gap_below_stop_on_entry", "skip")).strip().lower()
    return mode if mode in ("exit_at_open", "ignore") else "skip"


def _prearm_decision(high, low, stop_level, target, window_bars, side="long",
                     bar_open=None, gap_mode="level"):
    """Outcome of ONE pre-arm bar for a ``trailing_atr`` position.

    Returns ``("stop", fill)`` | ``("arm", None)`` | ``("hold", None)``:

    - both the initial stop and the arm target sit inside this coarse bar → the
      order is resolved from finer sub-bar data (``resolve_order_precedence``);
      with no finer coverage the STOP is assumed first (conservative — the coarse
      engine's prior behaviour),
    - only the stop → ``("stop", stop_level)`` (reference parity: the leg1 loop
      never gap-refines a plain stop-only hit, same convention as the armed
      leg2 trail — only the both-hit race above consults finer data); with
      ``gap_mode="open"`` and ``bar_open`` supplied, a gap-through fills at the
      worse open (issue #425),
    - only the target → ``("arm", None)`` (caller arms + seeds the trail),
    - neither → ``("hold", None)``.

    This is the seam that lets the engine reproduce the reference's leg1 loop,
    which evaluates the ENTRY bar and resolves same-bar both-hit from 1-minute
    data. Opt-in: callers only reach it when ``intrabar_resolution`` is on and
    finer data was supplied.
    """
    if pd.isna(stop_level) or target is None:
        return ("hold", None)
    if side == "long":
        hit_s = pd.notna(low) and low <= stop_level
        hit_t = pd.notna(high) and high >= target
    else:
        hit_s = pd.notna(high) and high >= stop_level
        hit_t = pd.notna(low) and low <= target
    if hit_s and hit_t:
        which, fill, _ = _intrabar.resolve_order_precedence(window_bars, stop_level, target, side=side)
        if which == "target":
            return ("arm", None)
        if which == "stop":
            return ("stop", fill)
        return ("stop", _coarse_stop_fill(stop_level, bar_open, side, gap_mode))   # no finer coverage -> conservative stop-first
    if hit_s:
        return ("stop", _coarse_stop_fill(stop_level, bar_open, side, gap_mode))
    if hit_t:
        return ("arm", None)
    return ("hold", None)


def _walk_back(prev_dates, date, n):
    """Step ``n`` trading bars back from ``date`` using a prev-date mapping.

    ``n=0`` returns ``date`` unchanged. Returns ``pd.NaT`` if the chain runs off the
    start of the series, which callers treat as "no stop for this trade". A negative
    ``n`` is clamped to ``0`` (there is no "forward" walk — anchoring past the signal
    bar would be look-ahead), so a stray negative ``bars_back`` anchors to the signal
    bar rather than silently doing something else.
    """
    n = max(0, int(n or 0))
    for _ in range(n):
        if pd.isna(date):
            return pd.NaT
        date = prev_dates.get(date, pd.NaT)
    return date


def _kelly_stats(trade_log, completed_count=None):
    """Rolling ``win_rate`` / ``avg_win`` / ``avg_loss`` for kelly sizing.

    Empty until 10 trades have completed and both a win and a loss exist, in
    which case ``_kelly_criterion`` falls back to fixed allocation. One builder
    for all three sizing call sites: the short legs used to supply none of these
    keys, so past ten trades a long sized off the strategy's record while a
    short on the same bar stayed pinned at the fallback (#386, @shardul0701).

    Under open execution, completed_count freezes the available history before
    this bar's exits (#466). This conservatively excludes even exits at the same
    open; close orders may use all outcomes already booked during the bar.
    """
    if completed_count is not None:
        trade_log = trade_log[:completed_count]
    if len(trade_log) < 10:
        return {}
    wins = [t for t in trade_log if t.get("is_win") == 1 and t.get("ProfitPct") is not None]
    losses = [t for t in trade_log if t.get("is_win") == 0 and t.get("ProfitPct") is not None]
    if not (wins and losses):
        return {}
    return {
        "win_rate": len(wins) / len(trade_log),
        "avg_win": sum(t["ProfitPct"] for t in wins) / len(wins),
        "avg_loss": sum(abs(t["ProfitPct"]) for t in losses) / len(losses),
    }


def _build_entry_edge_masks(signals):
    """
    Precompute, per symbol, the bars on which a signal series TRANSITIONS INTO
    an entry state -- long (1) or short (-2).

    Returns ``{symbol: {1: BoolSeries, -2: BoolSeries}}``. A bar is an edge when
    it holds the entry value and the PRECEDING BAR IN THAT SERIES does not, so
    the first bar of a series counts as an edge (a transition from nothing).

    A NaN BREAKS THE HOLD RUN, deliberately: ``NaN != entry_value``, so the bar
    after a gap re-counts as an edge. That is the right reading for a signal
    series with holes in it -- a hold whose evidence is missing is not a hold
    that continued -- and it is why an all-NaN series yields no edges at all.

    Built once up front rather than resolved inside the date loop: that loop runs
    bars x symbols, and a positional lookup there would be both O(n) per hit and
    easy to get wrong at series boundaries.
    """
    masks = {}
    for sym, s in signals.items():
        per_value = {}
        for entry_value in (1, -2):
            is_entry = (s == entry_value)
            per_value[entry_value] = is_entry & ~is_entry.shift(1, fill_value=False)
        masks[sym] = per_value
    return masks


# Exit reasons whose fill is at the bar's Open under execution_time="open".
# Every other exit (stop, margin call, last-close PIT) fills after the open and
# blocks a same-bar, same-symbol entry -- see the guard in the date loop.
_AT_OPEN_EXIT_REASONS = frozenset({"Strategy Exit", "Short Cover", "PIT Membership Exit"})


def _is_entry_bar(signals, edge_masks, symbol, sig_date, entry_value):
    """
    True when ``symbol`` may be ENTERED on ``sig_date`` for ``entry_value``
    (1 = long, -2 = short).

    ``edge_masks`` is None in "level" mode, where this reduces to the original
    equality test byte-for-byte. In "edge" mode (the default since #401) the bar
    must ALSO be a transition into the entry state.
    """
    if pd.isna(sig_date) or symbol not in signals:
        return False
    _s = signals[symbol]
    if sig_date not in _s.index or _s.loc[sig_date] != entry_value:
        return False
    if edge_masks is None:
        return True
    # Guard `edge_masks` exactly as `signals` is guarded above. In-tree the two
    # are always built from the same dict so a miss cannot happen -- but the
    # asymmetry becomes reachable the moment masks are built for a subset, and
    # it would surface as a KeyError deep in the date loop rather than as a
    # skipped entry. Caught by @zachisit on review.
    _sym_masks = edge_masks.get(symbol)
    if _sym_masks is None or entry_value not in _sym_masks:
        return False
    return bool(_sym_masks[entry_value].loc[sig_date])


def run_portfolio_simulation(portfolio_data, signals, initial_capital, allocation_pct, spy_df, vix_df, tnx_df, stop_config, size_mults=None, delisting_dates=None, intrabar_data=None, start_date=None, signal_aux=None, _shadow=False, split_events=None):
    """
    Runs a portfolio simulation with integrated stop-loss handling and logs
    a rich set of features for each trade for future machine learning analysis.
    (Version hardened against KeyError from misaligned dates).

    Parameters
    ----------
    delisting_dates : dict[str, str], optional
        {symbol: "YYYY-MM-DD"} mapping of delisting dates from helpers/survivorship.py.
        When provided, open positions are force-closed on delisting.
    start_date : date-like, optional
        First execution/timeline date. Earlier bars remain available for signal
        timing, structural stops and prior-bar ADV, but are never simulated.
    signal_aux : dict[str, pd.DataFrame], optional
        Per-symbol extra columns the strategy returned next to ``Signal``,
        indexed like the signal series. Read: ``raw_low`` (the signal bar's
        UNADJUSTED low, for the ``signal_bar_low`` stop, #501, and the
        as-traded share scale, #509), ``entry_score`` (score-based entry
        priority, #500) and, for a ``signal_column`` stop, the column it
        names (#548). Only values at the signal bar are read.
    split_events : dict[str, dict], optional
        ``{symbol: {"events": [(ex, ratio), ...], "from": "YYYY-MM-DD" | None}}``
        from :mod:`helpers.split_events` (#509): the symbol's split history, usable
        for fills on/after ``from``. Whole-unit sizing (``fixed_risk``, integer-
        unit instruments) floors on AS-TRADED units at the fill with it, instead
        of on the split-adjusted count. ``None``: no split source applies to this
        run (no ``zero_size_adjusted_scale`` counting); ``{}`` or a missing
        symbol: a source was consulted but has no history for it.
    """
    from helpers.timeframe_utils import get_bars_per_year, get_bars_per_day_exact

    execution_time = CONFIG.get("execution_time", "open").lower()
    htb_rate_annual = CONFIG.get("htb_rate_annual", 0.0)

    # #387: one account of every entry that did not get the configured size.
    # Per-run, not module state -- this function is called once per portfolio
    # per strategy across worker processes, so a module accumulator would mix
    # runs together and need resetting from a fixture, which is the maintenance
    # shape the #372 banner just cost us.
    _sizing_diag = _SizingDiagnostics()

    # (The #372 banner that warned this book was sized by two different
    # methods depending on direction lived here. #386 made the equity short
    # leg honour position_sizing_method, so the gap it described is closed
    # and the warning is gone with it -- along with the module-level
    # _WARNED_SHORT_SIZING dedup set and the autouse fixture in
    # tests/test_signal_bar_stop.py that reset it. A warning that outlives
    # the gap it describes is worse than none: the next reader has to prove
    # it is stale before ignoring it. The fixture was the piece most likely
    # to be left behind -- it only reset module state, so with the set gone
    # it would have gone silently green forever rather than failing.)
    # Sub-bar resolution: opt-in and requires finer-resolution data to be supplied.
    # Off / no data -> stop fills behave exactly as before (no-op).
    _intrabar_on = bool(CONFIG.get("intrabar_resolution", False)) and intrabar_data is not None

    # --- ENTRY TRIGGER MODE: edge (default) vs level ---
    # "level" enters on ANY bar whose signal reads the entry value. A strategy
    # that emits a forward-filled *state* series -- 1 on every bar of a hold, as
    # custom_strategies/bull_flag.py does via .replace(0, np.nan).ffill() --
    # therefore makes every hold bar entry-eligible. Capacity starvation then
    # silently becomes a LATE entry at a worse price instead of a skipped trade,
    # and which bar gets taken is a function of book size: on the Bull Flag live
    # window this engine reproduces 10/27 forward entries at allocation 0.10 and
    # 26/27 at 0.01, with the strategy and the data held constant.
    # "edge" enters only on the transition INTO the entry state, which is how the
    # live SignalDeck scanner triggers (`last == 1 and prev != 1`).
    # Default is "edge" since #401: under "level" a hold-state signal stopped out
    # on bar N re-enters on N (or N+1) because the series still reads 1, booking
    # trades the strategy never signalled. "level" remains available per run.
    # The golden master pins both (scenario hold_state_stop). The fallback
    # matches the shipped default so a config missing the key does not silently
    # get the behaviour the default was flipped away from.
    # Only an explicit "level" selects level; ANY other value -- a typo like
    # "edges", None, "Edge " -- runs as edge. Inverted from the original test
    # (`== "edge"`), under which every unrecognised value silently ran level,
    # the very behaviour the flip removed, while config_validator told the user
    # it had fallen back to edge (adversarial QA on #405).
    _entry_trigger = str(CONFIG.get("entry_trigger", "edge")).strip().lower()
    _edge_masks = None if _entry_trigger == "level" else _build_entry_edge_masks(signals)
    _ts_cfg = _time_stop_cfg(stop_config)   # (sessions, mode) or None (#501)

    def _is_at_open_exit(reason):
        """Exits that do NOT block a same-bar re-entry under the #401 guard.

        A time stop is deliberately NOT one of them, even in next_open mode: the
        re-entry would have been decided on the prior bar while the position was
        still held, which is exactly the case the guard exists to refuse (a
        gapped stop that fills at the open blocks for the same reason). Kept as
        a function so the rule is stated in one place (#501 QA round 2)."""
        return reason in _AT_OPEN_EXIT_REASONS

    # signal_column (#548): fail fast on a config without its column.
    _sigcol = (_signal_column_name(stop_config)
               if stop_config.get("type") == "signal_column" else None)
    if stop_config.get("type") == "signal_bar_low" and any(
            (s == -2).any() for s in signals.values()):
        logger.warning("signal_bar_low is a long-only stop type: short entries in this "
                       "run carry no stop (#501)")
    # --- SCORE PRIORITY + PER-BAR ENTRY LIMITS + CANDIDATE LOG (#500) ---
    _priority_cfg = str(CONFIG.get("entry_priority", "alphabetical")).strip().lower()
    if _priority_cfg == "score" and not _shadow and not any(
            aux is not None and "entry_score" in aux.columns
            for aux in (signal_aux or {}).values()):
        raise ValueError(
            "entry_priority='score' needs an 'entry_score' column returned by the "
            "strategy next to 'Signal' (computed from data known at the signal bar); "
            "none was supplied. It does not fall back to alphabetical (#500).")
    _score_desc = not bool(CONFIG.get("entry_score_ascending", False))
    _max_new_n = None if _shadow else CONFIG.get("max_new_positions_per_bar")
    _max_new_risk = None if _shadow else CONFIG.get("max_new_risk_per_bar")
    _cand_log_on = (not _shadow) and bool(CONFIG.get("log_entry_candidates", False))
    entry_candidates = []
    _bar_new = {"n": 0, "risk": 0.0}

    def _entry_score(symbol, sig_date):
        return _aux_value(symbol, sig_date, "entry_score")

    def _score_key(symbol, sig_date):
        """Sort key: signalled bars first, by score (desc by default), NaN score
        last among them, ties alphabetical. Non-signalled bars sort after."""
        sc = _entry_score(symbol, sig_date)
        if pd.isna(sc):
            return (1, 0.0, symbol)
        return (0, -float(sc) if _score_desc else float(sc), symbol)

    def _bar_limit_reason(new_risk, equity):
        """None when the per-bar caps admit one more entry with ``new_risk``
        dollars at risk, else the skip reason. Checked after every other gate,
        so a failure skips this candidate and the loop tries the next."""
        if _max_new_n is not None and _bar_new["n"] + 1 > int(_max_new_n):
            return "bar_count"
        if (_max_new_risk is not None and pd.notna(new_risk)
                and _bar_new["risk"] + new_risk > float(_max_new_risk) * max(equity, 0.0) + 1e-9):
            return "bar_risk"
        return None

    # The bar's caps are shared by both legs, and the short leg runs before the
    # long leg, so with both active shorts consume the caps first (score order
    # holds WITHIN a leg). Said once per run rather than silently.
    _cross_leg_warned = [False]

    def _bar_admit(new_risk, side="long"):
        if side == "short":
            _bar_new["short_n"] = _bar_new.get("short_n", 0) + 1
        _bar_new["n"] += 1
        _bar_new["risk"] += float(new_risk) if pd.notna(new_risk) else 0.0

    def _cand(symbol, side, sig_date, taken, reason=None, shares=None, fill=None):
        if not _cand_log_on:
            return
        entry_candidates.append({
            "Date": date.isoformat(), "Symbol": symbol, "Side": side,
            "SignalDate": sig_date.isoformat() if pd.notna(sig_date) else None,
            "Score": _entry_score(symbol, sig_date), "Taken": bool(taken),
            "skipped_reason": None if taken else reason,
            "Shares": shares, "FillPrice": fill,
        })

    # Dynamic HTB rate compounding based on timeframe (fixes issue #55)
    bars_per_year = get_bars_per_year(CONFIG)
    htb_rate_per_bar = (1.0 + htb_rate_annual) ** (1.0 / bars_per_year) - 1.0 if htb_rate_annual > 0 else 0.0

    # --- 20-trading-day average DAILY volume (issue #264) ---
    # A hardcoded rolling(window=20).mean() on raw bars is the mean volume of
    # one BAR, not one DAY, whenever more than one bar makes up a trading
    # session (H/MIN timeframes) -- e.g. on 5-minute bars it averages ~100
    # minutes of volume and calls that "daily" volume, silently miscalibrating
    # both the max_pct_adv liquidity cap and the volume-impact market-impact
    # model. get_bars_per_day_exact() (unlike get_bars_for_period, which
    # ignores `timeframe_multiplier` in its H-timeframe branch) correctly
    # resolves how many bars make up one session, so the window spans ~20 real
    # trading days and the per-bar mean is rescaled back up into a genuine
    # daily-volume figure. The correctness identity is
    #
    #     mean(20*bpd bars) * bpd == sum(window)/(20*bpd) * bpd == sum(window)/20
    #
    # i.e. total volume over the window / 20 days -- but that only holds while
    # the window actually spans 20 days. Hence the EXACT (float) bars-per-day
    # here rather than the truncated bar count (issue #268): int() truncation
    # cost 1H/2H 7.7% and 4H 38.5% of their true ADV, leaving #264 closed only
    # for D/W/M and MIN 5/15/30. For D/W/M bars_per_day == 1.0 exactly, so the
    # window is 20 and the rescale is x1.0 -- a byte-for-byte no-op that
    # protects the equity golden master.
    # Resolved PER SYMBOL (issue #270): `trading_hours_per_day` is one
    # process-wide number, but instruments already resolve per symbol, so a
    # book mixing equities (6.5h RTH) with 24h futures gets the wrong
    # bars-per-day for one side of it whatever the global says. Defaults are
    # unchanged -- resolve_session_hours() falls back to the global unless a
    # run sets a per-symbol override or opts into calendar-derived hours --
    # so this is a no-op for every existing config.
    _adv_params_cache: dict = {}

    def _adv_params(symbol):
        """(window_bars, bars_per_day) for *symbol*, computed once."""
        params = _adv_params_cache.get(symbol)
        if params is None:
            # Passed as a CALLABLE so per-symbol resolution happens only on
            # intraday timeframes. A D/W/M run never reads a session length,
            # and must not start failing on a bad `trading_hours_per_day` it
            # would otherwise have ignored.
            bars_per_day = get_bars_per_day_exact(
                CONFIG,
                session_hours=lambda: _inst.resolve_session_hours(symbol, CONFIG),
            )
            params = _adv_params_cache[symbol] = (
                max(1, round(20 * bars_per_day)),
                bars_per_day,
            )
        return params

    # Per-symbol memo for the rolling ADV series (issue #269). Each call used
    # to recompute .rolling().mean() across the WHOLE series and then keep a
    # single value; with four call sites (and two of them on the same entry
    # bar) that is a lot of repeated work. Cost is driven by series length
    # rather than window width -- measured at ~0.6ms per call on 2 years of
    # 5-minute bars (39k rows) vs ~0.09ms on daily -- so it is intraday runs
    # that pay, roughly a minute of pure re-computation on a 100-symbol book.
    #
    # Scoped to this closure ON PURPOSE, not module level: workers process
    # many strategies/portfolios in one process, and a module-level cache
    # would serve one portfolio's volume series to the next.
    #
    # Deliberately unbounded. It trades memory for time at roughly one
    # float64 series per traded symbol -- on a 500-name book of 5-minute
    # bars over 2 years that is ~314KB x 500 = ~157MB, against the ~790MB of
    # OHLCV the same run already holds resident, so ~20% on top of data that
    # must be in memory anyway. Only symbols that actually reach an ADV
    # lookup are cached, and the whole dict is released when the simulation
    # returns. An LRU bound would reintroduce exactly the recomputation this
    # exists to remove, so size it down only if a real run shows pressure.
    _adv_cache: dict = {}

    # min_periods stays 1 DELIBERATELY (issue #269). Raising it to one full
    # session so the early estimate has a day behind it looks like an
    # improvement but is a regression: both consumers guard with
    # `if pd.notna(adv) and adv > 0`, so a NaN does not produce a cautious
    # cap -- it skips the cap block entirely. Raising min_periods would
    # therefore leave the first session of every intraday backtest with NO
    # liquidity cap and NO market impact at all, which is strictly worse than
    # the noisy-but-unbiased estimate min_periods=1 gives (one bar's volume
    # rescaled by bars-per-day is a fair guess at the day's volume, just a
    # high-variance one). Revisit only alongside a decision about what a
    # missing ADV should mean -- see the discussion on #269.
    def _daily_adv(volume_series, at_date, symbol):
        """Trailing ~20-trading-day average DAILY volume known at order time.

        Timing (issue #436): under ``execution_time="open"`` the order fills at
        the bar's open, but ``volume_series`` at ``at_date`` holds that bar's
        FULL-session volume, which is not known yet. The rolling mean is
        therefore shifted one bar so the value returned for ``at_date`` covers
        bars strictly BEFORE it. Under ``"close"`` the fill is the bar's last
        print, so the same-bar value is used unchanged.

        First bar of a series: the shifted value is NaN (no prior bar). Both
        consumers skip their block on NaN, which would silently remove the cap
        and impact for that fill, so in that case (and only that case) we fall
        back to the same-bar value -- a deliberately accepted one-bar
        look-ahead per symbol, preferred over an uncapped fill.
        """
        cached = _adv_cache.get(symbol)
        if cached is None:
            window_bars, bars_per_day = _adv_params(symbol)
            same_bar = (
                volume_series.rolling(
                    window=window_bars, min_periods=1
                ).mean()
                * bars_per_day
            )
            cached = _adv_cache[symbol] = (same_bar, same_bar.shift(1))
        same_bar, prior_bar = cached
        # NaN propagates through the multiply, so a missing/NaN bar still
        # yields NaN here exactly as the per-call version did.
        if execution_time != "open":
            return same_bar.get(at_date, np.nan)
        val = prior_bar.get(at_date, np.nan)
        if pd.isna(val) and at_date in same_bar.index and same_bar.index.get_loc(at_date) == 0:
            return same_bar.get(at_date, np.nan)
        return val

    short_positions: dict = {}

    # Resolve per-symbol instrument metadata once. For equities the resolved
    # instrument reproduces the engine's prior arithmetic byte-for-byte (see
    # helpers/instruments.py); futures branch on margin_mode / integer_units.
    instruments = {sym: _inst.resolve_instrument(sym, CONFIG) for sym in portfolio_data}
    cash = initial_capital
    reserved_margin = 0.0  # initial margin reserved by open futures positions (buying-power)
    # Collateral reserved by open EQUITY shorts (#430): a constraint on new entries,
    # not a cash debit (total_equity stays cash + MTM). Released on every cover path.
    reserved_short_collateral = 0.0
    _short_margin_req = max(float(CONFIG.get("short_margin_requirement", 0.5) or 0.0), 0.0)
    positions = {}
    all_dates = sorted(list(set(date for df in portfolio_data.values() for date in df.index)))
    if start_date is not None and all_dates:
        _start = pd.Timestamp(start_date)
        _tz = all_dates[0].tzinfo
        _start = (_start.tz_localize(_tz) if _start.tzinfo is None
                  else _start.tz_convert(_tz) if _tz is not None
                  else _start.tz_localize(None))
        all_dates = [dt for dt in all_dates if dt >= _start]
    if not all_dates:
        return None
    portfolio_timeline = pd.Series(index=all_dates, dtype=float)
    trade_log = []
    trade_counter = 0
    cumulative_profit = 0.0

    prev_trading_dates = { symbol: df.index.to_series().shift(1) for symbol, df in portfolio_data.items() }
    # Next-bar timestamp per symbol — bounds the sub-bar window of the CURRENT bar
    # for intrabar resolution ([date, next_date)). For a daily bar this is exactly
    # the calendar day; for an intraday (e.g. 45-min) bar it is that bar's own span.
    next_trading_dates = { symbol: df.index.to_series().shift(-1) for symbol, df in portfolio_data.items() }

    # Symbols whose entry signal can fill on each date, resolved once. The entry
    # loops run bars x symbols, and most of those bars carry no entry signal.
    # Only unique dates of one type and plain numeric signals are matched in bulk.
    # Anything else keeps every bar, so _is_entry_bar reads it or raises.
    _entry_symbols = {1: {}, -2: {}}
    for _sym, _df in portfolio_data.items():
        _bars = _df.index
        if _sym not in signals or not len(_bars):
            continue
        _sig = signals[_sym]
        _bulk = (_bars.dtype == _sig.index.dtype and _bars.is_unique and _sig.index.is_unique
                 and isinstance(_sig.dtype, np.dtype) and _sig.dtype.kind in "biuf")
        for _val, _by_date in _entry_symbols.items():
            _fills = _bars
            if _bulk:
                _mask = _sig == _val if _edge_masks is None else _edge_masks[_sym][_val]
                _on = _bars.isin(_mask.index[_mask])
                if execution_time == "open":
                    _on = np.r_[False, _on[:-1]]  # fills on the bar after the signal
                _fills = _bars[_on]
            for _d in _fills[_fills >= all_dates[0]]:
                _by_date.setdefault(_d, set()).add(_sym)

    def _close_long_now(symbol, pos, exit_date, raw_exit_price, exit_reason):
        """Close a long position immediately, logging it exactly like the main
        exit path (helpers.instruments slippage/commission, R-multiple, MAE/MFE).

        Used for same-bar entry+exit closes on the fill bar (the entry-day gap
        exit, the entry-bar intrabar check, the fill-bar stop, the 1-session
        close time stop). The ordinary multi-bar exit path is untouched by this
        helper. Under execution_time="open" its proceeds do not fund later
        entries on the same open (#495).
        """
        nonlocal cash, reserved_margin, cumulative_profit, trade_counter
        trade_df = portfolio_data[symbol].loc[pos['entry_date']:exit_date]
        mae_pct, mfe_pct = 0.0, 0.0
        if not trade_df.empty:
            mae_pct = (trade_df['Low'].min() - pos['entry_price']) / pos['entry_price']
            mfe_pct = (trade_df['High'].max() - pos['entry_price']) / pos['entry_price']
        trade_counter += 1
        exit_price = _inst.apply_slippage(instruments[symbol], raw_exit_price, "sell")
        exit_impact_bps = 0.0
        _coeff = CONFIG.get('volume_impact_coeff', 0.0)
        if _coeff > 0 and 'Volume' in portfolio_data[symbol].columns:
            _adv = _daily_adv(portfolio_data[symbol]['Volume'], exit_date, symbol)
            if pd.notna(_adv) and _adv > 0:
                _impact = _coeff * np.sqrt(pos['shares'] / _adv)
                exit_price = exit_price * (1 - _impact)
                exit_impact_bps = round(_impact * 10000, 1)
        _exit_inst = instruments[symbol]
        commission = _inst.commission(_exit_inst, pos['shares'])
        _late_pre = _late_snap()   # #495
        if _exit_inst.margin_mode == _inst.INITIAL_MARGIN:
            gross_pnl = (exit_price - pos['entry_price']) * pos['shares'] * _exit_inst.point_value
            cash += gross_pnl - commission
            reserved_margin -= pos.get('margin', 0.0)
            net_pnl = gross_pnl - (2 * commission)
        else:
            # Credit at the entry debit's scale: margin_required applies point_value.
            cash += _inst.market_value(_exit_inst, pos['shares'], exit_price) - commission
            net_pnl = ((exit_price - pos['entry_price']) * pos['shares'] * _exit_inst.point_value) - (2 * commission)
        _late_note(_late_pre, "long", symbol, pos, exit_reason, exit_date, raw_exit_price, exit_price)
        cumulative_profit += net_pnl
        duration = _hold_duration_days(pos['entry_date'], exit_date)
        position_value = _inst.notional(_exit_inst, pos['shares'], pos['entry_price'])
        _isl = pos.get('initial_stop_loss_level')
        if pd.notna(_isl) and _isl > 0 and _isl < pos['entry_price']:
            _irps = pos['entry_price'] - _isl
        else:
            _irps = pos['entry_price'] * 0.01
        _rm = (net_pnl / (_irps * pos['shares'] * _exit_inst.point_value)
               if _irps > 0 and pos['shares'] > 0 else None)
        log_entry = {
            'Symbol': symbol, 'Trade': f"Long {trade_counter}",
            'EntryDate': pos['entry_date'].isoformat(), 'EntryPrice': pos['entry_price'],
            'ExitDate': exit_date.isoformat(), 'ExitPrice': exit_price,
            'Profit': net_pnl, 'ProfitPct': net_pnl / position_value if position_value > 0 else 0,
            'Shares': pos['shares'], 'PosSizeMult': pos.get('size_mult', 1.0),
            'is_win': 1 if net_pnl > 0 else 0, 'HoldDuration': duration,
            'MAE_pct': mae_pct, 'MFE_pct': mfe_pct, 'ExitReason': exit_reason,
            'InitialRisk': _irps, 'RMultiple': _rm,
            'VolumeImpact_bps': round(pos.get('entry_impact_bps', 0.0) + exit_impact_bps, 1),
        }
        log_entry.update(pos.get('features', {}))
        trade_log.append(log_entry)

    def _close_short_now(symbol, spos, exit_date, raw_cover_price, cover_reason):
        """Cover a short position immediately — mirror of ``_close_long_now``
        for the same-bar short closes (entry-day gap exit, entry-bar intrabar
        check, fill-bar stop, 1-session close time stop). Under
        execution_time="open" its proceeds do not fund later entries on the
        same open (#495)."""
        nonlocal cash, reserved_margin, reserved_short_collateral, trade_counter
        inst_c = instruments[symbol]
        cover_slip = _inst.apply_slippage(inst_c, raw_cover_price, "buy")
        # Cover-leg market impact (mirror of the strategy-cover path, #312 QA).
        _cover_impact_bps = 0.0
        _cov_coeff = CONFIG.get('volume_impact_coeff', 0.0)
        if _cov_coeff > 0 and 'Volume' in portfolio_data[symbol].columns:
            _cov_adv = _daily_adv(portfolio_data[symbol]['Volume'], exit_date, symbol)
            if pd.notna(_cov_adv) and _cov_adv > 0:
                _cov_imp = _cov_coeff * np.sqrt(spos['shares'] / _cov_adv)
                cover_slip = cover_slip * (1 + _cov_imp)
                _cover_impact_bps = round(_cov_imp * 10000, 1)
        commission = _inst.commission(inst_c, spos['shares'])
        _gross = (spos['shares'] * (spos['entry_price'] - cover_slip)) * inst_c.point_value
        net_pnl = _gross - (2 * commission) - spos.get('total_borrow_cost', 0.0)
        _late_pre = _late_snap()   # #495
        cash += _gross - commission
        if inst_c.margin_mode == _inst.INITIAL_MARGIN:
            reserved_margin -= spos.get('margin', 0.0)
        reserved_short_collateral = max(reserved_short_collateral - spos.get('collateral', 0.0), 0.0)
        _late_note(_late_pre, "short", symbol, spos, cover_reason, exit_date, raw_cover_price, cover_slip)
        trade_counter += 1
        short_trade_df = portfolio_data[symbol].loc[spos['entry_date']:exit_date]
        if not short_trade_df.empty:
            _ep = spos['entry_price']
            short_mfe = (_ep - short_trade_df['Low'].min()) / _ep
            short_mae = (short_trade_df['High'].max() - _ep) / _ep
        else:
            short_mfe, short_mae = 0.0, 0.0
        _s_ir = spos.get('initial_risk')
        _s_rm = (net_pnl / (_s_ir * spos['shares'] * inst_c.point_value)
                 if _s_ir and _s_ir > 0 and spos['shares'] > 0 else None)
        trade_log.append({
            'Symbol': symbol, 'Trade': f"Short {trade_counter}",
            'EntryDate': spos['entry_date'].isoformat(), 'EntryPrice': spos['entry_price'],
            'ExitDate': exit_date.isoformat(), 'ExitPrice': cover_slip,
            'Profit': net_pnl, 'ProfitPct': net_pnl / spos['notional'] if spos['notional'] > 0 else 0,
            'Shares': spos['shares'], 'PosSizeMult': spos.get('size_mult', 1.0),
            'is_win': 1 if net_pnl > 0 else 0,
            'HoldDuration': _hold_duration_days(spos['entry_date'], exit_date),
            'MAE_pct': short_mae, 'MFE_pct': short_mfe,
            'ExitReason': cover_reason,
            'InitialRisk': _s_ir if (_s_ir and _s_ir > 0) else 0.0,
            'RMultiple': _s_rm,
            'VolumeImpact_bps': round(spos.get('entry_impact_bps', 0.0) + _cover_impact_bps, 1),
        })
        trade_log[-1].update(spos.get('features', {}))

    def _pit_flag(symbol, date, column, default):
        df = portfolio_data[symbol]
        if column not in df.columns or date not in df.index:
            return default
        value = df.at[date, column]
        return default if pd.isna(value) else bool(value)

    def _mtm_close(df, at_date):
        """Close used to mark a held position to market on `at_date`: the bar's
        own Close when present and non-NaN, else the most recent prior non-NaN
        Close, else None. Symmetric across long and short (issue #320): the long
        missing-bar fallback previously had no NaN guard (a NaN last-known Close
        propagated NaN into equity, then got dropped, shortening the return
        series), and the short side had no fallback at all (its MTM silently
        dropped to 0 on a missing bar, spiking equity by the whole open P&L)."""
        if at_date in df.index:
            c = df.at[at_date, 'Close']
            if pd.notna(c):
                return c
        # Rare fallback (missing/NaN bar only): last non-NaN Close at or before.
        prior = df.loc[:at_date, 'Close'].dropna()
        return prior.iloc[-1] if len(prior) else None

    def _mtm_open(df, at_date, positive_only=False):
        """Price used to mark a held position when sizing an order that fills at
        `at_date`'s Open (execution_time="open", issue #490): the bar's own Open
        when present and valid, else the most recent valid Close strictly
        BEFORE `at_date`, else None. Never reads `at_date`'s Close, which is not
        known when an opening order is placed.

        Valid means finite (not NaN or +/-inf: an ``inf`` Open marked the book
        at infinity and sized a 1,500-share order instead of 525, #494 review),
        and also > 0 when ``positive_only`` is set (cash equities). A zero Open on an equity bar is a data gap, not a price: the
        parquet corpus keeps such bars with a valid Close (e.g. ``UFMC-200512``),
        and marking the book at 0 under-sized every entry made that day (#494
        review). Futures pass ``positive_only=False``: a back-adjusted
        continuous series can legitimately trade at or below zero."""
        def _ok(v):
            return pd.notna(v) and np.isfinite(v) and (not positive_only or v > 0)
        if at_date in df.index:
            o = df.at[at_date, 'Open']
            if _ok(o):
                return o
        prior = df.loc[df.index < at_date, 'Close']
        prior = prior[np.isfinite(pd.to_numeric(prior, errors='coerce'))]
        if positive_only:
            prior = prior[prior > 0]
        return prior.iloc[-1] if len(prior) else None

    _sbl_atr_cache: dict = {}
    _sbl_warned = set()
    # (symbol, signal_date) whose signal_bar_low level came from the adjusted
    # Low because no raw low was supplied; read when the entry is taken (#511).
    _sbl_fallback_bars = set()

    def _aux_value(symbol, at_date, column):
        """Strategy-supplied value at ``at_date`` (signal_aux), else NaN."""
        if not signal_aux:
            return np.nan
        aux = signal_aux.get(symbol)
        if aux is None or column not in aux.columns or at_date not in aux.index:
            return np.nan
        v = aux.at[at_date, column]
        return v if pd.notna(v) else np.nan

    _split_conflict_warned = set()

    def _entry_scale(symbol, df, signal_date, fill_date, aux=True, print_only=False):
        """As-traded units per adjusted unit for an entry filling on ``fill_date``
        (#509), or ``None`` when no as-traded price is known. Sources: a raw
        print (which wins) and the symbol's split history (``split_events``).
        The print is the price frame's per-bar ``Low_raw`` / ``raw_low`` column
        at the FILL bar when it has one -- its adjusted/raw ratio is the split
        factor in force at that open, so a split between the signal and the
        fill is in it even with no history (Codex QA) -- else the signal bar's
        (the strategy's ``signal_aux['raw_low']``, a signal-bar value, or the
        column), bridged to the fill by the history's events between the two.
        ``aux=False`` reads only the price frame's per-bar columns: for a bar
        that is not the entry's signal bar, where a carried-forward
        ``signal_aux['raw_low']`` would make a price move look like a split.
        ``print_only=True`` returns ``None`` when there is no raw print (never
        a history-only scale) and records no conflict diagnostic: for an
        exit."""
        # Splits are an equity concept: a back-adjusted futures
        # series' raw/adjusted ratio is a roll offset, not a share scale.
        if not _splits_apply(instruments[symbol]):
            return None
        # A multi-session bar (weekly, monthly, daily x N, intraday of a day
        # or more) spans several sessions: a split inside it
        # has no single factor "as of the fill" (QA session 18).
        from helpers.split_events import is_multi_session
        if is_multi_session(CONFIG):
            return None

        def _raw_scale_at(day, aux=True):
            if pd.isna(day) or day not in df.index:
                return None
            # signal_aux['raw_low'] is a SIGNAL-bar value by contract (a
            # strategy may carry it forward on later rows), so it is read only
            # there; a price-frame column is per-bar and can be read anywhere.
            _rl = _aux_value(symbol, day, 'raw_low') if aux else np.nan
            if pd.isna(_rl):
                for _c in ('Low_raw', 'raw_low'):
                    if _c in df.columns:
                        _rl = df.at[day, _c]
                        break
            _al = df.at[day, 'Low'] if 'Low' in df.columns else np.nan
            if pd.notna(_rl) and pd.notna(_al) and _rl > 0 and _al > 0:
                return float(_al) / float(_rl)
            return None

        raw_day = fill_date
        raw_scale = _raw_scale_at(fill_date, aux=False)
        if raw_scale is None:
            raw_day = signal_date
            raw_scale = _raw_scale_at(signal_date, aux=aux)
        entry = split_events.get(symbol) if split_events else None
        if raw_scale is None and (entry is None or print_only):
            return None
        scale, conflict = _as_traded_scale(
            entry, fill_date, raw_scale, raw_day if pd.notna(raw_day) else None,
            intraday=str(CONFIG.get("timeframe", "D")).upper() in ("H", "MIN"))
        if conflict and not print_only:
            _sizing_diag.record("split_factor_conflict", symbol)
            if symbol not in _split_conflict_warned and not _shadow:
                _split_conflict_warned.add(symbol)
                logger.warning("%s: raw_low/Low_raw and the split history disagree on the "
                               "as-traded scale at %s; using the raw price (#509)",
                               symbol, raw_day)
        return scale

    def _signal_bar_low_level(symbol, df, signal_date):
        """Initial stop for ``{"type": "signal_bar_low", "offset": 0.01}`` (#501).

        stop_raw = round(raw signal-bar low - offset, 2), placed in RAW dollars the
        way a broker order is; it is then mapped onto the engine's (adjusted)
        price scale with the signal bar's own adjustment factor Low_adj/Low_raw,
        so a series that later splits stops at the same economic level.
        Raw low source: signal_aux['raw_low'] -> a 'Low_raw' / 'raw_low' column
        on the price frame -> the adjusted Low (factor 1, warned once per symbol).
        """
        if pd.isna(signal_date) or signal_date not in df.index:
            return np.nan
        adj_low = df.at[signal_date, 'Low']
        if pd.isna(adj_low) or adj_low <= 0:
            return np.nan
        raw_low = _aux_value(symbol, signal_date, 'raw_low')
        if pd.isna(raw_low):
            for _c in ('Low_raw', 'raw_low'):
                if _c in df.columns and pd.notna(df.at[signal_date, _c]):
                    raw_low = df.at[signal_date, _c]
                    break
        _used_adjusted = pd.isna(raw_low) or raw_low <= 0
        if _used_adjusted:
            if symbol not in _sbl_warned:
                _sbl_warned.add(symbol)
                logger.warning("signal_bar_low: no raw low for %s; using the adjusted "
                               "Low (offset applied in adjusted dollars)", symbol)
            raw_low = adj_low
        stop_raw = float(raw_low) - float(stop_config.get("offset", 0.01) or 0.0)
        if stop_config.get("round_cents", True):
            stop_raw = round(stop_raw, 2)
        if stop_raw <= 0:
            return np.nan
        if _used_adjusted:
            _sbl_fallback_bars.add((symbol, signal_date))
        # Round away float noise from the factor: 13.676 * (a/a) came back as
        # 13.675999999999998, so a bar whose Low printed exactly at the stop
        # never touched it. 8 dp is far below any price tick.
        return round(stop_raw * (float(adj_low) / float(raw_low)), 8)

    _sigcol_warned = set()

    def _signal_column_level(symbol, df, signal_date, side="long"):
        """Initial stop for ``{"type": "signal_column", "column": "StopPrice"}`` (#548).

        The strategy's own level, read from its ``column`` at the SIGNAL bar
        (signal_aux first, then a column of that name on the price frame). It
        is on the engine's price scale as-is: the strategy computed it on the
        same frame the engine fills on, so no adjustment factor is applied.

        NaN -- and so no trade, see the entry blocks -- when the value is
        missing, non-finite, non-positive, or on the wrong side of the signal
        bar's Close (long: must be below it; short: above it). A level that is
        valid at the signal bar but gapped through by the fill is the #499
        entry-gap case and is handled by ``gap_below_stop_on_entry``.
        """
        if pd.isna(signal_date):
            return np.nan
        v = _aux_value(symbol, signal_date, _sigcol)
        if pd.isna(v) and _sigcol in df.columns and signal_date in df.index:
            v = df.at[signal_date, _sigcol]
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = np.nan
        ref = df.at[signal_date, 'Close'] if signal_date in df.index else np.nan
        ok = (np.isfinite(v) and v > 0 and pd.notna(ref)
              and (v < ref if side == "long" else v > ref))
        return v if ok else np.nan

    def _reject_signal_column_entry(symbol, side, signal_date, df):
        """Count + warn for a signal_column entry that has no usable stop (#548)."""
        v = _aux_value(symbol, signal_date, _sigcol)
        if pd.isna(v) and _sigcol in df.columns and signal_date in df.index:
            v = df.at[signal_date, _sigcol]
        _d = signal_date.date() if hasattr(signal_date, "date") else signal_date
        detail = f"{symbol} {side} {_d} {_sigcol}={v}"
        _sizing_diag.record("no_signal_column_stop", symbol, detail=detail)
        if symbol not in _sigcol_warned:
            _sigcol_warned.add(symbol)
            logger.warning("signal_column: no usable stop in column %r (%s); entry "
                           "skipped -- the level must be set on the signal bar, "
                           "below its Close for a long, above it for a short. "
                           "Further skips for %s are counted, not logged (#548)",
                           _sigcol, detail, symbol)
        _cand(symbol, side, signal_date, False, "no_stop")

    def _sbl_trail_update(symbol, pos, date):
        """Ratchet a ``signal_bar_low`` trail after the bar's stop check (#501).

        cand = max(entry, highs from the entry bar through the PRIOR bar)
               - trail_atr * ATR(atr_period) at the prior bar,
        raised only, then this bar's High is folded into the running max. The
        level set here is first checked on the NEXT bar (next-day activation),
        i.e. a stop order updated after the close and working from the next session.
        """
        mult = stop_config.get("trail_atr")
        if not mult or mult <= 0:
            return
        df = portfolio_data[symbol]
        prev = prev_trading_dates[symbol].get(date)
        if pd.notna(prev) and prev in df.index:
            period = int(stop_config.get("atr_period", 10))
            atr = _sbl_atr_cache.get((symbol, period))
            if atr is None:
                atr = _sbl_atr_cache[(symbol, period)] = _simple_atr(df, period)
            a = atr.get(prev, np.nan)
            if pd.notna(a):
                cand = pos['sbl_max_h'] - float(mult) * float(a)
                cur = pos.get('stop_loss_level')
                if pd.isna(cur) or cand > cur:
                    pos['stop_loss_level'] = cand
                    # Label only (#511): the stop now sits at a trail level.
                    pos['sbl_trail_raised'] = True
        h = df.at[date, 'High'] if date in df.index else np.nan
        if pd.notna(h) and h > pos['sbl_max_h']:
            pos['sbl_max_h'] = float(h)

    def _sessions_held(symbol, pos, date):
        """Trading sessions of ``symbol`` since the entry bar (entry bar = 0)."""
        idx = portfolio_data[symbol].index
        return idx.get_loc(date) - idx.get_loc(pos['entry_date'])

    def _initial_long_stop(symbol, df, signal_date, raw_entry_price, entry_price, guard=True):
        """Resolve long stop/trail state for both heat admission and the final fill.

        ``guard=False`` returns a structural level (signal_bar) even when it sits
        at or above the fill, so the entry-day gap check (#499) can see it; the
        position itself is always built from the guarded call.
        """
        inst = instruments[symbol]
        stop_loss_level = np.nan
        _trail_target = None   # arm price for trailing_atr (None otherwise)
        _atr_locked = None     # ATR frozen at the breakout bar for trailing_atr
        _trail_anchor = None   # stop/target/floor anchor price for trailing_atr
        _stype = stop_config.get("type")
        if _stype in ('percentage', 'points'):
            # Margined instruments (futures): anchor to the RAW pre-slippage
            # price, not the slipped fill. Slippage is a separate, symmetric
            # friction applied to the realized entry/exit fills; for futures it
            # must not also shift where the stop/target levels sit, or every
            # stop distance is silently shrunk (long side) by the entry-slippage
            # amount.
            #
            # Cash-full instruments (equities): keep the PRE-EXISTING behaviour
            # of anchoring to the slipped `entry_price`. The equity backtest path
            # is protected byte-for-byte by the golden-master suite
            # (tests/fixtures/engine_golden_master.json); changing this anchor
            # for equities would silently alter historical equity results, which
            # is out of scope for this futures-only fix.
            _stop_anchor = (
                raw_entry_price if inst.margin_mode == _inst.INITIAL_MARGIN
                else entry_price)
            stop_loss_level = _inst.stop_level(
                instruments[symbol], _stop_anchor, stop_config, side="long")

        elif _stype == 'atr':
            # Anchor to the SIGNAL bar. `signal_date` is already
            # execution-aware (:1147): the bar before the fill under
            # execution_time="open", the fill bar itself under "close".
            #
            # This previously read prev_trading_dates[entry_exec_date],
            # which is only the signal bar under "open" -- under
            # "close" entry_exec_date == signal_date, so it read one
            # bar too EARLY. Same defect class as #310, but this one
            # moves P&L rather than exported features: it sets the
            # exit level and InitialRisk, hence every R-multiple,
            # expectancy and SQN downstream. Measured 10x difference
            # in stop distance (97.00 vs 70.00) on identical inputs,
            # from the execution mode alone.
            day_before_entry = signal_date

            if pd.notna(day_before_entry) and day_before_entry in df.index:
                day_before_data = df.loc[day_before_entry]
                atr_before_entry = day_before_data.get('ATR_14')
                close_before_entry = day_before_data.get('Close')

                if pd.notna(atr_before_entry) and pd.notna(close_before_entry):
                    # The initial stop is based on the previous day's data,
                    # matching the "Next Day Activation" spec. point_cap (if set)
                    # clips the ATR distance to a fixed point ceiling per trade.
                    stop_loss_level = _inst.atr_stop_level(
                        close_before_entry, atr_before_entry,
                        stop_config.get("multiplier", 3.0), side="long",
                        point_cap=stop_config.get("point_cap"))

        elif _stype == 'signal_bar':
            # Structural stop anchored to the SIGNAL bar's low, not to the entry
            # price. `signal_date` is the bar that produced the signal — the bar
            # before the fill under execution_time="open", the fill bar itself
            # under "close". Either way the level is known at entry, so there is
            # no look-ahead; unlike the 'atr' branch this reads the signal bar
            # directly instead of assuming the open-fill offset.
            #
            # bars_back>0 walks the anchor further back: "stop beyond the bar
            # BEFORE the trigger" is how a lot of setups are actually specified
            # (the trigger bar is the reversal; the level to defend is the last
            # bar of the move that preceded it).
            _sb_date = _walk_back(prev_trading_dates[symbol], signal_date,
                                  stop_config.get("bars_back", 0))
            if pd.notna(_sb_date) and _sb_date in df.index:
                _sb = df.loc[_sb_date]
                _lvl = _inst.signal_bar_stop_level(
                    _sb.get('High'), _sb.get('Low'),
                    stop_config.get("buffer", 0.0), side="long")
                # Protective-side guard: only arm the stop if it sits BELOW the
                # actual long fill. Under execution_time="open" the fill is the
                # next bar's open, which can gap DOWN through the signal-bar low;
                # a structural level above entry is not a stop at all — left
                # unguarded it fires next bar and fills at the phantom level
                # (in the trade's FAVOR), booking a spurious "Stop Loss" profit
                # and a 1%-proxy InitialRisk. Fall through to no stop instead.
                if _lvl is not None and (_lvl < entry_price or not guard):
                    stop_loss_level = _lvl

        elif _stype == 'signal_bar_low':
            # #501: raw signal-bar low minus a dollar offset, mapped to the
            # adjusted scale. Same protective-side guard as signal_bar.
            _lvl = _signal_bar_low_level(symbol, df, signal_date)
            if pd.notna(_lvl) and (_lvl < entry_price or not guard):
                stop_loss_level = _lvl

        elif _stype == 'signal_column':
            # #548: the strategy's own level from its signal frame. Same
            # protective-side guard as signal_bar / signal_bar_low.
            _lvl = _signal_column_level(symbol, df, signal_date, side="long")
            if pd.notna(_lvl) and (_lvl < entry_price or not guard):
                stop_loss_level = _lvl

        elif _stype == 'trailing_atr':
            # Sleeve A mechanic. Lock ATR at the breakout (signal) bar and keep it
            # fixed for the whole trade — stop, target, and trail all use this one
            # value (never recomputed live). Initial stop is a point-capped ATR stop;
            # the arm target is a reward:risk ratio off that CAPPED stop so the cap
            # propagates into the target:
            #   eff_stop_dist = min(stop_mult*atr, point_cap)
            #   target_dist   = eff_stop_dist * (t1_mult / stop_mult)
            # Signal bar ("the breakout bar"), not prev(fill bar).
            # A FIFTH instance of the #310 defect class -- this one
            # was documented in CLAUDE.md as "assumes
            # execution_time='open'", which is exactly what made it
            # invisible: a known limitation nobody had ticketed.
            # Under "close" it locked the ATR of the bar BEFORE the
            # breakout, and that value is fixed for the whole trade
            # (stop, target and trail all derive from it).
            _dbe = signal_date
            _atr_b = df.loc[_dbe].get('ATR_14') if (pd.notna(_dbe) and _dbe in df.index) else np.nan
            if pd.notna(_atr_b):
                _atr_locked = float(_atr_b)
                _stop_mult = stop_config.get("stop_mult", 1.0)
                _eff_stop_dist = _atr_locked * _stop_mult
                _pc = stop_config.get("point_cap")
                if _pc is not None and _pc > 0:
                    _eff_stop_dist = min(_eff_stop_dist, _pc)
                # Anchor to the RAW pre-slippage price for margined
                # instruments (futures) and to the slipped fill for
                # cash-full instruments (equities) — mirrors the
                # percentage/points _stop_anchor gating pattern (#238).
                _trail_anchor = (
                    raw_entry_price if inst.margin_mode == _inst.INITIAL_MARGIN
                    else entry_price)
                stop_loss_level = _trail_anchor - _eff_stop_dist
                _t1_mult = stop_config.get("t1_mult", 0.0)
                if _stop_mult > 0 and _t1_mult > 0:
                    _trail_target = _trail_anchor + _eff_stop_dist * (_t1_mult / _stop_mult)

        return stop_loss_level, _trail_target, _atr_locked, _trail_anchor

    # --- SURVIVORSHIP BIAS: DELISTING LIQUIDATION (issue #431) ---
    # Held positions in a delisted symbol are liquidated INSIDE the daily loop, on
    # the first loop date on/after the delisting date, so cash is credited and the
    # slot freed before any later sizing / heat decision (no phantom equity).
    _delist_on = bool(delisting_dates) and CONFIG.get("include_delisted", False)
    _delist_assumption = CONFIG.get("delisting_price_assumption", "last_close")
    _delist_ts = {}
    if _delist_on:
        _end_day = pd.Timestamp(CONFIG.get("end_date") or pd.Timestamp.now().date())
        _end_day = _end_day.tz_localize(None).normalize()
        for sym, value in delisting_dates.items():
            if sym not in portfolio_data:
                continue
            ts = pd.Timestamp(value)
            # A delisting known today must not be applied to an earlier backtest.
            if ts.tz_localize(None).normalize() > _end_day:
                continue
            tz = portfolio_data[sym].index.tz
            _delist_ts[sym] = (ts.tz_localize(tz) if ts.tzinfo is None
                               else ts.tz_convert(tz) if tz is not None
                               else ts.tz_localize(None))
    _delist_stats = {"n": 0, "loss": 0.0}

    def _is_delisted(symbol, date):
        dts = _delist_ts.get(symbol)
        return dts is not None and date >= dts

    def _delist_exit_price(symbol, fallback_price, delisting_ts):
        if _delist_assumption == "zero":
            return 0.0
        # "last_close": last available Close on/before the delisting date
        sym_df = portfolio_data.get(symbol)
        if sym_df is not None and not sym_df.empty:
            prior = sym_df.loc[sym_df.index <= delisting_ts, 'Close'].dropna()
            if not prior.empty:
                return float(prior.iloc[-1])
        return fallback_price

    def _close_delisted(symbol, pos, delisting_ts, side="long"):
        """Force-close a held long (or short) in a delisted symbol at the
        configured assumption price. Credits cash, releases reserved
        margin/collateral, logs the 'Delisting' trade. Returns the exit price."""
        nonlocal cash, reserved_margin, reserved_short_collateral, trade_counter
        exit_price = _delist_exit_price(symbol, pos['entry_price'], delisting_ts)
        _dl_inst = instruments[symbol]
        commission = _inst.commission(_dl_inst, pos['shares'])
        _pos_value = _inst.notional(_dl_inst, pos['shares'], pos['entry_price'])
        if side == "short":
            # Symmetric cover at the assumption price (no slippage — no market).
            gross_pnl = pos['shares'] * (pos['entry_price'] - exit_price) * _dl_inst.point_value
            net_pnl = gross_pnl - (2 * commission) - pos.get('total_borrow_cost', 0.0)
            cash += gross_pnl - commission
            if _dl_inst.margin_mode == _inst.INITIAL_MARGIN:
                reserved_margin -= pos.get('margin', 0.0)
            reserved_short_collateral = max(reserved_short_collateral - pos.get('collateral', 0.0), 0.0)
            _ir = pos.get('initial_risk')
            _initial_risk_per_share = _ir if (_ir and _ir > 0) else 0.0
            _r_multiple = (net_pnl / (_ir * pos['shares'] * _dl_inst.point_value)
                           if _ir and _ir > 0 and pos['shares'] > 0 else None)
            _pos_value = pos.get('notional', _pos_value)
            _pct = net_pnl / _pos_value if _pos_value > 0 else 0
        else:
            if _dl_inst.margin_mode == _inst.INITIAL_MARGIN:
                # Futures: realise P&L (via $/point) into cash and release reserved
                # margin — cash never held the notional, so crediting proceeds would
                # inject phantom capital.
                gross_pnl = (exit_price - pos['entry_price']) * pos['shares'] * _dl_inst.point_value
                cash += gross_pnl - commission
                reserved_margin -= pos.get('margin', 0.0)
                net_pnl = gross_pnl - (2 * commission)
            else:
                net_pnl = ((exit_price - pos['entry_price']) * pos['shares'] * _dl_inst.point_value) - (2 * commission)
                # Realised proceeds return to cash (delisting is a real liquidation).
                cash += _inst.market_value(_dl_inst, pos['shares'], exit_price) - commission
            _initial_sl = pos.get('initial_stop_loss_level')
            if pd.notna(_initial_sl) and _initial_sl > 0 and _initial_sl < pos['entry_price']:
                _initial_risk_per_share = pos['entry_price'] - _initial_sl
            else:
                _initial_risk_per_share = pos['entry_price'] * 0.01
            _r_multiple = (net_pnl / (_initial_risk_per_share * pos['shares'] * _dl_inst.point_value)
                           if _initial_risk_per_share > 0 and pos['shares'] > 0 else None)
            _pct = net_pnl / _pos_value if _pos_value > 0 else -1.0

        # The assumption price can sit outside every bar (zero), so it counts
        # toward the excursion along with the held bars.
        _ep = pos['entry_price']
        _held = portfolio_data[symbol].loc[pos['entry_date']:delisting_ts]
        _lo = min(_held['Low'].min(), exit_price) if not _held.empty else exit_price
        _hi = max(_held['High'].max(), exit_price) if not _held.empty else exit_price
        if side == "short":
            mae_pct, mfe_pct = (_hi - _ep) / _ep, (_ep - _lo) / _ep
        else:
            mae_pct, mfe_pct = (_lo - _ep) / _ep, (_hi - _ep) / _ep

        trade_counter += 1
        trade_log.append({
            'Symbol': symbol, 'Trade': f"{'Short' if side == 'short' else 'Long'} {trade_counter}",
            'EntryDate': pos['entry_date'].isoformat(), 'EntryPrice': pos['entry_price'],
            'ExitDate': delisting_ts.isoformat(), 'ExitPrice': exit_price,
            'Profit': net_pnl, 'ProfitPct': _pct,
            'Shares': pos['shares'], 'PosSizeMult': pos.get('size_mult', 1.0),
            'is_win': 1 if net_pnl > 0 else 0,
            'HoldDuration': _hold_duration_days(pos['entry_date'], delisting_ts),
            'MAE_pct': mae_pct, 'MFE_pct': mfe_pct, 'ExitReason': "Delisting",
            'InitialRisk': _initial_risk_per_share, 'RMultiple': _r_multiple,
            **pos.get('features', {}),
        })
        _delist_stats["n"] += 1
        _delist_stats["loss"] += net_pnl
        return exit_price

    def _liquidate_delisted(date, at_close=False):
        """Liquidate eligible positions when the assumption price is available."""
        for side, book in (("long", positions), ("short", short_positions)):
            for symbol, pos in list(book.items()):
                dts = _delist_ts.get(symbol)
                if dts is None or date < dts or dts < pos['entry_date']:
                    continue
                df = portfolio_data[symbol]
                if (execution_time == "open" and not at_close
                        and _delist_assumption != "zero" and date == dts
                        and date in df.index and pd.notna(df.at[date, 'Close'])):
                    # Today's Close cannot fund today's earlier open. Older
                    # closes (and the fixed zero assumption) remain available
                    # before entries; this close is settled at the end of bar.
                    continue
                _close_delisted(symbol, pos, dts, side)
                del book[symbol]

    # --- LATER-IN-BAR EXIT FUNDING (execution_time="open", #495) ---
    # Every entry on a bar fills at its Open, but the exit loops run first and
    # credit stops, margin calls and close-priced exits to `cash` before the
    # entry loops read it. Proceeds that only exist later in the bar must not
    # fund that bar's opening orders, and the positions they close were still
    # held at the open, so they keep counting toward portfolio heat.
    # `_late` accumulates the signed buying-power change of such exits: "F" is
    # futures buying power (cash - reserved_margin), "E" equity buying power
    # (cash - reserved_short_collateral). The entry clamps subtract only the
    # positive part, so a bar's entries see min(post-exit, at-open) buying
    # power: a later-in-bar gain is withheld, a later-in-bar loss still binds.
    # Exits whose order was known before the open and fills at the open
    # (strategy exit / cover, at-open PIT exit, next_open time stop) fund
    # entries as before. A gapped stop does not: whether it fills is not
    # known when the opening orders go in. Reset each bar; the cash itself
    # is credited as before and funds the next bar.
    _late_on = execution_time == "open"
    _late = {"F": 0.0, "E": 0.0}
    _late_heat = {}   # positions closed later in the bar, still at risk at the open

    def _late_held(kind):
        return max(_late[kind], 0.0)

    def _late_snap():
        return (cash - reserved_margin, cash - reserved_short_collateral)

    def _late_note(pre, side, symbol, pos, reason, at, raw_fill=None, fill=None):
        """Record an exit executed after the snapshot `pre` (see #495 above).
        `raw_fill` / `fill` are the exit's price before / after slippage and
        market impact."""
        if not _late_on or reason in _AT_OPEN_EXIT_REASONS:
            return
        if (reason == TIME_STOP_REASON and _ts_cfg is not None and _ts_cfg[1] == "next_open"
                and pd.notna(portfolio_data[symbol].loc[at].get('Open'))):
            return
        # A strategy exit / cover signalled on the prior bar is a market-on-open
        # order that was already in when the opening entries went in, even when
        # the stop (checked first) is what gets logged for this bar. Its
        # proceeds existed at the open; don't withhold them (#495 QA). The
        # stop-before-strategy fill ordering itself is pre-existing (#554).
        # Only what that order would have paid AT the Open is released: when
        # the logged fill is better than the Open (a `level` gap fill, an armed
        # trail, a short margin call at the Close) the difference is withheld.
        _sd = prev_trading_dates[symbol].get(at)
        _open_px = portfolio_data[symbol].loc[at].get('Open')
        if pd.notna(_sd) and _sd in signals[symbol].index and pd.notna(_open_px):
            _sv = signals[symbol].loc[_sd]
            if (_sv <= -1) if side == "long" else (_sv < 0 and _sv != -2):
                if (raw_fill is not None and fill is not None
                        and pd.notna(raw_fill) and pd.notna(fill)):
                    # The same order filled at the Open: the instrument's own
                    # slippage on the Open, times the impact factor this fill
                    # was booked with (1.0 when impact is off).
                    _xi = instruments[symbol]
                    _dir = "sell" if side == "long" else "buy"
                    _slipped = _inst.apply_slippage(_xi, raw_fill, _dir)
                    _at_open = _inst.apply_slippage(_xi, _open_px, _dir) * (
                        fill / _slipped if _slipped else 1.0)
                    _over = pos['shares'] * _xi.point_value * (
                        (fill - _at_open) if side == "long" else (_at_open - fill))
                    if _over > 0:
                        _late["F"] += _over
                        _late["E"] += _over
                return
        _late["F"] += (cash - reserved_margin) - pre[0]
        _late["E"] += (cash - reserved_short_collateral) - pre[1]
        _late_heat[(side, symbol, len(_late_heat))] = pos

    for date in portfolio_timeline.index:
        _bar_new["n"], _bar_new["risk"], _bar_new["short_n"] = 0, 0.0, 0
        _late["F"], _late["E"] = 0.0, 0.0
        _late_heat.clear()
        # Freeze before delisting, ordinary exits, and fill-bar stops can append
        # outcomes unavailable to an order at this bar's open.
        kelly_completed_count = len(trade_log) if execution_time == "open" else None
        if _delist_on:
            _liquidate_delisted(date)
        # --- SIZING EQUITY ---
        # Drives every sizing and heat decision this iteration (all entry paths,
        # long and short). It is NOT the recorded timeline point: that is taken
        # at the end of the bar, post-trade and marked at the Close (#438).
        #
        # Under execution_time="open" every entry fills at this bar's Open, so
        # the held book is marked at this bar's Open (prior Close if the bar or
        # its Open is missing) -- never at this bar's Close, which is not known
        # when an opening order is placed (#490). Cash is the start-of-bar cash.
        # A position that exits at this open is therefore valued at its gross
        # opening price (realised proceeds differ only by its exit slippage and
        # commission), and a stop that fills later in the bar is not anticipated
        # in THIS figure. (The cash / buying-power clamps and the heat book are
        # read after this bar's exits, but withhold later-in-bar exits: #495.)
        # Under "close" the fill is the bar's last print, so close-marked equity
        # is causally available and is kept unchanged.
        def _mark(symbol):
            if execution_time != "open":
                return _mtm_close(portfolio_data[symbol], date)
            return _mtm_open(portfolio_data[symbol], date,
                             positive_only=instruments[symbol].margin_mode == _inst.CASH_FULL)
        current_market_value = 0.0
        for symbol, pos in positions.items():
            mark_price = _mark(symbol)
            if mark_price is not None:
                current_market_value += _equity_contribution(instruments[symbol], pos, mark_price, side="long")

        for symbol, spos in short_positions.items():
            cur = _mark(symbol)
            if cur is not None:
                current_market_value += _inst.unrealized_pnl(
                    instruments[symbol], spos['shares'], spos['entry_price'], cur, side="short")

        total_equity = cash + current_market_value

        # --- SAME-BAR RE-ENTRY GUARD (execution_time="open") ---
        # Under "open" every entry on this bar fills at the bar's Open, i.e.
        # BEFORE anything that happens intrabar. A stop, margin call or
        # last-close PIT liquidation fills after the open, so a same-symbol
        # entry booked at this bar's open would be bought while the position it
        # "replaces" was still held -- a temporally inverted fill (#401
        # follow-up). Exits that themselves fill at the open (a strategy exit
        # or an at-open PIT exit) do not block: a -2 that closes a long and
        # opens a short at the same open is a genuine reversal. A stop that
        # gapped and filled AT the open still blocks: the entry was decided on
        # the prior bar's signal while that position was open, and booking both
        # is the same phantom round trip #401 removed for hold-state series.
        _guard_same_bar = (execution_time == "open"
                           and CONFIG.get("open_exec_same_bar_reentry_guard", True))
        _open_entry_blocked = set()

        # --- POSITION MANAGEMENT (EXITS) ---
        exited_symbols = []
        for symbol, pos in list(positions.items()):
            # <-- NEW CHECK: The most important check. If the current date doesn't exist for this stock,
            # we can't possibly check for signals or get prices. Skip to the next stock.
            if date not in portfolio_data[symbol].index:
                continue

            raw_exit_price, exit_date, exit_reason = np.nan, pd.NaT, "Strategy Exit"

            # PIT membership is enforced on the execution date. This prevents a
            # prior-day signal from entering or retaining a position at the first
            # non-member open. If no post-leave bar exists, main.py marks the last
            # available member bar for a conservative close liquidation.
            pit_member = _pit_flag(symbol, date, '_pit_member', True)
            pit_force_exit = _pit_flag(symbol, date, '_pit_force_exit', False)
            if pit_force_exit:
                raw_exit_price = portfolio_data[symbol].loc[date].get('Close')
                exit_date = date
                exit_reason = "PIT Membership Exit (last available close)"
            elif not pit_member:
                raw_exit_price = portfolio_data[symbol].loc[date].get(
                    'Open' if execution_time == 'open' else 'Close')
                exit_date = date
                exit_reason = "PIT Membership Exit"

            # --- TIME STOP, next_open (#501) ---
            # Exit at the open of session N+1 after entry. Checked BEFORE the
            # stop: the order is a market-on-open, so it fills first; a stop
            # hit on any earlier bar has already closed the trade.
            if pd.isna(raw_exit_price) and _ts_cfg is not None and _ts_cfg[1] == "next_open":
                if _sessions_held(symbol, pos, date) >= _ts_cfg[0]:
                    _ts_px = portfolio_data[symbol].loc[date].get('Open')
                    if pd.isna(_ts_px):
                        _ts_px = portfolio_data[symbol].loc[date].get('Close')
                    if pd.notna(_ts_px):
                        raw_exit_price, exit_date, exit_reason = _ts_px, date, TIME_STOP_REASON

            # --- STOP-LOSS CHECK ---
            if (pd.isna(raw_exit_price) and stop_config.get("type") != "none"
                    and pd.notna(pos.get('stop_loss_level'))):
                current_low = portfolio_data[symbol].loc[date].get('Low')
                # Pre-arm both-hit resolution (opt-in): while a trailing_atr position
                # hasn't armed yet, a bar that touches BOTH the initial stop and the
                # arm target is ambiguous on daily/coarse OHLC alone. Resolve the
                # ordering from finer-resolution sub-bars — reproducing the reference
                # mechanic's leg1 loop — instead of always assuming the stop won.
                if (stop_config.get("type") == "trailing_atr" and _intrabar_on
                        and not pos.get('trail_armed', False) and pos.get('trail_target') is not None):
                    current_high = portfolio_data[symbol].loc[date].get('High')
                    _wbars = _intrabar.window_bars(intrabar_data.get(symbol), date,
                                                   next_trading_dates[symbol].get(date))
                    _decision, _fill = _prearm_decision(
                        current_high, current_low, pos['stop_loss_level'], pos['trail_target'],
                        _wbars, side="long",
                        bar_open=portfolio_data[symbol].loc[date].get('Open'),
                        gap_mode=_stop_gap_mode(stop_config, pos))
                    if _decision == "stop":
                        raw_exit_price = _fill
                        exit_date = date
                        exit_reason = _stop_exit_reason(stop_config, _fill, pos['stop_loss_level'], "long", pos)
                    # "arm" / "hold": leave raw_exit_price NaN — the TRAIL block below
                    # calls _update_trailing_atr_stop, which arms + seeds off THIS same
                    # bar's High when the target was reached (idempotent on "hold").
                elif pd.notna(current_low) and current_low <= pos['stop_loss_level']:
                    # Gap-through: a bar opening below the stop fills at the open (#425).
                    raw_exit_price = _coarse_stop_fill(
                        pos['stop_loss_level'], portfolio_data[symbol].loc[date].get('Open'),
                        "long", _stop_gap_mode(stop_config, pos))
                    exit_date = date
                    exit_reason = f"Stop Loss ({_stop_type_label(stop_config, pos)})"
                    # Sub-bar resolution: refine the fill from finer-resolution bars
                    # when enabled + available — a gap through the stop fills at the
                    # (worse) sub-bar open rather than optimistically at the stop.
                    # Skipped once an ATR trail has armed: the reference trailing
                    # mechanic (Sleeve A leg2) always fills at the exact trail level,
                    # gap or not — gap-refinement there would diverge from parity.
                    if (_intrabar_on and symbol in intrabar_data
                            and not (stop_config.get("type") == "trailing_atr" and pos.get('trail_armed', False))):
                        _day_bars = _intrabar.window_bars(intrabar_data[symbol], date,
                                                          next_trading_dates[symbol].get(date))
                        _fill, _ = _intrabar.resolve_stop_fill(_day_bars, pos['stop_loss_level'], side="long")
                        if _fill is not None:
                            raw_exit_price = _fill
                    exit_reason = _stop_exit_reason(stop_config, raw_exit_price, pos['stop_loss_level'], "long", pos)

            # --- STRATEGY-BASED EXIT (full <= -1) or PARTIAL SCALE-OUT (-1 < s < 0) ---
            partial_fraction = 0.0
            if pd.isna(raw_exit_price):
                signal_date_to_check = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
                if pd.notna(signal_date_to_check) and signal_date_to_check in signals[symbol].index:
                    signal_value = signals[symbol].loc[signal_date_to_check]
                    if signal_value <= -1:
                        raw_exit_price = portfolio_data[symbol].loc[date].get('Open' if execution_time == 'open' else 'Close')
                        exit_date = date
                    elif signal_value < 0:
                        # Fractional exit signal: scale OUT this fraction of the position,
                        # keeping the remainder open. Full exit remains signal <= -1.
                        partial_fraction = abs(float(signal_value))

            # --- PARTIAL SCALE-OUT EXECUTION (position stays open) ---
            if pd.isna(raw_exit_price) and partial_fraction > 0:
                _pinst = instruments[symbol]
                _praw = portfolio_data[symbol].loc[date].get('Open' if execution_time == 'open' else 'Close')
                _pexit_shares = pos['shares'] * partial_fraction
                # Whole units on the as-traded scale TODAY (#509), as an entry
                # would size it: a raw print wins -- today's per-bar raw
                # column, else the exit signal bar's, bridged by any history
                # (Codex QA: a history, even an empty one, must not override a
                # print that shows a split during the hold). Never the
                # strategy's raw_low here: a signal-bar value, it may be carried
                # forward (QA session 21). With no print, the entry's scale is
                # carried across any split during the hold through the history
                # (scale x factor(entry) / factor(today)), else kept.
                _pscale = pos.get('unit_scale')
                if _pscale is not None:
                    _ps_now = _entry_scale(symbol, portfolio_data[symbol], signal_date_to_check, date,
                                           aux=False, print_only=True)
                    if _ps_now is not None:
                        _pscale = _ps_now
                    elif split_events and symbol in split_events:
                        _pscale, _ = _as_traded_scale(
                            split_events[symbol], date, raw_scale_at_signal=_pscale,
                            signal_day=pos['entry_date'],
                            intraday=str(CONFIG.get("timeframe", "D")).upper() in ("H", "MIN"))
                if _pinst.integer_units:
                    _pexit_shares = _round_units_traded(_pinst, _pexit_shares, _pscale)
                _min_units = _unit_step(_pscale) if _pinst.integer_units else 1e-9
                if pd.notna(_praw) and _pexit_shares >= _min_units and _pexit_shares < pos['shares']:
                    _pexit = _inst.apply_slippage(_pinst, _praw, "sell")
                    # Market impact on the shares sold (mirror of the full exit below).
                    _pexit_impact_bps = 0.0
                    _pexit_coeff = CONFIG.get('volume_impact_coeff', 0.0)
                    if _pexit_coeff > 0 and 'Volume' in portfolio_data[symbol].columns:
                        _adv_pexit = _daily_adv(portfolio_data[symbol]['Volume'], date, symbol)
                        if pd.notna(_adv_pexit) and _adv_pexit > 0:
                            _pimpact = _pexit_coeff * np.sqrt(_pexit_shares / _adv_pexit)
                            _pexit = _pexit * (1 - _pimpact)
                            _pexit_impact_bps = round(_pimpact * 10000, 1)
                    _pcomm = _inst.commission(_pinst, _pexit_shares)
                    if _pinst.margin_mode == _inst.INITIAL_MARGIN:
                        _pgross = (_pexit - pos['entry_price']) * _pexit_shares * _pinst.point_value
                        cash += _pgross - _pcomm
                        _prel = pos.get('margin', 0.0) * (_pexit_shares / pos['shares'])
                        reserved_margin -= _prel
                        pos['margin'] = pos.get('margin', 0.0) - _prel
                        _pnet = _pgross - (2 * _pcomm)
                    else:
                        cash += _inst.market_value(_pinst, _pexit_shares, _pexit) - _pcomm
                        _pnet = ((_pexit - pos['entry_price']) * _pexit_shares * _pinst.point_value) - (2 * _pcomm)
                    cumulative_profit += _pnet
                    trade_counter += 1
                    _ptdf = portfolio_data[symbol].loc[pos['entry_date']:date]
                    _pmae = (_ptdf['Low'].min() - pos['entry_price']) / pos['entry_price'] if not _ptdf.empty else 0.0
                    _pmfe = (_ptdf['High'].max() - pos['entry_price']) / pos['entry_price'] if not _ptdf.empty else 0.0
                    _pisl = pos.get('initial_stop_loss_level')
                    if pd.notna(_pisl) and _pisl > 0 and _pisl < pos['entry_price']:
                        _pirps = pos['entry_price'] - _pisl
                    else:
                        _pirps = pos['entry_price'] * 0.01
                    _prm = (_pnet / (_pirps * _pexit_shares * _pinst.point_value)
                            if _pirps > 0 and _pexit_shares > 0 else None)
                    _pval = _inst.notional(_pinst, _pexit_shares, pos['entry_price'])
                    _plog = {
                        'Symbol': symbol, 'Trade': f"Long {trade_counter} (partial)",
                        'EntryDate': pos['entry_date'].isoformat(), 'EntryPrice': pos['entry_price'],
                        'ExitDate': date.isoformat(), 'ExitPrice': _pexit,
                        'Profit': _pnet, 'ProfitPct': _pnet / _pval if _pval > 0 else 0,
                        'Shares': _pexit_shares, 'PosSizeMult': pos.get('size_mult', 1.0),
                        'is_win': 1 if _pnet > 0 else 0,
                        'HoldDuration': _hold_duration_days(pos['entry_date'], date),
                        'MAE_pct': _pmae, 'MFE_pct': _pmfe, 'ExitReason': 'Partial Scale-Out',
                        'InitialRisk': _pirps, 'RMultiple': _prm,
                        'VolumeImpact_bps': round(pos.get('entry_impact_bps', 0.0) + _pexit_impact_bps, 1),
                    }
                    _plog.update(pos.get('features', {}))
                    trade_log.append(_plog)
                    # Scale the position's registered heat risk down with the
                    # remaining size (issue #317): a partial scale-out reduced the
                    # shares, so its contribution to the portfolio-heat pot must
                    # shrink proportionally or later entries are over-rejected.
                    if pos['shares'] > 0 and 'risk' in pos:
                        pos['risk'] *= (pos['shares'] - _pexit_shares) / pos['shares']
                    pos['shares'] -= _pexit_shares

            # --- TIME STOP, close (#501): exit at the close of session N ---
            if pd.isna(raw_exit_price) and _ts_cfg is not None and _ts_cfg[1] == "close":
                if _sessions_held(symbol, pos, date) >= _ts_cfg[0] - 1:
                    _ts_px = portfolio_data[symbol].loc[date].get('Close')
                    if pd.notna(_ts_px):
                        raw_exit_price, exit_date, exit_reason = _ts_px, date, TIME_STOP_REASON

            # --- MAINTENANCE MARGIN / MARGIN CALL (futures only) ---
            # Force-liquidate a futures position when posted margin + unrealized P&L
            # falls below the maintenance requirement (notional * maintenance_margin_pct).
            # Disabled by default (0.0). Equities (cash_full) never margin-call.
            if pd.isna(raw_exit_price):
                _mm_pct = CONFIG.get("maintenance_margin_pct", 0.0) or 0.0
                _mc_inst = instruments[symbol]
                if _mm_pct > 0 and _mc_inst.margin_mode == _inst.INITIAL_MARGIN:
                    _mc_close = portfolio_data[symbol].loc[date].get('Close')
                    if pd.notna(_mc_close):
                        _unreal = _inst.unrealized_pnl(
                            _mc_inst, pos['shares'], pos['entry_price'], _mc_close, side="long")
                        _mc_notional = _inst.notional(_mc_inst, pos['shares'], pos['entry_price'])
                        if pos.get('margin', 0.0) + _unreal < _mc_notional * _mm_pct:
                            raw_exit_price = _mc_close   # forced liquidation at market
                            exit_date = date
                            exit_reason = "Margin Call"

            # --- TRAIL THE STOP AND CONTINUE IF NOT EXITING ---
            if pd.isna(raw_exit_price):
                if stop_config.get("type") == "atr" and pd.notna(pos.get('stop_loss_level')):
                    current_close = portfolio_data[symbol].loc[date].get('Close')
                    current_atr = portfolio_data[symbol].loc[date].get('ATR_14')
                    if pd.notna(current_close) and pd.notna(current_atr):
                        new_stop_level = _inst.atr_stop_level(
                            current_close, current_atr, stop_config.get("multiplier", 3.0),
                            side="long", point_cap=stop_config.get("point_cap"))
                        pos['stop_loss_level'] = max(pos['stop_loss_level'], new_stop_level)
                elif stop_config.get("type") == "trailing_atr":
                    _update_trailing_atr_stop(pos, portfolio_data[symbol], date, stop_config)
                elif stop_config.get("type") == "signal_bar_low" and 'sbl_max_h' in pos:
                    _sbl_trail_update(symbol, pos, date)
                continue

            # --- TRADE EXIT AND LOGGING LOGIC ---
            trade_df = portfolio_data[symbol].loc[pos['entry_date']:exit_date]
            mae_pct, mfe_pct = 0.0, 0.0
            if not trade_df.empty:
                lowest_price = trade_df['Low'].min()
                mae_pct = (lowest_price - pos['entry_price']) / pos['entry_price']
                highest_price = trade_df['High'].max()
                mfe_pct = (highest_price - pos['entry_price']) / pos['entry_price']
                
            trade_counter += 1
            exit_price = _inst.apply_slippage(instruments[symbol], raw_exit_price, "sell")

            # --- VOLUME-BASED MARKET IMPACT (exit) ---
            exit_impact_bps = 0.0
            _exit_impact_coeff = CONFIG.get('volume_impact_coeff', 0.0)
            if _exit_impact_coeff > 0 and 'Volume' in portfolio_data[symbol].columns:
                _adv_exit = _daily_adv(portfolio_data[symbol]['Volume'], date, symbol)
                if pd.notna(_adv_exit) and _adv_exit > 0:
                    _order_pct = pos['shares'] / _adv_exit
                    _impact = _exit_impact_coeff * np.sqrt(_order_pct)
                    exit_price = exit_price * (1 - _impact)
                    exit_impact_bps = round(_impact * 10000, 1)

            _late_pre = _late_snap()   # #495
            _exit_inst = instruments[symbol]
            commission = _inst.commission(_exit_inst, pos['shares'])
            if _exit_inst.margin_mode == _inst.INITIAL_MARGIN:
                # Futures: realise P&L (via $/point) into cash and release reserved margin.
                gross_pnl = (exit_price - pos['entry_price']) * pos['shares'] * _exit_inst.point_value
                cash += gross_pnl - commission
                reserved_margin -= pos.get('margin', 0.0)
                net_pnl = gross_pnl - (2 * commission)
            else:
                # Credit at the entry debit's scale: margin_required applies point_value.
                cash += _inst.market_value(_exit_inst, pos['shares'], exit_price) - commission
                net_pnl = ((exit_price - pos['entry_price']) * pos['shares'] * _exit_inst.point_value) - (2 * commission)
            cumulative_profit += net_pnl
            duration = _hold_duration_days(pos['entry_date'], exit_date)
            position_value = _inst.notional(_exit_inst, pos['shares'], pos['entry_price'])

            # --- Initial Risk and R-Multiple ---
            _initial_sl = pos.get('initial_stop_loss_level')
            if pd.notna(_initial_sl) and _initial_sl > 0 and _initial_sl < pos['entry_price']:
                _initial_risk_per_share = pos['entry_price'] - _initial_sl
            else:
                _initial_risk_per_share = pos['entry_price'] * 0.01
            _r_multiple = (net_pnl / (_initial_risk_per_share * pos['shares'] * _exit_inst.point_value)
                           if _initial_risk_per_share > 0 and pos['shares'] > 0 else None)

            log_entry = {
                'Symbol': symbol, 'Trade': f"Long {trade_counter}",
                'EntryDate': pos['entry_date'].isoformat(), 'EntryPrice': pos['entry_price'],
                'ExitDate': exit_date.isoformat(), 'ExitPrice': exit_price,
                'Profit': net_pnl, 'ProfitPct': net_pnl / position_value if position_value > 0 else 0,
                'Shares': pos['shares'],
                'PosSizeMult': pos.get('size_mult', 1.0),
                'is_win': 1 if net_pnl > 0 else 0,
                'HoldDuration': duration,
                'MAE_pct': mae_pct, 'MFE_pct': mfe_pct,
                'ExitReason': exit_reason,
                'InitialRisk': _initial_risk_per_share,
                'RMultiple': _r_multiple,
                'VolumeImpact_bps': round(pos.get('entry_impact_bps', 0.0) + exit_impact_bps, 1),
            }
            log_entry.update(pos.get('features', {}))
            trade_log.append(log_entry)
            _late_note(_late_pre, "long", symbol, pos, exit_reason, date, raw_exit_price, exit_price)
            exited_symbols.append(symbol)
            if _guard_same_bar and not _is_at_open_exit(exit_reason):
                _open_entry_blocked.add(symbol)

        for symbol in exited_symbols: del positions[symbol]

        # --- BORROW COST DEBIT (shorts held overnight) ---
        for symbol, spos in list(short_positions.items()):
            # The rate is per bar of the shorted symbol: a date that only other
            # symbols trade on is not one of its bars.
            if date not in portfolio_data[symbol].index:
                continue
            cost = _inst.borrow_cost_per_bar(instruments[symbol], spos['notional'], htb_rate_per_bar)
            if cost:
                cash -= cost
                spos['total_borrow_cost'] = spos.get('total_borrow_cost', 0.0) + cost

        # --- SHORT COVER (stop-loss / margin call / strategy signal / PIT) ---
        short_exited = []
        for symbol, spos in list(short_positions.items()):
            if date not in portfolio_data[symbol].index:
                continue
            inst_c = instruments[symbol]
            row = portfolio_data[symbol].loc[date]
            cover_raw, cover_reason = np.nan, "Short Cover"

            # PIT membership exit
            pit_member = _pit_flag(symbol, date, '_pit_member', True)
            pit_force_exit = _pit_flag(symbol, date, '_pit_force_exit', False)
            if pit_force_exit:
                cover_raw = row.get('Close')
                cover_reason = "PIT Membership Exit (last available close)"
            elif not pit_member:
                cover_raw = row.get('Open' if execution_time == 'open' else 'Close')
                cover_reason = "PIT Membership Exit"

            # TIME STOP, next_open (#501, mirror of the long side)
            if pd.isna(cover_raw) and _ts_cfg is not None and _ts_cfg[1] == "next_open":
                if _sessions_held(symbol, spos, date) >= _ts_cfg[0]:
                    _ts_px = row.get('Open')
                    if pd.isna(_ts_px):
                        _ts_px = row.get('Close')
                    if pd.notna(_ts_px):
                        cover_raw, cover_reason = _ts_px, TIME_STOP_REASON

            # STOP-LOSS (short is stopped when the High trades up through the stop)
            if (pd.isna(cover_raw) and stop_config.get("type") != "none"
                    and pd.notna(spos.get('stop_loss_level'))):
                cur_high = row.get('High')
                # Pre-arm both-hit resolution (opt-in, mirror of the long side): while
                # not yet armed, a bar touching both the initial stop and the arm
                # target is resolved from finer sub-bars instead of assumed-stop.
                if (stop_config.get("type") == "trailing_atr" and _intrabar_on
                        and not spos.get('trail_armed', False) and spos.get('trail_target') is not None):
                    cur_low = row.get('Low')
                    _wbars = _intrabar.window_bars(intrabar_data.get(symbol), date,
                                                   next_trading_dates[symbol].get(date))
                    _decision, _fill = _prearm_decision(
                        cur_high, cur_low, spos['stop_loss_level'], spos['trail_target'],
                        _wbars, side="short", bar_open=row.get('Open'),
                        gap_mode=_stop_gap_mode(stop_config, spos))
                    if _decision == "stop":
                        cover_raw = _fill
                        cover_reason = _stop_exit_reason(stop_config, _fill, spos['stop_loss_level'], "short", spos)
                    # "arm" / "hold": leave cover_raw NaN — the trail-update below arms
                    # + seeds off THIS same bar's Low when the target was reached.
                elif pd.notna(cur_high) and cur_high >= spos['stop_loss_level']:
                    # Gap-through: a bar opening above the stop covers at the open (#425).
                    cover_raw = _coarse_stop_fill(
                        spos['stop_loss_level'], row.get('Open'),
                        "short", _stop_gap_mode(stop_config, spos))
                    cover_reason = f"Stop Loss ({_stop_type_label(stop_config, spos)})"
                    # See mirrored long-side comment: skip gap-refinement once the ATR
                    # trail has armed, matching the reference's exact-level trail fill.
                    if (_intrabar_on and symbol in intrabar_data
                            and not (stop_config.get("type") == "trailing_atr" and spos.get('trail_armed', False))):
                        _day_bars = _intrabar.window_bars(intrabar_data[symbol], date,
                                                          next_trading_dates[symbol].get(date))
                        _fill, _ = _intrabar.resolve_stop_fill(_day_bars, spos['stop_loss_level'], side="short")
                        if _fill is not None:
                            cover_raw = _fill
                    cover_reason = _stop_exit_reason(stop_config, cover_raw, spos['stop_loss_level'], "short", spos)

            # MAINTENANCE MARGIN / MARGIN CALL (futures short)
            if pd.isna(cover_raw):
                _mm_pct = CONFIG.get("maintenance_margin_pct", 0.0) or 0.0
                if _mm_pct > 0 and inst_c.margin_mode == _inst.INITIAL_MARGIN:
                    _mc_close = row.get('Close')
                    if pd.notna(_mc_close):
                        _unreal = _inst.unrealized_pnl(
                            inst_c, spos['shares'], spos['entry_price'], _mc_close, side="short")
                        _mc_notional = _inst.notional(inst_c, spos['shares'], spos['entry_price'])
                        if spos.get('margin', 0.0) + _unreal < _mc_notional * _mm_pct:
                            cover_raw = _mc_close
                            cover_reason = "Margin Call"

            # STRATEGY cover: any negative signal EXCEPT -2, which is the
            # short-entry value and, on a bar already short, means "hold". This
            # covered on -2 too, so a hold-state short ([-2, -2, -2, ...], e.g.
            # a short ORB) covered every bar: under "level" it churned a round
            # trip per bar, and under the "edge" default (#401) the re-entry is
            # refused, so the position went flat after ONE bar
            # (adversarial QA on #405).
            if pd.isna(cover_raw):
                sig_date = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
                if (pd.notna(sig_date) and sig_date in signals[symbol].index
                        and signals[symbol].loc[sig_date] < 0
                        and signals[symbol].loc[sig_date] != -2):
                    cover_raw = row.get('Open' if execution_time == 'open' else 'Close')
                    cover_reason = "Short Cover"

            # TIME STOP, close (#501, mirror of the long side)
            if pd.isna(cover_raw) and _ts_cfg is not None and _ts_cfg[1] == "close":
                if _sessions_held(symbol, spos, date) >= _ts_cfg[0] - 1 and pd.notna(row.get('Close')):
                    cover_raw, cover_reason = row.get('Close'), TIME_STOP_REASON

            # Not covering this bar → trail the short stop and move on.
            if pd.isna(cover_raw):
                if stop_config.get("type") == "atr" and pd.notna(spos.get('stop_loss_level')):
                    _cc, _ca = row.get('Close'), row.get('ATR_14')
                    if pd.notna(_cc) and pd.notna(_ca):
                        _ns = _inst.atr_stop_level(_cc, _ca, stop_config.get("multiplier", 3.0),
                                                   side="short", point_cap=stop_config.get("point_cap"))
                        spos['stop_loss_level'] = min(spos['stop_loss_level'], _ns)
                elif stop_config.get("type") == "trailing_atr":
                    _update_trailing_atr_stop(spos, portfolio_data[symbol], date, stop_config, side="short")
                continue

            # --- EXECUTE COVER ---
            cover_slip = _inst.apply_slippage(inst_c, cover_raw, "buy")
            # Market impact on the cover buy-back: fills HIGHER as size grows
            # (mirror of the long exit, sign-flipped for a buy). Summed with the
            # entry impact into VolumeImpact_bps so the short column is round-trip
            # like the long trade's (#312 QA).
            _cover_impact_bps = 0.0
            _cov_coeff = CONFIG.get('volume_impact_coeff', 0.0)
            if _cov_coeff > 0 and 'Volume' in portfolio_data[symbol].columns:
                _cov_adv = _daily_adv(portfolio_data[symbol]['Volume'], date, symbol)
                if pd.notna(_cov_adv) and _cov_adv > 0:
                    _cov_imp = _cov_coeff * np.sqrt(spos['shares'] / _cov_adv)
                    cover_slip = cover_slip * (1 + _cov_imp)
                    _cover_impact_bps = round(_cov_imp * 10000, 1)
            commission = _inst.commission(inst_c, spos['shares'])
            _gross = (spos['shares'] * (spos['entry_price'] - cover_slip)) * inst_c.point_value
            net_pnl = _gross - (2 * commission) - spos.get('total_borrow_cost', 0.0)
            _late_pre = _late_snap()   # #495
            cash += _gross - commission
            if inst_c.margin_mode == _inst.INITIAL_MARGIN:
                reserved_margin -= spos.get('margin', 0.0)
            reserved_short_collateral = max(reserved_short_collateral - spos.get('collateral', 0.0), 0.0)
            _late_note(_late_pre, "short", symbol, spos, cover_reason, date, cover_raw, cover_slip)
            trade_counter += 1
            # MAE/MFE for shorts: favorable = price drops, adverse = price rises
            short_trade_df = portfolio_data[symbol].loc[spos['entry_date']:date]
            if not short_trade_df.empty:
                _ep = spos['entry_price']
                short_mfe = (_ep - short_trade_df['Low'].min())  / _ep  # max drop = best case
                short_mae = (short_trade_df['High'].max() - _ep) / _ep  # max rise = worst case
            else:
                short_mfe, short_mae = 0.0, 0.0
            _s_ir = spos.get('initial_risk')
            _s_rm = (net_pnl / (_s_ir * spos['shares'] * inst_c.point_value)
                     if _s_ir and _s_ir > 0 and spos['shares'] > 0 else None)
            trade_log.append({
                'Symbol': symbol, 'Trade': f"Short {trade_counter}",
                'EntryDate': spos['entry_date'].isoformat(), 'EntryPrice': spos['entry_price'],
                'ExitDate': date.isoformat(), 'ExitPrice': cover_slip,
                'Profit': net_pnl, 'ProfitPct': net_pnl / spos['notional'] if spos['notional'] > 0 else 0,
                'Shares': spos['shares'], 'PosSizeMult': spos.get('size_mult', 1.0),
                'is_win': 1 if net_pnl > 0 else 0,
                'HoldDuration': _hold_duration_days(spos['entry_date'], date),
                'MAE_pct': short_mae, 'MFE_pct': short_mfe,
                'ExitReason': cover_reason,
                'InitialRisk': _s_ir if (_s_ir and _s_ir > 0) else 0.0,
                'RMultiple': _s_rm,
                'VolumeImpact_bps': round(spos.get('entry_impact_bps', 0.0) + _cover_impact_bps, 1),
            })
            trade_log[-1].update(spos.get('features', {}))
            short_exited.append(symbol)
            if _guard_same_bar and not _is_at_open_exit(cover_reason):
                _open_entry_blocked.add(symbol)
        for symbol in short_exited:
            del short_positions[symbol]

        # --- SHORT ENTRY (signal = -2, not already in any position) ---
        _priority = _priority_cfg
        _enter_today = _entry_symbols[-2].get(date, ())
        if _priority == "signal_date":
            def _short_sig_key(item):
                sym, _df = item
                if sym not in _enter_today:
                    return (1, "", sym)
                sd = prev_trading_dates[sym].get(date) if execution_time == "open" else date
                if _is_entry_bar(signals, _edge_masks, sym, sd, -2):
                    return (0, str(sd), sym)
                return (1, "", sym)
            _short_items = sorted(portfolio_data.items(), key=_short_sig_key)
        elif _priority == "score":
            _short_items = sorted(
                portfolio_data.items(),
                key=lambda it: _score_key(
                    it[0], prev_trading_dates[it[0]].get(date) if execution_time == "open" else date))
        elif _priority == "random_seed":
            # Seeded per bar from (seed, date, side): a different order every
            # bar, identical across runs with the same seed (#412). One RNG
            # built from the bare seed on every bar gave the SAME permutation
            # every day, i.e. a fixed arbitrary priority, not a random one.
            _rng_short = _random.Random(f"{CONFIG.get('entry_random_seed', 42)}|{date}|short")
            _short_items = sorted(portfolio_data.items(), key=lambda x: x[0])
            _rng_short.shuffle(_short_items)
        else:
            _short_items = sorted(portfolio_data.items(), key=lambda x: x[0])
        for symbol, df in _short_items:
            if symbol not in _enter_today:
                continue
            if symbol in positions or symbol in short_positions:
                if _cand_log_on:
                    _sdl = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
                    if _is_entry_bar(signals, _edge_masks, symbol, _sdl, -2):
                        _cand(symbol, "short", _sdl, False, "duplicate_symbol")
                continue
            sig_date = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
            _s_sig_here = _cand_log_on and _is_entry_bar(signals, _edge_masks, symbol, sig_date, -2)
            if symbol in _open_entry_blocked:
                if _s_sig_here:
                    _cand(symbol, "short", sig_date, False, "same_bar_reentry")
                continue
            if _is_delisted(symbol, date):
                continue
            if (not _pit_flag(symbol, date, '_pit_member', True)
                    or _pit_flag(symbol, date, '_pit_force_exit', False)):
                if _s_sig_here:
                    _cand(symbol, "short", sig_date, False, "pit")
                continue
            if _is_entry_bar(signals, _edge_masks, symbol, sig_date, -2):
                ep = df.loc[date].get('Open' if execution_time == 'open' else 'Close')
                if pd.isna(ep) or ep <= 0:
                    continue
                inst_se = instruments[symbol]

                # Short-side stop / target / trail init (mirror of the long entry block).
                # Stop sits ABOVE entry; target BELOW; ATR locked at the signal bar.
                _s_stop, _s_target, _s_atr, _s_trail_anchor = np.nan, None, None, None
                _s_gap_lvl = np.nan   # unguarded structural level for the #499 entry-gap check
                _sc_type = stop_config.get("type")
                if _sc_type in ('percentage', 'points'):
                    _s_stop = _inst.stop_level(inst_se, ep, stop_config, side="short")
                elif _sc_type == 'atr':
                    # Signal bar, not prev(fill bar). `sig_date` (L861) already
                    # carries the execution_time ternary -- the `signal_bar`
                    # branch below uses it and says so. Sites 6 and 7 of the
                    # #310 class; the long-path fix missed them because the
                    # short block names the fill bar `date`, not
                    # `entry_exec_date`.
                    _dbe = sig_date
                    if pd.notna(_dbe) and _dbe in df.index:
                        _ab, _cb = df.loc[_dbe].get('ATR_14'), df.loc[_dbe].get('Close')
                        if pd.notna(_ab) and pd.notna(_cb):
                            _s_stop = _inst.atr_stop_level(_cb, _ab, stop_config.get("multiplier", 3.0),
                                                           side="short", point_cap=stop_config.get("point_cap"))
                            _s_gap_lvl = _s_stop
                elif _sc_type == 'signal_bar':
                    # Mirror of the long-side branch: stop ABOVE the signal bar's high.
                    # `sig_date` is already the true signal bar for both execution_time modes.
                    _sb_date = _walk_back(prev_trading_dates[symbol], sig_date,
                                          stop_config.get("bars_back", 0))
                    if pd.notna(_sb_date) and _sb_date in df.index:
                        _sb = df.loc[_sb_date]
                        _lvl = _inst.signal_bar_stop_level(
                            _sb.get('High'), _sb.get('Low'),
                            stop_config.get("buffer", 0.0), side="short")
                        # Protective-side guard (mirror of the long branch): only arm the
                        # stop if it sits ABOVE the short fill `ep`. A next-open that gaps
                        # UP through the signal-bar high leaves the level below entry — not
                        # a stop; unguarded it covers next bar in the trade's FAVOR.
                        if _lvl is not None:
                            _s_gap_lvl = _lvl
                        if _lvl is not None and _lvl > ep:
                            _s_stop = _lvl
                elif _sc_type == 'signal_column':
                    # #548: the strategy's level, above the signal-bar Close.
                    # Same protective-side guard as signal_bar above.
                    _lvl = _signal_column_level(symbol, df, sig_date, side="short")
                    if pd.notna(_lvl):
                        _s_gap_lvl = _lvl
                        if _lvl > ep:
                            _s_stop = _lvl
                elif _sc_type == 'trailing_atr':
                    # Signal bar -- as above. This is the LOCKED ATR, fixed for
                    # the whole trade, so stop/target/trail all inherited the
                    # wrong bar under execution_time="close".
                    _dbe = sig_date
                    _ab = df.loc[_dbe].get('ATR_14') if (pd.notna(_dbe) and _dbe in df.index) else np.nan
                    if pd.notna(_ab):
                        _s_atr = float(_ab)
                        _sm = stop_config.get("stop_mult", 1.0)
                        _eff = _s_atr * _sm
                        _pc = stop_config.get("point_cap")
                        if _pc is not None and _pc > 0:
                            _eff = min(_eff, _pc)
                        # Anchor: both arms use the RAW pre-slippage `ep`. After
                        # #312 the equity short fill is slipped below `ep`, so this
                        # no longer matches the long-side #238 convention (equity
                        # stops anchor to the slipped fill). Aligning the equity
                        # short stop anchor to the fill is tracked as #332; kept raw
                        # here to avoid re-baselining stop-bearing short scenarios in
                        # this PR. Futures (INITIAL_MARGIN) correctly use raw `ep`.
                        _s_trail_anchor = ep
                        _s_stop = _s_trail_anchor + _eff
                        _t1 = stop_config.get("t1_mult", 0.0)
                        if _sm > 0 and _t1 > 0:
                            _s_target = _s_trail_anchor - _eff * (_t1 / _sm)
                # Entry-day gap through the initial stop (#499, mirror of the long side).
                _s_gap_exit_now = False
                if (pd.notna(_s_gap_lvl) and ep >= _s_gap_lvl
                        and _entry_gap_mode() != "ignore"):
                    if _entry_gap_mode() == "skip":
                        _sizing_diag.record("skipped_gap_below_stop", symbol)
                        _cand(symbol, "short", sig_date, False, "gap_below_stop")
                        continue
                    _s_gap_exit_now = True
                # signal_column (#548): no usable strategy stop -> no trade,
                # whatever the sizing method (a gapped entry under
                # exit_at_open is taken and stopped at the fill, as #499 does).
                if (_sc_type == 'signal_column' and pd.isna(_s_stop)
                        and not _s_gap_exit_now):
                    _reject_signal_column_entry(symbol, "short", sig_date, df)
                    continue
                # #550: risk is measured from the fill the short records, not the
                # raw `ep`. The stop LEVEL stays anchored where it was set above;
                # only the sizing/InitialRisk distance moves to the slipped fill.
                # The guard stays on the RAW `ep`, so which entries are taken is
                # unchanged: a stop at or below `ep` (gapped through, under
                # "ignore"/"exit_at_open") still yields no distance, even when
                # the lower slipped fill sits under it. `_s_stop > ep` implies
                # `_s_stop > _s_entry_fill`, so the distance is always positive.
                _s_entry_fill = _inst.apply_slippage(inst_se, ep, "sell")
                _s_ir = (float(_s_stop - _s_entry_fill)
                         if (pd.notna(_s_stop) and _s_stop > ep) else None)

                # --- CAPTURE FEATURES AT ENTRY (mirror of the long entry block) ---
                # Read from the SIGNAL bar (sig_date), not the fill bar (issue
                # #310): under execution_time="open" the fill bar's same-day
                # close/volume were not known when the short was decided.
                _s_features = {}
                try:
                    _s_features['entry_RSI_14'] = df.loc[sig_date, 'RSI_14']
                    _s_features['entry_ATR_14_pct'] = df.loc[sig_date, 'ATR_14_pct']
                    _s_features['entry_SMA200_dist_pct'] = df.loc[sig_date, 'SMA200_dist_pct']
                    _s_features['entry_Volume_Spike'] = df.loc[sig_date, 'Volume_Spike']
                except KeyError:
                    pass
                # Per-frame guards (see the long-entry block, issue #310).
                if spy_df is not None:
                    try:
                        _s_features['entry_SPY_RSI_14'] = spy_df.loc[sig_date, 'RSI_14']
                        _s_features['entry_SPY_SMA200_dist_pct'] = spy_df.loc[sig_date, 'SMA200_dist_pct']
                    except KeyError:
                        pass
                if vix_df is not None:
                    try:
                        _s_features['entry_VIX_Close'] = vix_df.loc[sig_date, 'Close']
                    except KeyError:
                        pass
                if tnx_df is not None:
                    try:
                        _s_features['entry_TNX_Close'] = tnx_df.loc[sig_date, 'Close']
                    except KeyError:
                        pass

                # --- SHORT-SIDE SIZING INPUTS (#386) ---
                # Resolved once, above the margin_mode split, so both legs read
                # the same values. `_s_ir` (initial risk in POINTS) is already
                # computed above: unlike the long path, the short path sets its
                # stop BEFORE sizing, which is why it is handed the REALISED
                # distance rather than predicting one. See #391.
                _s_eq_sizing_method = CONFIG.get('position_sizing_method', 'fixed')
                # #550: the two risk-BUDGETED methods size from the fill-based
                # `_s_ir`. risk_parity keeps the raw-open distance it had, so
                # its long/short legs stay matched until #381-D unifies the long
                # leg's fraction; only its InitialRisk moves to the fill basis.
                _s_budgeted = _s_eq_sizing_method in ("fixed_risk", "risk_pct_capped")
                _s_size_ir = (_s_ir if _s_budgeted else
                              (float(_s_stop - ep) if (pd.notna(_s_stop) and _s_stop > ep)
                               else None))
                df_se = portfolio_data[symbol]
                _s_sizing_kwargs_base = {
                    "diagnostics": _sizing_diag, "diagnostic_symbol": symbol,
                    "stop_type": stop_config.get("type", "none"),
                    "stop_distance_points": _s_size_ir,
                    "point_value": inst_se.point_value,
                    "margined": inst_se.margin_mode == _inst.INITIAL_MARGIN,
                }
                # As-traded whole units at the fill (#509), as on the long leg.
                _s_scale = (_entry_scale(symbol, df_se, sig_date, date)
                            if _whole_units(inst_se, _s_eq_sizing_method) else None)
                _s_flag_adj = (_s_scale is None and split_events is not None
                               and _splits_apply(inst_se))
                if _s_eq_sizing_method == "fixed_risk":
                    _s_sizing_kwargs_base["unit_scale"] = _s_scale
                    _s_sizing_kwargs_base["flag_adjusted_scale"] = _s_flag_adj
                # kelly's inputs, from the same builder the long path uses. The
                # method was DISPATCHED on both short legs but never SUPPLIED,
                # so it degraded to fixed allocation on every short past ten
                # trades -- dispatching a method is not the same as feeding it.
                if _s_eq_sizing_method == "kelly":
                    _s_sizing_kwargs_base.update(_kelly_stats(trade_log, kelly_completed_count))
                # EQUITY short portfolio-heat risk fraction, by the LONG path's
                # rule so the gate admits the same position in either
                # direction: the real stop fraction for the two methods whose
                # long sizing carries stop_distance_pct (risk_parity with a
                # resolvable stop, risk_pct_capped), the target_risk_per_trade
                # proxy otherwise. Before this the equity short always used the
                # proxy (adversarial QA on #392: risk_parity 5% stop, 0.3% heat
                # cap -> LONG rejected, SHORT admitted 80 shares).
                #
                # Futures shorts use their real stop risk (#331), and #467
                # now applies real protective-stop risk to futures longs too.
                # This equity-specific fraction does not control either
                # futures gate.
                _s_heat_frac = (
                    (_s_ir / _s_entry_fill if _s_budgeted else _s_size_ir / ep)
                    if (_s_eq_sizing_method in ("risk_parity", "risk_pct_capped")
                        and _s_size_ir and _s_size_ir > 0 and _s_entry_fill > 0)
                    else CONFIG.get("target_risk_per_trade", 0.02))
                # NOTE: no `stop_distance_pct` here. It would be DEAD --
                # `_risk_parity` prefers `stop_distance_points` when both are
                # given (#384), and the condition under which a fraction could
                # be derived (`_s_ir > 0`) is exactly the condition under which
                # points is usable, so the fraction could never be read. The
                # first draft set it anyway; deleting it moved nothing, which is
                # how I found out. Kept as a note because the long path DOES
                # need its fraction, and the asymmetry looks like an omission.
                # Per-signal size multiplier, resolved exactly as the long path
                # does (search `_size_mult = 1.0` in the long entry block) -- same
                # key, same NaN/<=0 guard.
                _s_size_mult = 1.0
                if size_mults is not None and symbol in size_mults:
                    _sm_s = size_mults[symbol].get(sig_date, np.nan)
                    if pd.notna(_sm_s) and _sm_s > 0:
                        _s_size_mult = float(_sm_s)

                if inst_se.margin_mode == _inst.INITIAL_MARGIN:
                    # Futures short: integer contracts, reserve initial margin, pay commission.
                    # Short-sale fill is unfavourable (lower), mirroring the long-side "buy"
                    # slippage above. `ep` stays the RAW anchor for the stop/target levels
                    # already computed from it (_s_stop/_s_target); this slipped price is
                    # only the realized fill used for margin/notional/P&L accounting.
                    # `_s_entry_fill` is computed above, before `_s_ir` (#550).
                    _free = cash - reserved_margin - _late_held("F")   # #495
                    _s_sizing_method = _s_eq_sizing_method
                    # ALL SIX methods, not the two-name list this used to
                    # carry. The comment here said "same two methods the long
                    # path dispatches" -- true when #384 wrote it, and false
                    # by the end of that same PR, because #384 is what made
                    # the long path unconditional. So the long leg called
                    # this for six and the short leg for two, and
                    # vol_parity / risk_parity / kelly fell to a
                    # fixed-fractional-over-margin branch (now removed).
                    #
                    # The short leg was INERT, not merely different --
                    # sweeping the axis each method keys off (MES):
                    #
                    #   vol_parity, ATR swept      risk_parity, stop swept
                    #    ATR  LONG  SHORT           stop  LONG  SHORT
                    #     1%   197     19             2%   198     19
                    #     2%   198     19             5%    79     19
                    #     4%   100     19            10%    39     19
                    #     8%    50     19            20%    19     19  <- agree
                    #
                    # The long leg tracks its input; the short was pinned at
                    # the 10% allocation. And at a 20% stop the two coincide
                    # exactly, so a comparative test that happened to pick
                    # that distance passes on the bug.
                    #
                    # kelly looked like it agreed on both legs, but only by
                    # DEGRADING: the short legs never supplied win_rate /
                    # avg_win / avg_loss, so past ten trades the long sized
                    # off the record and the short stayed at the fixed
                    # fallback. Both short legs now read _kelly_stats(),
                    # carried in _s_sizing_kwargs_base.
                    #
                    # (@shardul0701 on #392, who also traced the coverage gap
                    # to his own narrowing of the #372 banner: it was scoped
                    # to `margin_mode != INITIAL_MARGIN` on evidence from
                    # `fixed_contracts`, one of the two methods that DID
                    # work here -- so futures were excluded from the only
                    # surface naming the gap.)
                    #
                    # _s_ir (initial risk in POINTS) is computed above,
                    # before this dispatch -- unlike the long path, the short
                    # path sets its stop before sizing. See #391.
                    _s_sizing_info = {}
                    shares = calculate_position_size(
                        method=_s_sizing_method,
                        equity=total_equity,
                        price=_s_entry_fill,
                        symbol_data=portfolio_data[symbol].loc[
                            :(sig_date if pd.notna(sig_date) else date)],
                        config=CONFIG,
                        allocation_pct=allocation_pct,
                        stop_distance_points=_s_size_ir,
                        point_value=inst_se.point_value,
                        # Always True here -- this block is inside the
                        # INITIAL_MARGIN branch -- but written as the
                        # expression rather than the literal so it stays
                        # correct when #386 routes equity shorts through
                        # the same call. A hardcoded True would silently
                        # apply the contract cap to equities at that point.
                        margined=(inst_se.margin_mode
                                  == _inst.INITIAL_MARGIN),
                        sizing_info=_s_sizing_info,
                        **{k: v for k, v in _s_sizing_kwargs_base.items()
                           if k in ("win_rate", "avg_win", "avg_loss", "diagnostics",
                                    "diagnostic_symbol", "stop_type")},
                    )
                    # size_mults on the FUTURES short leg too (#386), at the
                    # same point the long leg applies it: on the raw sized
                    # answer, BEFORE unit conversion, the free-margin clamp and
                    # the single round_units. The first version multiplied after
                    # clamping and rounding, so floor(floor(x)*m) < floor(x*m)
                    # and min(x, cap)*m < min(x*m, cap): vol_parity at mult 0.6
                    # sized LONG 2 / SHORT 1 contracts (adversarial QA on #392).
                    shares = shares * _s_size_mult

                    # Unit-vs-dollar conversion, mirroring the long path's gate.
                    # risk_pct_capped, fixed_contracts and fixed_risk answer in
                    # CONTRACTS and skip it; vol_parity / risk_parity (when they
                    # sized off their risk budget) convert by point_value; fixed
                    # and kelly answer in dollars and size off
                    # margin capacity rather than full notional -- dividing the
                    # target dollar amount by point_value treats it as unlevered
                    # notional, which for a leveraged contract eventually floors
                    # to 0 forever as price appreciates.
                    _s_per_contract_margin = _inst.margin_required(inst_se, 1, ep)
                    # vol_parity / risk_parity are risk budgets, not dollar
                    # allocations: convert by point_value (see the long leg).
                    if (_s_sizing_method in _RISK_BUDGET_SIZING_METHODS
                            and _s_sizing_info.get("risk_budget")):
                        shares = shares / inst_se.point_value
                    elif _s_sizing_method not in ("risk_pct_capped",
                                                  "fixed_contracts", "fixed_risk"):
                        shares = ((shares * _s_entry_fill)
                                  / _s_per_contract_margin
                                  if _s_per_contract_margin > 0 else 0.0)

                    # Portfolio-heat gate (#324 QA / issue #331), BEFORE the
                    # free-margin clamp and round_units, where the long leg
                    # checks it -- gating the clamped count instead admitted a
                    # short whose unclamped size the long rejected (vol_parity,
                    # ATR 0.2: LONG None / SHORT 2000 even at heat 1.0;
                    # adversarial QA round 2 on #392). Risk is the REAL stop
                    # risk when the stop is known, as #331 chose: futures set
                    # their stop before sizing, and the target_risk proxy
                    # understates it (two 5%-stop MES shorts = 10% real risk were
                    # both admitted under a 6% cap when the proxy was used).
                    def _fs_risk(n):
                        if pd.notna(_s_stop) and _s_stop > _s_entry_fill:
                            return (_s_stop - _s_entry_fill) * inst_se.point_value * n
                        return (_inst.notional(inst_se, n, _s_entry_fill)
                                * CONFIG.get("target_risk_per_trade", 0.02))
                    if not check_portfolio_heat({**positions, **short_positions, **_late_heat},
                                                _fs_risk(shares), total_equity,
                                                CONFIG.get("max_portfolio_heat", 1.0)):
                        _sizing_diag.record("rejected_by_heat", symbol)
                        _cand(symbol, "short", sig_date, False, "heat")
                        continue

                    # Same contract-volume cap and prior-bar ADV timing as longs.
                    _s_max_pct_adv = CONFIG.get('max_pct_adv') or 0
                    if _s_max_pct_adv > 0 and 'Volume' in df_se.columns:
                        _s_adv = _daily_adv(df_se['Volume'], date, symbol)
                        if pd.notna(_s_adv) and _s_adv > 0:
                            if _s_adv * _s_max_pct_adv < shares:
                                _sizing_diag.record("clamped_by_adv", symbol)
                            shares = min(shares, _s_adv * _s_max_pct_adv)

                    # A short sale fills lower. Stops stay anchored to the raw
                    # signal/fill price, so impact increases actual stop risk.

                    # Free-margin and commission clamp, followed by
                    # impact-aware futures short sizing. Keep the requested
                    # count after the ADV cap so the final cash diagnostic is
                    # recorded exactly once and only when cash reduced it.
                    _s_requested_shares = _inst.round_units(inst_se, shares)
                    _s_free = cash - reserved_margin - _late_held("F")
                    _s_base_fill = _s_entry_fill
                    _s_impact_coeff = CONFIG.get('volume_impact_coeff', 0.0)
                    # Resolve ADV independently for this symbol. In particular,
                    # a symbol without Volume must not inherit another symbol's
                    # ADV from a previous iteration.
                    _s_adv = (
                        _daily_adv(df_se['Volume'], date, symbol)
                        if 'Volume' in df_se.columns else np.nan
                    )

                    # Start with the largest pre-impact count whose margin and
                    # commission fit. The impact-aware pass below can then
                    # reduce it or recover contracts at their own impacted fill.
                    _s_per = (
                        _inst.margin_required(inst_se, 1, _s_base_fill)
                        + _inst.commission(inst_se, 1)
                    )
                    if _s_per > 0:
                        shares = min(
                            _s_requested_shares,
                            _inst.round_units(inst_se, _s_free / _s_per),
                        )
                    else:
                        shares = _s_requested_shares
                    shares = _inst.round_units(inst_se, shares)

                    _s_entry_impact_bps = 0.0
                    _s_impact_add = 0.0
                    _s_margin = 0.0
                    commission = 0.0

                    if (_s_impact_coeff > 0
                            and pd.notna(_s_adv)
                            and _s_adv > 0):
                        # First reduce the starting count until it is affordable
                        # at its own impacted fill.
                        while shares >= 1:
                            _candidate_impact = (
                                _s_impact_coeff * np.sqrt(shares / _s_adv)
                            )
                            _candidate_fill = (
                                _s_base_fill * (1 - _candidate_impact)
                            )
                            _candidate_margin = _inst.margin_required(
                                inst_se, shares, _candidate_fill
                            )
                            _candidate_commission = _inst.commission(
                                inst_se, shares
                            )
                            if (np.isfinite(_candidate_fill)
                                    and _candidate_fill > 0
                                    and _candidate_margin + _candidate_commission
                                    <= _s_free):
                                break

                            if inst_se.integer_units:
                                shares -= 1
                            else:
                                if not np.isfinite(_candidate_fill) or _candidate_fill <= 0:
                                    shares = 0
                                    break

                                _fit_cost = (
                                    _inst.margin_required(
                                        inst_se, 1, _candidate_fill
                                    )
                                    + _inst.commission(inst_se, 1)
                                )
                                if not np.isfinite(_fit_cost) or _fit_cost <= 0:
                                    shares = 0
                                    break

                                _fit = _s_free / _fit_cost
                                shares = min(
                                    np.nextafter(shares, 0.0),
                                    max(shares - 1, _fit),
                                )

                        if shares > 0:
                            _s_impact_add = (
                                _s_impact_coeff * np.sqrt(shares / _s_adv)
                            )
                            _s_entry_fill = (
                                _s_base_fill * (1 - _s_impact_add)
                            )
                            _s_margin = _inst.margin_required(
                                inst_se, shares, _s_entry_fill
                            )
                            commission = _inst.commission(inst_se, shares)
                        else:
                            shares = 0
                            _s_entry_fill = _s_base_fill
                            _s_margin = 0.0
                            commission = 0.0
                        if inst_se.integer_units:
                            # Integer instruments: recover one contract at a time.
                            while shares < _s_requested_shares:
                                _next_shares = min(
                                    shares + 1, _s_requested_shares
                                )
                                if _next_shares <= shares:
                                    break

                                _next_impact = (
                                    _s_impact_coeff
                                    * np.sqrt(_next_shares / _s_adv)
                                )
                                _next_fill = (
                                    _s_base_fill * (1 - _next_impact)
                                )
                                if (
                                    not np.isfinite(_next_fill)
                                    or _next_fill <= 0
                                ):
                                    break

                                _next_margin = _inst.margin_required(
                                    inst_se, _next_shares, _next_fill
                                )
                                _next_commission = _inst.commission(
                                    inst_se, _next_shares
                                )

                                if _next_margin <= _s_margin:
                                    break
                                if (
                                    _next_margin + _next_commission
                                    > _s_free
                                ):
                                    break

                                shares = _next_shares
                                _s_entry_fill = _next_fill
                                _s_margin = _next_margin
                                commission = _next_commission
                                _s_impact_add = _next_impact

                        else:
                            # Fractional instruments: search for the largest
                            # affordable quantity without rounding to whole units.
                            _low = shares
                            _high = _s_requested_shares

                            for _ in range(60):
                                _mid = (_low + _high) / 2.0
                                if _mid <= _low:
                                    break

                                _mid_impact = (
                                    _s_impact_coeff
                                    * np.sqrt(_mid / _s_adv)
                                )
                                _mid_fill = (
                                    _s_base_fill * (1 - _mid_impact)
                                )

                                if (
                                    not np.isfinite(_mid_fill)
                                    or _mid_fill <= 0
                                ):
                                    _high = _mid
                                    continue

                                _mid_margin = _inst.margin_required(
                                    inst_se, _mid, _mid_fill
                                )
                                _mid_commission = _inst.commission(
                                    inst_se, _mid
                                )

                                if (
                                    _mid_margin > _s_margin
                                    and _mid_margin + _mid_commission
                                    <= _s_free
                                ):
                                    _low = _mid
                                else:
                                    _high = _mid

                            if _low > shares:
                                shares = _low
                                _s_impact_add = (
                                    _s_impact_coeff
                                    * np.sqrt(shares / _s_adv)
                                )
                                _s_entry_fill = (
                                    _s_base_fill * (1 - _s_impact_add)
                                )
                                _s_margin = _inst.margin_required(
                                    inst_se, shares, _s_entry_fill
                                )
                                commission = _inst.commission(
                                    inst_se, shares
                                )

                        if shares > 0:
                            _s_entry_impact_bps = round(
                                _s_impact_add * 10000, 1
                            )
                        else:
                            _s_entry_fill = _s_base_fill
                    else:
                        if shares > 0:
                            _s_margin = _inst.margin_required(
                                inst_se, shares, _s_base_fill
                            )
                            commission = _inst.commission(inst_se, shares)

                    # One diagnostic for the final outcome, not one per clamp
                    # or decrement. The requested count is already ADV-limited.
                    if shares < _s_requested_shares:
                        _sizing_diag.record("clamped_by_cash", symbol)

                    # Shorts must meet the same one-unit minimum as longs.
                    # Preserve zero_size when the original request was below 1.
                    if shares < 1:
                        _cand(
                            symbol,
                            "short",
                            sig_date,
                            False,
                            (
                                "zero_size"
                                if _s_requested_shares < 1
                                else "cash"
                            ),
                        )
                        continue

                    # Recalculate the impact-adjusted fill and affordability
                    # after every quantity adjustment.
                    while shares >= 1:
                        if (
                            _s_impact_coeff > 0
                            and pd.notna(_s_adv)
                            and _s_adv > 0
                        ):
                            _s_impact_add = (
                                _s_impact_coeff * np.sqrt(shares / _s_adv)
                            )
                            _s_entry_fill = (
                                _s_base_fill * (1 - _s_impact_add)
                            )
                        else:
                            _s_impact_add = 0.0
                            _s_entry_fill = _s_base_fill

                        if (
                            not np.isfinite(_s_entry_fill)
                            or _s_entry_fill <= 0
                        ):
                            shares = 0
                            break

                        _s_margin = _inst.margin_required(
                            inst_se, shares, _s_entry_fill
                        )
                        commission = _inst.commission(inst_se, shares)

                        if _s_margin + commission <= _s_free:
                            break

                        # Step down one contract for integer instruments.
                        # For fractional instruments, use the immediately
                        # smaller representable quantity.
                        if inst_se.integer_units:
                            shares -= 1
                        else:
                            shares = np.nextafter(shares, 0.0)

                    if shares < 1:
                        _cand(symbol, "short", sig_date, False, "cash")
                        continue

                    # Register margin from the FINAL quantity and its own
                    # impact-adjusted fill for later buying-power gates (#317).
                    _s_margin = _inst.margin_required(
                        inst_se, shares, _s_entry_fill
                    )
                    commission = _inst.commission(inst_se, shares)

                    if _s_margin + commission > _s_free:
                        _cand(symbol, "short", sig_date, False, "cash")
                        continue

                    _s_entry_impact_bps = round(
                        _s_impact_add * 10000, 1
                    )
                    _fs_new_risk = _fs_risk(shares)
                    if not check_portfolio_heat({**positions, **short_positions, **_late_heat},
                                                _fs_new_risk, total_equity,
                                                CONFIG.get("max_portfolio_heat", 1.0)):
                        _sizing_diag.record("rejected_by_heat", symbol)
                        continue
                    # Include the newly applied impact in the realized R basis.
                    _s_final_ir = (_s_stop - _s_entry_fill
                                   if _s_impact_add > 0 and pd.notna(_s_stop)
                                   and _s_stop > _s_entry_fill else _s_ir)
                    _s_bar_risk = (shares * inst_se.point_value * (_s_stop - _s_entry_fill)
                                   if pd.notna(_s_stop) and _s_stop > _s_entry_fill else _fs_new_risk)
                    _blr = _bar_limit_reason(_s_bar_risk, total_equity)
                    if _blr is not None:
                        _cand(symbol, "short", sig_date, False, _blr)
                        continue
                    _bar_admit(_s_bar_risk, "short")
                    _cand(symbol, "short", sig_date, True, shares=shares, fill=_s_entry_fill)
                    reserved_margin += _s_margin
                    cash -= commission
                    short_positions[symbol] = {
                        'entry_date': date, 'entry_price': _s_entry_fill, 'raw_entry_price': ep,
                        'shares': shares, 'notional': _inst.notional(inst_se, shares, _s_entry_fill),
                        'total_borrow_cost': 0.0, 'margin': _s_margin,
                        'stop_loss_level': _s_stop, 'initial_stop_loss_level': _s_stop,
                        'trail_target': _s_target, 'atr_locked': _s_atr,
                        'trail_anchor': _s_trail_anchor,
                        'trail_armed': False, 'initial_risk': _s_final_ir, 'features': _s_features,
                        'entry_impact_bps': _s_entry_impact_bps,
                        'risk': _fs_new_risk,  # registered for the portfolio-heat pot (#324 QA)
                        'size_mult': _s_size_mult,
                    }
                else:
                    # Equity cash_full short. Mirror the long entry's four cost
                    # mechanics (issue #312), none of which the short path used
                    # before — so every equity short was overstated by one side
                    # of slippage, unbounded vs ADV, paid no market impact, and
                    # ignored the portfolio-heat budget.
                    #
                    # `ep` stays the RAW anchor for the stop/target levels already
                    # computed from it above; the slipped/impacted price is only
                    # the realized fill used for notional / P&L accounting.
                    # `_s_entry_fill` is computed above, before `_s_ir` (#550).
                    # Equity buying power is cash net of existing short collateral.
                    # The configured method chooses units below; the final clamp
                    # accounts for this entry's collateral and commission.
                    _s_bp = cash - reserved_short_collateral - _late_held("E")   # #495
                    if _s_bp <= 1e-9 * max(total_equity, 1.0):
                        _sizing_diag.record("clamped_by_cash", symbol)
                        _cand(symbol, "short", sig_date, False, "cash")
                        continue

                    # #386: honour position_sizing_method here. This branch
                    # hardcoded `alloc / fill` -- fixed-fractional -- so
                    # `calculate_position_size` had exactly one production call
                    # site (the long path) and the two knobs INVERTED by
                    # direction:
                    #
                    #     long :  allocation_per_trade INERT, method LIVE
                    #     short:  allocation_per_trade LIVE,  method INERT
                    #
                    # Measured at $100k / $100 / 5% stop, every non-default
                    # method collapsed to 0.10 x 100,000 on the short leg:
                    #
                    #     method             long      short
                    #     fixed             99.95     100.05   <- control, agrees
                    #     fixed_contracts    3.00     100.05   <- 33x
                    #     risk_pct_capped   20.00     100.05
                    #     vol_parity       999.48     100.05
                    #     risk_parity      399.80     100.05
                    #
                    # `fixed` matching to the tick (the 0.10 is slippage sign)
                    # is what shows the harness is symmetric by direction and
                    # only the non-default methods diverged.
                    _s_sizing_kwargs = dict(_s_sizing_kwargs_base)
                    if _s_eq_sizing_method == "fixed_risk":
                        _s_sizing_kwargs["stop_distance_points"] = _s_ir
                    shares = calculate_position_size(
                        method=_s_eq_sizing_method,
                        equity=total_equity,
                        price=_s_entry_fill,
                        # Signal bar, not the fill bar -- same look-ahead rule as
                        # the long path (#324 review).
                        symbol_data=df_se.loc[
                            :(sig_date if pd.notna(sig_date) else date)],
                        config=CONFIG,
                        allocation_pct=allocation_pct,
                        **_s_sizing_kwargs,
                    )
                    _s_sized_zero = not (shares > 0)   # the sizer itself declined (#500 log)

                    # size_mults, which this leg also dropped. It is a public
                    # parameter of run_portfolio_simulation and the long path
                    # honours it at three sites; the short path honoured it at
                    # none, so a 0.5x band scaled one leg of a long/short book
                    # and not the other. Nothing in-repo passes it, so no test
                    # caught it -- latent through main.py, live for anything
                    # sizing off an ML probability band. Fixed here rather than
                    # warned about, since a banner keyed on size_mults would
                    # have to fire on `fixed` sizing (the default).
                    shares = shares * _s_size_mult

                    # Unit-count methods answer in contracts/shares already, so
                    # they skip the point_value conversion -- the same gate the
                    # long path carries (#384). Equities have point_value 1.0 so
                    # this is identity today; it is here so the branch stays
                    # correct if a non-unit-value CASH_FULL instrument appears.
                    if (_s_eq_sizing_method not in
                            ("risk_pct_capped", "fixed_contracts", "fixed_risk")
                            and inst_se.point_value != 1.0):
                        shares = shares / inst_se.point_value

                    # Portfolio heat gate (mirror of the long path), with the
                    # long path's risk fraction (_s_heat_frac above), at the
                    # long's position: BEFORE the cash clamp and ADV cap. It sat
                    # after the cash clamp, so a method sizing past cash had its
                    # long rejected on the unclamped count and its short admitted
                    # on the clamped one (vol_parity: LONG None / SHORT 1000;
                    # adversarial QA round 2 on #392). The pre-clamp
                    # over-statement is tracked for both legs as #317.
                    _s_stop_dist = _s_heat_frac
                    _s_new_risk = _inst.notional(inst_se, shares, _s_entry_fill) * _s_stop_dist
                    _s_max_heat = CONFIG.get("max_portfolio_heat", 1.0)
                    # Gate against BOTH open longs and open shorts, and register
                    # this short's own risk below so subsequent entries see it —
                    # otherwise a shorts-only book never accumulates heat (#312 QA).
                    if not check_portfolio_heat({**positions, **short_positions, **_late_heat},
                                                _s_new_risk, total_equity, _s_max_heat):
                        _sizing_diag.record("rejected_by_heat", symbol)
                        _cand(symbol, "short", sig_date, False, "heat")
                        continue

                    # Clamp the desired units to free buying power, including
                    # entry commission. Keep this after the heat check, like
                    # the long leg's affordability clamp.
                    # A positive requirement reserves a fraction of notional;
                    # zero retains the legacy per-entry full-cash clamp. Per-unit
                    # notional carries point_value (== fill at pv 1, #528).
                    _s_budget_price = _inst.notional(inst_se, 1.0, _s_entry_fill) * (
                        _short_margin_req if _short_margin_req > 0 else 1.0)
                    _s_unit_budget = _s_budget_price + _inst.commission(inst_se, 1.0)
                    if _s_unit_budget <= 0:
                        _cand(symbol, "short", sig_date, False, "cash")
                        continue
                    if _s_bp / _s_unit_budget < shares:
                        _sizing_diag.record("clamped_by_cash", symbol)
                    # #507: a clamped count keeps the method's unit rule
                    # (whole shares under fixed_risk), as on the long leg.
                    _s_whole = _whole_units(inst_se, _s_eq_sizing_method)
                    _s_cash_whole = False   # cash bound under the whole-unit rule
                    if _s_bp / _s_unit_budget < shares:
                        shares = _clamp_units(_s_bp / _s_unit_budget, _s_whole, _s_scale)
                        _s_cash_whole = _s_whole
                        if _s_whole and _s_flag_adj and _s_bp > 0 and shares <= 0:
                            _sizing_diag.record("zero_size_adjusted_scale", symbol)
                    while (shares > 0 and shares * _s_budget_price
                           + _inst.commission(inst_se, shares) > _s_bp):
                        shares = ((shares - _unit_step(_s_scale)) if _s_whole
                                  else float(np.nextafter(shares, 0.0)))
                    if shares <= 0:
                        _cand(symbol, "short", sig_date, False,
                              "zero_size" if _s_sized_zero else "cash")
                        continue


                    # ADV liquidity cap (mirror of the long path).
                    _s_max_pct_adv = CONFIG.get('max_pct_adv') or 0
                    if _s_max_pct_adv > 0 and 'Volume' in df.columns:
                        _s_adv20 = _daily_adv(df['Volume'], date, symbol)
                        if pd.notna(_s_adv20) and _s_adv20 > 0:
                            _s_max_shares = _s_adv20 * _s_max_pct_adv
                            if _s_max_shares <= 0:
                                _cand(symbol, "short", sig_date, False, "adv")
                                continue
                            if _s_max_shares < shares:
                                _sizing_diag.record("clamped_by_adv", symbol)
                                # #507 review: keep a cash-bound whole-unit
                                # count whole through the ADV cut; 0 whole
                                # units is an ADV refusal (mirror of long).
                                if _s_cash_whole:
                                    _s_max_shares = _clamp_units(_s_max_shares, True, _s_scale)
                                    if _s_max_shares <= 0:
                                        _cand(symbol, "short", sig_date, False, "adv")
                                        continue
                            shares = min(shares, _s_max_shares)

                    # Market impact: a short SALE fills LOWER as size grows
                    # (mirror of the long buy, sign-flipped).
                    _s_entry_impact_bps = 0.0
                    _s_impact_coeff = CONFIG.get('volume_impact_coeff', 0.0)
                    if _s_impact_coeff > 0 and 'Volume' in df.columns:
                        _s_adv_imp = _daily_adv(df['Volume'], date, symbol)
                        if pd.notna(_s_adv_imp) and _s_adv_imp > 0:
                            _s_order_pct = shares / _s_adv_imp
                            _s_impact_add = _s_impact_coeff * np.sqrt(_s_order_pct)
                            _s_entry_fill = _s_entry_fill * (1 - _s_impact_add)
                            _s_entry_impact_bps = round(_s_impact_add * 10000, 1)
                            # Impact moves the fill away from the stop, so the
                            # InitialRisk basis moves with it, as on the futures leg.
                            if _s_ir is not None:
                                _s_ir = float(_s_stop - _s_entry_fill)

                    # Whole-unit instruments are floored here, after the cash
                    # clamp and ADV cap, as the long path rounds after its cap
                    # (#525). Flooring only shrinks the size, so it still fits;
                    # identity for fractional units (QA on #530).
                    _s_pre_round = shares
                    shares = _round_units_traded(inst_se, shares, _s_scale)
                    if inst_se.integer_units and _s_flag_adj and _s_pre_round > 0 and shares <= 0:
                        _sizing_diag.record("zero_size_adjusted_scale", symbol)
                    # Match the cash-long minimum meaningful equity size.
                    if shares * (_s_scale or 1.0) <= 0.001:
                        _cand(symbol, "short", sig_date, False,
                              "zero_size" if _s_sized_zero else "cash")
                        continue
                    # --- PER-BAR ENTRY LIMITS (#500) ---
                    _s_bar_risk = (shares * inst_se.point_value * (_s_stop - _s_entry_fill)
                                   if pd.notna(_s_stop) and _s_stop > _s_entry_fill
                                   else _inst.notional(inst_se, shares, _s_entry_fill) * _s_stop_dist)
                    _blr = _bar_limit_reason(_s_bar_risk, total_equity)
                    if _blr is not None:
                        _cand(symbol, "short", sig_date, False, _blr)
                        continue
                    _bar_admit(_s_bar_risk, "short")
                    _cand(symbol, "short", sig_date, True, shares=shares, fill=_s_entry_fill)
                    commission = _inst.commission(inst_se, shares)
                    cash -= commission   # proceeds and collateral cancel; only commission is a real cash cost
                    # Reserve collateral off the FINAL (post-ADV-cap) notional (#430),
                    # point_value included (#528).
                    _s_notional = _inst.notional(inst_se, shares, _s_entry_fill)
                    _s_collateral = _s_notional * _short_margin_req
                    reserved_short_collateral += _s_collateral
                    # Recompute registered heat risk from the FINAL post-ADV-cap
                    # share count (#317), mirroring the long path.
                    _s_new_risk = _inst.notional(inst_se, shares, _s_entry_fill) * _s_stop_dist
                    short_positions[symbol] = {
                        'entry_date': date, 'entry_price': _s_entry_fill, 'raw_entry_price': ep,
                        'shares': shares, 'notional': _s_notional, 'total_borrow_cost': 0.0,
                        'margin': 0.0, 'collateral': _s_collateral,
                        'stop_loss_level': _s_stop, 'initial_stop_loss_level': _s_stop,
                        'trail_target': _s_target, 'atr_locked': _s_atr,
                        'trail_anchor': _s_trail_anchor,
                        'trail_armed': False, 'initial_risk': _s_ir, 'features': _s_features,
                        'entry_impact_bps': _s_entry_impact_bps,
                        'risk': _s_new_risk,  # registered for the portfolio-heat pot (#312 QA)
                        'size_mult': _s_size_mult,
                    }

                # --- ENTRY-DAY GAP: exit_at_open (#499, mirror of the long side) ---
                if _s_gap_exit_now and symbol in short_positions:
                    _close_short_now(symbol, short_positions[symbol], date, ep,
                                     _gap_stop_reason(stop_config, short_positions[symbol]))
                    del short_positions[symbol]
                # --- ENTRY-BAR EVALUATION (opt-in, mirror of the long entry-bar check) ---
                elif (_intrabar_on and symbol in short_positions and stop_config.get("type") == "trailing_atr"
                        and short_positions[symbol].get('trail_target') is not None):
                    _spos0 = short_positions[symbol]
                    _hi0 = df.loc[date].get('High')
                    _lo0 = df.loc[date].get('Low')
                    _wbars0 = _intrabar.window_bars(intrabar_data.get(symbol), date,
                                                    next_trading_dates[symbol].get(date))
                    _dec0, _fill0 = _prearm_decision(
                        _hi0, _lo0, _spos0['stop_loss_level'], _spos0['trail_target'],
                        _wbars0, side="short")
                    if _dec0 == "stop":
                        _close_short_now(symbol, _spos0, date, _fill0,
                                         _stop_exit_reason(stop_config, _fill0, _spos0['stop_loss_level'], "short", _spos0))
                        del short_positions[symbol]
                    else:
                        _update_trailing_atr_stop(_spos0, df, date, stop_config, side="short")
                # --- FILL-BAR STOP CHECK (mirror of the long side, issue #426) ---
                elif (execution_time == 'open' and CONFIG.get("entry_bar_stop_check", True)
                        and pd.notna(short_positions[symbol].get('stop_loss_level'))):
                    _spos0 = short_positions[symbol]
                    _hi0 = df.loc[date].get('High')
                    if pd.notna(_hi0) and _hi0 >= _spos0['stop_loss_level']:
                        _cov0 = _coarse_stop_fill(
                            _spos0['stop_loss_level'], df.loc[date].get('Open'),
                            "short", _stop_gap_mode(stop_config, _spos0))
                        if _intrabar_on and symbol in intrabar_data:
                            _bars0 = _intrabar.window_bars(intrabar_data[symbol], date,
                                                          next_trading_dates[symbol].get(date))
                            _refined0, _ = _intrabar.resolve_stop_fill(
                                _bars0, _spos0['stop_loss_level'], side="short")
                            if _refined0 is not None:
                                _cov0 = _refined0
                        _close_short_now(symbol, _spos0, date, _cov0,
                                         _stop_exit_reason(stop_config, _cov0, _spos0['stop_loss_level'], "short", _spos0))
                        del short_positions[symbol]
                # --- ENTRY BAR survived: 1-session close time stop (#501, mirror of the long side) ---
                if (symbol in short_positions and _ts_cfg is not None and _ts_cfg == (1, "close")
                        and short_positions[symbol]['entry_date'] == date
                        and pd.notna(df.loc[date].get('Close'))):
                    _close_short_now(symbol, short_positions[symbol], date,
                                     df.loc[date].get('Close'), TIME_STOP_REASON)
                    del short_positions[symbol]

        # --- POSITION ENTRY LOGIC ---
        _enter_today = _entry_symbols[1].get(date, ())
        if _priority == "signal_date":
            def _long_sig_key(item):
                sym, _df = item
                if sym not in _enter_today:
                    return (1, "", sym)
                sd = prev_trading_dates[sym].get(date) if execution_time == "open" else date
                if _is_entry_bar(signals, _edge_masks, sym, sd, 1):
                    return (0, str(sd), sym)
                return (1, "", sym)
            _entry_items = sorted(portfolio_data.items(), key=_long_sig_key)
        elif _priority == "score":
            _entry_items = sorted(
                portfolio_data.items(),
                key=lambda it: _score_key(
                    it[0], prev_trading_dates[it[0]].get(date) if execution_time == "open" else date))
        elif _priority == "random_seed":
            # Per-bar seed, see the short-entry block above (#412).
            _rng_long = _random.Random(f"{CONFIG.get('entry_random_seed', 42)}|{date}|long")
            _entry_items = sorted(portfolio_data.items(), key=lambda x: x[0])
            _rng_long.shuffle(_entry_items)
        else:
            _entry_items = sorted(portfolio_data.items(), key=lambda x: x[0])
        for symbol, df in _entry_items:
            # No bar on this date, or no entry signal that fills on it.
            if symbol not in _enter_today:
                continue

            # Mirror the short-entry guard: never open a long while a short is
            # still open on the same symbol (issue #313). A signal of 1 does not
            # cover a short (only a negative signal other than -2 does), so without this the long would
            # stack on top of the open short — a hedged double position the
            # strategy never intended. A flip is still expressible as a two-bar
            # sequence: -1 on one bar covers the short, then 1 on a later bar
            # enters the long. A stop or margin exit earlier in this bar also
            # frees the symbol before this loop. Under execution_time="open" the
            # same-bar guard (_open_entry_blocked) refuses that entry outright,
            # since it would fill at an open that precedes the exit. Under
            # "close", whether a 1 on that bar can enter is decided by
            # entry_trigger (#401): under the default "edge"
            # only a genuine transition into 1 does (e.g. -2 -> 1 after a short
            # stop), so a hold-state series that still reads 1 does not re-buy
            # the bar it was stopped out of. (A PIT cover cannot reach here: the
            # membership / force-exit check just below refuses the entry.)
            if _cand_log_on:
                _sd_log = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
                _sig_here = _is_entry_bar(signals, _edge_masks, symbol, _sd_log, 1)
            else:
                _sig_here = False
            if symbol in positions or symbol in short_positions:
                if _sig_here:
                    _cand(symbol, "long", _sd_log, False, "duplicate_symbol")
                continue
            if symbol in _open_entry_blocked:
                if _sig_here:
                    _cand(symbol, "long", _sd_log, False, "same_bar_reentry")
                continue
            if _is_delisted(symbol, date):
                continue
            if (not _pit_flag(symbol, date, '_pit_member', True)
                    or _pit_flag(symbol, date, '_pit_force_exit', False)):
                if _sig_here:
                    _cand(symbol, "long", _sd_log, False, "pit")
                continue
            raw_entry_price, entry_exec_date = np.nan, pd.NaT
            signal_date = prev_trading_dates[symbol].get(date) if execution_time == 'open' else date
            if _is_entry_bar(signals, _edge_masks, symbol, signal_date, 1):
                raw_entry_price = df.loc[date].get('Open' if execution_time == 'open' else 'Close')
                entry_exec_date = date

            if pd.isna(raw_entry_price): continue

            entry_price = _inst.apply_slippage(instruments[symbol], raw_entry_price, "buy")

            # --- ENTRY-DAY GAP THROUGH THE INITIAL STOP (#499) ---
            # A structural stop (atr / signal_bar) is fixed before the fill. When
            # the fill itself is already at or below it, the stop has been gapped
            # through before the order could rest. "skip" declines the trade (a
            # broker would reject a sell-stop above the market); "exit_at_open"
            # takes the entry and stops out at the same fill. Anchored-to-entry
            # stops (percentage/points/trailing_atr) can never trigger this.
            _gap_exit_now = False
            if (stop_config.get("type") in _STRUCTURAL_STOP_TYPES
                    and _entry_gap_mode() != "ignore"):
                _gap_lvl = _initial_long_stop(symbol, df, signal_date, raw_entry_price,
                                              entry_price, guard=False)[0]
                if pd.notna(_gap_lvl) and raw_entry_price <= _gap_lvl:
                    if _entry_gap_mode() == "skip":
                        _sizing_diag.record("skipped_gap_below_stop", symbol)
                        _cand(symbol, "long", signal_date, False, "gap_below_stop")
                        continue
                    _gap_exit_now = True
            # signal_column (#548): a missing / NaN / wrong-side strategy stop
            # takes no trade under every sizing method, not only the risk ones.
            if (stop_config.get("type") == "signal_column" and not _gap_exit_now
                    and pd.isna(_initial_long_stop(symbol, df, signal_date,
                                                   raw_entry_price, entry_price)[0])):
                _reject_signal_column_entry(symbol, "long", signal_date, df)
                continue

            # Equity buying power nets out collateral held by open shorts (#430);
            # futures buying power is governed by reserved_margin instead.
            # Later-in-bar exit proceeds are withheld under "open" (#495).
            _bp = (cash - (0.0 if instruments[symbol].margin_mode == _inst.INITIAL_MARGIN
                           else reserved_short_collateral)
                   - _late_held("F" if instruments[symbol].margin_mode == _inst.INITIAL_MARGIN
                                else "E"))
            if entry_price > 0 and _bp <= 0:
                _sizing_diag.record("clamped_by_cash", symbol)
                _cand(symbol, "long", signal_date, False, "cash")
            if entry_price > 0 and _bp > 0:
                # --- PER-SIGNAL SIZE MULTIPLIER ---
                # Apply per-signal size multiplier when the strategy provides one
                # (e.g. 0.6x / 0.8x / 1.0x based on ML probability band). Multiplied
                # into the sized position below, before the portfolio heat check.
                _size_mult = 1.0
                if size_mults is not None and symbol in size_mults:
                    _sm_val = size_mults[symbol].get(signal_date, np.nan)
                    if pd.notna(_sm_val) and _sm_val > 0:
                        _size_mult = float(_sm_val)

                # --- POSITION SIZING ---
                sizing_method = CONFIG.get('position_sizing_method', 'fixed')
                sizing_kwargs = {
                    "diagnostics": _sizing_diag, "diagnostic_symbol": symbol,
                    "stop_type": stop_config.get("type", "none"),
                }
                # Whole units are whole AS-TRADED units (#509): the scale at the
                # fill, only where a whole-unit rule applies.
                _scale = (_entry_scale(symbol, df, signal_date, date)
                          if _whole_units(instruments[symbol], sizing_method) else None)
                # A refusal by an adjusted-scale whole-unit floor, where a split
                # history was consulted for an equity (#509).
                _flag_adj = (_scale is None and split_events is not None
                             and _splits_apply(instruments[symbol]))
                if sizing_method == "fixed_risk":
                    sizing_kwargs["unit_scale"] = _scale
                    # Count a refusal on the adjusted scale only where a split
                    # history was consulted and could have applied: a cash-
                    # funded instrument on a run with a source (not futures,
                    # not already-as-traded data).
                    sizing_kwargs["flag_adjusted_scale"] = _flag_adj

                # For risk_parity: derive stop_distance_pct from the configured stop so
                # sizing uses the actual stop rather than always falling back to 3x ATR.
                if sizing_method == "risk_parity":
                    stop_type = stop_config.get("type", "none")
                    if stop_type == "percentage":
                        sizing_kwargs["stop_distance_pct"] = stop_config.get("value", 0.05)
                    elif stop_type == "trailing_atr":
                        # trailing_atr had NO branch here, so stop_distance_pct was
                        # never set and risk_parity fell through to the fallback in
                        # position_sizing.py:205 -- symbol_data["ATR_14"].iloc[-1],
                        # the last row of whatever slice the caller passed, which is
                        # execution-mode dependent. Found by the parametrised
                        # invariant test, not by inspection: 10x share divergence on
                        # long/trailing_atr/risk_parity. Setting it explicitly here
                        # means the ATR-family paths never reach that fallback.
                        if pd.notna(signal_date) and signal_date in df.index and "ATR_14" in df.columns:
                            _atr_tp = df.loc[signal_date, 'ATR_14']
                            _close_tp = df.loc[signal_date, 'Close']
                            if pd.notna(_atr_tp) and pd.notna(_close_tp) and _close_tp > 0:
                                _eff_tp = float(_atr_tp) * stop_config.get("stop_mult", 1.0)
                                _pc_tp = stop_config.get("point_cap")
                                if _pc_tp is not None and _pc_tp > 0:
                                    _eff_tp = min(_eff_tp, _pc_tp)
                                sizing_kwargs["stop_distance_pct"] = _eff_tp / float(_close_tp)
                    elif stop_type == "atr":
                        # Signal bar, not prev(fill bar) -- see the `atr` stop
                        # anchor below. A FOURTH instance of the same defect,
                        # in risk_parity sizing; caught by the AST regression
                        # guard in tests/test_heat_gate_symmetry.py rather than
                        # by inspection, which is why that guard scans for the
                        # pattern instead of listing known sites.
                        _day_before = signal_date
                        if _day_before is not None and _day_before in df.index and "ATR_14" in df.columns:
                            _atr = df.loc[_day_before, 'ATR_14']
                            _close = df.loc[_day_before, 'Close']
                            if pd.notna(_atr) and pd.notna(_close) and _close > 0:
                                # point_cap applied here too, because the stop LEVEL
                                # applies it (atr_stop_level) and atr_stop_distance_pct
                                # has no cap parameter. Uncapped sizing against a capped
                                # stop is a 6x UNDER-size when the cap binds (0.34% of
                                # book against a 2% target) -- wrong in the safe
                                # direction, and mode-INDEPENDENT, so the execution-mode
                                # invariant cannot see it. Pinned by a value test.
                                _eff_ap = float(_atr) * stop_config.get("multiplier", 3.0)
                                _pc_ap = stop_config.get("point_cap")
                                if _pc_ap is not None and _pc_ap > 0:
                                    _eff_ap = min(_eff_ap, _pc_ap)
                                sizing_kwargs["stop_distance_pct"] = _eff_ap / float(_close)
                    elif stop_type == "points":
                        # The distance is KNOWN for a points stop and there was no
                        # branch, so risk_parity fell through to the 3xATR proxy at
                        # position_sizing.py:205 and ignored a number it already had.
                        _pv = stop_config.get("value")
                        if _pv is not None and _pv > 0 and raw_entry_price > 0:
                            sizing_kwargs["stop_distance_pct"] = float(_pv) / raw_entry_price
                    elif stop_type == "signal_bar":
                        # Also known before entry: the level is the signal bar's own
                        # extreme, which is exactly what the stop path computes at
                        # :1520 via signal_bar_stop_level(). Deriving it here rather
                        # than falling through to the 3xATR proxy keeps sizing and
                        # the stop on the SAME number -- the disagreement that put
                        # 20% of the book at risk on the atr branch (#324).
                        #
                        # `bars_back` is honoured for the same reason: the stop path
                        # walks back through _walk_back(), so sizing must walk the
                        # same distance or it sizes against a bar the stop is not on.
                        _sb_d = _walk_back(prev_trading_dates[symbol], signal_date,
                                           stop_config.get("bars_back", 0))
                        if pd.notna(_sb_d) and _sb_d in df.index and raw_entry_price > 0:
                            _sb_row = df.loc[_sb_d]
                            _sb_lvl = _inst.signal_bar_stop_level(
                                _sb_row.get('High'), _sb_row.get('Low'),
                                stop_config.get("buffer", 0.0), side="long")
                            # Only when the level is actually protective. A next-open
                            # that gaps through the signal-bar low leaves the level
                            # ABOVE entry, the stop path declines to arm it, and a
                            # negative distance here would size a nonsense position.
                            if _sb_lvl is not None and _sb_lvl < raw_entry_price:
                                sizing_kwargs["stop_distance_pct"] = (
                                    (raw_entry_price - _sb_lvl) / raw_entry_price)

                # fixed_risk (#501) and any signal_bar_low / signal_column (#548)
                # sizing: take the distance from the SAME resolver that sets the
                # position's stop rather than predicting it with another ladder (#391).
                if (sizing_method == "fixed_risk"
                        or stop_config.get("type") in ("signal_bar_low", "signal_column")):
                    _fr_stop = _initial_long_stop(symbol, df, signal_date,
                                                  raw_entry_price, entry_price)[0]
                    _fr_dist = (entry_price - _fr_stop) if pd.notna(_fr_stop) else np.nan
                    if pd.notna(_fr_dist) and _fr_dist > 0:
                        sizing_kwargs["stop_distance_points"] = float(_fr_dist)
                        sizing_kwargs["stop_distance_pct"] = float(_fr_dist) / entry_price
                    elif sizing_method == "fixed_risk":
                        sizing_kwargs["stop_distance_points"] = None
                    if sizing_method == "fixed_risk":
                        sizing_kwargs["point_value"] = instruments[symbol].point_value

                # For kelly: compute rolling stats from completed trades so sizing
                # actually adapts to the strategy's live performance.
                if sizing_method == "kelly":
                    sizing_kwargs.update(_kelly_stats(trade_log, kelly_completed_count))

                # Slice to current date to prevent look-ahead bias: vol_parity and
                # risk_parity use .iloc[-1] on the passed DataFrame, so passing the
                # full history would use a future ATR value on early simulation dates.
                inst = instruments[symbol]
                if sizing_method == "risk_pct_capped":
                    # Resolve the stop distance IN POINTS and hand it to
                    # position_sizing._risk_pct_capped, which owns the arithmetic (#384).
                    #
                    # #550: the distance is `entry_price - stop`, from the SAME resolver
                    # that sets the position's stop (as fixed_risk does), measured from
                    # the slipped fill the trade records. The per-stop-type ladder this
                    # replaces measured from the RAW price (percentage, points,
                    # signal_bar) or as a bare ATR multiple (atr), so it under-measured
                    # the real risk by the entry slippage -- and, for `atr` under
                    # execution_time="open", by the gap between the signal-bar close the
                    # level hangs off and the next open (+33% over budget on a 2-point
                    # gap with zero slippage). Stop LEVELS are unchanged.
                    _rp_stop = _initial_long_stop(symbol, df, signal_date,
                                                  raw_entry_price, entry_price)[0]
                    _rp_stop_dist_pts = (float(entry_price - _rp_stop)
                                         if pd.notna(_rp_stop) and _rp_stop < entry_price
                                         else None)
                    sizing_kwargs["stop_distance_points"] = _rp_stop_dist_pts
                    sizing_kwargs["point_value"] = inst.point_value
                    # #385: the integer floor and max_contracts_cap are contract-
                    # shaped and apply to margined instruments only; the
                    # unmargined path gets a notional ceiling instead. Resolved
                    # here because position_sizing.py must not import the
                    # instruments enum.
                    sizing_kwargs["margined"] = (
                        inst.margin_mode == _inst.INITIAL_MARGIN)
                    if _rp_stop_dist_pts and _rp_stop_dist_pts > 0:
                        # The portfolio heat check below falls back to the flat
                        # target_risk_per_trade (2%) proxy when stop_distance_pct is
                        # absent from sizing_kwargs. For risk_pct_capped the position
                        # was already sized to risk exactly risk_pct_per_trade (1%) of
                        # equity via the REAL stop distance -- which is typically much
                        # smaller than 2% of price for this strategy (point_cap=60 on
                        # a multi-thousand-point index is a small fraction). Passing the
                        # flat 2% proxy instead of the true stop_dist_pts/entry_price
                        # fraction overstates dollar risk on every trade (by ~10-15x
                        # observed), so check_portfolio_heat() spuriously rejects
                        # already-correctly-risk-capped trades once notional grows
                        # large relative to equity. Populate the real fraction so the
                        # heat check evaluates the position's actual risk. Divided by
                        # the slipped entry_price, the fill the distance is measured
                        # from (#550), so notional x fraction == units x distance.
                        sizing_kwargs["stop_distance_pct"] = _rp_stop_dist_pts / entry_price

                _sizing_info = {}
                shares = calculate_position_size(
                    method=sizing_method,
                    equity=total_equity,
                    price=entry_price,
                    sizing_info=_sizing_info,
                    # Slice to the SIGNAL bar, not the fill bar (#324 review).
                    # Both consumers take .iloc[-1] of this frame:
                    # _volatility_parity (position_sizing.py) and the
                    # risk_parity ATR fallback. Sliced to `date` that
                    # last row is the FILL bar, so under execution_time="open"
                    # sizing reads a bar the signal never saw -- same-bar
                    # look-ahead -- and the modes diverge 5x on shares. A
                    # sizing decision may only use information available at
                    # the signal.
                    symbol_data=df.loc[:(signal_date if pd.notna(signal_date) else date)],
                    config=CONFIG,
                    allocation_pct=allocation_pct,  # honour the caller's allocation, not CONFIG only
                    **sizing_kwargs
                )

                # Apply the per-signal size multiplier (entry-queue / ML band)
                # to the sized position before the heat check.
                shares = shares * _size_mult
                _sized_zero = not (shares > 0)   # sizing itself declined (e.g. no stop distance)
                _adv_cut = False                  # the ADV cap reduced this order
                _cash_whole = False               # cash bound under the whole-unit rule (#507)

                # risk_pct_capped, fixed_contracts and fixed_risk already answer
                # in UNITS (contracts/shares); fixed and kelly return
                # equity-equivalent dollar allocations at entry_price, and
                # vol_parity / risk_parity risk-budgeted counts (below). Only those counts get converted
                # below -- putting an instrument-unit count through margin or
                # point_value conversion re-scales a
                # number that is already in the right units. This method check is
                # the one piece of the old three-way dispatch that is load-bearing
                # rather than duplication, so it survives #384 as an explicit gate.
                if sizing_method in ("risk_pct_capped", "fixed_contracts", "fixed_risk"):
                    pass
                # vol_parity / risk_parity answer in RISK-BUDGETED units at
                # point_value 1 (one ATR / the stop distance costs
                # target_risk_per_trade of equity), not a dollar allocation --
                # unless they fell back to fixed allocation (no ATR / stop),
                # which sizing_info reports and which then converts like fixed.
                # Converting them through margin_required() like ``fixed``
                # multiplied the contract count by 1/initial_margin_pct (10x
                # at the default) and so the configured risk; dividing by
                # point_value keeps the risk budget on every instrument.
                elif (sizing_method in _RISK_BUDGET_SIZING_METHODS
                      and _sizing_info.get("risk_budget")):
                    shares = shares / inst.point_value
                # Convert equity-equivalent shares to futures contracts: use
                # their dollar target for margined instruments, otherwise
                # normalize by point_value (pv=1 for ordinary equities).
                elif inst.margin_mode == _inst.INITIAL_MARGIN:
                    # Margined (leveraged) futures: the sizing target is a dollar
                    # amount of equity to commit. Converting it via point_value
                    # treats that dollar amount as full unlevered notional, so as
                    # price appreciates the position size keeps shrinking below 1
                    # contract and, once it floors to 0, equity never moves again
                    # and it never recovers. Size off margin_required() instead,
                    # which is what the account actually posts to hold the contract.
                    # Checked BEFORE point_value (rather than nested inside a
                    # `point_value != 1.0` gate) so a margined instrument whose
                    # point_value happens to be 1.0 still gets margin-based sizing
                    # instead of silently falling through as if it were unlevered.
                    _target_dollars = shares * entry_price
                    _per_contract_margin = _inst.margin_required(inst, 1, entry_price)
                    shares = _target_dollars / _per_contract_margin if _per_contract_margin > 0 else 0.0
                elif inst.point_value != 1.0:
                    shares = shares / inst.point_value

                # --- PORTFOLIO HEAT CHECK ---
                # Compute the dollar risk this position adds. For methods with a
                # known stop distance we use that; otherwise fall back to the
                # target_risk_per_trade parameter (which is what vol/risk parity
                # sized against anyway). notional() applies $/point for futures.
                _stop_dist = sizing_kwargs.get("stop_distance_pct") or CONFIG.get("target_risk_per_trade", 0.02)
                new_position_risk = _inst.notional(inst, shares, entry_price) * _stop_dist
                if inst.margin_mode == _inst.INITIAL_MARGIN:
                    _heat_stop = _initial_long_stop(
                        symbol, df, signal_date, raw_entry_price, entry_price)[0]
                    if pd.notna(_heat_stop) and _heat_stop < entry_price:
                        # Same stop resolver as the final position, not a third
                        # prediction ladder. Include the actual entry fill.
                        new_position_risk = shares * inst.point_value * (entry_price - _heat_stop)
                max_heat = CONFIG.get("max_portfolio_heat", 1.0)
                # Gate against BOTH open longs and open shorts. Before #312 an
                # equity short carried no 'risk' key, so passing `positions`
                # alone here was inert. #312 registers short risk -- and only
                # the short-entry gate (see the {**positions, **short_positions}
                # call above) was updated to read it. That left the cap
                # breachable through the long side, with admit/reject depending
                # on entry ORDER and DIRECTION: 2.0% of risk against a 1.5% cap
                # was rejected entering short and admitted entering long.
                if not check_portfolio_heat({**positions, **short_positions, **_late_heat},
                                            new_position_risk, total_equity, max_heat):
                    _sizing_diag.record("rejected_by_heat", symbol)
                    _cand(symbol, "long", signal_date, False, "heat")
                    continue

                # Cash constraint (equity full-notional pre-clamp; futures clamp on margin below)
                if inst.margin_mode != _inst.INITIAL_MARGIN:
                    capital_needed = _inst.margin_required(inst, shares, entry_price)
                    if capital_needed > _bp:
                        # Per-unit cost carries point_value (== entry_price at pv 1).
                        # #507: keep the method's unit rule through the clamp.
                        _cash_whole = _whole_units(inst, sizing_method)
                        _pre = _bp / _inst.margin_required(inst, 1, entry_price)
                        shares = _clamp_units(_pre, _cash_whole, _scale)
                        _sizing_diag.record("clamped_by_cash", symbol)
                        if _cash_whole and _flag_adj and _pre > 0 and shares <= 0:
                            _sizing_diag.record("zero_size_adjusted_scale", symbol)

                # --- VOLUME-BASED LIQUIDITY FILTER ---
                max_pct_adv = CONFIG.get('max_pct_adv') or 0
                if max_pct_adv > 0 and 'Volume' in df.columns:
                    adv_20 = _daily_adv(df['Volume'], entry_exec_date, symbol)
                    if pd.notna(adv_20) and adv_20 > 0:
                        max_shares_allowed = adv_20 * max_pct_adv
                        if max_shares_allowed <= 0:
                            _sizing_diag.record("clamped_by_adv", symbol)
                            _cand(symbol, "long", signal_date, False, "adv")
                            continue
                        if max_shares_allowed < shares:
                            _sizing_diag.record("clamped_by_adv", symbol)
                            _adv_cut = True
                            # #507 review: once cash has bound a whole-unit
                            # count, the ADV cut must not hand back a fraction
                            # (1 share -> 0.5). Floor it; 0 whole units is an
                            # ADV refusal. ADV-only cuts keep their size.
                            if _cash_whole:
                                max_shares_allowed = _clamp_units(
                                    max_shares_allowed, True, _scale)
                                if max_shares_allowed <= 0:
                                    _cand(symbol, "long", signal_date, False, "adv")
                                    continue
                        shares = min(shares, max_shares_allowed)

                # --- VOLUME-BASED MARKET IMPACT ---
                entry_impact_bps = 0.0
                impact_coeff = CONFIG.get('volume_impact_coeff', 0.0)
                adv_20_impact = np.nan
                if impact_coeff > 0 and 'Volume' in df.columns:
                    adv_20_impact = _daily_adv(df['Volume'], entry_exec_date, symbol)
                    if pd.notna(adv_20_impact) and adv_20_impact > 0:
                        if inst.margin_mode != _inst.INITIAL_MARGIN:
                            order_pct_of_adv = shares / adv_20_impact
                            impact_additional = impact_coeff * np.sqrt(order_pct_of_adv)
                            entry_price = entry_price * (1 + impact_additional)
                            entry_impact_bps = round(impact_additional * 10000, 1)

                # Integer contracts for futures; fractional shares pass through for equities.
                _pre_round = shares
                shares = _round_units_traded(inst, shares, _scale)
                if inst.integer_units and _flag_adj and _pre_round > 0 and shares <= 0:
                    _sizing_diag.record("zero_size_adjusted_scale", symbol)
                if inst.integer_units and shares < 1 and not _adv_cut:
                    _sized_zero = True   # target under one contract: a size outcome, not cash

                # --- AFFORDABILITY (margin-mode aware) ---
                commission_cost = _inst.commission(inst, shares)
                if inst.margin_mode == _inst.INITIAL_MARGIN:
                    # Futures: reserve initial margin against free buying power; the only
                    # cash outlay at entry is commission (margin is collateral, not spent).
                    _margin = _inst.margin_required(inst, shares, entry_price)
                    _free = cash - reserved_margin - _late_held("F")   # #495
                    _cash_cut = _margin + commission_cost > _free
                    if _cash_cut:
                        _sizing_diag.record("clamped_by_cash", symbol)
                        # Largest count whose margin AND commission fit:
                        # floor(free / (margin_per + commission_per)). This
                        # subtracted the commission of the OVERSIZED count
                        # before dividing, so a size far past free margin was
                        # cut further than it needed to be (MES vol_parity,
                        # $2.50/contract: 1800 where 1904 fit). Fixed with the
                        # short leg's identical step (#386, QA round 3).
                        _per = (_inst.margin_required(inst, 1, entry_price)
                                + _inst.commission(inst, 1))
                        shares = _inst.round_units(inst, _free / _per) if _per > 0 else 0.0
                        commission_cost = _inst.commission(inst, shares)
                        _margin = _inst.margin_required(inst, shares, entry_price)
                        # floor(free/per) can land one unit over by float error
                        # (~1e-9) when free is an exact multiple of per; take
                        # one fewer rather than skip (QA round 4 on #392).
                        if _margin + commission_cost > _free and shares >= 1:
                            shares -= 1
                            commission_cost = _inst.commission(inst, shares)
                            _margin = _inst.margin_required(inst, shares, entry_price)
                    # Apply futures market impact only after margin sizing.
                    if impact_coeff > 0 and pd.notna(adv_20_impact) and adv_20_impact > 0:
                        while shares >= 1:
                            impact_additional = impact_coeff * np.sqrt(shares / adv_20_impact)
                            _impacted_price = entry_price * (1 + impact_additional)
                            _impacted_margin = _inst.margin_required(inst, shares, _impacted_price)
                            _impacted_commission = _inst.commission(inst, shares)
                            if _impacted_margin + _impacted_commission <= _free:
                                entry_price = _impacted_price
                                _margin = _impacted_margin
                                commission_cost = _impacted_commission
                                entry_impact_bps = round(impact_additional * 10000, 1)
                                break
                            if not _cash_cut:
                                _sizing_diag.record("clamped_by_cash", symbol)
                                _cash_cut = True
                            if inst.integer_units:
                                shares -= 1
                            else:
                                # Fractional-unit instruments must not lose a
                                # full unit when only a small fractional
                                # reduction is needed. Recompute the affordable
                                # count at this pass's impacted price; next loop
                                # pass recalculates impact for that count.
                                _fit = _free / (
                                    _inst.margin_required(
                                        inst, 1, _impacted_price
                                    )
                                    + _inst.commission(inst, 1)
                                )
                                shares = min(
                                    np.nextafter(shares, 0.0),
                                    max(shares - 1, _fit),
                                )
                        else:
                            entry_impact_bps = 0.0
                    can_afford = shares >= 1 and (_margin + commission_cost) <= _free
                else:
                    # Equity cash_full: full notional + commission debited from cash.
                    # Every cost below is priced by _entry_cost, the same
                    # instrument helpers that set the `total_cost` debited from
                    # cash on fill, so the affordability test and the charged
                    # cost cannot diverge (#496). The clamp used to recompute it
                    # as `shares * price + shares * CONFIG['commission_per_share']`,
                    # ignoring a per-symbol commission_value / point_value
                    # override: it sized off the global commission and debited
                    # a cost different from the commission the trade log booked.
                    def _entry_cost(units):
                        return (_inst.margin_required(inst, units, entry_price)
                                + _inst.commission(inst, units))
                    total_cost = _entry_cost(shares)
                    if total_cost > _bp:
                        _sizing_diag.record("clamped_by_cash", symbol)
                        # Largest size the cash covers, from the per-unit cost
                        # (#496 instrument cost helpers).
                        _unit_cost = _entry_cost(1.0)
                        # Whole units when the instrument is integer-unit (#510
                        # review W1) or the method is (fixed_risk, #507), so the
                        # clamp cannot hand back a fractional size and leftover
                        # cash can still fund a cheaper later candidate on this
                        # bar. Identity for fractional-unit methods.
                        _whole = _whole_units(inst, sizing_method)
                        shares = (_clamp_units(_bp / _unit_cost, _whole, _scale)
                                  if _unit_cost > 0 else 0.0)
                        if _whole and _flag_adj and _unit_cost > 0 and _bp > 0 and shares <= 0:
                            _sizing_diag.record("zero_size_adjusted_scale", symbol)
                        if shares <= 0:  # Cannot afford even a fraction (or one whole unit)
                            _cand(symbol, "long", signal_date, False, "cash")
                            continue
                        total_cost = _entry_cost(shares)
                        # Division followed by separate notional/fee products can
                        # round a fully affordable trade a few ULPs above cash
                        # (#488). Step down to a representable size that really
                        # fits (one whole unit at a time under the whole-unit
                        # rule), rather than rejecting the entire entry or overdrawing.
                        while total_cost > _bp and shares > 0:
                            shares = (shares - _unit_step(_scale) if _whole
                                      else float(np.nextafter(shares, 0.0)))
                            total_cost = _entry_cost(shares)
                        if shares <= 0:
                            _cand(symbol, "long", signal_date, False, "cash")
                            continue
                    # The minimum meaningful size, in as-traded shares (#509).
                    can_afford = _bp >= total_cost and shares * (_scale or 1.0) > 0.001

                # Final check: Ensure we can afford the trade and it's a meaningful size
                if not can_afford:
                    _cand(symbol, "long", signal_date, False,
                          "zero_size" if _sized_zero
                          else "adv" if (_adv_cut and inst.integer_units and shares < 1)
                          else "cash")
                if can_afford:
                    # --- CAPTURE FEATURES AT ENTRY ---
                    # Read from the SIGNAL bar, not the fill bar (issue #310).
                    # ``signal_date`` is the bar before the fill under
                    # execution_time="open" (whose close/volume were known when
                    # the entry was decided) and the fill bar itself under
                    # "close". Reading the fill bar (entry_exec_date) leaked the
                    # fill bar's same-day close/volume into the entry_* features,
                    # contaminating ml_features.parquet under open execution.
                    features = {}
                    try:
                        features['entry_RSI_14'] = df.loc[signal_date, 'RSI_14']
                        features['entry_ATR_14_pct'] = df.loc[signal_date, 'ATR_14_pct']
                        features['entry_SMA200_dist_pct'] = df.loc[signal_date, 'SMA200_dist_pct']
                        features['entry_Volume_Spike'] = df.loc[signal_date, 'Volume_Spike']
                    except KeyError:
                        pass
                    # Per-frame guards: a comparison frame that starts later than
                    # the symbol (e.g. Polygon caps I:VIX/I:TNX at 2023-02-14) may
                    # not contain signal_date at a boundary. Isolate each read so
                    # a miss on one frame does not drop the others (issue #310).
                    if spy_df is not None:
                        try:
                            features['entry_SPY_RSI_14'] = spy_df.loc[signal_date, 'RSI_14']
                            features['entry_SPY_SMA200_dist_pct'] = spy_df.loc[signal_date, 'SMA200_dist_pct']
                        except KeyError:
                            pass
                    if vix_df is not None:
                        try:
                            features['entry_VIX_Close'] = vix_df.loc[signal_date, 'Close']
                        except KeyError:
                            pass
                    if tnx_df is not None:
                        try:
                            features['entry_TNX_Close'] = tnx_df.loc[signal_date, 'Close']
                        except KeyError:
                            pass
                    
                    # --- STRATEGIC DECISION: ATR TRAILING STOP CALCULATION METHOD ---
                    #
                    # This system implements a "Next Day Activation" model for ATR trailing stops,
                    # which aligns with a realistic, end-of-day trading workflow. This is a deliberate
                    # choice over other interpretations.
                    #
                    # INTERPRETATION A (The Implemented Logic):
                    #   - PURPOSE: To model a trader who analyzes the market after the close and sets
                    #     orders for the NEXT trading session. It strictly avoids look-ahead bias.
                    #   - INITIAL STOP: Calculated using the CLOSE and ATR from the day BEFORE entry (the signal day).
                    #     This value becomes the active stop for the entire entry day.
                    #   - TRAILING STOP: The active stop for any given day (Day D) is the value that was
                    #     calculated at the close of the PREVIOUS day (Day D-1). A new potential stop is
                    #     calculated at the close of Day D, which will then become active on Day D+1.
                    #   - CHECK: The Low of Day D is compared against the stop calculated on Day D-1.
                    #
                    # INTERPRETATION B (Alternative, Not Used Here):
                    #   - LOGIC: The stop is calculated and updated using the current day's data
                    #     (e.g., `entry_price - (ATR_on_entry_day * multiplier)`).
                    #   - REASON FOR REJECTION: While this simulates setting a stop immediately after a
                    #     fill, it introduces a slight look-ahead bias in a daily-bar backtest, as
                    #     the full day's ATR (which depends on the day's High and Low) would not be
                    #     known at the market open. Interpretation A is a more conservative and
                    #     academically rigorous approach for daily-bar systems.
                    #
                    # By adhering strictly to Interpretation A, this code ensures that all stop-loss
                    # decisions are based only on information that would have been available *before*
                    # the trading session in which the stop is active.
                    # ---
                    # --- SET INITIAL STOP LOSS ONCE ENTRY PRICE IS KNOWN ---
                    stop_loss_level, _trail_target, _atr_locked, _trail_anchor = (
                        _initial_long_stop(symbol, df, signal_date,
                                           raw_entry_price, entry_price))

                    # Recompute risk from the FINAL post-clamp share count (#317):
                    # new_position_risk was computed pre-ADV-cap / pre-round_units /
                    # pre-affordability-clamp, so storing it overstated open risk and
                    # made check_portfolio_heat over-reject later entries.
                    _final_risk = _inst.notional(inst, shares, entry_price) * _stop_dist
                    if (inst.margin_mode == _inst.INITIAL_MARGIN
                            and pd.notna(stop_loss_level) and stop_loss_level < entry_price):
                        _final_risk = shares * inst.point_value * (entry_price - stop_loss_level)
                        # Impact changes the fill after the first heat check.
                        # Recheck and register the final, post-clamp exposure.
                        if not check_portfolio_heat({**positions, **short_positions, **_late_heat},
                                                    _final_risk, total_equity, max_heat):
                            _sizing_diag.record("rejected_by_heat", symbol)
                            _cand(symbol, "long", signal_date, False, "heat")
                            continue
                    # --- PER-BAR ENTRY LIMITS (#500), after every other gate ---
                    _bar_risk_new = (shares * inst.point_value * (entry_price - stop_loss_level)
                                     if pd.notna(stop_loss_level) and stop_loss_level < entry_price
                                     else _final_risk)
                    _blr = _bar_limit_reason(_bar_risk_new, total_equity)
                    if _blr is not None:
                        _cand(symbol, "long", signal_date, False, _blr)
                        if _bar_new.get("short_n", 0) and not _cross_leg_warned[0]:
                            _cross_leg_warned[0] = True
                            logger.warning(
                                "max_new_*_per_bar: shorts are admitted before longs on a bar, "
                                "so a long was refused by a cap that shorts had already used "
                                "(score order applies within each leg, not across them; #500)")
                        continue
                    _bar_admit(_bar_risk_new)
                    _cand(symbol, "long", signal_date, True, shares=shares, fill=entry_price)
                    _sc_feat = _entry_score(symbol, signal_date)
                    if pd.notna(_sc_feat):
                        features['EntryScore'] = _sc_feat
                    positions[symbol] = {
                        'unit_scale': _scale,   # as-traded units per adjusted unit at entry (#509)
                        'shares': shares, 'entry_price': entry_price,
                        'raw_entry_price': raw_entry_price,
                        'entry_date': entry_exec_date, 'features': features,
                        'stop_loss_level': stop_loss_level,
                        'initial_stop_loss_level': stop_loss_level,
                        'entry_impact_bps': entry_impact_bps,
                        'size_mult': _size_mult,
                        'risk': _final_risk,
                        'trail_armed': False,
                        'trail_target': _trail_target,
                        'atr_locked': _atr_locked,
                        'trail_anchor': _trail_anchor,
                        'margin': _margin if inst.margin_mode == _inst.INITIAL_MARGIN else 0.0,
                    }
                    if stop_config.get("type") == "signal_bar_low":
                        # Running max for the trail starts at the entry fill (#501).
                        positions[symbol]['sbl_max_h'] = float(raw_entry_price)
                        # Count, per entry taken, a level built on the adjusted
                        # Low (#511). The once-per-symbol warning still fires.
                        # Only a level that took effect counts (#513): under
                        # gap_below_stop_on_entry="ignore" the guard discards a
                        # level at/above the fill (NaN, no stop). exit_at_open's
                        # level is NaN too but decides the exit, so it counts.
                        if ((symbol, signal_date) in _sbl_fallback_bars
                                and (pd.notna(stop_loss_level) or _gap_exit_now)):
                            _sizing_diag.record("sbl_adjusted_fallback", symbol)
                    if inst.margin_mode == _inst.INITIAL_MARGIN:
                        reserved_margin += _margin
                        cash -= commission_cost
                    else:
                        cash -= total_cost

                    # --- ENTRY-DAY GAP: exit_at_open (#499) ---
                    if _gap_exit_now:
                        _close_long_now(symbol, positions[symbol], date, raw_entry_price,
                                        _gap_stop_reason(stop_config, positions[symbol]))
                        del positions[symbol]
                    # --- ENTRY-BAR EVALUATION (opt-in, trailing_atr + intrabar_resolution) ---
                    # The reference Sleeve A mechanic checks the stop/target starting ON
                    # the entry bar itself (leg1 loop is `range(entry_i, cap+1)`), but the
                    # position-management loop above only re-checks `positions` starting
                    # the NEXT date. Reproduce the entry-bar check here: if the entry bar's
                    # own High/Low already resolves the stop or the arm target, apply it
                    # immediately instead of silently deferring to the next bar.
                    elif (_intrabar_on and stop_config.get("type") == "trailing_atr"
                            and positions[symbol].get('trail_target') is not None):
                        _pos0 = positions[symbol]
                        _hi0 = df.loc[date].get('High')
                        _lo0 = df.loc[date].get('Low')
                        _wbars0 = _intrabar.window_bars(intrabar_data.get(symbol), date,
                                                        next_trading_dates[symbol].get(date))
                        _dec0, _fill0 = _prearm_decision(
                            _hi0, _lo0, _pos0['stop_loss_level'], _pos0['trail_target'],
                            _wbars0, side="long")
                        if _dec0 == "stop":
                            _close_long_now(symbol, _pos0, date, _fill0,
                                            _stop_exit_reason(stop_config, _fill0, _pos0['stop_loss_level'], "long", _pos0))
                            del positions[symbol]
                        else:
                            # "arm" / "hold": _update_trailing_atr_stop arms + seeds off
                            # THIS bar's High when the target was already reached (no-op
                            # otherwise), matching the reference's same-bar arm.
                            _update_trailing_atr_stop(_pos0, df, date, stop_config, side="long")
                    # --- FILL-BAR STOP CHECK (execution_time="open", issue #426) ---
                    # An open fill leaves the rest of the bar (its Low) live against the
                    # initial stop, but the management loop only re-checks from the NEXT
                    # date, so a same-bar breach was ignored. A resting stop would have
                    # filled; close now. Not applied under "close" (the fill is the bar's
                    # last print). The trailing_atr + intrabar path above owns its case.
                    elif (execution_time == 'open' and CONFIG.get("entry_bar_stop_check", True)
                            and pd.notna(positions[symbol].get('stop_loss_level'))):
                        _pos0 = positions[symbol]
                        _lo0 = df.loc[date].get('Low')
                        if pd.notna(_lo0) and _lo0 <= _pos0['stop_loss_level']:
                            _fill0 = _coarse_stop_fill(
                                _pos0['stop_loss_level'], df.loc[date].get('Open'),
                                "long", _stop_gap_mode(stop_config, _pos0))
                            if _intrabar_on and symbol in intrabar_data:
                                _bars0 = _intrabar.window_bars(intrabar_data[symbol], date,
                                                              next_trading_dates[symbol].get(date))
                                _refined0, _ = _intrabar.resolve_stop_fill(
                                    _bars0, _pos0['stop_loss_level'], side="long")
                                if _refined0 is not None:
                                    _fill0 = _refined0
                            _close_long_now(symbol, _pos0, date, _fill0,
                                            _stop_exit_reason(stop_config, _fill0, _pos0['stop_loss_level'], "long", _pos0))
                            del positions[symbol]
                    # --- ENTRY BAR survived: signal_bar_low trail + 1-session time stop (#501) ---
                    if symbol in positions:
                        if 'sbl_max_h' in positions[symbol]:
                            _sbl_trail_update(symbol, positions[symbol], date)
                        if (_ts_cfg is not None and _ts_cfg == (1, "close")
                                and pd.notna(df.loc[date].get('Close'))):
                            _close_long_now(symbol, positions[symbol], date,
                                            df.loc[date].get('Close'), TIME_STOP_REASON)
                            del positions[symbol]

        if _delist_on:
            _liquidate_delisted(date, at_close=True)

        # --- END-OF-BAR EQUITY SNAPSHOT (issue #438) ---
        # Recorded after exits, borrow debit, covers and entries so a position
        # sold/stopped at today's open shows its realised proceeds today, and one
        # bought today is valued at today's Close. Same-bar round trips
        # (_close_*_now) are already out of `positions` / in `cash` here.
        _eob_mv = 0.0
        for symbol, pos in positions.items():
            close_price = _mtm_close(portfolio_data[symbol], date)
            if close_price is not None:
                _eob_mv += _equity_contribution(instruments[symbol], pos, close_price, side="long")
        for symbol, spos in short_positions.items():
            cur = _mtm_close(portfolio_data[symbol], date)
            if cur is not None:
                _eob_mv += _inst.unrealized_pnl(
                    instruments[symbol], spos['shares'], spos['entry_price'], cur, side="short")
        portfolio_timeline[date] = cash + _eob_mv

    exclude_open = CONFIG.get('exclude_open_positions', False)

    # --- SURVIVORSHIP BIAS: DELISTING SAFETY NET ---
    # Delisted positions are normally liquidated inside the daily loop (#431). Only
    # a position whose delisting date falls AFTER the last loop date is still open
    # here; force-close it (must precede the End-of-Backtest mark-to-market below,
    # else the delisting loss would be silently ignored) and patch the final
    # equity point, which the loop snapshotted at mark-to-market.
    survivorship_stats = {}
    if delisting_dates and CONFIG.get("include_delisted", False):
        _last_loop_date = all_dates[-1]
        for symbol, pos in list(positions.items()) + list(short_positions.items()):
            dts = _delist_ts.get(symbol)
            if dts is None or dts < pos['entry_date']:
                continue
            _is_short = symbol in short_positions
            logger.info("Delisting of %s (%s) falls after the last loop date; "
                        "closing via post-loop safety net", symbol, dts.date())
            exit_price = _close_delisted(symbol, pos, dts, "short" if _is_short else "long")
            _mtm = _mtm_close(portfolio_data[symbol], _last_loop_date)
            if _mtm is not None and pd.notna(portfolio_timeline.loc[_last_loop_date]):
                _sign = -1 if _is_short else 1
                portfolio_timeline.loc[_last_loop_date] += (
                    _sign * pos['shares'] * (exit_price - _mtm) * instruments[symbol].point_value
                    - _inst.commission(instruments[symbol], pos['shares']))
            if _is_short:
                del short_positions[symbol]
            else:
                del positions[symbol]

        _total_delisting_loss = _delist_stats["loss"]
        survivorship_stats = {
            "positions_delisted": _delist_stats["n"],
            "total_delisting_loss": _total_delisting_loss,
            "delisting_loss_pct": (_total_delisting_loss / initial_capital
                                   if initial_capital > 0 else 0.0),
        }

    # --- START: MARK-TO-MARKET LOGIC ---
    # After the main loop, check for any positions that are still open.
    # Skipped when exclude_open_positions=True (realized-only reporting mode).
    last_date = all_dates[-1]
    if positions and not exclude_open:
        for symbol, pos in list(positions.items()):
            # Value at the last-known non-NaN close (issue #320): if the symbol
            # has no bar on the union's last_date, the daily loop still valued
            # this position there, so the EoB trade must be logged to match the
            # equity curve (otherwise headline P&L diverges from the trade log).
            last_price = _mtm_close(portfolio_data[symbol], last_date)
            if last_price is not None:
                exit_date = last_date
                exit_reason = "End of Backtest"

                # --- This is the same logging logic from the main loop ---
                trade_df = portfolio_data[symbol].loc[pos['entry_date']:exit_date]
                mae_pct = (trade_df['Low'].min() - pos['entry_price']) / pos['entry_price'] if not trade_df.empty else 0.0
                mfe_pct = (trade_df['High'].max() - pos['entry_price']) / pos['entry_price'] if not trade_df.empty else 0.0
                trade_counter += 1
                _mtm_inst = instruments[symbol]
                exit_price = _inst.apply_slippage(_mtm_inst, last_price, "sell")
                commission = _inst.commission(_mtm_inst, pos['shares'])
                # We don't add to cash as this is a hypothetical close
                net_pnl = ((exit_price - pos['entry_price']) * pos['shares'] * _mtm_inst.point_value) - (2 * commission)

                # --- Initial Risk and R-Multiple ---
                _initial_sl = pos.get('initial_stop_loss_level')
                if pd.notna(_initial_sl) and _initial_sl > 0 and _initial_sl < pos['entry_price']:
                    _initial_risk_per_share = pos['entry_price'] - _initial_sl
                else:
                    _initial_risk_per_share = pos['entry_price'] * 0.01
                _r_multiple = (net_pnl / (_initial_risk_per_share * pos['shares'] * _mtm_inst.point_value)
                               if _initial_risk_per_share > 0 and pos['shares'] > 0 else None)

                log_entry = {'Symbol': symbol, 'Trade': f"Long {trade_counter}", 'EntryDate': pos['entry_date'].isoformat(), 'EntryPrice': pos['entry_price'], 'ExitDate': exit_date.isoformat(), 'ExitPrice': exit_price, 'Profit': net_pnl, 'ProfitPct': net_pnl / _inst.notional(_mtm_inst, pos['shares'], pos['entry_price']), 'Shares': pos['shares'], 'is_win': 1 if net_pnl > 0 else 0, 'HoldDuration': _hold_duration_days(pos['entry_date'], exit_date), 'MAE_pct': mae_pct, 'MFE_pct': mfe_pct, 'ExitReason': exit_reason, 'InitialRisk': _initial_risk_per_share, 'RMultiple': _r_multiple, **pos.get('features', {})}
                trade_log.append(log_entry)

    # Open SHORTS still on the book at the last bar — mark to market (parallel to longs).
    # Without this an open short vanishes from the trade log (and, if it's the only
    # trade, run returns None), even though the equity curve already carries its MTM.
    if short_positions and not exclude_open:
        for symbol, spos in list(short_positions.items()):
            last_price = _mtm_close(portfolio_data[symbol], last_date)  # last-known close (#320)
            if last_price is None:
                continue
            _s_inst = instruments[symbol]
            cover_slip = _inst.apply_slippage(_s_inst, last_price, "buy")
            commission = _inst.commission(_s_inst, spos['shares'])
            _gross = (spos['shares'] * (spos['entry_price'] - cover_slip)) * _s_inst.point_value
            net_pnl = _gross - (2 * commission) - spos.get('total_borrow_cost', 0.0)
            # hypothetical close — do not touch cash (parallel to the long EoB branch)
            trade_counter += 1
            _std = portfolio_data[symbol].loc[spos['entry_date']:last_date]
            if not _std.empty:
                _ep = spos['entry_price']
                _s_mfe = (_ep - _std['Low'].min()) / _ep
                _s_mae = (_std['High'].max() - _ep) / _ep
            else:
                _s_mfe, _s_mae = 0.0, 0.0
            _s_ir = spos.get('initial_risk')
            _s_rm = (net_pnl / (_s_ir * spos['shares'] * _s_inst.point_value)
                     if _s_ir and _s_ir > 0 and spos['shares'] > 0 else None)
            trade_log.append({
                'Symbol': symbol, 'Trade': f"Short {trade_counter}",
                'EntryDate': spos['entry_date'].isoformat(), 'EntryPrice': spos['entry_price'],
                'ExitDate': last_date.isoformat(), 'ExitPrice': cover_slip,
                'Profit': net_pnl, 'ProfitPct': net_pnl / spos['notional'] if spos['notional'] > 0 else 0,
                'Shares': spos['shares'], 'PosSizeMult': spos.get('size_mult', 1.0),
                'is_win': 1 if net_pnl > 0 else 0,
                'HoldDuration': _hold_duration_days(spos['entry_date'], last_date),
                'MAE_pct': _s_mae, 'MFE_pct': _s_mfe, 'ExitReason': "End of Backtest",
                'InitialRisk': _s_ir if (_s_ir and _s_ir > 0) else 0.0, 'RMultiple': _s_rm,
                'VolumeImpact_bps': round(spos.get('entry_impact_bps', 0.0), 1),
            })
            trade_log[-1].update(spos.get('features', {}))
    # --- END: MARK-TO-MARKET LOGIC ---

    pnl_list = [t['Profit'] for t in trade_log]
    if not pnl_list:
        # #387: report BEFORE the early return, not after it. The zero-trade
        # run is the case this whole mechanism exists for -- "select a sizing
        # method and change nothing else" produces exactly this, and it reads
        # as a strategy finding. Logging only on the success path would have
        # left the headline case silent, which is the defect being fixed.
        # Caught by this ticket's own tests, not by inspection.
        if not _shadow:
            _sizing_diag.log_report()
            if _cand_log_on and entry_candidates:
                # The zero-trade run returns None (callers branch on it), so the
                # candidate log cannot ride home on the result; summarise it here
                # instead of dropping it (#500 QA round 2).
                _why = pd.Series([c["skipped_reason"] for c in entry_candidates]).value_counts()
                logger.warning("No trades: %d entry candidates, all skipped (%s)",
                               len(entry_candidates),
                               ", ".join(f"{k}={v}" for k, v in _why.items()))
        return None

    duration_list = [t['HoldDuration'] for t in trade_log]
    if exclude_open:
        # Realized-only: headline P&L is the sum of closed trade profits only.
        final_pnl_percent = sum(pnl_list) / initial_capital
    else:
        final_pnl_percent = (portfolio_timeline.dropna().iloc[-1] / initial_capital) - 1
    metrics = calculate_advanced_metrics(pnl_list, portfolio_timeline.dropna(), duration_list, initial_capital=initial_capital)

    # #387. Logged once per run rather than per site: the ADV cap is armed by
    # default and fires per entry, so a per-site warning is thousands of lines
    # on a thin universe and gets filtered out within a day. The counts also go
    # on the result, so a test asserts them instead of scraping a log.
    if not _shadow:
        _sizing_diag.log_report()

    if _cand_log_on and CONFIG.get("shadow_skipped_candidates", False):
        _attach_shadow_returns(entry_candidates, portfolio_data, signals, initial_capital,
                               allocation_pct, spy_df, vix_df, tnx_df, stop_config,
                               signal_aux, intrabar_data, split_events=split_events)
    _extra = {"entry_candidates": entry_candidates} if _cand_log_on else {}

    return {**metrics, "pnl_percent": final_pnl_percent, "Trades": len(pnl_list),
            "trade_pnl_list": pnl_list, "trade_log": trade_log, "initial_capital": initial_capital,
            "portfolio_timeline": portfolio_timeline.dropna(),
            "sizing_diagnostics": _sizing_diag.as_dict(), **survivorship_stats, **_extra}


# Skip reasons that are selection / budget effects -- the ones a shadow return
# is meant to audit. Structural refusals (duplicate symbol, PIT, gap) are not
# trades the book chose against, so they get no shadow.
_SHADOW_REASONS = frozenset({"cash", "heat", "bar_risk", "bar_count", "adv"})


def _attach_shadow_returns(candidates, portfolio_data, signals, initial_capital,
                           allocation_pct, spy_df, vix_df, tnx_df, stop_config,
                           signal_aux, intrabar_data, split_events=None):
    """Hypothetical outcome of every budget-skipped candidate (#500).

    Each one is re-run through ``run_portfolio_simulation`` itself -- the same
    fills, stops, trail, time stop and strategy exits -- as the only position in
    an otherwise empty one-symbol book, entered on the bar it was skipped. Only
    the candidate's own entry signal is kept; later exit signals stay. The
    frame is cut ``shadow_horizon_bars`` (default 260) after the fill, so a
    trade still open there is marked at that close (ExitReason "End of
    Backtest"). Adds ShadowReturnPct / ShadowExitDate / ShadowExitReason.
    """
    horizon = int(CONFIG.get("shadow_horizon_bars", 260) or 260)
    for c in candidates:
        if c.get("Taken") or c.get("skipped_reason") not in _SHADOW_REASONS:
            continue
        sym = c["Symbol"]
        df = portfolio_data.get(sym)
        if df is None or c.get("SignalDate") is None:
            continue
        fill = pd.Timestamp(c["Date"])
        sig_d = pd.Timestamp(c["SignalDate"])
        if fill.tzinfo is None and df.index.tz is not None:
            fill, sig_d = fill.tz_localize(df.index.tz), sig_d.tz_localize(df.index.tz)
        if fill not in df.index or sig_d not in df.index:
            continue
        i_sig, i_fill = df.index.get_loc(sig_d), df.index.get_loc(fill)
        sub = df.iloc[max(0, i_sig - 300): i_fill + horizon + 1]
        sig = signals[sym].reindex(sub.index).astype(float).copy()
        if c["Side"] == "long":
            # -2 also exits a long: keep it as an exit (-1), drop every other entry.
            sig[sig == 1] = 0.0
            sig[sig == -2] = -1.0
            sig.loc[sig_d] = 1.0
        else:
            # a 1 never covers a short; drop it and every other short entry.
            sig[(sig == 1) | (sig == -2)] = 0.0
            sig.loc[sig_d] = -2.0
        aux = None
        if signal_aux and sym in signal_aux:
            aux = {sym: signal_aux[sym].reindex(sub.index)}
        ib = {sym: intrabar_data[sym]} if intrabar_data and sym in intrabar_data else None
        res = run_portfolio_simulation(
            {sym: sub}, {sym: sig}, initial_capital, allocation_pct, spy_df, vix_df,
            tnx_df, stop_config, intrabar_data=ib, start_date=fill, signal_aux=aux,
            _shadow=True,
            split_events=({sym: split_events[sym]} if split_events and sym in split_events
                          else ({} if split_events is not None else None)))
        if not res:
            continue
        t = next((t for t in res["trade_log"]
                  if pd.Timestamp(t["EntryDate"]) == fill.tz_localize(None)
                  or t["EntryDate"] == fill.isoformat()), None)
        if t is not None:
            c["ShadowReturnPct"] = t["ProfitPct"]
            c["ShadowExitDate"] = t["ExitDate"]
            c["ShadowExitReason"] = t["ExitReason"]
