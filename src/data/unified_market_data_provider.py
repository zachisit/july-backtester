"""Task 9 — UnifiedMarketDataProvider.

The single read interface for the backtester. Reads data/market_data/merged/ ONLY.
The engine is agnostic to whether a row came from Norgate, Polygon, or a local
fallback; provenance (source / adjustment_factor / adjustment_method /
data_quality_status) is preserved internally and available via
get_with_provenance().

Drop-in data-provider compatibility: get_price_data(symbol, start, end, config)
returns Open/High/Low/Close/Volume with a tz-naive midnight DatetimeIndex named
'Datetime', matching the engine's fetcher contract.
"""
import os
import re
import glob
import json
import logging

import pandas as pd

from .pipeline import paths

logger = logging.getLogger(__name__)

_CANON = ["open", "high", "low", "close", "volume"]
_SUFFIX_RE = re.compile(r"-\d{6}$")  # delisted files carry a -YYYYMM suffix
_RENAME = {"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}


class UnifiedMarketDataProvider:
    def __init__(self, merged_dir=None, metadata_dir=None, identity_safe=False):
        self.merged_dir = merged_dir or paths.MERGED
        self.metadata_dir = metadata_dir or paths.METADATA
        self._class = None
        self._range_cache = {}
        # identity_safe_loading (Phase 0A; PR #574
        # audit #7): a symbol is a security key and every loader reads only the
        # file named exactly that. Per instance here, or per call via a
        # method's ``config``; either one switches it on.
        if not isinstance(identity_safe, bool):
            raise ValueError(f"identity_safe must be True or False, got {identity_safe!r}")
        self.identity_safe = identity_safe
        self._check_store_exists()

    def _safe(self, config=None):
        """Identity-safe for this call: the instance flag or ``config``'s."""
        if self.identity_safe:
            return True
        from helpers.config_validator import config_flag
        return config_flag(config, "identity_safe_loading")

    def _names(self):
        """The store's file names, listed once per directory change (audit:
        no O(symbols x files) listing per symbol).

        Shares ``services.parquet_service``'s listing cache, keyed on the
        canonical path of the CURRENT ``merged_dir`` and validated against
        its (st_dev, st_ino, mtime) (PR #574 round-2 #4): retargeting
        ``merged_dir`` or replacing the directory lists it again."""
        from services.parquet_service import _dir_names
        return _dir_names(self.merged_dir)

    def clear_listing_cache(self):
        """Forget cached directory listings (see
        ``services.parquet_service.clear_listing_cache``)."""
        from services.parquet_service import clear_listing_cache
        clear_listing_cache()

    def _exact_path(self, symbol):
        """``{merged_dir}/{symbol}.parquet`` if that exact name exists, else None.

        Listing membership, not ``os.path.exists``: on a case-insensitive
        filesystem ``exists("xyz.parquet")`` is True for ``XYZ.parquet``."""
        name = f"{symbol}.parquet"
        if name not in self._names():
            logger.warning("identity_safe_loading: no merged file named exactly '%s'", symbol)
            return None
        return os.path.join(self.merged_dir, name)

    def _check_store_exists(self):
        """Fail loudly at init time if the merged store isn't built yet.

        Without this, a missing store silently produces zero symbols fetched
        and the engine reports a generic "Could not fetch data for any
        symbols" a run later, with no indication why."""
        if not os.path.isdir(self.merged_dir):
            raise FileNotFoundError(
                f"Merged market-data store not found at: {self.merged_dir}\n"
                f"Fix: run `python scripts/build_merged_dataset.py` to build it, "
                f"or set config['merged_data_root'] (env MERGED_DATA_ROOT) to an "
                f"existing store."
            )
        with os.scandir(self.merged_dir) as it:
            if not any(entry.name.endswith(".parquet") for entry in it):
                raise FileNotFoundError(
                    f"Merged market-data store at {self.merged_dir} exists but "
                    f"contains no .parquet files.\n"
                    f"Fix: run `python scripts/build_merged_dataset.py` to build it, "
                    f"or set config['merged_data_root'] (env MERGED_DATA_ROOT) to an "
                    f"existing store."
                )

    # ------------------------------------------------------------- internals ---
    def _candidate_paths(self, symbol):
        """All existing merged files that could be this symbol: bare/share-class
        variants first, then date-suffixed delisted files. Returns
        ``[(path, is_suffixed), ...]`` de-duplicated, order-preserving."""
        cands = []
        for c in (symbol, symbol.upper(), symbol.replace("/", "-"),
                  symbol.upper().replace(".", "-"), symbol.upper().replace("-", ".")):
            if c not in cands:
                cands.append(c)
        # SANITIZED spellings too (#355). This provider previously built its
        # own candidate list only, so a symbol arriving in its SOURCE spelling
        # could not reach the file the corpus actually stores:
        #
        #     CON   -> _CON.parquet     (Windows reserved-name guard)
        #     BRK/B -> BRK_B.parquet    (illegal-character scrub)
        #
        # It stayed self-consistent — `available_symbols()` returns on-disk stems, so
        # anything round-tripping through it worked — which is why the loss was
        # invisible until a symbol arrived from outside: a PIT roster, a config
        # list, a scanner. Exactly what filename_candidates exists for.
        #
        # LAZY import: `helpers/__init__.py` does `from .indicators import *`,
        # so a module-level `from helpers.filename_utils import ...` pulls in 14
        # helpers modules plus config.py — measured 0.600s -> 0.772s on a fresh
        # interpreter. Free for the engine (main.py loads helpers first anyway)
        # but a real cost for standalone src.data pipeline tools, and it put
        # this module one hop from an import cycle. The read-path derivation
        # counts a function-body import too — that form is a pinned self-test —
        # so the coverage tripwire still sees this module.
        from helpers.filename_utils import filename_candidates
        for c in filename_candidates(symbol):
            for variant in (c, c.upper()):
                if variant not in cands:
                    cands.append(variant)
        out, seen = [], set()
        for c in cands:
            p = os.path.join(self.merged_dir, f"{c}.parquet")
            if os.path.exists(p) and p not in seen:
                out.append((p, False)); seen.add(p)
        for c in cands:
            for h in glob.glob(os.path.join(self.merged_dir, f"{c}-*.parquet")):
                stem = os.path.splitext(os.path.basename(h))[0]
                # ALL-B-201512 belongs to ALL-B. Only the date may follow the symbol.
                if _SUFFIX_RE.fullmatch(stem, len(c)) and h not in seen:
                    out.append((h, True)); seen.add(h)
        return out

    def _index_range(self, path):
        """(min_ts, max_ts) of a parquet's index, cached. (None, None) on error."""
        if path not in self._range_cache:
            try:
                idx = pd.read_parquet(path, columns=["close"]).index
                self._range_cache[path] = ((idx.min(), idx.max()) if len(idx)
                                           else (None, None))
            except Exception:
                self._range_cache[path] = (None, None)
        return self._range_cache[path]

    def _resolve(self, symbol, start_date=None, end_date=None):
        """Return the merged parquet path for a requested symbol, or None.

        DATE-AWARE: when a [start, end] window is given and several files share a
        base ticker (a recycled ticker — the delisted original AND a live namesake,
        e.g. historical JAVA/SNDK/LIFE vs today's company), pick the file whose data
        actually covers the requested window, NOT just whichever file matches the
        name. Without a window, falls back to the legacy preference: a bare
        (non-suffixed) exact file, else the most recent ``-YYYYMM`` delisted file.
        """
        paths_ = self._candidate_paths(symbol)
        if not paths_:
            return None
        if start_date is None and end_date is None:
            bare = [p for p, suf in paths_ if not suf]
            if bare:
                return bare[0]
            suff = sorted(p for p, suf in paths_ if suf)
            return suff[-1] if suff else None
        # date-aware scoring: most calendar-day overlap with [start, end],
        # tie-broken by "contains the start date", then by recency (later end).
        s = pd.Timestamp(start_date) if start_date is not None else pd.Timestamp.min
        e = pd.Timestamp(end_date) if end_date is not None else pd.Timestamp.max
        best, best_key = None, None
        for p, _suf in paths_:
            lo, hi = self._index_range(p)
            if lo is None:
                continue
            overlap = min(hi, e) - max(lo, s)
            overlap_days = overlap.days if overlap > pd.Timedelta(0) else -1
            key = (overlap_days, bool(lo <= s <= hi), hi)
            if best_key is None or key > best_key:
                best_key, best = key, p
        if best is not None:
            return best
        bare = [p for p, suf in paths_ if not suf]
        return bare[0] if bare else sorted(p for p, _ in paths_)[-1]

    def _read(self, symbol, start_date=None, end_date=None, safe=None):
        safe = self.identity_safe if safe is None else safe
        p = self._exact_path(symbol) if safe else self._resolve(symbol, start_date, end_date)
        if p is None:
            return None
        return pd.read_parquet(p)

    @staticmethod
    def _slice(df, start_date, end_date):
        if start_date is not None:
            df = df[df.index >= pd.Timestamp(start_date)]
        if end_date is not None:
            df = df[df.index <= pd.Timestamp(end_date)]
        return df

    # ------------------------------------------------------------- public API ---
    def get_price_data(self, symbol, start_date=None, end_date=None, config=None):
        """Engine-compatible OHLCV (Open/High/Low/Close/Volume, Datetime index).

        Identity-safe (instance flag or ``config["identity_safe_loading"]``):
        only the file named exactly *symbol*."""
        df = self._read(symbol, start_date, end_date, safe=self._safe(config))
        if df is None or df.empty:
            return None
        df = self._slice(df, start_date, end_date)
        if df.empty:
            return None
        out = df[_CANON].rename(columns=_RENAME).copy()
        out.index = pd.DatetimeIndex(out.index).normalize()
        out.index.name = "Datetime"
        return out

    def get_price_data_exact(self, symbol, start_date=None, end_date=None):
        """Engine-compatible OHLCV from the file named exactly *symbol*, or None.

        Identity-safe read (Phase 0A): no respelling
        and no fallback to another file sharing the bare ticker.
        """
        p = self._exact_path(symbol)
        if p is None:
            return None
        df = self._slice(pd.read_parquet(p), start_date, end_date)
        if df.empty:
            return None
        out = df[_CANON].rename(columns=_RENAME).copy()
        out.index = pd.DatetimeIndex(out.index).normalize()
        out.index.name = "Datetime"
        return out

    def get_price_data_for_intervals(self, symbol, intervals, warmup_days=400,
                                     exit_buffer_days=10, config=None):
        """Resolve and combine the correct parquet file for each PIT spell.

        Refused when identity-safe: it resolves a file per spell and
        concatenates them, which can splice two securities together."""
        if self._safe(config):
            raise ValueError("get_price_data_for_intervals concatenates per-spell files and is "
                             "refused under identity_safe_loading; load each security key with "
                             "get_price_data instead")
        frames = []
        warmup = pd.Timedelta(days=warmup_days)
        exit_buffer = pd.Timedelta(days=exit_buffer_days)
        for start, end in intervals or ():
            start = pd.Timestamp(start)
            end = pd.Timestamp(end)
            lo = start - warmup
            hi = end + exit_buffer
            df = self._read(symbol, lo, hi)
            if df is None or df.empty:
                continue
            piece = self._slice(df, lo, hi).copy()
            if not piece.empty:
                piece["_pit_era_priority"] = 0
                piece.loc[(piece.index >= start) & (piece.index <= end),
                          "_pit_era_priority"] = 2
                piece.loc[(piece.index > end) & (piece.index <= hi),
                          "_pit_era_priority"] = 1
                frames.append(piece)
        if not frames:
            return None
        df = pd.concat(frames)
        df["_pit_sort_index"] = df.index
        df = df.sort_values(["_pit_sort_index", "_pit_era_priority"])
        df = df[~df.index.duplicated(keep="last")]
        df = df.drop(columns=["_pit_sort_index", "_pit_era_priority"])
        out = df[_CANON].rename(columns=_RENAME).copy()
        out.index = pd.DatetimeIndex(out.index).normalize()
        out.index.name = "Datetime"
        return out

    def load_prices(self, symbols, start_date=None, end_date=None, config=None):
        """Return {symbol: OHLCV DataFrame} for the symbols that exist."""
        out = {}
        for s in symbols:
            df = self.get_price_data(s, start_date, end_date, config)
            if df is not None:
                out[s] = df
        return out

    def load_required_asset(self, symbol, start_date=None, end_date=None, config=None):
        """Required commodity/bond/FX/index asset (same store, may be index-named)."""
        return self.get_price_data(symbol, start_date, end_date, config)

    def get_with_provenance(self, symbol, start_date=None, end_date=None, config=None):
        """Full canonical schema including source / adjustment_factor / method / status."""
        df = self._read(symbol, start_date, end_date, safe=self._safe(config))
        if df is None or df.empty:
            return None
        return self._slice(df, start_date, end_date)

    # ------------------------------------------------ raw (unadjusted) price API ---
    def get_raw_price_data(self, symbol, start_date=None, end_date=None, config=None):
        """RAW (unadjusted) OHLC, NOT total-return adjusted.

        Canonical prices are forward-adjusted to the 2026-04-22 anchor, so after a
        post-anchor split/dividend they diverge from the unadjusted print. Use THIS
        when you need the raw unadjusted price (e.g. display or external comparison),
        never get_price_data. raw = canonical / adjustment_factor (per row). Volume is
        passed through unchanged (price factor does not reconstruct raw volume).
        Returns Open/High/Low/Close/Volume with a Datetime index, or None.
        """
        df = self._read(symbol, start_date, end_date, safe=self._safe(config))
        if df is None or df.empty:
            return None
        df = self._slice(df, start_date, end_date)
        if df.empty:
            return None
        factor = pd.to_numeric(df.get("adjustment_factor", 1.0), errors="coerce").fillna(1.0)
        factor = factor.replace(0.0, 1.0)
        out = pd.DataFrame(index=df.index)
        for lc, cc in (("open", "Open"), ("high", "High"), ("low", "Low"), ("close", "Close")):
            out[cc] = df[lc].astype("float64") / factor
        out["Volume"] = df["volume"].astype("float64")
        out.index = pd.DatetimeIndex(out.index).normalize()
        out.index.name = "Datetime"
        return out

    def get_execution_price(self, symbol, date, field="close", config=None):
        """Scalar RAW price for `symbol` on the last bar on/before `date`.

        Returns a float (raw unadjusted price) or None if no bar exists
        on/before the date.
        """
        df = self._read(symbol, date, date, safe=self._safe(config))
        if df is None or df.empty:
            return None
        df = df[df.index <= pd.Timestamp(date)]
        if df.empty:
            return None
        row = df.iloc[-1]
        factor = row.get("adjustment_factor", 1.0)
        try:
            factor = float(factor)
        except (TypeError, ValueError):
            factor = 1.0
        if not factor:
            factor = 1.0
        return float(row[field]) / factor

    def load_universe(self, date, universe_name):
        """Symbols in a named ticker list that have data on/through `date`.

        universe_name may be a tickers_to_scan/*.json filename or a bucket name.
        """
        date = pd.Timestamp(date)
        symbols = self._universe_symbols(universe_name)
        live = []
        for s in symbols:
            p = self._exact_path(s) if self.identity_safe else self._resolve(s)
            if p is None:
                continue
            # cheap last-date check via the parquet (already small)
            try:
                idx = pd.read_parquet(p, columns=["close"]).index
            except Exception:
                continue
            if idx.min() <= date <= idx.max() or idx.max() >= date:
                live.append(s)
        return sorted(live)

    def _universe_symbols(self, universe_name):
        # named JSON list under tickers_to_scan/
        jpath = os.path.join(paths.ROOT, "tickers_to_scan", universe_name)
        if os.path.exists(jpath):
            with open(jpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else list(data)
        # otherwise treat as a classification bucket
        if self._class is None:
            self._class = pd.read_csv(
                os.path.join(self.metadata_dir, "symbol_classification.csv"),
                keep_default_na=False, na_values=[""])
        sub = self._class[self._class["bucket"] == universe_name]
        return sub["symbol"].astype(str).tolist()

    def available_symbols(self):
        return sorted(f[:-8] for f in os.listdir(self.merged_dir) if f.endswith(".parquet"))

    # --------------------------------------------------------- quality screen ---
    def quality_status(self, symbol, config=None):
        """Last-row data_quality_status for a symbol, or None if not found.
        Values: ok / review_no_patch / insufficient_history / identity_review /
        flagged."""
        df = self._read(symbol, safe=self._safe(config))
        if df is None or df.empty or "data_quality_status" not in df.columns:
            return None
        return str(df["data_quality_status"].iloc[-1])

    # NOT yet wired into the default backtest path — reserved for a future
    # data-quality-screen integration (see pit_enforcement 'Integration status').
    def filter_universe(self, symbols,
                        exclude_statuses=("insufficient_history", "review_no_patch",
                                          "identity_review", "flagged"),
                        min_bars=0, min_avg_dollar_volume=0.0, lookback=60,
                        as_of=None):
        """Screen a symbol list for backtest fitness. Returns (kept, dropped) where
        dropped is ``{symbol: reason}``.

        - exclude_statuses: drop quarantined data. Defaults are FAIL-CLOSED and
          exclude new listings with too little history (#8), active Norgate names
          with no Polygon patch / stale at the anchor (#6), identity-flagged
          fail-closed names (#7), and seam/identity ``flagged`` rows held to
          history-only. Pass ``exclude_statuses=()`` to keep everything, or a
          narrower tuple (e.g. drop only ``insufficient_history``) to opt back in.
        - min_bars: drop series shorter than this (long-lookback strategies).
        - min_avg_dollar_volume: drop illiquid names (mean close*volume over
          `lookback` bars ending at `as_of`) — mitigates micro-cap anomalies (#12).
        - as_of: evaluate `min_bars` and `min_avg_dollar_volume` using ONLY bars
          at or before this date. Omitting it screens on the end of the file,
          which is survivorship bias whenever the universe is historical: a
          2010 universe gets screened on 2026 liquidity, so the names dropped
          are the ones that later died. Measured on a 673-name seasoned sample
          anchored 2010-01-01 at a $1M/day floor, 44 names (15.2% of the true
          universe) were dropped despite being liquid at the anchor — every one
          a delisting or bankruptcy — and 96 illiquid ones were kept (#361).
          `exclude_statuses` is deliberately NOT sliced: `data_quality_status`
          is the merge pipeline's retrospective verdict on the file, not a
          point-in-time field, so it is read from the last row either way.
        Only the requested symbols are opened (cheap for a few-hundred-name
        universe; do not call on all 35k)."""
        exclude_statuses = set(exclude_statuses or ())
        if as_of is not None:
            as_of = pd.Timestamp(as_of)
            if as_of.tz is not None:
                as_of = as_of.tz_localize(None)
        elif min_avg_dollar_volume or min_bars:
            logger.warning(
                "filter_universe: screening on liquidity/history with no as_of "
                "date. Bars are taken from the END of each file, so a historical "
                "universe is screened on today's tape and the names dropped are "
                "the ones that later died. Pass as_of=<universe date> (#361).")
        kept, dropped = [], {}
        for s in symbols:
            df = self.get_with_provenance(s)
            if df is None or df.empty:
                dropped[s] = "no data"
                continue
            status = str(df["data_quality_status"].iloc[-1]) if "data_quality_status" in df else "ok"
            if status in exclude_statuses:
                dropped[s] = f"status={status}"
                continue
            # Strictly causal once as_of is supplied: nothing after it is
            # visible to the numeric screens below. Sliced with the module's own
            # _slice so this stays consistent with get_price_data's end_date.
            window = df
            if as_of is not None:
                window = self._slice(df, None, as_of)
                if window.empty:
                    dropped[s] = f"no bars on or before {as_of.date()}"
                    continue
            if min_bars and len(window) < min_bars:
                dropped[s] = f"bars={len(window)}<{min_bars}"
                continue
            if min_avg_dollar_volume and {"close", "volume"} <= set(window.columns):
                tail = window.tail(lookback)
                adv = float((tail["close"] * tail["volume"]).mean())
                if adv < min_avg_dollar_volume:
                    dropped[s] = f"adv=${adv:,.0f}<${min_avg_dollar_volume:,.0f}"
                    continue
            kept.append(s)
        return kept, dropped

    def filter_membership_intervals(
            self, symbol, intervals,
            exclude_statuses=("insufficient_history", "review_no_patch",
                              "identity_review", "flagged"),
            tolerance_days=7):
        """Return complete, non-quarantined PIT spells plus an audit row per spell."""
        exclude_statuses = set(exclude_statuses or ())
        tolerance = pd.Timedelta(days=tolerance_days)
        kept, audit_rows = [], []

        for start, end in intervals or ():
            start, end = pd.Timestamp(start), pd.Timestamp(end)
            path = (self._exact_path(symbol) if self.identity_safe
                    else self._resolve(symbol, start, end))
            row = {
                "symbol": symbol,
                "spell_start": start.date().isoformat(),
                "spell_end": end.date().isoformat(),
                "path": os.path.basename(path) if path else "",
            }
            if path is None:
                row.update(action="drop", reason="no_file")
                audit_rows.append(row)
                continue

            lo, hi = self._index_range(path)
            if lo is None or hi is None:
                row.update(action="drop", reason="unreadable_file")
                audit_rows.append(row)
                continue
            row["data_start"] = lo.date().isoformat()
            row["data_end"] = hi.date().isoformat()

            missing_start = lo > start + tolerance
            missing_end = hi < end - tolerance
            if missing_start or missing_end:
                gaps = []
                if missing_start:
                    gaps.append("starts_after_join")
                if missing_end:
                    gaps.append("ends_before_leave")
                row.update(action="drop", reason="+".join(gaps))
                audit_rows.append(row)
                continue

            try:
                prov = pd.read_parquet(path, columns=["data_quality_status"])
            except Exception:
                prov = None
            statuses = set()
            if prov is not None and "data_quality_status" in prov.columns:
                relevant = prov[(prov.index >= start) & (prov.index <= end)]
                if relevant.empty:
                    relevant = prov
                statuses = {
                    str(v) for v in relevant["data_quality_status"].dropna().unique()
                }
            blocked = sorted(statuses & exclude_statuses)
            row["quality_statuses"] = ",".join(sorted(statuses))
            if blocked:
                row.update(action="drop", reason=f"status={','.join(blocked)}")
                audit_rows.append(row)
                continue

            kept.append((start, end))
            row.update(action="keep", reason="complete")
            audit_rows.append(row)

        return kept, audit_rows


# module-level singleton for drop-in use as a data provider
_PROVIDER = None


def _provider(config=None):
    """Lazily build the singleton, honoring config['merged_data_root'] the
    first time it's supplied. Later calls (including with config=None, e.g.
    from load_universe/available_symbols which don't thread config through)
    reuse the already-configured instance."""
    global _PROVIDER
    if _PROVIDER is None:
        merged_dir = (config or {}).get("merged_data_root") or None
        _PROVIDER = UnifiedMarketDataProvider(merged_dir=merged_dir)
    return _PROVIDER


def get_price_data(symbol, start_date=None, end_date=None, config=None):
    """Module-level fetcher matching services.* signature.

    With ``config["identity_safe_loading"]`` (Phase 0A)
    only the file named exactly *symbol* is read: no share-class respelling and
    no date-aware choice among a recycled ticker's files.
    """
    return _provider(config).get_price_data(symbol, start_date, end_date, config)


def get_price_data_for_intervals(symbol, intervals, warmup_days=400,
                                 exit_buffer_days=10, config=None):
    """Module-level PIT spell fetcher for the merged provider.

    Refused under ``config["identity_safe_loading"]``: it resolves a file per
    spell and concatenates them, which can splice two securities together.
    """
    from helpers.config_validator import config_flag
    if config_flag(config, "identity_safe_loading"):
        # Refuse before building the store singleton (same message as the method).
        raise ValueError("get_price_data_for_intervals concatenates per-spell files and is "
                         "refused under identity_safe_loading; load each security key with "
                         "get_price_data instead")
    return _provider().get_price_data_for_intervals(
        symbol, intervals, warmup_days=warmup_days,
        exit_buffer_days=exit_buffer_days, config=config)
