# services/polygon_service.py (Definitively Corrected for Authentication)

import datetime
import os
import requests
import pandas as pd
import orjson
import logging
import time as _time
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
from datetime import datetime, timedelta
from dotenv import load_dotenv
from helpers.caching import get_cached_data, set_cached_data
from helpers.corporate_actions import ADJUSTED_TO_TODAY, require_known_convention
from helpers.redaction import install_urllib3_redaction, redact_api_key
from helpers.ticker_normalizer import normalize_ticker

load_dotenv()

logger = logging.getLogger(__name__)
SESSION = requests.Session()

_BASE_URL = "https://api.polygon.io"   # module-level so tests can point at a local server
_RETRY_STATUSES = (429, 500, 502, 503, 504)
_BACKOFF_FACTOR = 1.0                  # sleeps 0, 2, 4, 8... s between retries (tests set 0)
_DEFAULT_MAX_RETRIES = 5
_mounted_retries = None


def _wants_adjusted(config: dict, is_index: bool) -> bool:
    """Whether to ask Polygon for adjusted bars.

    An unrecognised ``price_adjustment`` raises instead of silently requesting
    as-traded prices (#303). A missing key keeps requesting as-traded prices.
    """
    value = config.get("price_adjustment")
    if value is None:
        return False
    return (not is_index) and require_known_convention(value) == ADJUSTED_TO_TODAY

