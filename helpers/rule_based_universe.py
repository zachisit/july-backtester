"""helpers/rule_based_universe.py

Rule-based point-in-time universe from the delisted-inclusive Parquet corpus.

The problem this solves
-----------------------
A survivorship-free backtest needs to know *what was investable on date D*.
The usual answer is an index roster (S&P 500 members as of D), which is
vendor-locked: reconstructing it needs ``norgatedata.index_constituent_
timeseries()``, which needs a live Norgate Data Updater — Windows-only, and
gone once a subscription lapses.

But "reconstruct the index roster" was never the actual requirement. What a
systematic backtest needs is *a defensible, survivorship-free, point-in-time
investable set*. An index roster is one way to get one. A **rule** is another,
and it needs no membership data at all::

    universe(D) = { s : s has bars on D
                    and close(s, D)             >= min_price   (default 0 = off, #474)
                    and dollar_volume_20d(s, D) >= min_dollar_volume
                    and history(s, D)           >= min_bars }

(``close`` is the corpus's ADJUSTED close, so a non-zero ``min_price`` is
look-ahead: it depends on splits/dividends after D. Off by default — #474.
``universe_price_basis="split_unadjusted"`` reverses SPLITS only, rebuilt
from the corpus's ``_splits.json`` — #508. Dividend adjustment stays in the
price and can still move a name across the floor. The adjusted basis stays the
default; enable the new one on a real run only with complete,
security-ID-keyed split history.)

optionally capped to the top N by dollar volume for a fixed-size universe
comparable across dates (a liquidity-ranked stand-in for an index's size
screen).

Why this is defensible
----------------------
* **No survivorship bias by construction.** The corpus carries delisted
  securities named ``TICKER-YYYYMM`` — Bear Stearns is ``BSC-200805``,
  Lehman ``LEHMQ-201203``, Enron ``ENRNQ-200411``. They are present with the
  dates they failed, and drop out of the universe on their real last bar.
* **No look-ahead by construction.** Every test reads only bars at or before
  ``D``. A company that IPO'd later simply is not there.
* **Reproducible.** Deterministic from committed data. No vendor call, no
  scraped anchors, no hand-extracted PDFs.
* **Auditable.** Every membership decision is a threshold on observable data,
  not a claim about what a roster said.

What it is NOT
--------------
This is not the S&P 500, the Russell 3000, or any index. If a strategy's thesis
depends on index membership *itself* — reconstitution flow, inclusion effects,
benchmark-relative mandates — this does not substitute. **Results produced on
this universe must say so.**

Ticker reuse
------------
Resolution is by **security**, never by bare ticker string. ``WB`` is Wachovia
until 2008 (``WB-200812``) and Weibo from 2014 (``WB``); ``V`` was Vivendi
(``V-200608``) before Visa (``V``). This module returns security IDs, which the
Parquet provider resolves by exact filename — sidestepping its ambiguous
bare-ticker fallback entirely.
"""

from __future__ import annotations

import logging
import math
import numbers
import os
import re
from datetime import date, datetime

import pandas as pd

logger = logging.getLogger(__name__)

#: ``TICKER-YYYYMM`` marks a security that stopped trading in that month.
_DELISTED_RE = re.compile(r"^(?P<ticker>.+)-(?P<yyyymm>\d{6})$")

#: Where the parquet corpus lives when ``parquet_data_dir`` is not set, relative
#: to the project root. The single default shared by every consumer of the key
#: (the parquet price provider, ``resolve_universe`` and ``build_rule_schedule``)
#: so they cannot disagree again (#413).
DEFAULT_PARQUET_DATA_DIR = "parquet_data/data"

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_parquet_dir(config: dict | None) -> str:
    """Absolute corpus directory for *config*.

    ``parquet_data_dir`` if set (absolute, or relative to the project root),
    else :data:`DEFAULT_PARQUET_DATA_DIR`. A missing key and an explicit
    ``None`` both fall back to the default.
    """
    raw = (config or {}).get("parquet_data_dir") or DEFAULT_PARQUET_DATA_DIR
    raw = str(raw)
    return raw if os.path.isabs(raw) else os.path.join(_PROJECT_ROOT, raw)


DEFAULTS = {
    # Default OFF (#474). The corpus stores only retrospectively ADJUSTED
    # prices (Norgate total-return, then Polygon split-adjusted), so a stock's
    # "close" on date D depends on splits/dividends that happen after D. A
    # nominal-price screen on it is look-ahead: at $5 it removed AAPL ($0.95
    # adjusted), NVDA and AMZN from the 2005 top-500 — mostly future winners.
    # The dollar-volume screen (split-invariant: price/k * volume*k)
    # removes the illiquid tail but NOT every penny name: with it off,
    # rule:us_all (and large top-N) admits genuine sub-$1 and bankrupt names
    # that the old screen excluded correctly (#475 review). A correct as-of
    # screen needs the split history to un-adjust closes (#508).
    # Setting this > 0 still works but warns.
    "universe_min_price": 0.0,
    # Which close universe_min_price is compared against (#508):
    #   "adjusted"         - the corpus close as stored (look-ahead; warns when
    #                        the screen is on). Default, keeps #475 behaviour.
    #   "split_unadjusted" - close_adj(D) x product of split ratios executed
    #                        AFTER D, from the corpus's _splits.json. Reverses
    #                        SPLITS only: dividend adjustment stays in the
    #                        price and can still move a name across the floor.
    #                        Needs complete, security-ID-keyed split history
    #                        before use on a real run (#538 review).
    "universe_price_basis": "adjusted",
    "universe_min_dollar_volume": 1_000_000.0,
    "universe_min_bars": 252,
    "universe_top_n": None,
    "universe_adv_window": 20,
    "universe_exclude_prefixes": ("$", "#"),
    "universe_exclude_symbols": (),
    # Default ON: "run stocks" is the common intent, and a liquidity-ranked
    # universe is 13-17% ETFs (top-500) / 21-26% (top-100) from 2010 onward if
    # you don't filter. A stock-selection strategy holding SPY is partly just
    # holding the benchmark, and no metric reveals it. Set False to keep them.
    "universe_exclude_etfs": True,
}

