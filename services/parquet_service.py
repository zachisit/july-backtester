# services/parquet_service.py
"""
Local Parquet data provider.
Reads historical OHLCV data from Parquet files stored in a configured directory.
One file per symbol, named ``{SYMBOL}.parquet`` (case-insensitive lookup).

Expected Parquet schema:
    Index  : DatetimeIndex (named 'Datetime' or similar)
    Columns: Open, High, Low, Close, Volume — all numeric

Returned DataFrame:
    Index  : DatetimeIndex, UTC-aware, name='Datetime'
    Columns: ['Open', 'High', 'Low', 'Close', 'Volume']  — all numeric

Configuration key:
    config["parquet_data_dir"]  — path to the directory containing the Parquet files.
                                  Relative paths are resolved from the project root
                                  (the directory that contains config.py).
                                  Defaults to "parquet_data/data". Bring your own
                                  directory of {SYMBOL}.parquet files — this repo
                                  ships no dataset and assumes no particular source.
"""

import logging
import os
import re
from datetime import date

import pandas as pd

from helpers.filename_utils import (
    filename_candidates as _filename_candidates,
    sanitize_symbol_for_filename as _sanitize_filename,
)
from helpers.ticker_normalizer import _extract_canonical_name, normalize_ticker
from ._date_range import on_or_before_end

logger = logging.getLogger(__name__)

# Project root = parent of this services/ package
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CANONICAL_COLS = ["Open", "High", "Low", "Close", "Volume"]


def _resolve_dir(config: dict) -> str:
    """Return the absolute path to the parquet data directory."""
    # Default kept for backwards compatibility with existing configs. Nothing in
    # this repo creates or populates it — point --parquet-dir wherever your data is.
    # Shared with the rule-universe resolver so the two cannot disagree (#413).
    from helpers.rule_based_universe import resolve_parquet_dir
    return resolve_parquet_dir(config)


# A dashed share-class spelling: a base ticker, ONE hyphen, then a purely
# alphabetic class suffix of 1-3 letters (BRK-B, BF-B, MOG-A, APTV-WI).
# Letters only on purpose: the corpus already uses "-" for Norgate's delisted
# date stamp (BRKB-199602, CB-201601), and a digit suffix must never be read as
# a share class.
_DASHED_SHARE_CLASS_RE = re.compile(r"^([A-Za-z0-9]+)-([A-Za-z]{1,3})$")


def _dotted_share_class(symbol: str) -> str | None:
    """``"BRK-B" -> "BRK.B"``; ``None`` when *symbol* is not a dashed share class.

    Issue #485: the PIT roster normaliser (and Yahoo) spell share classes with a
    hyphen, but the parquet corpus stores them dotted (``BRK.B.parquet``), so a
    hyphenated request found no file and the symbol silently dropped out.
    """
    m = _DASHED_SHARE_CLASS_RE.match(str(symbol).strip())
    if m is None:
        return None
    return f"{m.group(1)}.{m.group(2)}"


def _find_parquet(symbol: str, parquet_dir: str) -> str | None:
    """
    Find the Parquet file for *symbol*, trying its dotted share-class spelling
    when the given spelling matches nothing at all.

    The given spelling is resolved first, completely: exact file, then
    case-insensitive, then Norgate date-suffixed files (see
    :func:`_find_parquet_exact`). Only when ALL of that finds nothing, and
    *symbol* looks like a dashed share class (``BRK-B``), is the dotted spelling
    (``BRK.B``) tried, through the same full lookup. Ordering this way means a
    dashed file that really exists (preferred shares such as ``ALL-B.parquet``)
    always wins over the dotted share class, and nothing that resolved before
    resolves differently now (issue #485).
    """
    found = _find_parquet_exact(symbol, parquet_dir)
    if found is not None:
        return found
    dotted = _dotted_share_class(symbol)
    if dotted is None or not os.path.isdir(parquet_dir):
        return None
    found = _find_parquet_exact(dotted, parquet_dir)
    if found is not None:
        logger.debug(f"'{symbol}' resolved via share-class spelling '{dotted}'")
    return found


def _dated_parquet_files(listing: list[str], safe: str) -> list[str]:
    """Return files for this exact ticker with a six-digit delisting suffix."""
    pattern = re.compile(rf"{re.escape(safe)}-\d{{6}}\.parquet", re.IGNORECASE)
    return sorted(fname for fname in listing if pattern.fullmatch(fname))