def _mount_retry_adapter(max_retries=_DEFAULT_MAX_RETRIES):
    """Mount a retrying adapter on SESSION (429/5xx, honours Retry-After). Idempotent per value."""
    global _mounted_retries
    max_retries = int(max_retries)
    if _mounted_retries == max_retries:
        return
    retry = Retry(
        total=max_retries,
        backoff_factor=_BACKOFF_FACTOR,
        status_forcelist=_RETRY_STATUSES,
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    SESSION.mount("https://", adapter)
    SESSION.mount("http://", adapter)
    _mounted_retries = max_retries


_mount_retry_adapter()
# urllib3 puts request URLs, apiKey included, in its own log lines (#578).
install_urllib3_redaction()

def get_previous_close_data(symbol, config):
    """
    Fetches only the single previous day's OHLC bar using Polygon's /prev endpoint.
    This is the most reliable way to get the last settled closing data.
    """
    api_key = os.environ.get("POLYGON_API_KEY")
    if not api_key:
        raise ValueError("POLYGON_API_KEY is not set. Add it to your .env file or environment.")
    _mount_retry_adapter(config.get("polygon_max_retries", _DEFAULT_MAX_RETRIES))

    is_index = symbol.upper().startswith("I:")
    # Use "total_return" setting from config to determine 'adjusted' flag
    is_adjusted = "true" if _wants_adjusted(config, is_index) else "false"
    
    url = f"{_BASE_URL}/v2/aggs/ticker/{symbol}/prev"
    params = {"apiKey": api_key, "adjusted": is_adjusted}

    try:
        response = SESSION.get(url, params=params)
        response.raise_for_status()
        data = orjson.loads(response.content)

        if data.get('status') in ['OK', 'DELAYED'] and data.get('results'):
            df = pd.DataFrame(data['results'])
            # Ensure the timestamp is parsed as timezone-aware (UTC)
            df['Datetime'] = pd.to_datetime(df['t'], unit='ms', utc=True)
            df.set_index('Datetime', inplace=True)
            df.rename(columns={'o': 'Open', 'h': 'High', 'l': 'Low', 'c': 'Close', 'v': 'Volume'}, inplace=True)
            
            expected_cols = ['Open', 'High', 'Low', 'Close', 'Volume']
            available_cols = [col for col in expected_cols if col in df.columns]
            return df[available_cols]
        
        logger.warning(f"No previous day data returned for '{symbol}'. Response: {data}")
        return None
        
    except requests.exceptions.RequestException as e:
        logger.error(f"Polygon HTTP ERROR for previous close on '{symbol}': {redact_api_key(e)}")
        return None
       
def get_price_data(symbol, start_date, end_date, config):
    """
    Polygon.io implementation for fetching price data.
    This version includes automatic pagination, correctly authenticates
    ALL requests, and dynamically handles different timeframes.

    Supports delisted symbols when `include_delisted=True` in config.
    Polygon's aggregates endpoint returns historical data for delisted
    symbols when queried by symbol name. Delisting dates are fetched
    separately via helpers/survivorship.py.
    """
    # Normalize ticker for Polygon format (e.g., "^VIX" → "I:VIX", "SPY" → "SPY")
    polygon_symbol = normalize_ticker(symbol, "polygon")

    api_key = os.environ.get("POLYGON_API_KEY")
    if not api_key:
        raise ValueError("POLYGON_API_KEY is not set. Add it to your .env file or environment.")
    _mount_retry_adapter(config.get("polygon_max_retries", _DEFAULT_MAX_RETRIES))

    # --- START: New Dynamic Timeframe Logic ---
    timeframe_code = config.get("timeframe", "D")
    timespan_map = {
        "D": "day", "H": "hour", "MIN": "minute", "W": "week", "M": "month"
    }
    timespan = timespan_map.get(timeframe_code)
    multiplier = config.get("timeframe_multiplier", 1)

    if not timespan:
        raise ValueError(f"Invalid timeframe '{timeframe_code}' in config. Must be one of {list(timespan_map.keys())}")
    # --- END: New Dynamic Timeframe Logic ---

    is_index = polygon_symbol.upper().startswith("I:")
    _adjusted = _wants_adjusted(config, is_index)

    basis = "tr" if _adjusted else "raw"  # adjusted and as-traded bars never share a file
    cached_df = get_cached_data(polygon_symbol, start_date, end_date, timespan, multiplier, basis)
    if cached_df is not None:
        if _adjusted:
            _note_price_basis(polygon_symbol, cached_df.attrs.get("cache_mtime"))
        # Read once, here: kept in attrs it would ride every derived frame.
        cached_df.attrs.pop("cache_mtime", None)
        return cached_df
    _fetch_epoch = _time.time()

    is_adjusted = "true" if _wants_adjusted(config, is_index) else "false"

    # The URL is now built dynamically using the timespan and multiplier.
    next_url = f"{_BASE_URL}/v2/aggs/ticker/{polygon_symbol}/range/{multiplier}/{timespan}/{start_date}/{end_date}"
    
    params = {
        "apiKey": api_key,
        "adjusted": is_adjusted,
        "sort": "asc",
        "limit": 50000
    }

    all_results = []
    request_count = 0
    complete = True   # False if pagination ended on an API ERROR page -> never cache

    while next_url:
        request_count += 1
        logger.debug(f"Fetching page {request_count} for '{symbol}' from URL: {next_url.split('?')[0]}")
        
        try:
            response = SESSION.get(next_url, params=params)
            response.raise_for_status()
            data = orjson.loads(response.content)

            if data.get('status') == 'ERROR':
                error_message = data.get('error', 'Unknown Polygon API error')
                logger.warning(f"Polygon API ERROR ... for '{symbol}': {error_message}")
                complete = False
                break

            results = data.get('results', [])
            if results:
                all_results.extend(results)

            next_url = data.get('next_url')
            
        except requests.exceptions.RequestException as e:
            logger.error(f"Polygon HTTP ERROR on page {request_count} for '{symbol}': {redact_api_key(e)}")
            return None

    if not all_results:
        logger.debug(f"No data returned for '{symbol}' after {request_count} page(s).")
        return None

    logger.debug(f"Successfully fetched {len(all_results)} total bars for '{symbol}' in {request_count} API call(s).")

    df = pd.DataFrame(all_results)
    df['Datetime'] = pd.to_datetime(df['t'], unit='ms', utc=True)
    df.set_index('Datetime', inplace=True)
    df.rename(columns={
        'o': 'Open', 'h': 'High', 'l': 'Low', 'c': 'Close', 'v': 'Volume'
    }, inplace=True)
    
    expected_cols = ['Open', 'High', 'Low', 'Close', 'Volume']
    available_cols = [col for col in expected_cols if col in df.columns]

    # Normalize datetime index for daily data (set time to midnight)
    # This ensures consistent datetime handling across daily and intraday timeframes
    if config.get("timeframe", "D").upper() == "D":
        df.index = df.index.normalize()

    if _adjusted:
        _note_price_basis(polygon_symbol, _fetch_epoch)
    if not complete:
        logger.warning(f"Incomplete Polygon data for '{symbol}' (pagination aborted); returning {len(df)} bars without caching.")
    elif not df.empty:
        set_cached_data(df, polygon_symbol, start_date, end_date, timespan, multiplier, basis)

    return df[available_cols]

def get_last_n_bars(symbol, n_bars, config):
    """
    Fetches the last N settled daily bars for a symbol.
    This is a highly reliable way to get "yesterday" and "the day before."
    """
    api_key = os.environ.get("POLYGON_API_KEY")
    if not api_key:
        raise ValueError("POLYGON_API_KEY is not set. Add it to your .env file or environment.")
    _mount_retry_adapter(config.get("polygon_max_retries", _DEFAULT_MAX_RETRIES))

    # We query a recent range to ensure we capture the latest data
    end_date = datetime.utcnow().strftime('%Y-%m-%d')
    start_date = (datetime.utcnow() - timedelta(days=n_bars + 20)).strftime('%Y-%m-%d')

    is_index = symbol.upper().startswith("I:")
    is_adjusted = "true" if _wants_adjusted(config, is_index) else "false"

    url = f"{_BASE_URL}/v2/aggs/ticker/{symbol}/range/1/day/{start_date}/{end_date}"
    params = {
        "apiKey": api_key,
        "adjusted": is_adjusted,
        "sort": "desc",  # <-- CRITICAL: Sort in descending order (newest first)
        "limit": n_bars  # <-- CRITICAL: Only ask for the exact number of bars we need
    }

    try:
        response = SESSION.get(url, params=params)
        response.raise_for_status()
        data = orjson.loads(response.content)

        # print(f"[DEBUG - get_last_n_bars for {symbol}] Full API Response: {data}")

        if data.get('status') in ['OK', 'DELAYED'] and data.get('results'):
            df = pd.DataFrame(data['results'])
            df['Datetime'] = pd.to_datetime(df['t'], unit='ms', utc=True)
            df.set_index('Datetime', inplace=True)
            df.rename(columns={'o': 'Open', 'h': 'High', 'l': 'Low', 'c': 'Close', 'v': 'Volume'}, inplace=True)
            # CRITICAL: Re-sort back to ascending (oldest first) for indicator calculations
            df.sort_index(inplace=True)
            return df[['Open', 'High', 'Low', 'Close', 'Volume']]
        
        logger.warning(f"No previous day data returned for '{symbol}'. Status: {data.get('status')}, Results Count: {data.get('resultsCount')}")
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"Polygon HTTP ERROR for last N bars on '{symbol}': {redact_api_key(e)}")
        return None