#: Liquid US-listed ETFs / ETNs, by era and category. Used when
#: ``universe_exclude_etfs`` is on (the default).
#:
#: WHY A LIST AND NOT A CLASSIFIER
#: -------------------------------
#: The corpus is a flat export of three Norgate databases and carries no
#: ``securitytype`` field, so ETFs are indistinguishable from equities by
#: metadata. A statistical classifier was tried and does not work — recorded
#: here so it is not re-attempted:
#:
#:   R^2 of daily returns vs SPY, on 89 known ETFs vs 52 known stocks (2019):
#:       threshold 0.80 -> caught 34.8% of ETFs, 0.0% false positives
#:       threshold 0.50 -> caught 65.2% of ETFs, 25.0% false positives
#:
#: It fails because commodity, currency and bond ETFs are not equity baskets at
#: all: GLD 0.018, SLV 0.0005, UUP 0.003, LQD 0.003, TLT 0.12. A count of
#: idiosyncratic 5-sigma jumps separates better (ETF median 0, stock median 2 —
#: ETFs have no earnings) but still misclassifies ~25% of stocks. Neither is
#: precise enough to silently drop names from a universe.
#:
#: WHY A LIST IS NEVERTHELESS ENOUGH
#: ---------------------------------
#: The screen is dollar-volume ranked, so the problem is self-limiting: the
#: question is not how many ETFs exist (hundreds) but how many are liquid enough
#: to occupy a top-N slot. Measured on the real corpus, this list accounts for
#: 13-17% of a top-500 and 21-26% of a top-100 from 2010 onward (2.6-4.0% in
#: 2004, when ETFs barely existed).
#:
#: It is a curated list, not an exhaustive classification. A newly launched or
#: obscure ETF can pass it. ``etf_report()`` exists so that gap is visible
#: rather than assumed away — check what a universe still contains before
#: trusting a single-name result.
ETF_TICKERS = frozenset("""
SPY QQQ IWM DIA VTI VOO IVV VEA VWO EFA EEM IEFA IEMG ACWI SCHB ITOT SPTM VT
XLF XLE XLK XLV XLI XLY XLP XLU XLB XLRE XLC XBI XOP XME XRT XHB XLG XSD XTL
VGT VHT VFH VDE VNQ VPU VAW VIS VCR VDC IYR IYF IYW IYH IYE IYJ IYK IYC IYT
SMH SOXX SOXL SOXS IGV HACK SKYY ARKK ARKG ARKW ARKQ ARKF FINX BOTZ ROBO
TLT IEF SHY AGG BND LQD HYG JNK TIP MUB EMB BNDX VCIT VCSH VGSH VGIT MBB BIV
BSV SHV BIL SJNK SRLN BKLN PCY EMLC IGSB IGIB USIG SPTL SPTS SPSB SPIB
GLD SLV IAU GDX GDXJ USO UNG DBA DBC DBO UGA PPLT PALL SIVR SGOL CPER OIH
FXE FXY FXB FXA FXF FXC UUP UDN CYB
EWJ EWZ EWG EWU EWC EWA EWW EWY EWT EWH EWS EWI EWP EWQ EWL EWD EWN EWK
EWO EWM EZA EPI INDA FXI MCHI ASHR KWEB EIDO THD TUR RSX GREK ARGT EPOL ILF
VUG VTV VBR VBK VOE VOT MTUM QUAL USMV VLUE SIZE IWF IWD IWN IWO IWP IWS IWB
IWV IJH IJR MDY SLY SPYG SPYV RSP QQQE EQAL OEF SCHX SCHA SCHG SCHV
TQQQ SQQQ SPXL SPXS TNA TZA FAS FAZ ERX ERY LABU LABD NUGT DUST JNUG JDST
UPRO SPXU UDOW SDOW UVXY SVXY VXX VIXY TVIX ZIV XIV UWM TWM QLD SSO DDM
SH PSQ DOG RWM SDS QID DXD EUM EFZ EFU SKF SRS
DVY VYM SDY NOBL SCHD HDV VIG DGRO SPHD PFF PGX PSK VRP
JETS TAN ICLN PBW QCLN LIT REMX URA NLR MOO WOOD CUT PHO FIW GRID PBD
""".split())

#: Back-compat alias for the original short list.
COMMON_ETFS = ETF_TICKERS


def etf_report(universe) -> dict:
    """Which members of *universe* are recognised ETFs.

    Returns ``{"etfs": [...], "n_etfs": int, "n_total": int, "pct": float}``.

    Use this to audit what a universe still contains. The ETF list is curated,
    not exhaustive, so a low count is evidence of a clean universe *only* to the
    extent the list covers what is actually there.
    """
    etfs = sorted(s for s in universe if parse_security(s)[0].upper() in ETF_TICKERS)
    n = len(universe)
    return {
        "etfs": etfs, "n_etfs": len(etfs), "n_total": n,
        "pct": (len(etfs) / n * 100.0) if n else 0.0,
    }

