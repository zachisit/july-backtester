# services/csv_service.py
"""
Local CSV data provider.

Reads historical OHLCV data from CSV files stored in a configured directory.
One file per symbol, named ``{SYMBOL}.csv`` (case-insensitive lookup).

Expected CSV schema (column names are case-insensitive):
    Date | Datetime | Timestamp  — any recognisable date/datetime string
    Open, High, Low, Close (or "Adj Close"), Volume

The date column may be either a named column or the CSV index.

Returned DataFrame:
    Index  : DatetimeIndex, UTC-aware, name='Datetime'
    Columns: ['Open', 'High', 'Low', 'Close', 'Volume']  — all numeric

Configuration key:
    config["csv_data_dir"]  — path to the directory containing the CSVs.
                              Relative paths are resolved from the project root
                              (the directory that contains config.py).
                              Defaults to "csv_data".
"""

import logging
import os
from datetime import date

import pandas as pd

from helpers.ticker_normalizer import normalize_ticker
from ._date_range import on_or_before_end

logger = logging.getLogger(__name__)

# Project root = parent of this services/ package
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_CANONICAL_COLS = ["Open", "High", "Low", "Close", "Volume"]

# Column name aliases recognised as the date/index column
_DATE_ALIASES = {"date", "datetime", "time", "timestamp"}

# Column name aliases mapped to canonical names
_COL_ALIASES: dict[str, str] = {
    "open":             "Open",
    "high":             "High",
    "low":              "Low",
    "close":            "Close",
    "close/last":       "Close",
    "adj close":        "Close",
    "adjusted close":   "Close",
    "volume":           "Volume",
}


from helpers.filename_utils import (
    filename_candidates as _filename_candidates,
    sanitize_symbol_for_filename as _sanitize_filename,
)


def _resolve_dir(config: dict) -> str:
    """Return absolute path to the CSV data directory."""
    csv_dir = config.get("csv_data_dir", "csv_data")
    if not os.path.isabs(csv_dir):
        csv_dir = os.path.join(_PROJECT_ROOT, csv_dir)
    return csv_dir


def _csv_probe_paths(symbol: str, csv_dir: str) -> list[str]:
    """Every path _find_csv will test for *symbol*, in probe order.

    Factored out so the not-found warning can report what was ACTUALLY tried
    rather than recomposing its own guess. @shardul0701 caught the recomposed
    version dropping the unguarded legacy spellings -- the exact spellings this
    change exists to support -- so a user debugging a missing ``CON.csv`` was
    told the loader never looked for it when it had.
    """
    # Every sanitized spelling, not just the guarded one. The Windows
    # reserved-name guard prefixes "_", but a user's pre-existing PRN.csv is a
    # perfectly legal filename on macOS/Linux; looking only for _PRN.csv would
    # silently drop the symbol. See helpers.filename_utils.filename_candidates.
    paths = []
    for safe in _filename_candidates(symbol):
        paths += [
            os.path.join(csv_dir, f"{safe.upper()}.csv"),
            os.path.join(csv_dir, f"{safe.lower()}.csv"),
            os.path.join(csv_dir, f"{safe}.csv"),
        ]
    # dedupe, preserving probe order (an all-caps ticker yields the same path
    # for the .upper() and bare spellings)
    seen, ordered = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


def _find_csv(symbol: str, csv_dir: str) -> str | None:
    """Return the first matching CSV path for *symbol*, or None.

    Special characters that are illegal in Windows filenames (e.g. ``:`` in
    ``I:VIX``) are replaced with underscores before constructing the path, so
    the expected file for ``I:VIX`` is ``I_VIX.csv``.
    """
    for path in _csv_probe_paths(symbol, csv_dir):
        if os.path.isfile(path):
            return path
    return None