# --- Split history (#509) ----------------------------------------------------
SPLITS_CACHE_SUBDIR = "splits"

# The split basis of the adjusted prices loaded in this process, per Polygon
# symbol: the exchange (New York) date they were fetched -- the cache file's
# mtime on a cache hit. Polygon rebases its adjusted bars for every split
# executed by then and no later one, so a split history used with these
# prices must stop at the same day (a 24h-old cache does not have today's split).
_PRICE_BASIS_DAY: dict = {}


def _ny_day(epoch):
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(epoch, ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def _note_price_basis(polygon_symbol, epoch):
    _PRICE_BASIS_DAY[polygon_symbol] = None if epoch is None else _ny_day(epoch)


def price_basis_day(symbol):
    """``YYYY-MM-DD``: the New York date whose split basis the adjusted prices
    loaded for ``symbol`` (by :func:`get_price_data`, in this process) are on,
    or ``None`` when none were loaded or the date is unknown."""
    return _PRICE_BASIS_DAY.get(normalize_ticker(symbol, "polygon"))


def _splits_cache_dir():
    from helpers.caching import CACHE_DIR
    return os.path.join(CACHE_DIR, SPLITS_CACHE_SUBDIR)


def _splits_cache_path(symbol):
    """Where a split list is WRITTEN (the guarded spelling)."""
    from helpers.filename_utils import sanitize_symbol_for_filename
    return os.path.join(_splits_cache_dir(), f"{sanitize_symbol_for_filename(symbol)}.json")


def _dedupe_splits(pairs):
    """Sorted ``(ex, ratio)`` with identical same-day events counted once
    (Polygon repeats some splits; the data repo's writer does the same)."""
    return sorted({(str(ex)[:10], float(r)) for ex, r in pairs})


def _executed(pairs, today, symbol):
    """The splits executed by ``today`` (the earlier of the exchange date and
    the loaded prices' basis day), or ``None`` when one of those days
    carries two different ratios: they cannot both be right, so the history
    is unknown. A conflict on an announced, not yet executed split does not
    count (QA session 19): it is in no stored price."""
    out = [e for e in pairs if e[0] <= today]
    days = [ex for ex, _ in out]
    if len(days) != len(set(days)):
        logger.warning("split history for %s lists different ratios on one day; not used", symbol)
        return None
    return out


def get_splits(symbol, config=None, fresh_since=None):
    """``[(ex_date, ratio), ...]`` for ``symbol`` from Polygon's
    ``/v3/reference/splits`` (``ratio = split_to / split_from``, the shape
    ``helpers.corporate_actions.split_adjustment_factor`` takes), or ``None``
    when the lookup failed -- unknown, which is not the same as "never split".

    Cached as JSON under ``data_cache/splits/`` with the price cache's TTL
    (``helpers.caching.CACHE_TTL_HOURS``); a failed lookup is not cached.
    ``fresh_since`` (``YYYY-MM-DD``, New York): a cached list written on an
    earlier day is re-fetched, so it is never older than the prices it is
    used with (a split announced and executed after it was cached).
    """
    from zoneinfo import ZoneInfo

    from helpers.caching import CACHE_TTL_HOURS
    from helpers.filename_utils import resolve_existing

    # The reference also lists ANNOUNCED splits; one not executed by today's
    # exchange date is in no stored price. Filtered on every read, so a list
    # cached before a split day still returns it once it executes.
    today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    # The splits in the prices: up to the price basis day when known (a split
    # after it is in no stored price, so a conflict there does not count).
    upto = min(today, fresh_since) if fresh_since else today

    # READ through resolve_existing, the one read-path entry point (every
    # spelling, CON / PRN included).
    cached = resolve_existing(_splits_cache_dir(), symbol, template="{name}.json")
    try:
        if (cached and datetime.now() - datetime.fromtimestamp(os.path.getmtime(cached)) < timedelta(hours=CACHE_TTL_HOURS)
                and (fresh_since is None or _ny_day(os.path.getmtime(cached)) >= fresh_since)):
            with open(cached, "rb") as fh:
                pairs = _dedupe_splits(orjson.loads(fh.read()))
            return _executed(pairs, upto, symbol)
    except (OSError, ValueError, TypeError):
        pass
    api_key = os.environ.get("POLYGON_API_KEY")
    if not api_key:
        logger.warning("POLYGON_API_KEY not set: no split history for %s", symbol)
        return None
    ticker = normalize_ticker(symbol, "polygon")
    url, params, out = f"{_BASE_URL}/v3/reference/splits", {"ticker": ticker, "limit": 1000}, []
    try:
        while url:
            resp = SESSION.get(url, params={**(params or {}), "apiKey": api_key}, timeout=30)
            resp.raise_for_status()
            body = resp.json()
            for s in body.get("results") or []:
                f, t = float(s["split_from"]), float(s["split_to"])
                if f > 0 and t > 0:
                    out.append((str(s["execution_date"])[:10], t / f))
            url, params = body.get("next_url"), None
    except (requests.exceptions.RequestException, ValueError, KeyError, TypeError) as err:
        logger.warning("split history lookup failed for %s: %s", symbol, redact_api_key(err))
        return None
    out = _dedupe_splits(out)
    try:
        dest = _splits_cache_path(symbol)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(orjson.dumps(out))
    except OSError:
        pass
    return _executed(out, upto, symbol)