#: The corpus is not all equities. ``$`` marks index series ($NYA, $DJITR,
#: $SP900TR — 1,160 of them) and ``#`` marks market-breadth / advance-decline
#: series (#NYSEAD, #SP1500AD — 455 more). They carry price and volume columns,
#: so nothing about the liquidity screen rejects them, and their notional
#: "dollar volume" is large enough that they otherwise dominate every top-N
#: ranking — a top-100 universe came back as almost entirely indices. They are
#: not investable and must be excluded before ranking.
NON_TRADEABLE_PREFIXES = ("$", "#")


def is_tradeable(security: str, exclude_prefixes=NON_TRADEABLE_PREFIXES) -> bool:
    """False for index / breadth series that are priced but not investable."""
    return not str(security).startswith(tuple(exclude_prefixes))


# ---------------------------------------------------------------------------
# Security identity
# ---------------------------------------------------------------------------

def parse_security(stem: str) -> tuple[str, str | None]:
    """Split a security ID into ``(bare_ticker, delisted_yyyymm | None)``.

    ``"BSC-200805" -> ("BSC", "200805")``; ``"AAPL" -> ("AAPL", None)``.

    Only a 6-digit suffix counts, so genuine hyphenated tickers (share classes
    like ``BRK-A``, ``MER-K``) are not mistaken for delisting stamps.
    """
    m = _DELISTED_RE.match(stem)
    if m:
        return m.group("ticker"), m.group("yyyymm")
    return stem, None


def is_delisted(stem: str) -> bool:
    """True if the security ID carries a delisting stamp."""
    return parse_security(stem)[1] is not None


# ---------------------------------------------------------------------------
# Span index
# ---------------------------------------------------------------------------

def _naive(ts) -> pd.Timestamp:
    """Normalise to a tz-naive Timestamp.

    The corpus is not uniform — some securities carry tz-aware timestamps and
    some do not. Mixing them makes the span index uncomparable
    ("Cannot compare tz-naive and tz-aware timestamps") the moment you filter
    by date, which is the only thing this index exists to do.
    """
    ts = pd.Timestamp(ts)
    return ts.tz_localize(None) if ts.tz is not None else ts


def _read_span(path: str) -> tuple[pd.Timestamp, pd.Timestamp, int] | None:
    """First bar, last bar and row count, from Parquet metadata only.

    Reads row-group statistics rather than the data, which is what makes a
    36k-file scan tractable.

    **The trap:** ``Datetime`` is not column 0 in these files — the column order
    is ``Open, High, Low, Close, Volume, Datetime`` because ``Datetime`` is the
    pandas index. Locating it by position yields float OHLC values interpreted
    as nanosecond timestamps, i.e. silently-1970 dates. It is located by *name*
    here, and that is deliberate.
    """
    import pyarrow.parquet as pq

    try:
        md = pq.ParquetFile(path).metadata
    except Exception as exc:  # noqa: BLE001 — a corrupt file must not kill the scan
        logger.debug("span scan: unreadable %s: %s", path, exc)
        return None

    if md.num_rows == 0:
        return None

    names = [md.schema.column(i).name for i in range(md.num_columns)]
    if "Datetime" not in names:
        return None
    dt_idx = names.index("Datetime")

    lo, hi = None, None
    for rg in range(md.num_row_groups):
        stats = md.row_group(rg).column(dt_idx).statistics
        if stats is None or not stats.has_min_max:
            # No statistics — fall back to reading just the timestamp column.
            try:
                col = pq.read_table(path, columns=["Datetime"])["Datetime"]
                series = pd.to_datetime(col.to_pandas())
                return _naive(series.min()), _naive(series.max()), md.num_rows
            except Exception:  # noqa: BLE001
                return None
        rg_lo, rg_hi = _naive(stats.min), _naive(stats.max)
        lo = rg_lo if lo is None else min(lo, rg_lo)
        hi = rg_hi if hi is None else max(hi, rg_hi)

    if lo is None or hi is None:
        return None
    return lo, hi, md.num_rows


def default_cache_path(data_dir: str) -> str:
    """Where to cache the span index for *data_dir*.

    The filename carries a hash of the absolute corpus path. Caching as a plain
    ``.span_index.parquet`` next to the corpus looks tidy but silently collides
    whenever two different corpora share a parent directory — one corpus then
    resolves against the other's index and returns a universe that has nothing
    to do with its own data, with no error. (Caught by the test suite: pytest
    gives every test its own ``tmp_path`` but they share a parent.)
    """
    import hashlib

    abs_dir = os.path.abspath(data_dir)
    digest = hashlib.sha1(abs_dir.encode()).hexdigest()[:10]
    return os.path.join(os.path.dirname(abs_dir), f".span_index_{digest}.parquet")


_FINGERPRINT_KEY = b"corpus_fingerprint"


def span_cache_path(config: dict | None, data_dir: str) -> str | None:
    """``universe_span_cache``: a path, ``False`` for no cache, unset or ``True`` for the default."""
    cache = (config or {}).get("universe_span_cache")
    if cache is False:
        return None
    return default_cache_path(data_dir) if cache in (None, True, "") else cache