def _find_parquet_exact(symbol: str, parquet_dir: str) -> str | None:
    """
    Find the Parquet file for *symbol* with case-insensitive lookup.
    Returns the full file path, or None if not found.

    Also checks for Norgate-style date-suffixed files (e.g. ALTR-201512.parquet)
    used for delisted/acquired tickers:
      - exactly one dated file, no live bare file -> returned directly.
      - more than one dated file -> returns the sentinel "_multi_|<dir>|<safe>".
        These are DISTINCT SECURITIES that happen to share a bare ticker
        (Norgate's TICKER-YYYYMM suffix names the month a security stopped
        trading, and different companies have reused the same bare ticker
        over time — see issue #395). The caller (get_price_data) must refuse
        to merge them, not concatenate.
      - a live bare file exists alongside dated file(s) -> the live file wins
        (existing behaviour), but a warning is logged naming the delisted
        history that is being masked, since it would otherwise be dropped
        with no indication anything was hidden (issue #395 item 3).
    """
    if not os.path.isdir(parquet_dir):
        logger.warning(f"Parquet data directory does not exist: {parquet_dir}")
        return None

    # Sanitize the symbol so I:VIX looks for I_VIX.parquet.
    # Every spelling, not just the guarded one: the Windows reserved-name guard
    # prefixes "_", but the frozen Norgate corpus stores the real delisted
    # tickers CON and PRN unguarded (CON-199804.parquet, PRN-200207.parquet).
    # Looking only for "_CON" returns None and drops the symbol silently.
    spellings = _filename_candidates(symbol)

    listing = os.listdir(parquet_dir)

    # Try exact match first, then case-insensitive
    exact_path, exact_safe = None, None
    for safe in spellings:
        for candidate in [f"{safe}.parquet", f"{safe.upper()}.parquet",
                          f"{safe.lower()}.parquet"]:
            path = os.path.join(parquet_dir, candidate)
            if os.path.isfile(path):
                exact_path, exact_safe = path, safe
                break
        if exact_path:
            break

    # Brute-force case-insensitive scan
    if exact_path is None:
        for safe in spellings:
            target = f"{safe.upper()}.parquet"
            for fname in listing:
                if fname.upper() == target:
                    exact_path, exact_safe = os.path.join(parquet_dir, fname), safe
                    break
            if exact_path:
                break

    if exact_path is not None:
        # issue #395 item 3: a live/exact bare file can mask delisted history
        # filed under date-suffixed names for the same bare ticker (e.g. ABI
        # resolves to a 228-bar live file while ABI-199908/ABI-200811 sit
        # right next to it, silently dropped). Warn so this is visible.
        masked = _dated_parquet_files(listing, exact_safe)
        if masked:
            candidates = [os.path.splitext(f)[0] for f in masked]
            logger.warning(
                f"'{symbol}' resolved to '{os.path.basename(exact_path)}', but "
                f"{len(masked)} delisted date-suffixed file(s) sharing this bare "
                f"ticker exist and are being masked/dropped: {candidates}. "
                f"If that history is needed, request the security ID directly "
                f"(e.g. '{candidates[0]}')."
            )
        return exact_path

    # Fallback: Norgate date-suffixed files e.g. ALTR-201512.parquet
    for safe in spellings:
        dated = _dated_parquet_files(listing, safe)
        if len(dated) == 1:
            return os.path.join(parquet_dir, dated[0])
        if len(dated) > 1:
            # issue #395: more than one distinct security shares this bare
            # ticker. Signal ambiguity to the caller, which must refuse to
            # merge rather than concatenate them.
            return "_multi_|" + parquet_dir + "|" + safe

    return None


#: ``{canonical directory: ((st_dev, st_ino, st_mtime_ns), frozenset(file names))}``
#: for identity-safe lookups (shared with the merged provider).
_DIR_NAMES: dict = {}


def _dir_names(directory: str) -> frozenset:
    """The directory's file names, re-listed whenever the directory changes.

    A batch of identity-safe loads (or the delisting adapter) then lists a
    36k-file corpus once instead of once per symbol (PR #574 audit,
    O(symbols x files)). The cache is keyed on the canonical (resolved) path
    and validated against the directory's filesystem identity and mtime
    (``st_dev``, ``st_ino``, ``st_mtime_ns``; PR #574 round-2 #4): adding or
    removing a file changes the mtime, and a directory replaced by another
    (a new inode, even with the same mtime) or a path retargeted through a
    symlink is listed afresh. :func:`clear_listing_cache` drops every entry.
    """
    canonical = os.path.realpath(directory)
    st = os.stat(canonical)
    identity = (st.st_dev, st.st_ino, st.st_mtime_ns)
    cached = _DIR_NAMES.get(canonical)
    if cached is None or cached[0] != identity:
        cached = (identity, frozenset(os.listdir(canonical)))
        _DIR_NAMES[canonical] = cached
    return cached[1]


