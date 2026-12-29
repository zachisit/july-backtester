# services/databento_service.py
"""
Databento historical data provider (#609).

Fetcher signature matches the rest of the service layer:
    get_price_data(symbol, start_date, end_date, config) -> pd.DataFrame | None

Returned DataFrame:
    Index  : DatetimeIndex, UTC-aware, name='Datetime'
    Columns: ['Open', 'High', 'Low', 'Close', 'Volume']  — all numeric

Things a user must know (all enforced or logged below):

* **Prices are unadjusted.** Databento OHLCV bars are as traded; there is no
  split/dividend-adjusted series. Under the engine default
  ``price_adjustment="total_return"`` an equity fetch is REFUSED, because raw
  bars across a split create phantom trades. Set ``price_adjustment="none"`` to
  accept as-traded prices knowingly.
* **Index tickers are not served.** ``I:VIX``, ``I:TNX`` and similar return
  ``None`` with a warning. Strategies that depend on them get no data.
* **Billing is per byte.** Every request is priced with ``metadata.get_cost``
  first (a free call). ``databento_max_cost_usd`` caps the TOTAL estimated
  spend of the run: a request that would push the running total over it is
  refused before anything downloads.
* **Cached** in ``data_cache/`` (24h TTL) under a key prefixed with the
  provider and dataset, so it never collides with Polygon's cache for the
  same ticker. A cache hit makes no network call and costs nothing.
* **Futures** go to ``GLBX.MDP3``. Continuous symbols (``ES.c.0``, ``NQ.v.0``,
  ``CL.n.1``) use ``stype_in="continuous"``. These series are NOT
  back-adjusted, so roll gaps appear as price jumps. Contract months
  (``ESM6``) use ``raw_symbol``, and a code the exchange reused (``ESH6`` is
  both March 2016 and March 2026) is refused rather than joined into one series.
* **Daily futures bars follow the UTC day.** Globex reopens on Sunday evening,
  so Databento returns a one- or two-hour Sunday bar. It is folded into Monday's.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from helpers.caching import get_cached_data, set_cached_data
from helpers.instruments import CONTINUOUS_RE, is_futures_data_symbol
from ._date_range import exclusive_utc_end, on_or_before_end

logger = logging.getLogger(__name__)

DEFAULT_SECRET_NAME = "DATABENTO_API_KEY"
DEFAULT_DAILY_EQUITY_DATASET = "EQUS.SUMMARY"   # consolidated daily summary
DEFAULT_INTRADAY_EQUITY_DATASET = "XNAS.ITCH"   # single venue: volume is Nasdaq-only
DEFAULT_FUTURES_DATASET = "GLBX.MDP3"           # CME Globex
DEFAULT_MAX_COST_USD = 5.0   # total per run, not per request

# Native Databento schema per engine timeframe. Multipliers and W/M are built
# by resampling the native bars locally.
_NATIVE_SCHEMA = {
    "D": "ohlcv-1d",
    "W": "ohlcv-1d",
    "M": "ohlcv-1d",
    "H": "ohlcv-1h",
    "MIN": "ohlcv-1m",
}
_RESAMPLE_UNIT = {"H": "h", "MIN": "min"}
_CALENDAR_RULE = {"W": "W-FRI", "M": "ME"}


_OHLCV_AGG = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}

# Set by main._build_intrabar_data when the coarse bars are daily: Sunday-evening
# futures bars then carry Monday's date, matching _fold_sunday_bars.
SUNDAY_AS_MONDAY = "_databento_sunday_as_monday"

_client_cache: dict[str, object] = {}
# Estimated Databento spend so far in this process (one backtest run = one
# process; all fetching happens in the main process before workers start).
_run_spend_usd = 0.0
_range_cache: dict[tuple[str, str], tuple[pd.Timestamp, pd.Timestamp]] = {}
_warned: set[tuple[str, ...]] = set()   # one-per-run warnings already logged


class DatabentoRefusal(RuntimeError):
    """The provider refused a request the user must fix: the run should stop."""


class DatabentoCostLimitError(DatabentoRefusal):
    """The run's estimated spend would exceed ``databento_max_cost_usd``."""


class DatabentoAdjustmentError(DatabentoRefusal, ValueError):
    """Equity data requested under a price convention Databento cannot serve."""


class DatabentoSymbolError(DatabentoRefusal, ValueError):
    """A futures symbol the engine cannot size correctly, or that means two contracts."""


def reset_run_spend() -> None:
    """Zero the run's spend tally (tests; a long-lived process starting a new run)."""
    global _run_spend_usd
    _run_spend_usd = 0.0