def corpus_fingerprint(data_dir: str) -> str:
    """Hash of every parquet file's name, size and modification time.

    One ``scandir``, no file is opened. The names matter: renaming ``BBB`` to
    ``BBB-200812`` on delisting leaves the count, the sizes and the times as they
    were, and a stale index would drop the security from the universe.
    """
    import hashlib

    digest = hashlib.sha1()
    with os.scandir(data_dir) as entries:
        for e in sorted(entries, key=lambda e: e.name):
            if e.name.endswith(".parquet"):
                st = e.stat()
                digest.update(os.fsencode(e.name) + f":{st.st_size}:{st.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def _cached_fingerprint(cache_path: str) -> str | None:
    import pyarrow.parquet as pq

    try:
        meta = pq.read_schema(cache_path).metadata or {}
    except Exception:  # noqa: BLE001 - an unreadable cache is simply rebuilt
        return None
    raw = meta.get(_FINGERPRINT_KEY)
    return raw.decode() if raw else None


def build_span_index(data_dir: str, cache_path: str | None = None,
                     force: bool = False) -> pd.DataFrame:
    """Build (or load) the ``security -> [first_bar, last_bar, n_bars]`` index.

    Scanning 36k Parquet footers takes tens of seconds, so the result is cached.
    Without this index, resolving a universe for a single date would re-open
    every file in the corpus.

    The cache is reused only while the corpus is unchanged (see
    :func:`corpus_fingerprint`). It used to be reused forever: the corpus now
    refreshes daily from S3, so a cache built once kept every security's
    ``last_bar`` frozen at that day and never saw files added later (new
    listings, renamed or repaired securities) -- silently skewing both ``rule:``
    universes and ``pit:`` security resolution.

    Returns a DataFrame indexed by security ID with columns
    ``ticker``, ``delisted``, ``first_bar``, ``last_bar``, ``n_bars``.
    """
    fingerprint = corpus_fingerprint(data_dir) if data_dir and os.path.isdir(data_dir) else None
    if cache_path and os.path.exists(cache_path) and not force:
        cached = _cached_fingerprint(cache_path)
        if cached is not None and cached == fingerprint:
            return pd.read_parquet(cache_path)
        logger.info("Span index cache is stale (corpus changed); rebuilding %s", cache_path)

    if not data_dir or not os.path.isdir(data_dir):
        raise FileNotFoundError(
            f"Parquet corpus not found at '{data_dir}'. This repository ships no "
            "dataset — point `parquet_data_dir` (or --parquet-dir) at your own "
            "directory of {SYMBOL}.parquet files."
        )

    rows = []
    files = sorted(f for f in os.listdir(data_dir) if f.endswith(".parquet"))
    logger.info("Building span index over %d securities in %s", len(files), data_dir)

    for i, fname in enumerate(files):
        stem = fname[: -len(".parquet")]
        span = _read_span(os.path.join(data_dir, fname))
        if span is None:
            continue
        first, last, n = span
        ticker, delisted = parse_security(stem)
        rows.append({
            "security": stem, "ticker": ticker, "delisted": delisted,
            "first_bar": first, "last_bar": last, "n_bars": n,
        })
        if (i + 1) % 5000 == 0:
            logger.info("  span index: %d/%d", i + 1, len(files))

    idx = pd.DataFrame(rows).set_index("security").sort_index()

    if cache_path:
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pandas(idx)
        meta = dict(table.schema.metadata or {})
        meta[_FINGERPRINT_KEY] = (fingerprint or "").encode()
        # The default sits next to the corpus, which may be a read-only mount.
        try:
            os.makedirs(os.path.dirname(os.path.abspath(cache_path)), exist_ok=True)
            pq.write_table(table.replace_schema_metadata(meta), cache_path)
        except OSError as exc:
            logger.warning("Could not write span index cache %s: %s", cache_path, exc)
    return idx


# ---------------------------------------------------------------------------
# Universe resolution
# ---------------------------------------------------------------------------

def _liquidity_at(path: str, as_of: pd.Timestamp, adv_window: int,
                  with_bar_date: bool = False):
    """``(close, dollar_volume, n_bars)`` as of *as_of*, using only bars <= as_of.

    With *with_bar_date*, a fourth element: the date of the bar *close* came
    from (the last bar <= as_of), which the split un-adjustment keys on (#508).

    Returns ``None`` when the security has no bar on or before ``as_of``.
    """
    try:
        df = pd.read_parquet(path, columns=["Close", "Volume"])
    except Exception as exc:  # noqa: BLE001
        logger.debug("liquidity: unreadable %s: %s", path, exc)
        return None

    if df.empty:
        return None
    idx = df.index
    if getattr(idx, "tz", None) is not None:
        df.index = idx.tz_localize(None)

    # Strictly causal: nothing after as_of is visible.
    df = df.loc[df.index <= as_of]
    if df.empty:
        return None

    window = df.tail(adv_window)
    dollar_volume = float((window["Close"] * window["Volume"]).mean())
    if with_bar_date:
        return float(df["Close"].iloc[-1]), dollar_volume, len(df), df.index[-1]
    return float(df["Close"].iloc[-1]), dollar_volume, len(df)


_ADJUSTED_PRICE_WARNED: set = set()

# ---------------------------------------------------------------------------
# As-of price basis for the min-price screen (#508)
# ---------------------------------------------------------------------------

PRICE_BASIS_ADJUSTED = "adjusted"
PRICE_BASIS_SPLIT_UNADJUSTED = "split_unadjusted"
PRICE_BASES = (PRICE_BASIS_ADJUSTED, PRICE_BASIS_SPLIT_UNADJUSTED)

#: Corpus side file holding split history, next to ``_dividends.json`` and
#: ``_renames.json``. Same envelope as ``_dividends.json``::
#:
#:     {"version": 1,
#:      "through": "2026-11-17",          # optional: prices adjusted through here
#:      "known": ["AAPL", "NVDA", ...],   # optional: securities whose split
#:                                        #   history is complete
#:      "files": {"NVDA": {"events": [
#:          {"ex": "2024-06-10", "split_from": 1, "split_to": 10}]}}}
#:
#: ``files`` is keyed by **security ID** (the parquet stem, e.g. ``WB-200812``),
#: never by bare ticker: a reused ticker's splits must not un-adjust the
#: previous company's prices. ``ratio = split_to / split_from`` (10.0 for a
#: 10-for-1, 0.1 for a 1-for-10 reverse split).
SPLITS_FILE = "_splits.json"

_SPLITS_CACHE: dict = {}
_SPLIT_BASIS_NOTED: set = set()


def _validate_price_basis(value) -> str:
    """``universe_price_basis`` must be one of :data:`PRICE_BASES` (exact)."""
    if not isinstance(value, str) or value not in PRICE_BASES:
        raise ValueError(
            f"universe_price_basis must be one of {list(PRICE_BASES)}, got {value!r}")
    return value


_SPLIT_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _parse_split_date(value, path: str, field: str,
                      security: str | None = None) -> pd.Timestamp:
    """A ``_splits.json`` date: an exact calendar date in strict ``YYYY-MM-DD``.

    Returns a tz-naive midnight Timestamp, which is what the cutoff and the
    factor use. Anything else raises ``ValueError`` naming the file, the
    security (if any) and the field. ``pd.Timestamp`` is deliberately NOT the
    parser (#538 review): it accepts ``"NaT"``; a time component
    (``"2018-01-02T12:00:00"``) that sorts after that day's midnight bar, so a
    split already in the bar's close would be reversed; and relative or
    time-only text (``"today"``, ``"12:00"``) that resolves against the
    runtime clock.
    """
    where = f"split for {security}" if security is not None else "split history"
    day = None
    if isinstance(value, str) and _SPLIT_DATE_RE.fullmatch(value):
        try:
            day = date.fromisoformat(value)
        except ValueError:          # e.g. 2018-02-30
            day = None
    if day is None:
        raise ValueError(
            f"{path}: {where} has a missing or invalid '{field}' date: "
            f"{value!r} (expected a calendar date as 'YYYY-MM-DD', no time)")
    return pd.Timestamp(day)


def load_corpus_splits(data_dir: str):
    """``(events_by_security, known)`` from ``<data_dir>/_splits.json``.

    ``events_by_security[security] = [(ex_date_str, ratio), ...]`` (the shape
    :func:`helpers.corporate_actions.split_adjustment_factor` takes). ``known``
    is a frozenset of security IDs whose history is complete, or ``None`` when
    the file does not say (then every security is treated as known: absent from
    ``files`` = never split).

    Events after ``through`` are dropped: the stored prices do not reflect them
    yet, so un-adjusting for them would push the price the wrong way.

    Raises
    ------
    FileNotFoundError
        The file is absent. Under ``split_unadjusted`` this is fatal on purpose:
        silently falling back to adjusted closes would bring back the exact
        look-ahead the caller opted out of.
    ValueError
        The file is unreadable; a split has a non-positive / non-finite side;
        an ``ex`` date (or a supplied ``through``) is not an exact calendar
        date in strict ``YYYY-MM-DD`` form; or a supplied ``known`` is not an array of non-empty
        security-ID strings. The message names the security and the field.

    Partial files are supported only through ``known``: a security outside it
    is screened on its adjusted close and each resolve logs a ``WARNING``
    naming it. Before enabling ``split_unadjusted`` on a real run, the file
    should hold complete, security-ID-keyed history for every security in the
    corpus. Only splits are reversed: dividend adjustment stays in the price
    and can still move a name across the floor.
    """
    import json

    path = os.path.join(data_dir, SPLITS_FILE)
    try:
        st = os.stat(path)
    except OSError:
        raise FileNotFoundError(
            f"universe_price_basis='split_unadjusted' needs split history at "
            f"'{path}', which does not exist. Add the corpus side file or set "
            f"universe_price_basis='adjusted' (look-ahead, see #474/#508).") from None
    key = (os.path.abspath(path), st.st_mtime_ns, st.st_size)
    if key in _SPLITS_CACHE:
        return _SPLITS_CACHE[key]

    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        files = raw["files"]
        if not isinstance(files, dict):
            raise TypeError("'files' must be an object")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"unreadable split history {path}: {exc}") from None

    # Dates are validated here, at load, not where they are compared:
    # pd.Timestamp("NaT") parses, and every comparison against NaT is False, so
    # a missing ex-date would apply the split on every bar and a missing
    # 'through' would disable the cutoff (#538 review).
    through = raw.get("through")
    through = (None if through is None
               else _parse_split_date(through, path, "through"))
    events_by_security: dict[str, list[tuple[str, float]]] = {}
    for security, entry in files.items():
        if entry is None:
            continue
        if not isinstance(entry, dict):
            raise ValueError(
                f"{path}: split entry for {security} must be an object, got {entry!r}")
        raw_events = entry.get("events")
        if raw_events is None:
            raw_events = []
        if not isinstance(raw_events, list):
            raise ValueError(
                f"{path}: 'events' for {security} must be an array, got {raw_events!r}")
        events = []
        for ev in raw_events:
            try:
                f, t = float(ev["split_from"]), float(ev["split_to"])
                ex = ev["ex"]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{path}: malformed split event for {security}: {ev!r} ({exc})") from None
            ex_day = _parse_split_date(ex, path, "ex", security)
            if not (math.isfinite(f) and math.isfinite(t) and f > 0 and t > 0):
                raise ValueError(
                    f"{path}: split for {security} on {ex} needs positive finite "
                    f"split_from/split_to, got {f!r}/{t!r}")
            if through is not None and ex_day > through:
                continue
            # Carry the validated date, not the raw text, into the factor.
            events.append((ex_day.strftime("%Y-%m-%d"), t / f))
        if events:
            events_by_security[str(security)] = sorted(events)
    known = raw.get("known")
    if known is not None:
        # A bare string would iterate into one-letter IDs ("WINNER" ->
        # W, I, N, E, R) and silently send the book through the adjusted
        # fallback (#538 review), so the shape is checked, not coerced.
        if not isinstance(known, list):
            raise ValueError(
                f"{path}: 'known' must be an array of security-ID strings, "
                f"got {type(known).__name__} {known!r}")
        bad = [s for s in known if not isinstance(s, str) or not s.strip()]
        if bad:
            raise ValueError(
                f"{path}: 'known' must be an array of non-empty security-ID "
                f"strings; bad entries: {bad[:5]!r}")
        known = frozenset(known)
    _SPLITS_CACHE.clear()          # one corpus at a time; keep memory flat
    _SPLITS_CACHE[key] = (events_by_security, known)
    return events_by_security, known