def clear_listing_cache() -> None:
    """Forget every cached directory listing (parquet and merged-provider loaders).

    Changes are detected automatically (see :func:`_dir_names`); call this
    when a directory may have changed in a way its mtime and inode do not
    show (e.g. a coarse-mtime network filesystem), or between test cases.
    """
    _DIR_NAMES.clear()


def identity_safe(config: dict | None) -> bool:
    """True when ``config["identity_safe_loading"]`` is on (default off).

    Phase 0A. In this mode a requested symbol is a
    security key and is loaded only from the file of exactly that name. The
    PIT layer skips ``PIT_TICKER_NORMALISATION`` successor aliases in the same
    mode (see :mod:`helpers.point_in_time`).
    """
    from helpers.config_validator import config_flag
    return config_flag(config, "identity_safe_loading")


def find_parquet_identity_safe(symbol: str, parquet_dir: str) -> str | None:
    """The file named exactly *symbol* (``CB`` -> ``CB.parquet``,
    ``CB-201601`` -> ``CB-201601.parquet``), or ``None``.

    Only the filesystem-safe spellings of the same name are tried (the
    reserved-name guard ``CON`` -> ``_CON``, ``I:VIX`` -> ``I_VIX``), each as
    given and upper-cased. Unlike :func:`_find_parquet` there is no fallback
    to a ``TICKER-YYYYMM`` file for a bare ticker, no dashed -> dotted share
    class respelling and no case-insensitive directory scan: each of those can
    hand back a different security than the one named.
    """
    if not os.path.isdir(parquet_dir):
        logger.warning(f"Parquet data directory does not exist: {parquet_dir}")
        return None
    names = _dir_names(parquet_dir)
    for safe in _filename_candidates(symbol):
        for candidate in (f"{safe}.parquet", f"{safe.upper()}.parquet"):
            # Membership in the listing, not os.path.isfile: on a
            # case-insensitive filesystem isfile("cb.parquet") is True for
            # CB.parquet, which is a respelling.
            if candidate in names:
                return os.path.join(parquet_dir, candidate)
    return None


