"""helpers/survivorship.py

Survivorship bias handling for backtests. Provides functions to:
1. Fetch delisting dates from data providers
2. Force-close positions when stocks are delisted

This prevents overly optimistic results from testing only on stocks that survived.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from typing import Any

logger = logging.getLogger(__name__)


def _parquet_delisting_flag(config: dict | None) -> bool:
    """``config["parquet_delisting_dates"]`` as a strict boolean (PR #574 audit #10)."""
    from helpers.config_validator import config_flag
    return config_flag(config, "parquet_delisting_dates")


def get_delisting_dates(symbols: list[str], data_provider: str, config: dict) -> dict[str, str]:
    """
    Return dict of {symbol: delisting_date} for all delisted symbols.

    Only data providers that support delisting data will return values.
    Yahoo and CSV providers log a warning and return empty dict.

    Parameters
    ----------
    symbols : list[str]
        List of all symbols (active and delisted) to check
    data_provider : str
        Name of the data provider ("norgate", "polygon", "yahoo", "csv")
    config : dict
        Full CONFIG dict (may contain provider-specific keys)

    Returns
    -------
    dict[str, str]
        {"SYMBOL": "YYYY-MM-DD", ...} for delisted symbols only.
        Active symbols are not included in the dict.
        Empty dict if provider doesn't support delisting data.

    Examples
    --------
    >>> delisting_dates = get_delisting_dates(["AAPL", "ENRON"], "polygon", CONFIG)
    >>> delisting_dates
    {"ENRON": "2001-11-28"}
    """
    if data_provider == "norgate":
        return _get_delisting_dates_norgate(symbols, config)
    elif data_provider == "polygon":
        return _get_delisting_dates_polygon(symbols, config)
    elif data_provider == "parquet" and _parquet_delisting_flag(config):
        # Opt-in (Phase 0A, private-strategies-2#2): default keeps the
        # "unknown provider" path below, so existing parquet runs are unchanged.
        return _get_delisting_dates_parquet(symbols, config)
    elif data_provider in ("yahoo", "csv"):
        logger.warning(
            f"[WARNING] Data provider '{data_provider}' does not support delisting "
            "data. Survivorship bias handling is disabled. Consider using Norgate "
            "or Polygon for production backtests."
        )
        return {}
    else:
        logger.warning(
            f"[WARNING] Unknown data provider '{data_provider}'. Cannot fetch "
            "delisting dates. Survivorship bias handling is disabled."
        )
        return {}


def _get_delisting_dates_norgate(symbols: list[str], config: dict) -> dict[str, str]:
    """
    Fetch delisting dates from Norgate Data.

    Norgate provides delisting information via `norgatedata.delistingdate(symbol)`.

    Returns
    -------
    dict[str, str]
        {symbol: "YYYY-MM-DD"} for delisted symbols only
    """
    try:
        import norgatedata
    except ImportError:
        logger.warning(
            "[WARNING] norgatedata library not installed. Cannot fetch delisting "
            "dates. Install with: pip install norgatedata"
        )
        return {}

    delisting_dates = {}
    for symbol in symbols:
        try:
            delisting_dt = norgatedata.delistingdate(symbol)
            if delisting_dt is not None:
                # Convert to ISO date string
                delisting_dates[symbol] = delisting_dt.strftime("%Y-%m-%d")
        except Exception as exc:
            # Symbol lookup failed or API error - skip silently
            logger.debug(f"Failed to fetch delisting date for {symbol}: {exc}")
            continue

    return delisting_dates


def _get_delisting_dates_polygon(symbols: list[str], config: dict) -> dict[str, str]:
    """
    Fetch delisting dates from Polygon.io.

    Polygon provides delisting information via the /v3/reference/tickers endpoint
    with `active=false` parameter.

    Returns
    -------
    dict[str, str]
        {symbol: "YYYY-MM-DD"} for delisted symbols only
    """
    from helpers.aws_utils import get_secret

    api_key = get_secret(config.get("polygon_api_secret_name", "POLYGON_API_KEY"))
    if not api_key:
        logger.warning(
            "[WARNING] POLYGON_API_KEY not set. Cannot fetch delisting dates."
        )
        return {}

    # Polygon API returns delisting dates in the ticker details endpoint
    # /v3/reference/tickers/{ticker}?date={date}
    # The `delisted_utc` field contains the delisting timestamp

    import requests

    delisting_dates = {}
    base_url = "https://api.polygon.io/v3/reference/tickers"

    for symbol in symbols:
        try:
            url = f"{base_url}/{symbol}"
            params = {"apiKey": api_key}
            response = requests.get(url, params=params, timeout=10)

            if response.status_code == 200:
                data = response.json()
                results = data.get("results", {})
                delisted_utc = results.get("delisted_utc")

                if delisted_utc:
                    # Parse ISO timestamp and extract date
                    delisting_dt = pd.Timestamp(delisted_utc)
                    delisting_dates[symbol] = delisting_dt.strftime("%Y-%m-%d")

            elif response.status_code == 429:
                # Rate limit hit - log and stop querying
                logger.warning(
                    f"[WARNING] Polygon API rate limit hit while fetching delisting "
                    f"dates. Only {len(delisting_dates)} of {len(symbols)} symbols checked."
                )
                break

        except Exception as exc:
            logger.debug(f"Failed to fetch delisting date for {symbol}: {exc}")
            continue

    return delisting_dates


#: ``parquet_delisting_records`` status values.
PARQUET_DELISTED = "delisted"        # dated TICKER-YYYYMM file: a real terminal date
PARQUET_ACTIVE = "active"            # bars run to the corpus end
PARQUET_DATA_ENDED = "data_ended"    # live (bare) file that stops early: stale/missing, NOT a delisting
PARQUET_MISSING = "missing_file"     # no file named exactly this security key
PARQUET_EMPTY = "empty"              # file exists but has no bars
#: Dated file whose last bar is not in its YYYYMM month (e.g. a truncated
#: ``BSC-200805`` ending 2008-04-30). The stamp says the security ended; the
#: file does not say when, so no terminal date is returned (PR #574 audit #4).
PARQUET_STAMP_INCONSISTENT = "stamp_inconsistent"
#: ``TICKER-YYYYMM`` whose YYYYMM is not a calendar month (``-200813``).
PARQUET_INVALID_STAMP = "invalid_stamp"
#: Statuses that need correction or authoritative metadata before use.
PARQUET_INCONSISTENT_STATUSES = (PARQUET_STAMP_INCONSISTENT, PARQUET_INVALID_STAMP)


def _valid_stamp(stamp: str) -> bool:
    """True if *stamp* is a real ``YYYYMM`` month (1800-2199, month 1-12)."""
    return (len(stamp) == 6 and stamp.isdigit() and 1800 <= int(stamp[:4]) <= 2199
            and 1 <= int(stamp[4:]) <= 12)


def _naive_day(value) -> pd.Timestamp:
    """A date as a tz-naive midnight Timestamp. A tz-aware value is taken in
    its own zone's calendar day (``2008-06-30 20:00-04:00`` is 2008-06-30)."""
    ts = pd.Timestamp(value)
    if ts.tz is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def parquet_delisting_records(symbols: list[str], config: dict, *,
                              corpus_end=None, stale_after_sessions: int = 5) -> dict[str, dict]:
    """Terminal-date audit of parquet security keys (Phase 0A, private-strategies-2#2).

    The Norgate-derived corpus names a delisted security ``TICKER-YYYYMM``
    ("held this ticker until YYYYMM"); a live security is a bare ``TICKER``
    file. Only the dated file is evidence that the security **ended**. A bare
    file whose bars stop before the corpus end is stale or truncated data, and
    a gap inside a file is missing bars. Neither is a terminal event, and this
    adapter never reports one as such.

    Each symbol is loaded by its exact file name (no dated-file fallback or
    respelling, see ``services.parquet_service.find_parquet_identity_safe``),
    so a bare ``CB`` is the live file only and ``CB-201601`` is Chubb Corp.

    Parameters
    ----------
    symbols : security keys (``"AAPL"``, ``"BSC-200805"``).
    config : CONFIG (``parquet_data_dir``).
    corpus_end : last session of the corpus. Default: the latest bar among
        the requested files (pass it explicitly when auditing a few names).
    stale_after_sessions : a bare file ending more than this many XNYS
        sessions before ``corpus_end`` is ``data_ended``.

    Returns
    -------
    ``{symbol: record}`` with keys ``status`` (one of the ``PARQUET_*``
    values), ``is_terminal`` (True only for ``delisted``), ``terminal_date``
    (the dated file's last bar, ``YYYY-MM-DD``, only when that bar falls in
    the stamp month; else None), ``stamp`` (``YYYYMM`` or None),
    ``stamp_consistent`` (last bar falls in the stamp month; None for bare
    files and invalid stamps), ``first_bar``, ``last_bar``,
    ``sessions_after_last_bar`` (XNYS sessions from the last bar to
    ``corpus_end``), ``gap_sessions`` / ``max_gap_sessions`` (XNYS sessions
    with no bar between the first and last bar, total and longest run) and
    ``file``.

    A dated file is ``delisted`` only if its stamp is a real calendar month
    and its last bar falls in that month. A last bar in another month (a
    truncated file, PR #574 audit #4) is ``stamp_inconsistent`` and an
    impossible stamp (``-200813``, audit #9) is ``invalid_stamp``: neither is
    terminal nor carries a terminal date, because the file's last bar is then
    not evidence of when the security ended. See
    :func:`parquet_delisting_report`. A tz-aware ``corpus_end`` is taken as
    its own calendar day.
    """
    import os

    from helpers.rule_based_universe import parse_security, resolve_parquet_dir
    from helpers.target_weight_portfolio import xnys_sessions
    from services.parquet_service import find_parquet_identity_safe

    parquet_dir = resolve_parquet_dir(config)
    loaded: dict[str, tuple] = {}
    out: dict[str, dict] = {}
    for symbol in symbols:
        _, stamp = parse_security(str(symbol))
        record = {"status": PARQUET_MISSING, "is_terminal": False, "terminal_date": None,
                  "stamp": stamp, "stamp_consistent": None, "first_bar": None,
                  "last_bar": None, "sessions_after_last_bar": None, "gap_sessions": None,
                  "max_gap_sessions": None, "file": None}
        out[symbol] = record
        path = find_parquet_identity_safe(str(symbol), parquet_dir)
        if path is None:
            continue
        record["file"] = os.path.basename(path)
        frame = pd.read_parquet(path)
        close = next((c for c in frame.columns if str(c).lower() == "close"), None)
        idx = frame.index if close is None else frame[close].dropna().index
        idx = pd.DatetimeIndex(idx)
        if idx.tz is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        idx = idx.normalize().unique().sort_values()
        if idx.empty:
            record["status"] = PARQUET_EMPTY
            continue
        loaded[symbol] = (idx, stamp)
        record["first_bar"] = str(idx[0].date())
        record["last_bar"] = str(idx[-1].date())
    if not loaded:
        return out
    end = (_naive_day(corpus_end) if corpus_end is not None
           else max(idx[-1] for idx, _ in loaded.values()))
    first = min(idx[0] for idx, _ in loaded.values())
    sessions = xnys_sessions(first, max(end, first))
    for symbol, (idx, stamp) in loaded.items():
        record = out[symbol]
        inside = sessions[(sessions >= idx[0]) & (sessions <= idx[-1])]
        missing = ~inside.isin(idx)
        record["gap_sessions"] = int(missing.sum())
        longest = run = 0
        for m in missing:
            run = run + 1 if m else 0
            longest = max(longest, run)
        record["max_gap_sessions"] = int(longest)
        after = int(((sessions > idx[-1]) & (sessions <= end)).sum())
        record["sessions_after_last_bar"] = after
        if stamp is not None and not _valid_stamp(stamp):
            record["status"] = PARQUET_INVALID_STAMP
        elif stamp is not None:
            record["stamp_consistent"] = idx[-1].strftime("%Y%m") == stamp
            if record["stamp_consistent"]:
                record["status"] = PARQUET_DELISTED
                record["is_terminal"] = True
                record["terminal_date"] = str(idx[-1].date())
            else:
                record["status"] = PARQUET_STAMP_INCONSISTENT
        elif after > stale_after_sessions:
            record["status"] = PARQUET_DATA_ENDED
        else:
            record["status"] = PARQUET_ACTIVE
    return out


def parquet_delisting_report(symbols: list[str], config: dict, *, corpus_end=None,
                             stale_after_sessions: int = 5) -> dict:
    """Delisting dates plus the records that cannot give one (Phase 0A).

    Returns ``{"dates": {symbol: "YYYY-MM-DD"}, "inconsistent": {symbol:
    record}, "data_ended": {symbol: record}, "records": {symbol: record}}``.
    ``dates`` is exactly what ``get_delisting_dates(..., "parquet")`` returns
    (consistent dated files only). ``inconsistent`` holds dated files whose
    last bar is outside their stamp month or whose stamp is not a calendar
    month (PR #574 audit #4, #9): the security ended, but the corpus does not
    say when, so they need a correction or authoritative metadata.
    ``data_ended`` holds live files that stop early (never delistings).
    """
    records = parquet_delisting_records(symbols, config, corpus_end=corpus_end,
                                        stale_after_sessions=stale_after_sessions)
    return {
        "dates": {s: r["terminal_date"] for s, r in records.items() if r["is_terminal"]},
        "inconsistent": {s: r for s, r in records.items()
                         if r["status"] in PARQUET_INCONSISTENT_STATUSES},
        "data_ended": {s: r for s, r in records.items() if r["status"] == PARQUET_DATA_ENDED},
        "records": records,
    }


def _get_delisting_dates_parquet(symbols: list[str], config: dict) -> dict[str, str]:
    """``{symbol: last bar}`` for consistent dated (delisted) parquet files only.

    Bare files that stop early are logged, not returned: missing bars are not a
    delisting. Dated files with an impossible stamp or a last bar outside the
    stamp month are logged and NOT returned (no premature delisting date); see
    :func:`parquet_delisting_report` for the structured list.
    """
    report = parquet_delisting_report(symbols, config)
    records = report["records"]
    ended = sorted(report["data_ended"])
    if ended:
        logger.warning(
            f"[WARNING] {len(ended)} live parquet file(s) stop before the corpus end without "
            f"a delisting record (stale or missing bars, NOT treated as delisted): {ended[:20]}"
        )
    bad = sorted(report["inconsistent"])
    if bad:
        detail = [f"{s} ({records[s]['status']}, last bar {records[s]['last_bar']})" for s in bad[:20]]
        logger.warning(
            f"[WARNING] {len(bad)} dated parquet file(s) have an invalid YYYYMM stamp or a last "
            f"bar outside the stamp month. They are NOT given a delisting date (the file's last "
            f"bar is not evidence of when the security ended); correct them or supply the date "
            f"(survivorship.parquet_delisting_report): {detail}"
        )
    return dict(report["dates"])


def adjust_for_survivorship(
    trade_log: list[dict],
    delisting_dates: dict[str, str],
    initial_capital: float,
    delisting_price_assumption: str = "last_close",
    portfolio_data: "dict | None" = None,
) -> tuple[list[dict], dict[str, Any]]:
    """
    Force-close open positions when stocks are delisted.

    Iterates through trade log. If a position is still open (no ExitDate) and
    the symbol has a delisting date, the position is force-closed on the
    delisting date with an assumed exit price.

    Parameters
    ----------
    trade_log : list[dict]
        Original trade log from simulation. May contain open positions.
    delisting_dates : dict[str, str]
        {symbol: "YYYY-MM-DD"} mapping from `get_delisting_dates()`
    initial_capital : float
        Used to compute delisting loss as % of initial capital
    delisting_price_assumption : str
        How to determine exit price when delisted:
        - "last_close": use last available Close from portfolio_data on or before
          delisting date. Falls back to entry price if portfolio_data is None or
          the symbol has no prior data.
        - "zero": assume total loss (price = 0)
    portfolio_data : dict | None
        {symbol: pd.DataFrame} OHLCV data dict. Required for "last_close" to
        look up the actual final trading price. If None, last_close falls back
        to entry price.

    Returns
    -------
    adjusted_trade_log : list[dict]
        Trade log with delisting exits added. Open positions are closed.
    survivorship_stats : dict
        {
            "positions_delisted": int,
            "total_delisting_loss": float,
            "delisting_loss_pct": float,  # vs initial capital
        }

    Examples
    --------
    >>> trade_log = [
    ...     {"Symbol": "ENRON", "EntryDate": "2001-01-01", "ExitDate": None, ...},
    ... ]
    >>> delisting_dates = {"ENRON": "2001-11-28"}
    >>> adjusted_log, stats = adjust_for_survivorship(trade_log, delisting_dates, 100000)
    >>> stats["positions_delisted"]
    1
    """
    adjusted_log = []
    positions_delisted = 0
    total_delisting_loss = 0.0

    for trade in trade_log:
        symbol = trade.get("Symbol")
        exit_date = trade.get("ExitDate")

        # Position already closed - pass through unchanged
        if exit_date is not None and pd.notna(exit_date):
            adjusted_log.append(trade)
            continue

        # Position is open - check if delisted
        if symbol in delisting_dates:
            delisting_date_str = delisting_dates[symbol]
            entry_date = pd.Timestamp(trade["EntryDate"])
            delisting_date = pd.Timestamp(delisting_date_str)

            # Only force-close if delisting happened after entry
            if delisting_date >= entry_date:
                shares = trade.get("Shares", 0)
                entry_price = trade.get("EntryPrice", 0.0)

                # Determine exit price
                if delisting_price_assumption == "zero":
                    exit_price = 0.0
                else:  # "last_close"
                    exit_price = entry_price  # default fallback
                    if portfolio_data is not None:
                        df = portfolio_data.get(symbol)
                        if df is not None and not df.empty:
                            prior = df.loc[df.index <= delisting_date, "Close"].dropna()
                            if not prior.empty:
                                exit_price = float(prior.iloc[-1])

                # Compute loss
                profit = shares * (exit_price - entry_price)

                # Create delisting exit trade
                delisted_trade = trade.copy()
                delisted_trade["ExitDate"] = delisting_date_str
                delisted_trade["ExitPrice"] = exit_price
                delisted_trade["Profit"] = profit
                delisted_trade["ProfitPct"] = (
                    (exit_price - entry_price) / entry_price if entry_price > 0 else -1.0
                )
                delisted_trade["ExitReason"] = "Delisting"

                adjusted_log.append(delisted_trade)
                positions_delisted += 1
                total_delisting_loss += profit
                continue

        # Open position, not delisted - pass through unchanged
        adjusted_log.append(trade)

    survivorship_stats = {
        "positions_delisted": positions_delisted,
        "total_delisting_loss": total_delisting_loss,
        "delisting_loss_pct": (
            total_delisting_loss / initial_capital if initial_capital > 0 else 0.0
        ),
    }

    return adjusted_log, survivorship_stats


def apply_delisting_to_timeline(
    portfolio_timeline: "pd.Series",
    adjusted_trade_log: list[dict],
) -> "pd.Series":
    """
    Apply delisting P&L deltas to an existing equity-curve Series.

    For each trade with ExitReason == "Delisting", shifts all equity values
    on or after the delisting date by the trade's Profit. This ensures that
    CAGR, Sharpe, drawdown, and every other metric derived from the equity
    curve reflect the delisting loss from the correct point in time.

    Parameters
    ----------
    portfolio_timeline : pd.Series
        Daily equity curve produced by run_portfolio_simulation, indexed by date.
    adjusted_trade_log : list[dict]
        Trade log returned by adjust_for_survivorship (contains Delisting exits).

    Returns
    -------
    pd.Series
        A copy of portfolio_timeline with delisting losses applied by date.
    """
    delisting_trades = [
        t for t in adjusted_trade_log if t.get("ExitReason") == "Delisting"
    ]
    if not delisting_trades:
        return portfolio_timeline

    timeline = portfolio_timeline.copy()
    for trade in delisting_trades:
        pnl_delta = trade.get("Profit", 0.0) or 0.0
        if pnl_delta == 0.0:
            continue
        exit_ts = pd.Timestamp(trade["ExitDate"])
        mask = timeline.index >= exit_ts
        if mask.any():
            timeline.loc[mask] += pnl_delta

    return timeline