def unsplit_factor(events, bar_date) -> float:
    """Multiply an adjusted close from *bar_date* by this to get the as-traded
    (split-unadjusted) close: the product of every split ratio executed
    **after** *bar_date*.

    Delegates to :func:`helpers.corporate_actions.split_adjustment_factor`
    under ``ADJUSTED_TO_TODAY``, which is exactly that product (a split
    executing ON *bar_date* is already in that bar's traded price, so it is
    excluded). Only splits after *bar_date* are used, and each only to undo an
    adjustment the vendor already applied to the stored bar, so no information
    later than *bar_date* reaches the screen except through the un-adjustment.
    """
    from helpers.corporate_actions import ADJUSTED_TO_TODAY, split_adjustment_factor
    return split_adjustment_factor(events, bar_date, price_adjustment=ADJUSTED_TO_TODAY)


def _price_floor_warnings(basis: str) -> list[str]:
    """The shared absolute-price-floor check, mapped to this module's basis."""
    from helpers.corporate_actions import (
        ADJUSTED_TO_TODAY, AS_TRADED, validate_fundamentals_basis)
    convention = AS_TRADED if basis == PRICE_BASIS_SPLIT_UNADJUSTED else ADJUSTED_TO_TODAY
    return validate_fundamentals_basis({"price_adjustment": convention},
                                       uses_per_share_ratio=False,
                                       uses_absolute_price_floor=True)