def _normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Ensure the DataFrame has the canonical column names
    [Open, High, Low, Close, Volume] regardless of source casing.
    """
    # With both present, 'Close' is on the same price basis as Open/High/Low.
    # Two spellings of 'Close' itself are still refused (#371).
    if any(col.strip().lower() == "close" for col in df.columns):
        df = df.drop(columns=[col for col in df.columns
                              if col.strip().lower() in ("adj close", "adjusted close")])

    col_map = {}
    for col in df.columns:
        lower = col.strip().lower()
        if lower == "open":
            col_map[col] = "Open"
        elif lower == "high":
            col_map[col] = "High"
        elif lower == "low":
            col_map[col] = "Low"
        elif lower in ("close", "adj close", "adjusted close"):
            col_map[col] = "Close"
        elif lower == "volume":
            col_map[col] = "Volume"

    if col_map:
        df = df.rename(columns=col_map)

    # Keep only canonical columns that exist
    present = [c for c in _CANONICAL_COLS if c in df.columns]
    if len(present) < len(_CANONICAL_COLS):
        missing = set(_CANONICAL_COLS) - set(present)
        logger.warning(f"Parquet file missing columns: {missing}")
        return None

    return df[_CANONICAL_COLS]


def _to_utc_index(df: pd.DataFrame) -> pd.DataFrame | None:
    """
    Ensure the DataFrame index is a UTC-aware DatetimeIndex named 'Datetime'.
    """
    # If the index is already a DatetimeIndex, use it
    if isinstance(df.index, pd.DatetimeIndex):
        idx = df.index
    else:
        # Try to convert the index
        try:
            idx = pd.to_datetime(df.index)
        except Exception:
            logger.warning("Could not convert parquet index to DatetimeIndex.")
            return None

    # Make UTC-aware
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    else:
        idx = idx.tz_convert("UTC")

    df.index = idx
    df.index.name = "Datetime"
    return df


def _index_canonical(symbol: str) -> str | None:
    """Canonical index name for an index-PREFIXED request, else None.

    Only ``I:``, ``$I:`` and ``^`` count: a bare ``VIX`` is a ticker as given,
    and a literal ``$VIX`` already names the Norgate index file.
    ``^GSPC`` -> ``SPX`` through the normaliser's alias table.
    """
    s = str(symbol).strip()
    u = s.upper()
    if not (u.startswith("I:") or u.startswith("$I:") or s.startswith("^")):
        return None
    name, _ = _extract_canonical_name(s)
    return name or None


def _find_index_parquet(requested: str, canonical: str, parquet_dir: str,
                        bare_index_files: bool) -> tuple[str | None, str]:
    """Resolve an index-prefixed request whose literal spelling has no file (#521).

    1. ``$<CANONICAL>`` -- the Norgate index spelling.
    2. bare ``<CANONICAL>`` -- ONLY with ``parquet_bare_index_files: True``,
       the user's statement that this folder stores indices under bare names
       (the CSV convention). It is never inferred: in the Norgate corpus, or
       any subset of it, a bare file is an unrelated security (``VIX.parquet``
       is VIX the stock, ``TNX.parquet`` another equity), and nothing in a
       folder proves which convention it follows.
    Otherwise the caller gets None and a warning naming the spellings tried.
    """
    dollar = f"${canonical}"
    found = _find_parquet(dollar, parquet_dir)
    if found is not None:
        logger.debug(f"'{requested}' resolved to the index file '{dollar}'")
        return found, dollar
    if bare_index_files:
        found = _find_parquet(canonical, parquet_dir)
        if found is not None:
            logger.info(f"'{requested}' resolved to '{canonical}.parquet' "
                        f"(parquet_bare_index_files=True)")
            return found, canonical
    tried = f"'{requested}', '{dollar}'" + (f", '{canonical}'" if bare_index_files else "")
    hint = ("" if bare_index_files else
            f" '{canonical}.parquet' is NOT read as the index: in the Norgate corpus a bare "
            f"file is a different security (VIX.parquet is VIX the stock). If this folder "
            f"stores indices under bare names, set parquet_bare_index_files=True.")
    logger.warning(f"Index '{requested}' not found in {parquet_dir}: tried {tried}.{hint} (#521)")
    return None, dollar


# The split stamp of each corpus file as its bars were LOADED (#509): the
# split basis of the bars in memory. A sync that rewrites the file later in
# the run must not vouch for bars read before it.
_LOADED_SPLIT_STAMPS: dict = {}
#: Recorded when the file changed while it was read: its stamp is unknown.
CHANGED_WHILE_LOADED = "changed while loaded"


def _stamp_key(path: str) -> tuple[str, str]:
    """The directory plus the UPPER-cased file name: on a case-insensitive
    filesystem the loader may open ``aaa.parquet`` while the reader lists the
    file as ``AAA.parquet`` (corpus stems are compared case-insensitively).
    Two files differing only by case (case-sensitive filesystem; none in the
    corpus) share a key; the reader then matches the stamp's security to the
    listed stem exactly, so a mixed-up stamp falls back."""
    full = os.path.abspath(path)
    return os.path.normcase(os.path.dirname(full)), os.path.basename(full).upper()


def _note_loaded_split_stamp(path: str, stat_before) -> None:
    from helpers.split_events import read_split_stamp

    stamp = read_split_stamp(path)
    try:
        st = os.stat(path)
        same = (st.st_mtime_ns, st.st_size) == (stat_before.st_mtime_ns, stat_before.st_size)
    except OSError:
        same = False
    _LOADED_SPLIT_STAMPS[_stamp_key(path)] = stamp if same else CHANGED_WHILE_LOADED


def loaded_split_stamp(path: str):
    """``(True, stamp)`` for a file whose bars were loaded in this process --
    the stamp they were loaded with, or :data:`CHANGED_WHILE_LOADED` -- else
    ``(False, None)``."""
    key = _stamp_key(path)
    if key in _LOADED_SPLIT_STAMPS:
        return True, _LOADED_SPLIT_STAMPS[key]
    return False, None


def get_price_data(symbol: str, start_date: str, end_date: str | date | None, config: dict):
    """
    Load OHLCV history for *symbol* from a local Parquet file.

    Parameters
    ----------
    symbol     : ticker string — looked up as ``{parquet_data_dir}/{SYMBOL}.parquet``
    start_date : ISO date string "YYYY-MM-DD" (inclusive filter)
    end_date   : inclusive UTC calendar date, or None for all available later bars
    config     : CONFIG dict from config.py

    Returns
    -------
    pd.DataFrame with columns [Open, High, Low, Close, Volume] and a
    UTC DatetimeIndex named 'Datetime', or None on any error / no data.
    """
    parquet_dir = _resolve_dir(config)
    requested_symbol = symbol
    if identity_safe(config):
        # Phase 0A (Phase 0A): the symbol IS the security key.
        # Exactly that file or nothing: no dated-file fallback, no share-class
        # or provider-normalised respelling, no index mapping.
        filepath = find_parquet_identity_safe(requested_symbol, parquet_dir)
        if filepath is None:
            logger.warning(
                f"identity_safe_loading: no file named exactly '{requested_symbol}' in "
                f"{parquet_dir}. Not falling back to a dated or respelled file; request "
                f"the security key (e.g. 'TICKER-YYYYMM') explicitly."
            )
            return None
    else:
        # Prefer the user's literal sanitized filename (I:VIX -> I_VIX.parquet),
        # then fall back to the provider-normalized convention (I:VIX -> VIX).
        # An index-prefixed request (I:VIX, ^VIX) never falls back to a bare
        # equity file in a Norgate-convention corpus (#521).
        filepath = _find_parquet(requested_symbol, parquet_dir)
    symbol = normalize_ticker(requested_symbol, "parquet")
    if filepath is None:
        canonical = _index_canonical(requested_symbol)
        if canonical is not None:
            filepath, symbol = _find_index_parquet(
                requested_symbol, canonical, parquet_dir,
                bool(config.get("parquet_bare_index_files", False)))
            if filepath is None:
                return None
        elif symbol != requested_symbol:
            filepath = _find_parquet(symbol, parquet_dir)

    if filepath is None:
        logger.warning(
            f"Parquet file not found for '{symbol}'. "
            f"Looked in: {parquet_dir}"
        )
        return None

    # Multiple date-suffix period files under one bare ticker (Norgate
    # delisted format) means distinct securities reused the same bare
    # ticker at different times. issue #395: there is no correct way to
    # merge them from a bare ticker alone (their spans can overlap, and
    # even end-to-end splices splice two unrelated companies into one
    # series) — refuse rather than guess.
    if filepath.startswith("_multi_|"):
        _, fdir, safe = filepath.split("|", 2)
        parts = _dated_parquet_files(os.listdir(fdir), safe)
        candidates = [os.path.splitext(f)[0] for f in parts]
        logger.error(
            f"'{symbol}' is ambiguous: {len(candidates)} distinct delisted "
            f"securities share this bare ticker ({candidates}). Refusing to "
            f"merge them into one series (see issue #395) — pass one of the "
            f"security IDs above instead of the bare ticker."
        )
        return None
    else:
        try:
            _st0 = os.stat(filepath)
            df = pd.read_parquet(filepath)
        except Exception as e:
            logger.error(f"Failed to read parquet file '{filepath}': {e}")
            return None
        _note_loaded_split_stamp(filepath, _st0)

    logger.debug(f"Loaded {len(df)} rows from {filepath}")

    # Normalise columns
    df = _normalise_columns(df)
    if df is None:
        return None

    # Normalise index to UTC DatetimeIndex
    df = _to_utc_index(df)
    if df is None:
        return None

    # The engine reads rows in file order.
    df = df.sort_index(kind="stable")

    # Ensure numeric types
    for col in _CANONICAL_COLS:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # Filter by date range
    start = pd.Timestamp(start_date, tz="UTC")
    df = df.loc[(df.index >= start) & on_or_before_end(df.index, end_date)]

    if df.empty:
        logger.warning(
            f"No data for '{symbol}' between {start_date} and {end_date} "
            f"in {filepath}."
        )
        return None

    # Drop any rows with NaN in OHLC
    df = df.dropna(subset=["Open", "High", "Low", "Close"])

    if df.empty:
        logger.warning(
            f"No usable prices for '{symbol}' between {start_date} and {end_date} "
            f"in {filepath}: every row is missing Open, High, Low or Close."
        )
        return None

    logger.debug(
        f"  {symbol}: {len(df)} bars, "
        f"{df.index[0].strftime('%Y-%m-%d')} → {df.index[-1].strftime('%Y-%m-%d')}"
    )

    return df