def is_index_symbol(symbol: str) -> bool:
    s = symbol.upper()
    # "$" is Norgate's index prefix ($VIX, $SPX); no tradable symbol uses it.
    return s.startswith(("I:", "$", "^"))


def is_continuous_symbol(symbol: str) -> bool:
    return bool(CONTINUOUS_RE.match(symbol))


def is_futures_symbol(symbol: str, config: dict) -> bool:
    return is_continuous_symbol(symbol) or is_futures_data_symbol(symbol, config)


def _require_futures_spec(symbol: str, config: dict) -> None:
    """Refuse a futures symbol the engine would size as an equity or at $1/point.

    Known roots (helpers/instruments.FUTURES_POINT_VALUES / FUTURES_TICK_SIZES:
    ES, NQ, CL, GC, ...) pass. Any other root needs an asset-class override, a
    point value AND a tick size in config["instruments"]: without the point
    value NG.c.0 trades at $1 a point; without the tick size it inherits a 0.25
    tick, so 1-tick slippage on NG (10,000/pt) costs $2,500 a side.
    """
    from helpers.instruments import (FUTURE, FUTURES_POINT_VALUES, FUTURES_TICK_SIZES,
                                     parse_root, resolve_instrument)

    root = parse_root(symbol)
    inst_cfg = config.get("instruments", {}) or {}
    point_values = {**FUTURES_POINT_VALUES, **(inst_cfg.get("point_values") or {})}
    tick_sizes = {**FUTURES_TICK_SIZES, **(inst_cfg.get("tick_sizes") or {})}
    if (resolve_instrument(symbol, config).asset_class == FUTURE
            and root in point_values and root in tick_sizes):
        return
    raise DatabentoSymbolError(
        f"Futures symbol '{symbol}' (root '{root}') has no complete contract spec in the "
        f"engine, so it would be sized and filled wrongly. Add it to config.py:\n"
        f'  "instruments": {{"overrides": {{"{symbol}": {{"asset_class": "future"}}}},\n'
        f'                  "point_values": {{"{root}": <dollars per point>}},\n'
        f'                  "tick_sizes": {{"{root}": <minimum price increment>}}}}'
    )


def build_request(symbol: str, config: dict) -> dict:
    """Return the dataset / schema / stype for *symbol* under *config*.

    Raises ``ValueError`` for an unsupported timeframe.
    """
    tf = str(config.get("timeframe", "D")).upper()
    if tf not in _NATIVE_SCHEMA:
        raise ValueError(
            f"Unsupported timeframe '{tf}' for Databento. "
            f"Must be one of: {list(_NATIVE_SCHEMA)}"
        )
    schema = _NATIVE_SCHEMA[tf]

    if is_futures_symbol(symbol, config):
        _require_futures_spec(symbol, config)
        dataset = config.get("databento_futures_dataset") or DEFAULT_FUTURES_DATASET
        stype_in = "continuous" if is_continuous_symbol(symbol) else "raw_symbol"
        asset = "future"
    else:
        dataset = config.get("databento_dataset")
        if not dataset:
            dataset = (DEFAULT_DAILY_EQUITY_DATASET if schema == "ohlcv-1d"
                       else DEFAULT_INTRADAY_EQUITY_DATASET)
        stype_in = "raw_symbol"
        asset = "equity"

    return {"dataset": dataset, "schema": schema, "stype_in": stype_in, "asset": asset}


def _cache_key(symbol: str, req: dict, tf: str) -> tuple[str, str]:
    """Cache (symbol, timeframe) labels that cannot collide with another provider.

    helpers/caching keys files by symbol/dates/timeframe only. Polygon writes
    ``SPY_<dates>_day_1_raw``; this writes ``DATABENTO-EQUS.SUMMARY-SPY_<dates>_dbn-D_1``.
    """
    return f"DATABENTO-{req['dataset']}-{symbol}", f"dbn-{tf}"