def _validate_min_price(value) -> float:
    """``universe_min_price`` must be a finite number >= 0 (#475 review).

    Before, ``-1`` and ``NaN`` silently switched the screen off, ``True``
    acted as $1 and a string raised a bare ``TypeError`` mid-schedule."""
    # numbers.Real covers numpy ints/floats (np.int64, np.float32) from a sweep
    # or a stats file; bool is a Real subclass and is rejected explicitly.
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"universe_min_price must be a number >= 0, got {value!r}")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"universe_min_price must be a finite number >= 0, got {value!r}")
    return value


def _warn_adjusted_price_screen(min_price: float) -> None:
    """Warn that a nominal-price screen on adjusted closes is look-ahead-biased
    (#474). Once per distinct threshold per process, because a re-based
    schedule calls ``resolve_universe`` ~20+ times per run, but a second
    portfolio or run with a different threshold still gets its own warning."""
    if min_price in _ADJUSTED_PRICE_WARNED:
        return
    _ADJUSTED_PRICE_WARNED.add(min_price)
    # The shared check (helpers.corporate_actions) is the authority on whether
    # an absolute floor on this basis is look-ahead; it logs its own generic
    # WARNING, and this adds the rule-universe specifics.
    if not _price_floor_warnings(PRICE_BASIS_ADJUSTED):
        return
    logger.warning(
        "rule universe: universe_min_price=%s is applied to retrospectively "
        "ADJUSTED closes, so eligibility on date D depends on splits/dividends "
        "after D (look-ahead; it excludes the early history of future split "
        "winners such as AAPL/NVDA/AMZN). The corpus has no as-traded price. "
        "Set universe_min_price=0.0 (the default) unless you accept this bias, "
        "or set universe_price_basis='split_unadjusted' with a corpus "
        "_splits.json (#508). See issue #474.", min_price)


def _note_split_basis(min_price: float) -> None:
    """Once per threshold: what the split-unadjusted basis does and does not fix."""
    if min_price in _SPLIT_BASIS_NOTED:
        return
    _SPLIT_BASIS_NOTED.add(min_price)
    _price_floor_warnings(PRICE_BASIS_SPLIT_UNADJUSTED)   # [] by contract: not the trap
    logger.info(
        "rule universe: universe_min_price=%s is applied to the SPLIT-UNADJUSTED "
        "close (adjusted close x splits executed after the bar, from %s, #508). "
        "Dividend adjustment stays in the price, so long-history payers sit "
        "slightly below their as-traded price; keep the floor low.",
        min_price, SPLITS_FILE)