def _normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Return a frame with canonical column names.
    Date-like columns → "Date"; OHLCV columns → Title-Case canonical names.
    """
    # Prefer the close on the same price basis as Open, High and Low (#667).
    if any(col.strip().lower() == "close" for col in df.columns):
        adjusted = [col for col in df.columns
                    if col.strip().lower() in ("adj close", "adjusted close")]
        if adjusted:
            df = df.drop(columns=adjusted)

    col_map: dict[str, str] = {}
    for col in df.columns:
        key = col.strip().lower()
        if key in _DATE_ALIASES:
            col_map[col] = "Date"
        elif key in _COL_ALIASES:
            col_map[col] = _COL_ALIASES[key]
    df = df.rename(columns=col_map)
    # Keep the first occurrence for any remaining duplicate aliases.
    return df.loc[:, ~df.columns.duplicated(keep="first")]


def _to_utc_index(df: pd.DataFrame, filepath: str) -> pd.DataFrame | None:
    """
    Ensure *df* has a UTC-aware DatetimeIndex named 'Datetime'.
    Handles: 'Date' column, existing DatetimeIndex, or string index.
    Returns None if the date cannot be parsed.
    """
    if "Date" in df.columns:
        try:
            df["Date"] = pd.to_datetime(df["Date"])
        except Exception as exc:
            logger.error(f"CSV '{filepath}': cannot parse 'Date' column: {exc}")
            return None
        df = df.set_index("Date")
    elif not isinstance(df.index, pd.DatetimeIndex):
        try:
            df.index = pd.to_datetime(df.index)
        except Exception as exc:
            logger.error(f"CSV '{filepath}': cannot parse index as dates: {exc}")
            return None

    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")

    df.index.name = "Datetime"
    return df


def get_price_data(symbol: str, start_date: str, end_date: str | date | None, config: dict):
    """
    Load OHLCV history for *symbol* from a local CSV file.

    Parameters
    ----------
    symbol     : ticker string — looked up as ``{csv_data_dir}/{SYMBOL}.csv``
    start_date : ISO date string "YYYY-MM-DD" (inclusive filter)
    end_date   : inclusive UTC calendar date, or None for all available later bars
    config     : CONFIG dict from config.py

    Returns
    -------
    pd.DataFrame with columns [Open, High, Low, Close, Volume] and a
    UTC DatetimeIndex named 'Datetime', or None on any error / no data.

    Notes
    -----
    CSV provider does not support delisting dates or delisted company data.
    If `include_delisted=True` in config, a warning is logged.
    """
    # Warn if survivorship bias handling is enabled
    if config.get("include_delisted", False):
        logger.warning(
            f"[WARNING] include_delisted=True but CSV provider does not provide "
            f"delisting data for symbol '{symbol}'. Survivorship bias handling is "
            f"disabled for this provider. Use Norgate or Polygon for production backtests."
        )

    # Normalize ticker for CSV format (e.g., "^VIX" → "VIX", "I:VIX" → "VIX")
    csv_symbol = normalize_ticker(symbol, "csv")

    csv_dir = _resolve_dir(config)
    # First try normalized symbol (e.g., VIX.csv)
    filepath = _find_csv(csv_symbol, csv_dir)

    # Backward compatibility: if normalized lookup fails, try original symbol
    # This handles legacy CSV files that may be named I_VIX.csv instead of VIX.csv
    if filepath is None and csv_symbol != symbol:
        filepath = _find_csv(symbol, csv_dir)
        if filepath is not None:
            logger.debug(
                f"Found CSV using original symbol '{symbol}' instead of normalized '{csv_symbol}'. "
                f"Consider renaming to {_sanitize_filename(csv_symbol)}.csv for consistency."
            )

    if filepath is None:
        # Report what was ACTUALLY probed. The previous version recomposed its
        # own list from the bare sanitizer, so it named only the guarded
        # spellings and silently omitted the unguarded legacy ones -- for CON it
        # claimed "_CON.csv, _con.csv" while having also tried CON.csv and
        # con.csv. Same defect class as the one this PR fixes, wearing a log
        # line: a diagnostic that under-reports is worse than none, because it
        # sends the reader looking in the wrong place.
        tried = list(_csv_probe_paths(csv_symbol, csv_dir))
        if csv_symbol != symbol:
            for p in _csv_probe_paths(symbol, csv_dir):
                if p not in tried:
                    tried.append(p)
        logger.warning(
            f"CSV file not found for '{symbol}' (normalized to '{csv_symbol}'). "
            f"Tried: {', '.join(tried)}"
        )
        return None

    # --- Read ---
    try:
        df = pd.read_csv(filepath)
    except Exception as exc:
        logger.error(f"CSV ERROR reading '{filepath}': {exc}")
        return None

    if df.empty:
        logger.debug(f"CSV file '{filepath}' is empty.")
        return None

    # --- Normalise columns ---
    df = _normalise_columns(df)

    # --- Date index ---
    df = _to_utc_index(df, filepath)
    if df is None:
        return None

    # --- Validate required columns ---
    missing = [c for c in _CANONICAL_COLS if c not in df.columns]
    if missing:
        logger.error(
            f"CSV '{filepath}': missing required columns {missing}. "
            f"Found: {list(df.columns)}"
        )
        return None

    # --- Keep only canonical columns, coerce to numeric ---
    df = df[_CANONICAL_COLS].copy()
    for col in _CANONICAL_COLS:
        # Strip currency formatting ($1,234.56 → 1234.56) before numeric coercion.
        # Use is_numeric_dtype rather than dtype == object so this works on both
        # pandas 2.x (object dtype) and pandas 3.x (StringDtype).
        if not pd.api.types.is_numeric_dtype(df[col]):
            df[col] = df[col].astype(str).str.replace(r"[$,]", "", regex=True).str.strip()
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # --- Filter by date range ---
    if start_date:
        start_ts = pd.Timestamp(start_date, tz="UTC")
        df = df[df.index >= start_ts]
    if end_date:
        df = df[on_or_before_end(df.index, end_date)]

    if df.empty:
        logger.debug(
            f"CSV '{filepath}': no data in range [{start_date} → {end_date}]."
        )
        return None

    # Normalize datetime index for daily data (set time to midnight)
    # This ensures consistent datetime handling across daily and intraday timeframes
    if config.get("timeframe", "D").upper() == "D":
        df.index = df.index.normalize()

    return df
