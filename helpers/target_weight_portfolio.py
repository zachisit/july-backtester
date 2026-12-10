"""helpers/target_weight_portfolio.py

Fully funded **target-weight portfolio** engine (issue #487).

The classic engine (:mod:`helpers.portfolio_simulations`) simulates one
independent position per symbol, sized as a fraction of equity, and reports a
closed-trade log. That shape cannot express a *basket* strategy whose signal is
a set of portfolio weights across several products held at once, with an
idle-cash sleeve, partial rebalances that never "close" a trade, and a cash
account that may only buy with settled money.

This module is that explicit, separate path. It never touches the single-asset
engine; strategies opt in by registering with
:func:`helpers.registry.register_target_weight`.

Accounting contract
-------------------
* **Fully funded, cash account.** No borrowing, no negative cash, no negative
  share counts, no short-sale proceeds. Inverse exposure is obtained by
  *holding* an inverse product, never by shorting one. Violations raise.
* **Information timing.** Target weights are produced from data up to and
  including the close of session ``t-1`` and evaluated at the **open of
  session t**. Session 0 has no prior signal: the whole account starts in the
  cash sleeve.
* **Rebalance rule.** Trade only when (a) it is the first session, (b) a held
  risk product has a zero target weight, (c) the sign of the signed exposure
  changes, (d) a risk product with a positive target is not held, or
  (e) ``|target exposure - current exposure| > band``. Exposure is
  ``sum(exposure_coeff[s] * value[s]) / NAV`` (``band_basis="exposure"``), or
  the largest absolute risk-weight drift when the strategy declares no
  exposure coefficients (``band_basis="weights"``).
* **Settlement.** Sale proceeds become a *receivable* that settles on the
  ``lag``-th eligible settlement session after the trade date. Three modes:

  - ``"settled_only"``: only settled cash may buy; receivables are part of NAV
    but cannot be spent. Stricter than Regulation T, so it understates what a
    real cash account can do (PR #489 review).
  - ``"gfv_aware"``: the Reg T cash-account rule. Risk-product purchases may
    use unsettled sale proceeds, but shares bought that way are *restricted*
    and are never sold before the proceeds that paid for them settle (selling
    them earlier is a good-faith violation). The cash sleeve is bought with
    settled cash only.
  - ``"immediate"``: reuses proceeds at the same open with no restriction. A
    non-deployable upper bound: it can commit good-faith violations.
* **Stale intentions are never executed.** Each open re-reads the latest
  prior-close target; there is no order queue.
* **Idle cash.** Every open, all settled cash left after the desired risk
  purchases is parked in the cash-sleeve product (e.g. SGOV) — that is the
  only "interest" the account earns; none is added on top.
* **Costs.** ``cost_bps[symbol]`` per traded notional on both sales and
  purchases, including the initial cash-sleeve purchase. Fractional units, no
  minimum commission, no terminal liquidation.
* **Prices.** The engine applies whatever Open/Close it is given and adds no
  cash flows. Distributions are therefore only included when the inputs are
  total-return adjusted; the runner records (and by default enforces) whether
  the data provider certifies that (see ``price_basis`` in
  :mod:`helpers.target_weight_runner`).

Phase 0A options (private-strategies-2#2), all off by default: an explicit
rebalance calendar (``rebalance_signal_dates``), point-in-time eligibility with
a hold-through or forced-exit policy (``eligible`` / ``pit_exit_policy``),
symbols that list and end mid-run (``allow_missing_prices``) and a
terminal-event hook (``terminal_events`` / :class:`TerminalEvent`). With all of
them at their defaults the engine is byte-for-byte the band engine described
above. :func:`active_plus_sleeve_weights` builds netted "N active slots +
equal-weight benchmark sleeve" targets.

The trade loop is a generalisation of the frozen standalone ledger in
private-strategies PR #179 (``sgov_study.simulate_funded``); arithmetic order
is preserved so that a run on the same inputs reproduces it to machine
precision (see ``scripts/vix_evrp_parity.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

SETTLED_ONLY = "settled_only"
GFV_AWARE = "gfv_aware"
IMMEDIATE = "immediate"
_SETTLEMENT_MODES = (SETTLED_ONLY, GFV_AWARE, IMMEDIATE)
#: Modes that carry sale proceeds as receivables on a settlement calendar.
_RECEIVABLE_MODES = (SETTLED_ONLY, GFV_AWARE)

#: US equities: T+2 before the SEC T+1 cut-over on 2024-05-28, T+1 after.
DEFAULT_SETTLEMENT_RULES = (("1900-01-01", 2), ("2024-05-28", 1))


#: PIT exit policies for ``simulate_target_weights(eligible=...)`` (Phase 0A,
#: private-strategies-2#2). Membership always gates new buys; the policy only
#: decides what happens to a name already held when it leaves the universe.
PIT_HOLD_THROUGH = "hold_through"
PIT_FORCE_EXIT = "force_exit"
_PIT_POLICIES = (PIT_HOLD_THROUGH, PIT_FORCE_EXIT)


class FundingViolation(AssertionError):
    """Raised when a simulated account would borrow or hold a negative amount."""


class MissingTerminalEvent(ValueError):
    """A held symbol's price data ended and no terminal event settles it.

    Raised only with ``allow_missing_prices=True``. The end of a symbol's bars
    is not evidence of a delisting: it can be a stale or truncated file. A
    position is therefore never silently marked at its last close forever; the
    caller must supply a :class:`TerminalEvent` that says what the holder
    received.
    """


@dataclass(frozen=True)
class TerminalEvent:
    """How a held security leaves the data (Phase 0A engine hook).

    On the first session on or after ``date`` (before that session's trades),
    every share held of the security is replaced by ``cash_per_share`` of
    settled cash plus ``ratio`` shares of ``successor``. Pure cash deals set
    ``successor=None``; stock deals set ``cash_per_share=0``; mixed deals set
    both; a bankruptcy with no recovery is ``TerminalEvent(date)`` (zero cash,
    no successor). The settlement is a corporate action, so it carries no
    trading cost. Once settled the security can never be bought again.

    ``successor`` must be another risk symbol of the run, with a usable price
    on the settlement session (so NAV can mark the new shares).
    """

    date: object
    cash_per_share: float = 0.0
    successor: str | None = None
    ratio: float = 0.0
    note: str = ""


@dataclass
class TargetWeightResult:
    """Output of :func:`simulate_target_weights`."""

    ledger: pd.DataFrame            # one row per session
    fills: pd.DataFrame             # one row per executed sale / purchase
    symbols: list                   # all held symbols, cash sleeve last
    cash_symbol: str
    initial_capital: float
    settlement: str
    settlement_map: dict = field(default_factory=dict)
    #: gfv_aware only: one row per restricted lot (Date, Symbol, Shares, FreeDate):
    #: shares bought with unsettled proceeds that may not be sold before FreeDate.
    restrictions: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(
        columns=["Date", "Symbol", "Shares", "FreeDate"]))
    #: Phase 0A options only (empty otherwise): one row per terminal-event
    #: settlement, PIT forced exit, deferred forced exit and blocked buy
    #: (Date, Symbol, Event, Detail).
    events: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(
        columns=["Date", "Symbol", "Event", "Detail"]))

    @property
    def nav(self) -> pd.Series:
        return self.ledger["nav"]

    @property
    def returns(self) -> pd.Series:
        return self.ledger["return"]


# ---------------------------------------------------------------------------
# Settlement calendar
# ---------------------------------------------------------------------------

def settlement_lag(date: pd.Timestamp, rules=DEFAULT_SETTLEMENT_RULES) -> int:
    """Settlement lag (in eligible sessions) in force on *date*."""
    lag = None
    for effective, value in sorted(((pd.Timestamp(d), int(v)) for d, v in rules)):
        if date >= effective:
            lag = value
    if lag is None:
        raise ValueError(f"No settlement rule covers {date.date()}")
    if lag < 1:
        raise ValueError("settlement lag must be >= 1 session; use settlement='immediate' "
                         "for same-open reuse of proceeds")
    return lag


def xnys_sessions(start, end) -> pd.DatetimeIndex:
    """US equity sessions, including exchange-only closures and unscheduled holidays."""
    import exchange_calendars as xcals
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    cal = xcals.get_calendar("XNYS", start=start - pd.Timedelta(days=7),
                             end=end + pd.Timedelta(days=7))
    dates = cal.sessions.tz_localize(None)
    return dates[(dates >= start) & (dates <= end)]


def settlement_dates(sessions: pd.DatetimeIndex, rules=DEFAULT_SETTLEMENT_RULES,
                     exclude_federal_holidays: bool = True) -> dict:
    """Map each trade date in *sessions* to the date its proceeds settle.

    Eligible settlement days are XNYS sessions minus
    US federal (bank) holidays when *exclude_federal_holidays*. Excluding bank
    holidays on which the exchange is open (Columbus Day, Veterans Day) is the
    conservative cash-account assumption used by the PR #179 study; it is not
    a certified broker clearing calendar.
    """
    sessions = pd.DatetimeIndex(sessions)
    if sessions.tz is not None:
        sessions = sessions.tz_localize(None)
    if sessions.empty:
        return {}
    last = sessions[-1] + pd.Timedelta(days=14 + 3 * max(int(lag) for _, lag in rules))
    eligible = xnys_sessions(sessions[0], last)
    if exclude_federal_holidays:
        # Note: USFederalHolidayCalendar moves a Saturday holiday to the
        # preceding Friday (e.g. 2021-06-18, 2021-12-31, 2023-11-10), which the
        # Federal Reserve does not observe. Those NYSE sessions are therefore
        # treated as non-settlement days: slightly more conservative than the
        # bank calendar, and kept for parity with the PR #179 study.
        from pandas.tseries.holiday import USFederalHolidayCalendar
        holidays = USFederalHolidayCalendar().holidays(start=sessions[0], end=eligible[-1])
        eligible = eligible[~eligible.isin(holidays)]
    result = {}
    for date in sessions:
        lag = settlement_lag(date, rules)
        future = eligible[eligible > date]
        result[date] = future[lag - 1]
    return result


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

def _validate_inputs(opens, closes, targets, risk_symbols, cash_symbol, allow_missing=False):
    symbols = list(risk_symbols) + [cash_symbol]
    if cash_symbol in risk_symbols:
        raise ValueError("cash_symbol must not also be a risk symbol")
    for name, frame in (("opens", opens), ("closes", closes)):
        missing = [s for s in symbols if s not in frame.columns]
        if missing:
            raise ValueError(f"{name} is missing columns {missing}")
    if not opens.index.equals(closes.index) or not opens.index.equals(targets.index):
        raise ValueError("opens, closes and targets must share one session index")
    if not opens.index.is_monotonic_increasing or not opens.index.is_unique:
        raise ValueError("session index must be unique and increasing")
    op = opens[symbols].to_numpy(dtype=float)
    cl = closes[symbols].to_numpy(dtype=float)
    if allow_missing:
        # Risk symbols may lack a bar (NaN) before they list, after their data
        # ends, or in a gap. A price that IS given must still be finite and
        # positive, and the cash sleeve must trade every session.
        for arr in (op, cl):
            given = ~np.isnan(arr)
            if np.isinf(arr).any() or (arr[given] <= 0).any() or not given[:, -1].all():
                raise ValueError("allow_missing_prices: prices must be NaN (no bar) or finite and "
                                 "positive, and the cash sleeve must have a price on every session")
    elif not np.isfinite(op).all() or not np.isfinite(cl).all() or (op <= 0).any() or (cl <= 0).any():
        raise ValueError("Open/Close prices must be finite and positive on every session")
    missing = [s for s in risk_symbols if s not in targets.columns]
    if missing:
        raise ValueError(f"targets is missing risk-symbol columns {missing}")
    if getattr(opens.index, "tz", None) is not None:
        raise ValueError("session index must be tz-naive dates")
    w = targets[list(risk_symbols)].to_numpy(dtype=float)
    if not np.isfinite(w).all():
        raise ValueError("target weights contain NaN/inf")
    if (w < 0).any():
        raise ValueError("negative target weights would require shorting; hold an inverse product instead")
    if (w.sum(axis=1) > 1 + 1e-12).any():
        raise ValueError("risk weights above 100% would require borrowing")
    return symbols, op, cl, w


def _validate_costs(cost_bps, symbols) -> np.ndarray:
    """Per-symbol fee rate (fraction of traded notional), in *symbols* order.

    A key that is not a traded symbol is refused rather than ignored: a
    mistyped override (``"vixy"``) would otherwise run at the default cost and
    look like a completed stress run. Fees must be finite, ``>= 0`` (a negative
    fee would create NAV) and below 100% of notional.
    """
    cost_bps = dict(cost_bps or {})
    unknown = [k for k in cost_bps if k not in symbols]
    if unknown:
        raise ValueError(f"cost_bps has keys that are not traded symbols: {unknown}. "
                         f"Traded symbols (case-sensitive): {list(symbols)}")
    try:
        bps = np.array([float(cost_bps.get(s, 0.0)) for s in symbols], dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"cost_bps values must be numbers of basis points: {exc}") from exc
    bad = [s for s, v in zip(symbols, bps) if not (np.isfinite(v) and 0 <= v < 10000)]
    if bad:
        raise ValueError(f"cost_bps must be finite, >= 0 and < 10000 bps; invalid for {bad}")
    return bps / 10000


def _signal_sessions(dates: pd.DatetimeIndex, schedule) -> set:
    """Snap an explicit list of signal (decision-close) dates onto *dates*.

    An entry that is not a session snaps to the last session on or before it
    (a Saturday decision is the Friday close). Entries before the first
    session are dropped with a warning; an entry on or after the last session
    can execute nothing (there is no next open) and is also warned about.
    Returns the set of session positions ``i`` whose close is a decision; the
    fill is the open of ``i + 1``.
    """
    import logging
    log = logging.getLogger(__name__)
    if isinstance(schedule, (str, bytes)) or not hasattr(schedule, "__iter__"):
        raise ValueError("rebalance_signal_dates must be a list of dates")
    entries = list(schedule)
    if not entries:
        raise ValueError("rebalance_signal_dates is empty: no rebalance would ever run")
    out, before, after = set(), [], []
    for raw in entries:
        d = pd.Timestamp(raw)
        if pd.isna(d):
            raise ValueError(f"rebalance_signal_dates contains a missing date: {raw!r}")
        if d.tz is not None:
            raise ValueError(f"rebalance_signal_dates entry {raw!r} is tz-aware; pass naive dates")
        i = int(dates.searchsorted(d.normalize(), side="right")) - 1
        if i < 0:
            before.append(str(raw))
            continue
        if i >= len(dates) - 1:
            after.append(str(raw))
        out.add(i)
    if before:
        log.warning("rebalance_signal_dates: %d date(s) before the first session dropped: %s",
                    len(before), before)
    if after:
        log.warning("rebalance_signal_dates: %d date(s) on/after the last session execute "
                    "nothing: %s", len(after), after)
    return out


def _validate_eligible(eligible, dates, risk_symbols, policy) -> np.ndarray:
    """Boolean PIT membership matrix (sessions x risk symbols)."""
    if policy not in _PIT_POLICIES:
        raise ValueError(f"eligible= needs pit_exit_policy in {_PIT_POLICIES}, got {policy!r}")
    if not isinstance(eligible, pd.DataFrame) or not eligible.index.equals(dates):
        raise ValueError("eligible must be a DataFrame on the same session index as opens")
    missing = [s for s in risk_symbols if s not in eligible.columns]
    if missing:
        raise ValueError(f"eligible is missing risk-symbol columns {missing}")
    frame = eligible[list(risk_symbols)]
    if frame.isna().to_numpy().any():
        raise ValueError("eligible must not contain missing values (True/False per session)")
    return frame.to_numpy(dtype=bool)


def _validate_terminal_events(events, risk_symbols) -> dict:
    """``{symbol: TerminalEvent}`` with dates as naive Timestamps."""
    out = {}
    for sym, ev in (events or {}).items():
        if isinstance(ev, dict):
            ev = TerminalEvent(**ev)
        if not isinstance(ev, TerminalEvent):
            raise ValueError(f"terminal_events[{sym!r}] must be a TerminalEvent or a dict of its fields")
        if sym not in risk_symbols:
            raise ValueError(f"terminal_events key {sym!r} is not a risk symbol")
        date = pd.Timestamp(ev.date)
        if pd.isna(date) or date.tz is not None:
            raise ValueError(f"terminal_events[{sym!r}].date must be a naive date, got {ev.date!r}")
        cash, ratio = float(ev.cash_per_share), float(ev.ratio)
        if not (np.isfinite(cash) and cash >= 0 and np.isfinite(ratio) and ratio >= 0):
            raise ValueError(f"terminal_events[{sym!r}]: cash_per_share and ratio must be finite and >= 0")
        if (ev.successor is None) != (ratio == 0):
            raise ValueError(f"terminal_events[{sym!r}]: give a successor with ratio > 0, or neither")
        if ev.successor is not None and (ev.successor not in risk_symbols or ev.successor == sym):
            raise ValueError(f"terminal_events[{sym!r}].successor {ev.successor!r} must be another "
                             f"risk symbol of the run")
        out[sym] = TerminalEvent(date=date.normalize(), cash_per_share=cash,
                                 successor=ev.successor, ratio=ratio, note=ev.note)
    return out


def active_plus_sleeve_weights(selected, sleeve, slot_weight: float = 0.10,
                               n_slots: int = 10) -> dict:
    """Net target weights for "N active slots + an equal-weight benchmark sleeve".

    Each of the ``selected`` names (at most ``n_slots``) gets ``slot_weight``.
    The unfilled slots' weight, ``slot_weight * (n_slots - len(selected))``, is
    spread equally over ``sleeve`` (the eligible universe, held directly).
    A name in both gets the **sum** (the holdings are netted into one
    position), so the engine trades only the net change. Returns
    ``{symbol: weight}``; the weights sum to ``slot_weight * n_slots`` (1.0 for
    the defaults), or to the active part alone when ``sleeve`` is empty.
    """
    selected, sleeve = list(dict.fromkeys(selected)), list(dict.fromkeys(sleeve))
    if len(selected) > n_slots:
        raise ValueError(f"{len(selected)} selected names exceed n_slots={n_slots}")
    if not (np.isfinite(slot_weight) and slot_weight > 0 and slot_weight * n_slots <= 1 + 1e-12):
        raise ValueError("slot_weight must be positive and slot_weight * n_slots <= 1")
    out = {s: slot_weight for s in selected}
    spare = slot_weight * (n_slots - len(selected))
    if sleeve and spare > 0:
        each = spare / len(sleeve)
        for s in sleeve:
            out[s] = out.get(s, 0.0) + each
    return out


def _pay_gfv(amount, cash, receivables, lots, unit_cost):
    """Fund a gfv_aware risk purchase: settled cash first, then receivables.

    Receivables are consumed earliest-settling first and reduced in place.
    The shares paid for with each receivable become a restricted lot that is
    free on that receivable's settlement date. ``unit_cost`` is the all-in
    cost of one share (price x (1 + fee)). The caller deducts the settled-cash
    part from ``cash``. Returns ``[(settlement_date, amount), ...]`` of the
    receivables used.
    """
    used_list = []
    rest = amount - min(max(cash, 0.0), amount)
    for rec in sorted(receivables, key=lambda r: r[0]):
        if rest <= 0:
            break
        used = min(rec[1], rest)
        if used <= 0:
            continue
        rec[1] -= used
        rest -= used
        lots.append([rec[0], used / unit_cost])
        used_list.append((rec[0], used))
    receivables[:] = [r for r in receivables if r[1] > 0]
    if rest > 1e-9 * max(amount, 1.0):
        raise FundingViolation("gfv_aware purchase exceeds settled cash plus receivables")
    return used_list


def simulate_target_weights(
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    targets: pd.DataFrame,
    risk_symbols: list,
    cash_symbol: str,
    *,
    exposure: dict | None = None,
    band: float = 0.02,
    cost_bps: dict | None = None,
    settlement: str = SETTLED_ONLY,
    settle_map: dict | None = None,
    settlement_rules=DEFAULT_SETTLEMENT_RULES,
    initial_capital: float = 1.0,
    rebalance_signal_dates=None,
    eligible: pd.DataFrame | None = None,
    pit_exit_policy: str | None = None,
    allow_missing_prices: bool = False,
    terminal_events: dict | None = None,
) -> TargetWeightResult:
    """Simulate a fully funded basket that tracks prior-close target weights.

    Parameters
    ----------
    opens, closes : DataFrame
        Adjusted Open/Close per symbol (columns) on every session (index).
        Every risk symbol and the cash sleeve must trade on every session.
    targets : DataFrame
        Target **risk** weights decided at each session's close, same index.
        The cash-sleeve weight is ``1 - sum(risk weights)``. Row ``t`` is
        executed at the open of row ``t+1``.
    risk_symbols : list
        Risk products, in purchase-priority order.
    cash_symbol : str
        The idle-cash product (bought with every dollar of settled cash).
    exposure : dict, optional
        Signed underlying exposure per unit of value (e.g. VIXY ``+1``, SVXY
        ``-0.5``). Selects ``band_basis="exposure"``; ``None`` bands on the
        largest risk-weight drift instead.
    band : float
        Rebalance tolerance (0.02 = 2 percentage points).
    cost_bps : dict
        Per-symbol cost in basis points of traded notional (default 0). Keys
        must be traded symbols; values finite, ``>= 0`` and ``< 10000``.
    settlement : "settled_only" | "gfv_aware" | "immediate"
    settle_map : dict, optional
        Precomputed ``{trade_date: settlement_date}``; derived from the session
        calendar and *settlement_rules* when omitted.
    initial_capital : float
        Starting cash, all of it placed in the cash sleeve on session 0.

    Phase 0A options (private-strategies-2#2). All default off; with every one
    at its default the simulation is the unchanged band engine above.

    rebalance_signal_dates : list of dates, optional
        Explicit rebalance calendar. Each entry is a **decision close** (snapped
        to the last session on or before it); the book is re-formed to that
        close's targets at the **next session's open**, and only then. The band
        and product entry/exit triggers are off: every position, retained ones
        included, is reset to its target weight on each scheduled rebalance
        and left to drift in between. Session 0 still parks the capital in the
        cash sleeve.
    eligible : DataFrame of bool, optional
        Point-in-time membership per session close (same index, risk-symbol
        columns). A name that is not eligible at the decision close cannot be
        bought or topped up at the next open: its desired value is capped at
        what is held, and the freed weight stays in the cash sleeve. Requires
        ``pit_exit_policy``.
    pit_exit_policy : "hold_through" | "force_exit"
        What happens to a held name that stops being eligible.
        ``"hold_through"``: nothing until a rebalance; the strategy's target
        then applies (capped at the holding, so it can be kept or reduced but
        never increased). ``"force_exit"``: the whole position is sold at the
        next open, on or off schedule (``Reason="pit_forced_exit"``).
    allow_missing_prices : bool
        Risk symbols may have NaN Open/Close (not yet listed, data ended, or a
        gap). A symbol with no Open cannot trade that session: a held one keeps
        its shares (marked at its last close; a forced exit waits for the next
        Open), an unheld one is not bought (its weight stays in the cash
        sleeve). A held symbol whose data has **ended** (after its last bar)
        must be settled by ``terminal_events``; otherwise
        :class:`MissingTerminalEvent` is raised, because missing bars are not a
        delisting.
    terminal_events : dict, optional
        ``{symbol: TerminalEvent}``: settle a held security into cash and/or a
        successor at its effective date (see :class:`TerminalEvent`).
    """
    if settlement not in _SETTLEMENT_MODES:
        raise ValueError(f"settlement must be one of {_SETTLEMENT_MODES}, got {settlement!r}")
    if not (np.isfinite(initial_capital) and initial_capital > 0):
        raise ValueError("initial_capital must be positive and finite")
    if not (np.isfinite(band) and band >= 0):
        raise ValueError("band must be finite and >= 0")
    risk_symbols = list(risk_symbols)
    symbols, op, cl, risk_w = _validate_inputs(opens, closes, targets, risk_symbols, cash_symbol,
                                               allow_missing=allow_missing_prices)
    dates = opens.index
    n_risk = len(risk_symbols)
    fees = _validate_costs(cost_bps, symbols)
    # --- Phase 0A options (all off by default -> the band engine, unchanged) ---
    schedule = None if rebalance_signal_dates is None else _signal_sessions(dates, rebalance_signal_dates)
    if eligible is None and pit_exit_policy is not None:
        raise ValueError("pit_exit_policy needs eligible= (a PIT membership frame)")
    member = None if eligible is None else _validate_eligible(eligible, dates, risk_symbols,
                                                              pit_exit_policy)
    events_in = _validate_terminal_events(terminal_events, risk_symbols)
    if (member is not None or allow_missing_prices) and schedule is None:
        # Under the band rule a target the engine refuses to fill (ineligible or
        # unpriced) would re-fire "product entry" and fully rebalance every session.
        raise ValueError("eligible= and allow_missing_prices=True need rebalance_signal_dates "
                         "(an explicit calendar)")
    extended = (schedule is not None or member is not None or allow_missing_prices
                or bool(events_in))
    if extended:
        # Marks: the Open where there is one, else the last Close before it; the
        # Close where there is one, else the last Close. Never-traded -> 0 (a
        # symbol can only be held after a filled buy, so 0 x 0 shares).
        last_close = pd.DataFrame(cl).ffill().to_numpy()
        prior_close = np.vstack([np.full((1, len(symbols)), np.nan), last_close[:-1]])
        tradable = np.isfinite(op)
        mark_op = np.nan_to_num(np.where(tradable, op, prior_close), nan=0.0)
        mark_cl = np.nan_to_num(last_close, nan=0.0)
        has_close = np.isfinite(cl[:, :n_risk])
        last_bar = np.where(has_close.any(axis=0),
                            len(dates) - 1 - np.argmax(has_close[::-1], axis=0), -1)
        sym_index = {s: j for j, s in enumerate(symbols)}
        event_at = {}   # session position -> [symbol index, ...] settling then
        for sym, ev in events_in.items():
            pos = int(dates.searchsorted(ev.date, side="left"))
            event_at.setdefault(pos, []).append(sym_index[sym])
        has_event = np.zeros(n_risk, dtype=bool)
        for sym in events_in:
            has_event[sym_index[sym]] = True
        terminated = np.zeros(n_risk, dtype=bool)
    else:
        mark_op, mark_cl, tradable = op, cl, None
    event_log: list = []
    coeffs = None
    if exposure is not None:
        missing = [s for s in risk_symbols if not float(exposure.get(s, 0.0))]
        if missing:
            raise ValueError(f"exposure must give every risk symbol a non-zero coefficient; "
                             f"missing/zero for {missing}. Use exposure=None to band on weights.")
        if ((risk_w > 0).sum(axis=1) > 1).any():
            raise ValueError("band_basis='exposure' needs at most one risk product targeted per "
                             "session (otherwise exposure does not identify the basket); "
                             "use exposure=None to band on per-product weights")
        coeffs = [float(exposure.get(s, 0.0)) for s in symbols]
    if settlement in _RECEIVABLE_MODES and settle_map is None:
        settle_map = settlement_dates(dates, settlement_rules)
    settle_map = settle_map or {}

    scale = float(initial_capital)
    tiny = 1e-14 * scale

    def _exposure(values, total):
        acc = 0.0
        for c, v in zip(coeffs, values):
            acc += c * v
        return float(acc) / total

    def _basket(i):
        if i == 0:
            w = np.zeros(len(symbols))
        else:
            w = np.zeros(len(symbols))
            w[:n_risk] = risk_w[i - 1]
        w[-1] = 1 - w[:n_risk].sum()
        if extended and -1e-12 <= w[-1] < 0:
            # Hundreds of equal weights can sum to 1 + 1e-16; _validate_inputs
            # already accepts up to 1 + 1e-12, so do not call that leverage.
            w[-1] = 0.0
        if w.min() < 0 or not np.isfinite(w).all():
            raise FundingViolation("Basket would require leverage")
        return w

    gfv = settlement == GFV_AWARE
    q = np.zeros(len(symbols))
    # gfv_aware: per risk product, [free_date, shares] lots bought with unsettled
    # proceeds. They may not be sold before free_date (good-faith violation).
    restricted: list = [[] for _ in range(n_risk)]
    cash, previous = scale, scale
    receivables: list = []
    rows, fills, lot_log = [], [], []
    for i, date in enumerate(dates):
        due = sum(value for when, value in receivables if when <= date)
        cash += due
        receivables = [[when, value] for when, value in receivables if when > date]
        pending = sum(value for _, value in receivables)
        if gfv:
            for j in range(n_risk):
                restricted[j] = [lot for lot in restricted[j] if lot[0] > date]
        if extended:
            # Terminal events settle before anything else at this open.
            for j in event_at.get(i, ()):
                ev = events_in[symbols[j]]
                shares = q[j]
                terminated[j] = True
                if shares > 0:
                    cash += shares * ev.cash_per_share
                    if ev.successor is not None:
                        s = sym_index[ev.successor]
                        if not mark_op[i, s] > 0:
                            raise ValueError(f"{date.date()}: terminal event for {symbols[j]} "
                                             f"needs a price for successor {ev.successor}")
                        q[s] += shares * ev.ratio
                    q[j] = 0.0
                    if gfv:
                        restricted[j] = []
                event_log.append({"Date": date, "Symbol": symbols[j], "Event": "terminal_settlement",
                                  "Detail": (f"shares={shares!r} cash_per_share={ev.cash_per_share!r} "
                                             f"successor={ev.successor} ratio={ev.ratio!r} {ev.note}").strip()})
            ended = (q[:n_risk] > 0) & (i > last_bar) & ~has_event
            if ended.any():
                names = [risk_symbols[j] for j in np.flatnonzero(ended)]
                raise MissingTerminalEvent(
                    f"{date.date()}: price data ended for held {names} and no terminal event "
                    f"settles them. Missing bars are not a delisting: pass terminal_events with "
                    f"what the holder received (cash, successor shares, or nothing).")
        old = q * mark_op[i]
        before = float(old.sum()) + cash + pending
        weights = _basket(i)
        if coeffs is not None:
            target = _exposure(weights, 1.0)
            current = _exposure(old, before)
            drift_trigger = np.sign(target) != np.sign(current) or abs(target - current) > band
        else:
            target = float(weights[:n_risk].sum())
            current = float(old[:n_risk].sum()) / before
            drift = np.abs(weights[:n_risk] - old[:n_risk] / before)
            drift_trigger = bool(n_risk and drift.max() > band)
        product_exit = bool(np.any((q[:n_risk] > 0) & (weights[:n_risk] == 0)))
        product_entry = bool(np.any((q[:n_risk] == 0) & (weights[:n_risk] > 0)))
        rebalance = i == 0 or product_exit or product_entry or drift_trigger
        forced = None
        if schedule is not None:
            # Explicit calendar: trade only at the open after a decision close.
            rebalance = i == 0 or (i - 1) in schedule
        if member is not None and pit_exit_policy == PIT_FORCE_EXIT and i > 0:
            forced = (q[:n_risk] > 0) & ~member[i - 1]
            if not forced.any():
                forced = None
        cost = turnover = 0.0
        if rebalance or forced is not None:
            if rebalance:
                # Plan the allocation on post-cost NAV; purchases below are still
                # limited to settled cash.
                after = before
                for _ in range(20):
                    after = before - float((fees * np.abs(weights * after - old)).sum())
                desired_values = weights * after
            else:
                # Off-schedule forced exit: sell those names, leave the rest.
                desired_values = old.copy()
            reasons = ["rebalance"] * len(symbols)
            if extended:
                if forced is not None:
                    for j in np.flatnonzero(forced):
                        desired_values[j] = 0.0
                        reasons[j] = "pit_forced_exit"
                for j in range(n_risk):
                    if not tradable[i, j]:
                        if desired_values[j] != old[j]:
                            event_log.append({"Date": date, "Symbol": symbols[j],
                                              "Event": ("forced_exit_deferred" if reasons[j] != "rebalance"
                                                        else "trade_blocked_no_price"),
                                              "Detail": "no Open this session"})
                        desired_values[j] = old[j]
                    elif desired_values[j] > old[j] and (
                            terminated[j] or (member is not None and i > 0 and not member[i - 1, j])):
                        event_log.append({"Date": date, "Symbol": symbols[j],
                                          "Event": ("buy_blocked_terminated" if terminated[j]
                                                    else "buy_blocked_ineligible"),
                                          "Detail": f"desired={desired_values[j]!r} held={old[j]!r}"})
                        desired_values[j] = old[j]
            sells = np.maximum(old - desired_values, 0.0)
            for j, sale in enumerate(sells):
                full_exit = bool(weights[j] == 0) if not extended else bool(desired_values[j] == 0)
                if gfv and j < n_risk and restricted[j]:
                    # Shares bought with still-unsettled proceeds cannot be sold yet.
                    locked = sum(shares for _, shares in restricted[j])
                    sale = min(sale, max(q[j] - locked, 0.0) * op[i, j])
                    full_exit = False
                if sale <= tiny:
                    if full_exit and q[j] > 0:
                        # Residual dust (value <= tiny) of a product being exited:
                        # clear it, otherwise "held with a zero target" fires a
                        # rebalance on every later session (PR #489 review #1).
                        q[j] = 0.0
                    continue
                # A full exit sells every share; ``q - sale/price`` can leave
                # ~1e-17 shares of floating-point residue (PR #489 review #1).
                q[j] = 0.0 if full_exit else max(q[j] - sale / op[i, j], 0.0)
                expense = sale * fees[j]
                proceeds = sale - expense
                cost += expense
                turnover += sale / before
                settles = date if settlement == IMMEDIATE else settle_map[date]
                if settlement == IMMEDIATE:
                    cash += proceeds
                else:
                    receivables.append([settles, proceeds])
                fills.append({"Date": date, "Symbol": symbols[j], "Side": "SELL",
                              "Shares": sale / op[i, j], "Price": op[i, j], "Notional": sale,
                              "Cost": expense, "NetCash": proceeds, "SettlementDate": settles,
                              "Reason": reasons[j]})
            # Desired risk holdings have priority over parking idle cash.
            for j in range(n_risk):
                deficit = max(desired_values[j] - q[j] * mark_op[i, j], 0.0)
                spendable = max(cash, 0)
                if gfv:
                    spendable += sum(value for _, value in receivables)
                purchase = min(deficit, spendable / (1 + fees[j]))
                if purchase:
                    q[j] += purchase / op[i, j]
                    unsettled_used = []
                    if gfv:
                        unsettled_used = _pay_gfv(purchase * (1 + fees[j]), cash, receivables, restricted[j],
                                 (1 + fees[j]) * op[i, j])
                        cash = max(cash, 0) - min(max(cash, 0), purchase * (1 + fees[j]))
                        # Same threshold as the BUY fill below, so every logged lot
                        # has a matching fill (PR #489 review F3). The lots held in
                        # ``restricted`` are unchanged (frozen-ledger parity).
                        if purchase > tiny:
                            lot_log.extend({"Date": date, "Symbol": symbols[j], "FreeDate": when,
                                            "Shares": amt / ((1 + fees[j]) * op[i, j])}
                                           for when, amt in unsettled_used)
                    else:
                        cash -= purchase * (1 + fees[j])
                    cost += purchase * fees[j]
                    turnover += purchase / before
                    # The arithmetic above is kept for every non-zero amount (frozen-ledger
                    # parity); only amounts above the dust threshold are fills, as for
                    # sales and cash parking.
                    if purchase > tiny:
                        fills.append({"Date": date, "Symbol": symbols[j], "Side": "BUY",
                                      "Shares": purchase / op[i, j], "Price": op[i, j],
                                      "Notional": purchase, "Cost": purchase * fees[j],
                                      "NetCash": -purchase * (1 + fees[j]), "SettlementDate": date,
                                      "Reason": "rebalance",
                                      "UnsettledFunding": float(sum(a for _, a in unsettled_used)),
                                      "RestrictedUntil": (max(d for d, _ in unsettled_used)
                                                          if unsettled_used else pd.NaT)})
        # Every dollar of settled cash goes to the cash sleeve; receivables wait.
        k = len(symbols) - 1
        purchase = max(cash, 0) / (1 + fees[k])
        q[k] += purchase / op[i, k]
        cash -= purchase * (1 + fees[k])
        cost += purchase * fees[k]
        turnover += purchase / before
        if purchase > tiny:
            fills.append({"Date": date, "Symbol": symbols[k], "Side": "BUY",
                          "Shares": purchase / op[i, k], "Price": op[i, k], "Notional": purchase,
                          "Cost": purchase * fees[k], "NetCash": -purchase * (1 + fees[k]),
                          "SettlementDate": date, "Reason": "park_cash"})
        pending = sum(value for _, value in receivables)
        if cash < -1e-12 * scale or (q < -1e-12).any() or pending < -1e-12 * scale:
            raise FundingViolation(f"{date.date()}: borrowing or short holdings are forbidden")
        cash = max(cash, 0.0)
        after_open = float((q * mark_op[i]).sum()) + cash + pending
        if not np.isclose(after_open, before - cost, rtol=1e-11, atol=1e-12 * scale):
            raise FundingViolation(f"{date.date()}: open is not self-financing "
                                   f"({after_open!r} != {before - cost!r})")
        if coeffs is not None:
            executed = _exposure(q * mark_op[i], after_open)
        else:
            executed = float((q[:n_risk] * mark_op[i, :n_risk]).sum()) / after_open
        # Per-product miss (PR #489 review F2): the aggregate flag below compares
        # total risk weight / exposure only, so a blocked A -> B switch that still
        # holds 100% A reads as filled. Only rebalance sessions are judged: on
        # the others the band rule chose not to trade. The cash sleeve is a
        # product too (review F8): proceeds still waiting to settle are not in
        # it, so an exit to cash can open well below the sleeve's target.
        product_miss = bool(rebalance and np.any(
            np.abs(q * mark_op[i] / after_open - weights) > max(band, 1e-9)))
        values = q * mark_cl[i]
        nav = float(values.sum()) + cash + pending
        close_exposure = (_exposure(values, nav) if coeffs is not None
                          else float(values[:n_risk].sum()) / nav)
        row = {"date": date, "nav": nav, "return": nav / previous - 1,
               "target": target, "exposure_open_before": current,
               "exposure_open_after": executed, "exposure_close": close_exposure,
               "rebalanced": bool(rebalance),
               "target_unfilled_at_open": abs(executed - target) > band,
               "product_unfilled_at_open": product_miss,
               "cash": cash, "unsettled": pending, "unsettled_weight": pending / nav,
               "cost": cost, "turnover": turnover}
        for j, s in enumerate(symbols):
            row[f"{s}_shares"] = q[j]
        for j, s in enumerate(symbols):
            row[f"{s}_value"] = values[j]
        for j, s in enumerate(symbols):
            row[f"{s}_weight"] = values[j] / nav
        for j, s in enumerate(symbols):
            row[f"{s}_target_weight"] = weights[j]
        rows.append(row)
        previous = nav
    ledger = pd.DataFrame(rows).set_index("date")
    # UnsettledFunding / RestrictedUntil (gfv_aware only): how much of a purchase
    # was paid with unsettled proceeds, and the latest date those shares free up.
    fill_cols = ["Date", "Symbol", "Side", "Shares", "Price", "Notional", "Cost",
                 "NetCash", "SettlementDate", "Reason", "UnsettledFunding", "RestrictedUntil"]
    fills_df = pd.DataFrame(fills, columns=fill_cols)
    return TargetWeightResult(ledger=ledger, fills=fills_df, symbols=symbols,
                              cash_symbol=cash_symbol, initial_capital=scale,
                              settlement=settlement,
                              settlement_map=dict(settle_map) if settlement in _RECEIVABLE_MODES else {},
                              restrictions=pd.DataFrame(lot_log, columns=["Date", "Symbol", "Shares", "FreeDate"]),
                              events=pd.DataFrame(event_log, columns=["Date", "Symbol", "Event", "Detail"]))


# ---------------------------------------------------------------------------
# Benchmarks and metrics
# ---------------------------------------------------------------------------

def buy_and_hold_returns(open_: pd.Series, close: pd.Series, entry_cost_bps: float = 0.0) -> pd.Series:
    """Daily returns of buying at the first session's open and holding.

    Session 0 is ``close/open/(1+cost) - 1``; later sessions are close-to-close.
    """
    if not open_.index.equals(close.index):
        raise ValueError("open/close misaligned")
    out = close.pct_change(fill_method=None)
    out.iloc[0] = close.iloc[0] / open_.iloc[0] / (1 + entry_cost_bps / 10000) - 1
    return out


def performance_metrics(returns: pd.Series, cash_reference: pd.Series | None = None,
                        periods_per_year: int = 252, risk_free_rate: float = 0.02) -> dict:
    """Return-series metrics, matching the PR #179 study's definitions.

    Drawdown is measured against ``max(1, running peak)`` of the growth path so
    an initial cost is a drawdown from the starting capital. CAGR annualises by
    ``sessions / periods_per_year``. ``sharpe_cash_reference`` is the
    annualised mean excess return over *cash_reference* divided by the
    annualised excess volatility. ``sharpe_rf`` uses *risk_free_rate* (the
    run's ``risk_free_rate`` config); ``sharpe_rf2`` is kept at a fixed 2% for
    parity with the study's ``metrics.csv``.
    """
    returns = returns.astype(float)
    wealth = (1 + returns).cumprod()
    years = len(returns) / periods_per_year
    vol = returns.std(ddof=1) * np.sqrt(periods_per_year)
    dd = wealth / wealth.cummax().clip(lower=1) - 1
    cagr = float(wealth.iloc[-1] ** (1 / years) - 1) if years > 0 else float("nan")
    out = {"total_return": float(wealth.iloc[-1] - 1), "cagr": cagr,
           "volatility": float(vol), "max_drawdown": float(dd.min()),
           "sharpe_rf0": float(returns.mean() * periods_per_year / vol) if vol else None,
           "sharpe_rf2": float((returns.mean() * periods_per_year - .02) / vol) if vol else None,
           "sharpe_rf": (float((returns.mean() * periods_per_year - risk_free_rate) / vol)
                         if vol else None),
           "risk_free_rate": float(risk_free_rate),
           "calmar": cagr / abs(float(dd.min())) if dd.min() else None,
           "observations": int(len(returns)),
           "start": str(returns.index[0].date()), "end": str(returns.index[-1].date())}
    if cash_reference is not None:
        cash_reference = cash_reference.reindex(returns.index)
        excess = returns - cash_reference
        evol = excess.std(ddof=1) * np.sqrt(periods_per_year)
        out["sharpe_cash_reference"] = (float(excess.mean() * periods_per_year / evol)
                                        if evol > 1e-10 else None)
        out["annualized_excess_mean"] = float(excess.mean() * periods_per_year)
    return out


def drawdown_series(nav: pd.Series, initial_capital: float) -> pd.Series:
    """Fractional drawdown of *nav* from its running peak, floored at *initial_capital*."""
    return nav / nav.cummax().clip(lower=float(initial_capital)) - 1