def resolve_universe(as_of, config: dict | None = None,
                     span_index: pd.DataFrame | None = None) -> list[str]:
    """Return the security IDs investable as of *as_of*.

    Parameters
    ----------
    as_of : str | datetime | pd.Timestamp
        The evaluation date. Only bars at or before this date are read.
    config : dict, optional
        Reads ``universe_min_price``, ``universe_price_basis``,
        ``universe_min_dollar_volume``,
        ``universe_min_bars``, ``universe_top_n``, ``universe_adv_window``,
        and ``parquet_data_dir``. Missing keys fall back to :data:`DEFAULTS`.
    span_index : DataFrame, optional
        Prebuilt index; built (and cached) on demand when omitted.

    Returns
    -------
    list[str]
        Security IDs (e.g. ``["AAPL", "BSC-200805", ...]``), sorted by
        descending dollar volume when ``universe_top_n`` is set, else
        alphabetically.
    """
    config = config or {}
    as_of = pd.Timestamp(as_of)
    if as_of.tz is not None:
        as_of = as_of.tz_localize(None)

    def _cfg(key):
        val = config.get(key, DEFAULTS[key])
        return DEFAULTS[key] if val is None and key != "universe_top_n" else val

    min_price = _validate_min_price(_cfg("universe_min_price"))
    price_basis = _validate_price_basis(_cfg("universe_price_basis"))
    unsplit = min_price > 0 and price_basis == PRICE_BASIS_SPLIT_UNADJUSTED
    if min_price > 0 and not unsplit:
        _warn_adjusted_price_screen(min_price)
    min_dollar_volume = _cfg("universe_min_dollar_volume")
    min_bars = _cfg("universe_min_bars")
    top_n = config.get("universe_top_n", DEFAULTS["universe_top_n"])
    adv_window = _cfg("universe_adv_window")

    data_dir = resolve_parquet_dir(config)

    # Split history is only needed when the screen is on; the basis is a no-op
    # with universe_min_price=0, so a missing file must not fail that run.
    split_events, split_known = load_corpus_splits(data_dir) if unsplit else ({}, None)
    if unsplit:
        _note_split_basis(min_price)
    unknown_split_history: list[str] = []

    if span_index is None:
        span_index = build_span_index(data_dir, cache_path=span_cache_path(config, data_dir))

    # --- Stage 0: drop non-investable series ($ indices, # breadth) ---------
    exclude_prefixes = config.get(
        "universe_exclude_prefixes", DEFAULTS["universe_exclude_prefixes"]
    )
    if exclude_prefixes:
        tradeable = span_index.index.map(
            lambda s: is_tradeable(s, exclude_prefixes)
        )
        span_index = span_index[list(tradeable)]

    # Explicit symbol exclusions, matched on the BARE ticker so a delisted
    # variant of an excluded name is excluded too.
    exclude_symbols = {
        s.upper() for s in config.get(
            "universe_exclude_symbols", DEFAULTS["universe_exclude_symbols"]
        )
    }
    if config.get("universe_exclude_etfs", DEFAULTS["universe_exclude_etfs"]):
        exclude_symbols |= set(ETF_TICKERS)

    if exclude_symbols:
        before = len(span_index)
        span_index = span_index[
            ~span_index["ticker"].str.upper().isin(exclude_symbols)
        ]
        logger.info("rule universe: excluded %d securities by symbol "
                    "(ETF list is curated, not exhaustive — see etf_report)",
                    before - len(span_index))

    # --- Stage 1: cheap span filter (was it trading, and long enough?) -------
    alive = span_index[
        (span_index["first_bar"] <= as_of) & (span_index["last_bar"] >= as_of)
    ]
    # min_bars is in *trading* days; require at least that many calendar days
    # of listed history before paying to read the file. 7/5 converts trading
    # days to calendar days; the exact bar count is checked in stage 2.
    if min_bars:
        need = pd.Timedelta(days=int(min_bars * 7 / 5))
        alive = alive[(as_of - alive["first_bar"]) >= need]

    logger.info("rule universe %s: %d securities alive after span filter",
                as_of.date(), len(alive))

    # --- Stage 2: liquidity screen (reads bars, strictly <= as_of) ----------
    rows = []
    for security in alive.index:
        stats = _liquidity_at(
            os.path.join(data_dir, f"{security}.parquet"), as_of, adv_window,
            with_bar_date=unsplit,
        )
        if stats is None:
            continue
        close, dollar_volume, n_bars = stats[:3]
        if unsplit:
            # Only the PRICE screen moves to the as-traded basis. Dollar volume
            # is split-invariant (price/k x volume*k), so it stays as stored.
            # Outside a present 'known' list the history may be partial even
            # when some events are recorded, so use the adjusted close and
            # say so, rather than apply an incomplete un-adjustment.
            if split_known is not None and security not in split_known:
                unknown_split_history.append(security)
            else:
                close *= unsplit_factor(split_events.get(security, ()), stats[3])
        if close < min_price or dollar_volume < min_dollar_volume:
            continue
        if min_bars and n_bars < min_bars:
            continue
        rows.append((security, dollar_volume))

    if unknown_split_history:
        logger.warning(
            "rule universe %s: %d securities are not in %s's 'known' list, so "
            "their split history is unknown and universe_min_price was applied "
            "to their ADJUSTED close (look-ahead for those names only, #508). "
            "e.g. %s", as_of.date(), len(unknown_split_history), SPLITS_FILE,
            ", ".join(sorted(unknown_split_history)[:5]))

    if top_n:
        rows.sort(key=lambda r: r[1], reverse=True)
        rows = rows[: int(top_n)]
        return [r[0] for r in rows]

    return sorted(r[0] for r in rows)


# ---------------------------------------------------------------------------
# Portfolio-spec parsing  ("rule:us_liquid_1000")
# ---------------------------------------------------------------------------

#: Named presets usable as ``"rule:<name>"`` in ``config["portfolios"]``.
PRESETS = {
    "us_liquid_1000": {"universe_top_n": 1000},
    "us_liquid_500":  {"universe_top_n": 500},
    "us_liquid_100":  {"universe_top_n": 100},
    "us_all":         {"universe_top_n": None},
}


