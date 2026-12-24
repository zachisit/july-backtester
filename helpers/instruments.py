"""helpers/instruments.py

Per-symbol instrument metadata — the missing abstraction that let the engine
hard-assume "1 share = $1/point, NYSE hours, full-notional cash, dividends apply".

Every cost / sizing / accounting decision that used to read a global CONFIG key
directly now flows through an :class:`Instrument`, so the same execution core can
price equities *and* futures (and, later, forex / crypto) correctly.

Design contract — NO REGRESSION FOR EQUITIES
--------------------------------------------
``resolve_instrument(symbol, config)`` returns an **equity** instrument by default,
built from the existing config keys (``commission_per_share``, ``slippage_pct``,
``htb_rate_annual``) with ``point_value=1``, ``margin_mode="cash_full"`` and
``integer_units=False``. The cost helpers below then reproduce the *exact* arithmetic
the engine used before this module existed:

- ``commission(inst, units)``        -> ``units * commission_per_share``
- ``apply_slippage(inst, p, "buy")`` -> ``p * (1 + slippage_pct)``
- ``apply_slippage(inst, p, "sell")``-> ``p * (1 - slippage_pct)``
- ``market_value(inst, units, p)``   -> ``units * p``
- ``margin_required(inst, units, p)``-> ``units * p``  (full notional)
- ``borrow_cost_per_bar(...)``       -> ``notional * htb_per_bar``

This module is pure and stateless — no I/O, no globals, no randomness.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

# --- Asset classes -----------------------------------------------------------
EQUITY = "equity"
FUTURE = "future"
FOREX = "forex"
CRYPTO = "crypto"

# --- Margin modes ------------------------------------------------------------
CASH_FULL = "cash_full"          # equities: post 100% of notional
INITIAL_MARGIN = "initial_margin"  # futures: post a small % of notional

# --- Commission / slippage models -------------------------------------------
PER_SHARE = "per_share"
PER_CONTRACT = "per_contract"
SLIP_PCT = "pct"
SLIP_TICKS = "ticks"

# --- Calendars ---------------------------------------------------------------
NYSE = "NYSE"
CME_ETH = "CME_ETH"

# Length of ONE trading session per calendar, in hours (issue #270).
# NYSE regular hours are 09:30-16:00 ET. CME electronic trading runs
# Sun 17:00 CT -> Fri 16:00 CT with a 60-minute daily maintenance break, so a
# session is 23 hours, not 24.
#
# NOT applied by default -- see resolve_session_hours(). The engine's global
# `trading_hours_per_day` stays authoritative unless a run opts in, because
# silently switching a futures book from 6.5 to 23 would move every ADV and
# annualised figure in it.
CALENDAR_SESSION_HOURS: dict[str, float] = {
    NYSE: 6.5,
    CME_ETH: 23.0,
}

DEFAULT_SESSION_HOURS = 6.5

# CME contract-month codes (Jan..Dec) — used to parse a root from e.g. "ESM6".
_MONTH_CODES = "FGHJKMNQUVXZ"
# Matches PRODUCT + MONTH_CODE + YEAR_DIGIT(s): "ESM6", "MNQZ26", "CLF7", "M2KZ6".
# The root group allows a digit after the first letter so products like M2K (Micro
# Russell 2000) parse correctly; the regex still backtracks so "ESM6" -> root "ES".
_CONTRACT_RE = re.compile(rf"^([A-Z][A-Z0-9]{{0,2}})([{_MONTH_CODES}])(\d{{1,2}})$")
# Databento continuous-contract symbology (#609): ROOT.{c,v,n}.N, e.g. ES.c.0
# (calendar), NQ.v.0 (volume), CL.n.1 (open interest). Case-sensitive, as
# Databento's symbology is.
CONTINUOUS_RE = re.compile(r"^([A-Z0-9]{1,4})\.[cvn]\.\d+$")

# $/point multipliers, seeded from SignalDeck's FUTURES_MULTIPLIERS map.
# All values are overridable via config["instruments"]["point_values"].
FUTURES_POINT_VALUES: dict[str, float] = {
    "ES": 50.0, "MES": 5.0,
    "NQ": 20.0, "MNQ": 2.0,
    "RTY": 50.0, "M2K": 5.0,
    "YM": 5.0, "MYM": 0.5,
    "CL": 1000.0, "MCL": 100.0,
    "GC": 100.0, "MGC": 10.0,
    "SI": 5000.0,
    "ZB": 1000.0, "ZN": 1000.0, "ZF": 1000.0,
}

# Minimum price increments. Overridable via config["instruments"]["tick_sizes"].
FUTURES_TICK_SIZES: dict[str, float] = {
    "ES": 0.25, "MES": 0.25,
    "NQ": 0.25, "MNQ": 0.25,
    "RTY": 0.10, "M2K": 0.10,
    "YM": 1.0, "MYM": 1.0,
    "CL": 0.01, "MCL": 0.01,
    "GC": 0.10, "MGC": 0.10,
    "SI": 0.005,
    "ZB": 0.03125, "ZN": 0.015625, "ZF": 0.0078125,
}

_DEFAULT_FUTURES_TICK = 0.25


@dataclass(frozen=True)
class Instrument:
    """Immutable trading metadata for one symbol."""

    symbol: str
    asset_class: str = EQUITY
    point_value: float = 1.0            # $ per 1.0 price point (1.0 for equities)
    tick_size: float = 0.01             # minimum price increment
    margin_mode: str = CASH_FULL        # CASH_FULL | INITIAL_MARGIN
    initial_margin_pct: float = 1.0     # fraction of notional posted at entry
    commission_model: str = PER_SHARE   # PER_SHARE | PER_CONTRACT
    commission_value: float = 0.0       # $/share or $/contract
    slippage_model: str = SLIP_PCT      # PCT | TICKS
    slippage_value: float = 0.0         # fraction (pct) or number of ticks
    integer_units: bool = False         # True -> whole contracts
    borrow_applies: bool = True         # False for futures (no stock-loan fee)
    calendar: str = NYSE                # NYSE | CME_ETH
    session_hours: float | None = None  # hours in one session; None -> resolve
                                        # from config (see resolve_session_hours)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------
def parse_root(symbol: str) -> str:
    """Return the product root for a futures ticker.

    ``"ESM6" -> "ES"``, ``"MNQZ26" -> "MNQ"``, ``"ES.c.0" -> "ES"`` (Databento
    continuous). A plain root (``"ES"``) or a non-futures symbol is returned
    unchanged / uppercased.
    """
    c = CONTINUOUS_RE.match(symbol)
    if c:
        return c.group(1)
    m = _CONTRACT_RE.match(symbol.upper())
    return m.group(1) if m else symbol.upper()


def _looks_like_futures_contract(symbol: str) -> bool:
    """True when *symbol* is an unambiguous contract-month code (e.g. ``ESM6``)
    whose root is a known futures product. Bare roots like ``"SI"`` (also a real
    equity ticker) are NOT auto-classified — they must be opted in via config.
    A Databento continuous symbol (``ES.c.0``) of a known root also qualifies."""
    c = CONTINUOUS_RE.match(symbol)
    if c:
        return c.group(1) in FUTURES_POINT_VALUES
    m = _CONTRACT_RE.match(symbol.upper())
    return bool(m and m.group(1) in FUTURES_POINT_VALUES)


def _equity_instrument(symbol: str, config: dict) -> Instrument:
    """Equity instrument built from legacy config keys — reproduces prior math."""
    return Instrument(
        symbol=symbol,
        asset_class=EQUITY,
        point_value=1.0,
        tick_size=0.01,
        margin_mode=CASH_FULL,
        initial_margin_pct=1.0,
        commission_model=PER_SHARE,
        commission_value=float(config.get("commission_per_share", 0.0)),
        slippage_model=SLIP_PCT,
        slippage_value=float(config.get("slippage_pct", 0.0)),
        integer_units=False,
        borrow_applies=True,
        calendar=NYSE,
    )


def _futures_instrument(symbol: str, config: dict) -> Instrument:
    """Futures instrument seeded from the point-value / tick tables + config."""
    inst_cfg = config.get("instruments", {}) or {}
    root = parse_root(symbol)

    point_values = {**FUTURES_POINT_VALUES, **inst_cfg.get("point_values", {})}
    tick_sizes = {**FUTURES_TICK_SIZES, **inst_cfg.get("tick_sizes", {})}

    return Instrument(
        symbol=symbol,
        asset_class=FUTURE,
        point_value=float(point_values.get(root, 1.0)),
        tick_size=float(tick_sizes.get(root, _DEFAULT_FUTURES_TICK)),
        margin_mode=INITIAL_MARGIN,
        initial_margin_pct=float(inst_cfg.get("futures_initial_margin_pct", 0.10)),
        commission_model=PER_CONTRACT,
        commission_value=float(inst_cfg.get("futures_commission_per_contract", 2.50)),
        slippage_model=SLIP_TICKS,
        slippage_value=float(inst_cfg.get("futures_slippage_ticks", 1.0)),
        integer_units=True,
        borrow_applies=False,
        calendar=CME_ETH,
    )


def resolve_session_hours(symbol: str, config: dict) -> float:
    """Hours in one trading session for *symbol* (issue #270).

    ``trading_hours_per_day`` is a single process-wide number, but instruments
    already resolve per symbol. A book mixing equities (6.5h RTH) with 24h
    futures therefore gets the wrong session length for one side no matter
    what the global is set to — which feeds straight into the 20-day ADV
    window (issues #264/#268) and into annualisation.

    Precedence, chosen so **no existing configuration changes behaviour**:

      1. ``config["instruments"]["overrides"][symbol]["session_hours"]`` —
         explicit per-symbol value, always wins.
      2. ``config["instruments"]["session_hours_from_calendar"] is True`` —
         opt-in: derive from the resolved instrument's calendar
         (:data:`CALENDAR_SESSION_HOURS`). This is what makes a genuinely
         mixed book correct.
      3. ``config["trading_hours_per_day"]`` — the existing global.
      4. :data:`DEFAULT_SESSION_HOURS` (6.5).

    Steps 3 and 4 are exactly the pre-#270 behaviour, so a run that sets
    neither an override nor the opt-in flag is unaffected.

    Raises:
        ValueError: If the resolved session length is not > 0.
    """
    inst_cfg = config.get("instruments", {}) or {}

    instrument = resolve_instrument(symbol, config)
    if instrument.session_hours is not None:
        hours = float(instrument.session_hours)
    elif inst_cfg.get("session_hours_from_calendar"):
        hours = float(
            CALENDAR_SESSION_HOURS.get(
                instrument.calendar,
                config.get("trading_hours_per_day", DEFAULT_SESSION_HOURS),
            )
        )
    else:
        hours = float(config.get("trading_hours_per_day", DEFAULT_SESSION_HOURS))

    if hours <= 0:
        raise ValueError(
            f"session hours for '{symbol}' must be > 0, got {hours}"
        )
    return hours


def is_futures_data_symbol(symbol: str, config: dict) -> bool:
    """True when *symbol* should be fetched from a futures **data** endpoint.

    Deliberately narrower than :func:`resolve_instrument`: only an explicit
    per-symbol override (``asset_class: "future"``) or an unambiguous
    contract-month code (``ESM6``) routes to the futures API.
    ``default_asset_class`` is intentionally ignored here — benchmark and
    dependency tickers (SPY, I:VIX, ...) share the same fetch path as portfolio
    symbols, and a blanket "future" default must not reroute them to an
    endpoint that cannot serve them.
    """
    inst_cfg = config.get("instruments", {}) or {}
    override = (inst_cfg.get("overrides", {}) or {}).get(symbol)
    if override is not None and "asset_class" in override:
        return override["asset_class"] == FUTURE
    return _looks_like_futures_contract(symbol)


def resolve_instrument(symbol: str, config: dict) -> Instrument:
    """Resolve an :class:`Instrument` for *symbol* from *config*.

    Precedence:
      1. ``config["instruments"]["overrides"][symbol]`` — explicit per-symbol dict.
      2. Unambiguous contract-month code (``ESM6``) with a known root -> future.
      3. ``config["instruments"]["default_asset_class"] == "future"`` -> future.
      4. Otherwise -> equity (the safe, no-regression default).

    An override dict may set ``"asset_class"`` and any :class:`Instrument` field;
    unspecified fields inherit the resolved asset-class defaults.
    """
    inst_cfg = config.get("instruments", {}) or {}
    overrides = inst_cfg.get("overrides", {}) or {}
    default_class = inst_cfg.get("default_asset_class", EQUITY)

    override = overrides.get(symbol)
    if override is not None:
        asset_class = override.get("asset_class", default_class)
        base = (_futures_instrument(symbol, config)
                if asset_class == FUTURE else _equity_instrument(symbol, config))
        fields = {k: v for k, v in override.items()
                  if k in Instrument.__dataclass_fields__ and k not in ("symbol", "asset_class")}
        return _validated(replace(base, asset_class=asset_class, **fields))

    if _looks_like_futures_contract(symbol):
        return _validated(_futures_instrument(symbol, config))

    if default_class == FUTURE:
        return _validated(_futures_instrument(symbol, config))

    return _equity_instrument(symbol, config)


def _validated(inst: Instrument) -> Instrument:
    """Reject a point_value that is not a finite, positive number (#525 review).

    point_value scales every entry cost, exit, mark and P&L. A negative value
    flips the sign of P&L (a winning long reported as a loss) and zero opens a
    position that costs nothing, so neither can come from a real contract.
    Equities are built with 1.0 and never reach this check.
    """
    pv = inst.point_value
    try:
        ok = not isinstance(pv, (bool, str)) and math.isfinite(float(pv)) and float(pv) > 0
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise ValueError(
            f"point_value for {inst.symbol} must be a finite number > 0, got {pv!r} "
            "(check config['instruments'] overrides / point_values).")
    return inst


# ---------------------------------------------------------------------------
# Cost / accounting helpers — replace the hard-coded call sites in the engine
# ---------------------------------------------------------------------------
def commission(inst: Instrument, units: float) -> float:
    """Commission for *units* (shares or contracts). One-side only — callers that
    charge round-trip (entry+exit) multiply by 2, exactly as the engine does."""
    return abs(units) * inst.commission_value


def apply_slippage(inst: Instrument, raw_price: float, side: str) -> float:
    """Slippage-adjusted fill price. ``side`` is ``"buy"`` or ``"sell"``.

    - ``pct`` model:   buy -> ``raw * (1 + s)``,  sell -> ``raw * (1 - s)``
    - ``ticks`` model: buy -> ``raw + n*tick``,   sell -> ``raw - n*tick``
    """
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    sign = 1.0 if side == "buy" else -1.0
    if inst.slippage_model == SLIP_TICKS:
        return raw_price + sign * inst.slippage_value * inst.tick_size
    return raw_price * (1.0 + sign * inst.slippage_value)


def round_units(inst: Instrument, raw_units: float) -> float:
    """Floor to whole contracts for integer-unit instruments; pass through
    fractional shares otherwise (equities kept their fractional sizing)."""
    if inst.integer_units:
        return float(math.floor(abs(raw_units))) * (1.0 if raw_units >= 0 else -1.0)
    return raw_units


def market_value(inst: Instrument, units: float, price: float) -> float:
    """Mark-to-market value of a long position: ``units * price * point_value``.
    For equities (``point_value=1``) this equals ``units * price`` — unchanged."""
    return units * price * inst.point_value


def notional(inst: Instrument, units: float, price: float) -> float:
    """Full contract/share notional (positive), independent of margin mode."""
    return abs(units) * price * inst.point_value


def margin_required(inst: Instrument, units: float, price: float) -> float:
    """Cash the account must set aside to open *units* at *price*.

    - ``cash_full`` (equities): full notional (``units * price``) — unchanged.
    - ``initial_margin`` (futures): ``notional * initial_margin_pct``.
    """
    n = notional(inst, units, price)
    if inst.margin_mode == INITIAL_MARGIN:
        return n * inst.initial_margin_pct
    return n


def unrealized_pnl(inst: Instrument, units: float, entry: float, current: float,
                   side: str = "long") -> float:
    """Open P&L in dollars. ``side`` is ``"long"`` or ``"short"``."""
    direction = 1.0 if side == "long" else -1.0
    return units * (current - entry) * inst.point_value * direction


def borrow_cost_per_bar(inst: Instrument, position_notional: float,
                        htb_per_bar: float) -> float:
    """Per-bar stock-loan (hard-to-borrow) fee on a short. Zero for instruments
    that don't pay borrow (futures) — the silent trap in the old code."""
    if not inst.borrow_applies:
        return 0.0
    return position_notional * htb_per_bar


def stop_level(inst: Instrument, entry: float, stop_config: dict,
               side: str = "long") -> float | None:
    """Initial stop price from a stop config. Supports ``percentage`` and the new
    ``points`` type here; ``atr`` needs bar context and stays in the engine.

    - ``percentage``: long -> ``entry*(1-v)``, short -> ``entry*(1+v)``
    - ``points``:     long -> ``entry - v``,   short -> ``entry + v``  (price points)
    Returns ``None`` for unsupported / ``none`` types.
    """
    stype = (stop_config or {}).get("type", "none")
    sign = -1.0 if side == "long" else 1.0
    if stype == "percentage":
        return entry * (1.0 + sign * stop_config.get("value", 0.05))
    if stype == "points":
        return entry + sign * stop_config.get("value", 0.0)
    return None


def atr_stop_level(reference_price: float, atr: float, multiplier: float,
                   side: str = "long", point_cap: float | None = None) -> float:
    """ATR stop price: ``ref - atr*mult`` (long) / ``ref + atr*mult`` (short).

    Single home for the ATR stop formula that the engine previously duplicated in
    three places (initial stop, trailing update, and risk-parity sizing). ``reference_price``
    is the close the stop is measured from (the signal-day close on entry, the
    current close while trailing).

    ``point_cap`` (in instrument price points) clips the ATR-derived distance so the
    stop never sits more than ``point_cap`` points from the reference — i.e.
    ``distance = min(atr*mult, point_cap)`` per trade. ``None``/``<=0`` disables the cap.
    """
    sign = -1.0 if side == "long" else 1.0
    distance = atr * multiplier
    if point_cap is not None and point_cap > 0:
        distance = min(distance, point_cap)
    return reference_price + sign * distance


def atr_stop_distance_pct(atr: float, multiplier: float, price: float) -> float:
    """ATR stop distance as a fraction of ``price`` — used by risk-parity sizing.
    Returns ``0.0`` when ``price <= 0``."""
    return (atr * multiplier) / price if price > 0 else 0.0


def signal_bar_stop_level(bar_high: float, bar_low: float,
                          buffer: float = 0.0, side: str = "long") -> float | None:
    """Stop placed at the *signal bar's* extreme, optionally padded by ``buffer``.

    This is a structural stop: rather than measuring a distance from the entry fill
    (``percentage``/``points``) or from volatility (``atr``), it anchors to a level the
    market actually printed on the bar that produced the signal.

    - long  -> ``bar_low  * (1 - buffer)``   (stop under the signal bar's low)
    - short -> ``bar_high * (1 + buffer)``   (stop above the signal bar's high)

    ``buffer`` is a fraction (``0.005`` = 0.5%) and exists because a stop sitting
    exactly on the printed extreme is grazed by noise; padding it is the difference
    between testing the idea and testing the tick.

    Returns ``None`` when the required extreme is missing or non-positive, which the
    engine treats the same as "no stop for this trade".
    """
    extreme = bar_low if side == "long" else bar_high
    # NaN fails `> 0`, so this one guard covers missing, zero, negative and NaN
    # without pulling pandas into this module.
    if extreme is None or not (extreme > 0):
        return None
    sign = -1.0 if side == "long" else 1.0
    return float(extreme * (1.0 + sign * buffer))