def _available_range(client, dataset: str, schema: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """[start, end) the dataset serves for *schema*, from metadata (free, cached per process)."""
    key = (dataset, schema)
    if key not in _range_cache:
        info = client.metadata.get_dataset_range(dataset)
        rng = (info.get("schema") or {}).get(schema) or info
        _range_cache[key] = (pd.Timestamp(rng["start"]), pd.Timestamp(rng["end"]))
    return _range_cache[key]


def _clamp(client, req: dict, symbol: str, start: pd.Timestamp, end: pd.Timestamp):
    """Clamp the request to the dataset's available range.

    Databento rejects (HTTP 422) any request that starts before a dataset's
    first day or ends after its last published bar. Unclamped, an engine
    end_date of today, or a start_date before the dataset existed, returned no
    data for every symbol (#609 live pass).
    """
    avail_start, avail_end = _available_range(client, req["dataset"], req["schema"])
    if start < avail_start:
        # A window that ends before the dataset starts isn't clamped, it's empty;
        # get_price_data says so instead (one clear warning, not two contradicting).
        if end > avail_start and (req["dataset"], req["schema"]) not in _warned:
            _warned.add((req["dataset"], req["schema"]))
            logger.warning(
                "Databento %s %s starts %s; requests before that are clamped "
                "(first affected: '%s' from %s).", req["dataset"], req["schema"],
                avail_start.date(), symbol, start.date())
        start = avail_start
    if end > avail_end:
        end = avail_end
    return start, end


def _get_client(config: dict):
    try:
        import databento as db
    except ImportError as exc:
        raise ImportError("databento is not installed. Run: pip install databento") from exc

    from helpers.aws_utils import get_secret
    key = get_secret(config.get("databento_api_secret_name", DEFAULT_SECRET_NAME))
    client = _client_cache.get(key)
    if client is None:
        client = db.Historical(key)
        _client_cache[key] = client
    return client


def _warn_once(key: tuple[str, ...], msg: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(msg, *args)


def _warn_equity_basis(req: dict) -> None:
    """Say, once per run, what an equity run on this dataset cannot be trusted for."""
    _warn_once(
        ("equity-unadjusted",),
        "Databento stock prices are as traded: splits and dividends are NOT applied. A split "
        "looks like a real one-day price move, strategies can trade on it, and the data quality "
        "check does not catch it. Use an adjusted provider for symbols that split in the period.")
    if req["schema"] == "ohlcv-1d" and req["dataset"] != DEFAULT_DAILY_EQUITY_DATASET:
        _warn_once(
            ("daily-dataset", req["dataset"]),
            "databento_dataset='%s' is not Databento's official consolidated daily dataset (%s). "
            "Daily bars built from one venue's feed can have wrong closes, a fraction of the real "
            "volume and weekend bars (measured on XNAS.ITCH: closes up to ~7%% off, 4-36%% of "
            "volume). Unset databento_dataset for daily, weekly or monthly stock runs.",
            req["dataset"], DEFAULT_DAILY_EQUITY_DATASET)


def _refuse_reused_contract(raw: pd.DataFrame, symbol: str) -> None:
    """Refuse a contract code that matched more than one instrument.

    Single-digit-year codes repeat every ten years: ESH6 is March 2016 and
    March 2026. Joined, they would trade as one series with a false price jump.
    """
    if "instrument_id" not in raw.columns or raw["instrument_id"].nunique() < 2:
        return
    spans = "; ".join(f"{g.index.min().date()} to {g.index.max().date()}"
                      for _, g in raw.groupby("instrument_id", sort=False))
    raise DatabentoSymbolError(
        f"Futures contract '{symbol}' matched {raw['instrument_id'].nunique()} different "
        f"instruments in the requested period ({spans}). Contract codes are reused every ten "
        f"years, so these can be different contracts. Move start_date (and pit_warmup_days, "
        f"which reaches back before it) or end_date so the period covers only the one you want."
    )


def _fold_sunday_bars(df: pd.DataFrame, instrument_ids: pd.Series | None,
                      end: pd.Timestamp) -> pd.DataFrame:
    """Merge each Sunday-evening futures bar into Monday's daily bar.

    Databento's daily bars follow the UTC day, so Globex's Sunday reopen comes
    back as its own bar, about 52 extra a year. *end* is the exclusive end of
    the request: a Sunday with no Monday bar is an unfinished session, and is
    dropped, unless the request covers all of that Monday. So is a Sunday bar from a different contract than Monday's (a
    continuous symbol rolling that day), since merging would mix two price levels.
    """
    sunday = df.index.dayofweek == 6
    if not sunday.any():
        return df
    monday = df.index[sunday] + pd.Timedelta(days=1)
    unfinished = ~monday.isin(df.index) & (monday + pd.Timedelta(days=1) > end)
    drop = pd.Series(unfinished, index=df.index[sunday])
    if instrument_ids is not None:
        next_id = instrument_ids.reindex(monday)
        drop |= next_id.notna().to_numpy() & (
            next_id.to_numpy() != instrument_ids[sunday].to_numpy())
    df = df.drop(index=drop.index[drop])
    session = df.index.where(df.index.dayofweek != 6, df.index + pd.Timedelta(days=1))
    return df.groupby(session).agg(_OHLCV_AGG)


def _drop_rolled_sundays(df: pd.DataFrame, instrument_ids: pd.Series | None) -> pd.DataFrame:
    """Intraday twin of the roll rule in _fold_sunday_bars."""
    sunday = df.index.dayofweek == 6
    if instrument_ids is None or not sunday.any():
        return df
    first_id = instrument_ids.groupby(instrument_ids.index.normalize()).first()
    next_id = first_id.reindex(df.index[sunday].normalize() + pd.Timedelta(days=1))
    rolled = next_id.notna().to_numpy() & (next_id.to_numpy() != instrument_ids[sunday].to_numpy())
    return df.drop(index=df.index[sunday][rolled])


def _date_sundays_as_monday(df: pd.DataFrame) -> pd.DataFrame:
    """Stamp Sunday bars Monday 00:00, keeping row order.

    The engine picks the sub-bars of a daily bar by date and walks them in row
    order. Left on Sunday they fall in Friday's window, and a stop hit on Sunday
    evening is missed or filled at Monday's price.
    """
    monday = df.index.normalize() + pd.Timedelta(days=1)
    return df.set_axis(df.index.where(df.index.dayofweek != 6, monday))


def _resample(df: pd.DataFrame, config: dict) -> pd.DataFrame:
    tf = str(config.get("timeframe", "D")).upper()
    mult = max(1, int(config.get("timeframe_multiplier", 1)))
    if tf in _CALENDAR_RULE:
        # Weekly / monthly bars are labelled with the LAST real bar in the
        # period: never dated before the close they contain (look-ahead), and
        # never after it, so a partial final period survives the end trim.
        grouper = pd.Grouper(freq=_CALENDAR_RULE[tf], label="right", closed="right")
        out = df.groupby(grouper).agg(_OHLCV_AGG)
        last_bar = df.index.to_series().groupby(grouper).max()
        out.index = pd.DatetimeIndex(last_bar.reindex(out.index).values, tz="UTC")
        return out.dropna(subset=["Close"])
    if tf in _RESAMPLE_UNIT and mult > 1:
        rule = f"{mult}{_RESAMPLE_UNIT[tf]}"
    else:
        if tf == "D" and mult != 1:
            logger.warning("Databento: multiplier=%s ignored for daily bars.", mult)
        return df
    out = df.resample(rule, label="left", closed="left").agg(_OHLCV_AGG)
    return out.dropna(subset=["Close"])


def get_price_data(symbol: str, start_date: str, end_date: str | date | None, config: dict):
    """Fetch OHLCV bars for *symbol* over [start_date, end_date] from Databento.

    Returns ``None`` when there is no data, the symbol is an index, or the
    request fails. Raises for configuration mistakes the user must fix:
    a missing key or package, an unsupported timeframe, an equity under
    ``price_adjustment="total_return"``, or a cost above the ceiling.
    """
    if is_index_symbol(symbol):
        logger.warning(
            "Databento does not serve index '%s' (e.g. VIX/TNX); returning no data. "
            "Strategies that depend on it will be skipped or run without it.", symbol)
        return None

    req = build_request(symbol, config)

    if req["asset"] == "equity" and config.get("price_adjustment", "total_return") != "none":
        raise DatabentoAdjustmentError(
            f"Databento equity bars for '{symbol}' are unadjusted (as traded), but "
            f"price_adjustment='{config.get('price_adjustment', 'total_return')}'. "
            "Set price_adjustment='none' to use as-traded prices (split days will "
            "show as price jumps), or use an adjusted provider such as polygon/norgate."
        )
    if req["asset"] == "equity":
        _warn_equity_basis(req)   # before the cache lookup: a cached run needs it too
    if req["stype_in"] == "continuous":
        logger.info("Databento continuous '%s' is not back-adjusted: rolls appear as gaps.", symbol)
    if req["dataset"] == DEFAULT_INTRADAY_EQUITY_DATASET and req["asset"] == "equity":
        logger.debug("Databento %s volume is single-venue (Nasdaq only).", req["dataset"])

    tf = str(config.get("timeframe", "D")).upper()
    mult = max(1, int(config.get("timeframe_multiplier", 1)))
    cache_symbol, cache_tf = _cache_key(symbol, req, tf)
    sunday_as_monday = (bool(config.get(SUNDAY_AS_MONDAY)) and req["asset"] == "future"
                        and req["schema"] != "ohlcv-1d")
    if sunday_as_monday:
        cache_tf += "-sunmon"   # never served to a plain intraday run
    cached = get_cached_data(cache_symbol, start_date, end_date, cache_tf, mult)
    if cached is not None:
        cached.attrs.pop("cache_mtime", None)
        return cached

    client = _get_client(config)

    start = pd.Timestamp(start_date).tz_localize("UTC") if pd.Timestamp(start_date).tzinfo is None \
        else pd.Timestamp(start_date).tz_convert("UTC")
    end = exclusive_utc_end(end_date)
    if end is None:
        end = pd.Timestamp.now(tz="UTC").normalize()
    try:
        start, end = _clamp(client, req, symbol, start, end)
    except Exception as exc:
        logger.error("Databento range lookup failed for %s: %s", req["dataset"], exc)
        return None
    if start >= end:
        if (req["dataset"], req["schema"], "empty") not in _warned:
            _warned.add((req["dataset"], req["schema"], "empty"))
            avail_start, avail_end = _available_range(client, req["dataset"], req["schema"])
            logger.warning(
                "Databento %s %s has no data in the requested window (it covers %s to %s); "
                "'%s' and any other symbol in this window get no bars. Move start_date/end_date "
                "into that range.", req["dataset"], req["schema"], avail_start.date(),
                avail_end.date(), symbol)
        return None
    query = dict(dataset=req["dataset"], symbols=[symbol], schema=req["schema"],
                 stype_in=req["stype_in"], start=start, end=end)

    global _run_spend_usd
    max_cost = float(config.get("databento_max_cost_usd", DEFAULT_MAX_COST_USD))
    try:
        cost = float(client.metadata.get_cost(**query))
    except Exception as exc:
        logger.error("Databento cost check failed for '%s': %s", symbol, exc)
        return None
    if _run_spend_usd + cost > max_cost:
        raise DatabentoCostLimitError(
            f"Databento request for '{symbol}' ({req['dataset']} {req['schema']} "
            f"{start.date()} → {end.date()}) is priced at ${cost:.4f}; with ${_run_spend_usd:.4f} "
            f"already spent this run that exceeds databento_max_cost_usd=${max_cost:.2f} "
            f"(the cap is the run's total). Nothing was downloaded for it. Raise the cap, "
            f"or shrink the run (fewer symbols, a shorter period, a coarser timeframe)."
        )
    logger.debug("Databento '%s' cost $%.4f", symbol, cost)

    try:
        store = client.timeseries.get_range(**query)
        _run_spend_usd += cost   # billed once the download succeeds, whatever we do next
        raw = store.to_df(price_type="float", pretty_ts=True, map_symbols=True)
    except Exception as exc:
        logger.error("Databento ERROR fetching '%s': %s", symbol, exc)
        return None

    if raw is None or raw.empty:
        logger.debug("Databento returned no data for '%s' [%s → %s].", symbol, start_date, end_date)
        return None

    df = raw.rename(columns={c: c.title() for c in ["open", "high", "low", "close", "volume"]})
    missing = [c for c in _OHLCV_AGG if c not in df.columns]
    if missing:
        logger.error("Databento response for '%s' is missing columns %s.", symbol, missing)
        return None
    if req["asset"] == "future" and req["stype_in"] == "raw_symbol":
        _refuse_reused_contract(raw, symbol)
    columns = list(_OHLCV_AGG) + [c for c in ("instrument_id",) if c in df.columns]
    df = df[columns].astype({c: float for c in _OHLCV_AGG})

    if not isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.to_datetime(df.index, utc=True)
    df.index = (df.index.tz_localize("UTC") if df.index.tz is None
                else df.index.tz_convert("UTC"))
    dupes = int(df.index.duplicated().sum())
    if dupes:
        logger.warning("Databento returned %d duplicate timestamps for '%s' "
                       "(several instruments or publishers); keeping the last.", dupes, symbol)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    ids = df.pop("instrument_id") if "instrument_id" in df.columns else None
    if req["asset"] == "future" and req["schema"] == "ohlcv-1d":
        df = _fold_sunday_bars(df, ids, end)
    elif sunday_as_monday:
        df = _drop_rolled_sundays(df, ids)

    # Trim native bars to the inclusive end BEFORE aggregating, so a W/M/N-min
    # period can never absorb bars past end_date.
    if end_date is not None:
        df = df[on_or_before_end(df.index, end_date)]
    df = _resample(df, config)
    if str(config.get("timeframe", "D")).upper() in ("D", "W", "M"):
        df.index = df.index.normalize()
    if sunday_as_monday:
        df = _date_sundays_as_monday(df)
    df.index.name = "Datetime"

    if end_date is not None:
        df = df[on_or_before_end(df.index, end_date)]
    if df.empty:
        return None
    set_cached_data(df, cache_symbol, start_date, end_date, cache_tf, mult)
    return df