def is_rule_spec(spec) -> bool:
    """True if *spec* is a ``"rule:..."`` portfolio specification."""
    return isinstance(spec, str) and spec.lower().startswith("rule:")


def parse_rule_spec(spec: str) -> dict:
    """Turn ``"rule:us_liquid_1000"`` into config overrides.

    Also accepts an inline top-N — ``"rule:top250"`` — so a one-off size does
    not need a preset.
    """
    name = spec.split(":", 1)[1].strip().lower()
    if name in PRESETS:
        return dict(PRESETS[name])
    m = re.fullmatch(r"top(\d+)", name)
    if m:
        return {"universe_top_n": int(m.group(1))}
    raise ValueError(
        f"Unknown rule universe '{spec}'. Expected one of "
        f"{sorted(PRESETS)} or 'rule:topN'."
    )


def resolve_rule_portfolio(spec: str, as_of, config: dict | None = None) -> list[str]:
    """Resolve a ``"rule:..."`` portfolio spec to a list of security IDs."""
    merged = dict(config or {})
    merged.update(parse_rule_spec(spec))
    return resolve_universe(as_of, merged)


# ---------------------------------------------------------------------------
# Periodic re-basing (review finding on PR #292)
# ---------------------------------------------------------------------------
#
# `resolve_universe(as_of, ...)` is genuinely date-varying, but resolving it
# ONCE at start_date and treating the result as static for the whole backtest
# reintroduces a selection bias of the same shape as the survivorship bug this
# module exists to remove - just pointing the other way.
#
# A 2004-2024 run frozen at 2004-01-02 never trades NVDA, TSLA, META or GOOGL,
# because none of them were top-500-by-liquidity names in 2004. The universe
# can only shrink as securities delist; nothing can ever enter it.
#
# Per-bar resolution is not affordable: `resolve_universe` costs ~10s/date
# because it reopens real Parquet files, so ~5,000 trading days is ~14 hours
# just to build the schedule. `pit:`'s per-bar mask is cheap only because it is
# driven by pre-existing membership YAML rather than by reading price data.
#
# Periodic re-basing is the tractable middle: resolve at N evenly-spaced dates,
# union them for the data fetch, and emit a membership schedule in EXACTLY the
# shape `helpers.point_in_time.build_membership_schedule` produces - so it is
# consumed by the existing `pit_members_on()` / per-bar mask machinery with no
# engine changes. Annual over 20 years is ~21 calls, not ~5,000.

REBASE_FREQUENCIES = {
    "annual": 12,
    "quarterly": 3,
    "monthly": 1,
}


def rebase_dates(start_date, end_date, frequency: str = "annual") -> list[str]:
    """Evenly-spaced re-basing dates across ``[start_date, end_date]``.

    Always includes *start_date*. ``frequency="none"`` yields only that, which
    reproduces the pre-fix frozen-at-start_date behaviour exactly.
    """
    start = _naive(pd.Timestamp(start_date))
    end = _naive(pd.Timestamp(end_date))
    if end < start:
        raise ValueError(f"end_date {end_date} precedes start_date {start_date}")

    freq = (frequency or "annual").lower()
    if freq == "none":
        return [str(start.date())]
    if freq not in REBASE_FREQUENCIES:
        raise ValueError(
            f"unknown universe_rebase {frequency!r}; expected 'none' or one of "
            f"{sorted(REBASE_FREQUENCIES)}"
        )

    step = REBASE_FREQUENCIES[freq]
    dates, cursor = [], start
    while cursor <= end:
        dates.append(str(cursor.date()))
        cursor = cursor + pd.DateOffset(months=step)
    return dates


def build_rule_schedule(spec: str, start_date, end_date, config: dict | None = None,
                        frequency: str | None = None, progress=None):
    """Resolve a ``rule:`` spec periodically across a backtest window.

    Returns ``(union, schedule)`` - the same pair shape the ``pit:`` dispatch
    produces, so the caller can hand *schedule* straight to the existing
    ``pit_members_on()`` masking without any engine change.

    * ``union``    - every security investable at ANY re-base date, for the
      data fetch. A name must be fetched to be tradeable later.
    * ``schedule`` - ``[(date_str, frozenset), ...]``, sorted, first entry at
      *start_date*. Consecutive identical snapshots are collapsed.

    ``frequency=None`` reads ``config["universe_rebase"]`` (default
    ``"annual"``). ``"none"`` reproduces the single-resolution behaviour.
    """
    config = dict(config or {})
    if frequency is None:
        frequency = config.get("universe_rebase", "annual")

    dates = rebase_dates(start_date, end_date, frequency)
    merged = dict(config)
    merged.update(parse_rule_spec(spec))

    # Build the span index once and reuse it: it is the expensive part, and
    # re-deriving it per re-base date would multiply the cost by len(dates).
    data_dir = resolve_parquet_dir(merged)
    span_index = build_span_index(data_dir, span_cache_path(merged, data_dir))

    union: set[str] = set()
    schedule: list[tuple[str, frozenset]] = []
    for i, d in enumerate(dates):
        members = frozenset(resolve_universe(d, merged, span_index=span_index))
        union |= members
        if not schedule or schedule[-1][1] != members:
            schedule.append((d, members))
        if progress:
            progress(i + 1, len(dates), d, len(members))

    if not schedule:                      # empty corpus - keep the shape valid
        schedule = [(str(_naive(pd.Timestamp(start_date)).date()), frozenset())]
    return sorted(union), schedule
