"""Per-symbol split history for as-traded whole-unit sizing (#509).

The engine prices every bar on the split-adjusted series. ``fixed_risk`` (and
any integer-unit instrument) floors its size to whole units, and on adjusted
prices that floor is look-ahead: a name that later reverse-splits 900:1 shows
a $27,000 bar on a day it traded at $30, so ``floor(5,000 / 27,000) = 0`` and a
trade that happened (166 real shares) is refused. With the symbol's split
history the engine floors whole AS-TRADED shares instead
(``portfolio_simulations._as_traded_scale``).

Sources, by ``data_provider``:

* ``parquet`` -- the corpus side file ``_splits.json`` (written by the data
  repo's ``scripts/split_history.py``; read with #538's
  :func:`helpers.rule_based_universe.load_corpus_splits`). A security in
  ``known`` gets its events for every fill; one in ``known_since_coverage`` only
  for fills on/after ``coverage_start`` (its earlier splits may be missing);
  either only from its ``verified_from`` day when the file gives one (the
  writer's check starts there). Any other security gets none.
  The whole file is refused (every symbol keeps the adjusted floor unless a
  raw print gives its scale, with a warning) unless its
  ``corpus_last_session`` equals the last bar of the local ``SPY.parquet``: a file and parquets from different syncs are off by
  a full split ratio for every security that split on the run day, and the
  reader cannot tell which bars were re-based. A file without the field
  (written before it existed) is refused the same way. SPY's last bar is a
  proxy for the build: two builds with no session between them (a weekend
  or holiday run and the next morning's) share it, and a partial sync can
  update SPY but not a split security's file -- neither is caught.
* ``polygon`` with ``price_adjustment="total_return"`` (Polygon's
  ``adjusted=true`` bars) -- Polygon's ``/v3/reference/splits`` per symbol,
  cached with the price cache's TTL (:func:`services.polygon_service.get_splits`).
  Usable for fills on/after :data:`POLYGON_COVERAGE_START`, where Polygon's
  split record becomes complete. Cut at the day the symbol's adjusted prices
  were fetched (:func:`services.polygon_service.price_basis_day`): a price
  cache from before a split's execution is not rebased for it, so that split
  is left out too.
* anything else (unadjusted Polygon bars are already as-traded; yahoo / csv /
  norgate have no source here) -- none.

A symbol without events keeps the adjusted floor; a refusal that causes is
counted as ``zero_size_adjusted_scale`` in the run's sizing diagnostics.

Only fetched when the run sizes in whole units (``fixed_risk``, or an
``integer_units`` override on an equity): other methods never floor, so the
lookup would cost API calls for nothing.
"""
from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)

#: Polygon's split reference is complete from here (dense from 2003; its
#: grouped daily bars start 2003-09-10). The data repo's writer uses the same date.
POLYGON_COVERAGE_START = "2003-09-10"


def needs_split_events(config: dict) -> bool:
    """True when the run floors a size to whole units (#509): ``fixed_risk``,
    or any instrument override with ``integer_units`` (an equity forced to
    whole shares floors under every method)."""
    if str(config.get("position_sizing_method", "fixed")).strip().lower() == "fixed_risk":
        return True
    overrides = ((config.get("instruments") or {}).get("overrides") or {})
    if not any(isinstance(o, dict) and o.get("integer_units") for o in overrides.values()):
        return False
    # Only an equity integer-unit override can split; a futures
    # override would only cost API calls for a scale the engine never uses.
    from helpers import instruments as _inst
    return any(isinstance(o, dict) and o.get("integer_units")
               and _inst.resolve_instrument(sym, config).asset_class == _inst.EQUITY
               and _inst.resolve_instrument(sym, config).margin_mode == _inst.CASH_FULL
               for sym, o in overrides.items())


def get_split_events(symbols, config: dict) -> dict | None:
    """``{symbol: {"events": [(ex, ratio), ...], "from": day | None}}`` for the
    symbols with a usable split history (see the module docstring), or ``None``
    when no split source applies to this run (then nothing is counted as
    ``zero_size_adjusted_scale``: the prices are already as-traded, or the
    method does not floor)."""
    if not needs_split_events(config):
        return None
    provider = str(config.get("data_provider", "polygon")).strip().lower()
    if provider == "parquet":
        from helpers.rule_based_universe import resolve_parquet_dir
        return corpus_split_events(symbols, resolve_parquet_dir(config))
    # Same default as services/polygon_service: only an explicit "total_return"
    # fetches adjusted bars; anything else is already as-traded.
    if provider == "polygon" and config.get("price_adjustment") == "total_return":
        return polygon_split_events(symbols, config)
    return None


def _coverage_fields(path: str):
    """``(coverage_start | None, frozenset(known_since_coverage), verified_from)``,
    validated like the rest of the file (strict dates, string IDs).
    ``verified_from`` is ``{SECURITY_ID (upper): "YYYY-MM-DD"}``."""
    from helpers.rule_based_universe import _parse_split_date

    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    vf_raw = raw.get("verified_from") or {}
    if not isinstance(vf_raw, dict):
        # ValueError like every other malformed-file case (#538's reader): the
        # caller handles exactly (OSError, ValueError).
        raise ValueError(f"{path}: 'verified_from' must be an object")  # noqa: TRY004
    verified_from = {str(k).upper(): _parse_split_date(v, path, "verified_from", k).strftime("%Y-%m-%d")
                     for k, v in vf_raw.items()}
    ids = raw.get("known_since_coverage") or []
    if not isinstance(ids, list) or any(not isinstance(s, str) or not s.strip() for s in ids):
        raise ValueError(f"{path}: 'known_since_coverage' must be an array of security-ID strings")
    if not ids:
        return None, frozenset(), verified_from
    start = _parse_split_date(raw.get("coverage_start"), path, "coverage_start")
    return start.strftime("%Y-%m-%d"), frozenset(ids), verified_from


#: The corpus file whose last bar ``corpus_last_session`` records.
SESSION_FILE = "SPY.parquet"


def _local_last_session(data_dir: str) -> str | None:
    """Last bar of the local ``SPY.parquet`` as ``YYYY-MM-DD`` (UTC date, as
    the writer reads it), or ``None`` if there is no such file or bar."""
    import pandas as pd

    spy = os.path.join(data_dir, SESSION_FILE)
    if not os.path.exists(spy):
        return None
    idx = pd.DatetimeIndex(pd.read_parquet(spy, columns=["Close"]).index)
    if not len(idx):
        return None
    last = idx[-1]
    if last.tzinfo is not None:
        last = last.tz_convert("UTC")
    return last.strftime("%Y-%m-%d")


def corpus_session_mismatch(path: str, data_dir: str) -> str | None:
    """Why the ``_splits.json`` at ``path`` does not match the local corpus,
    or ``None`` when its ``corpus_last_session`` equals the local SPY's last bar.

    The writer records the corpus session it verified against (data repo
    #64). Today's file over yesterday's parquets applies a run-day split to
    bars that were never re-based; yesterday's file over today's re-based
    parquets misses it. Either is a full split ratio wrong, so on any mismatch
    -- or a file too old to say -- nothing in the file is used.
    """
    from helpers.rule_based_universe import _parse_split_date

    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        # ValueError, the malformed-file contract main._load_split_events handles.
        raise ValueError(f"{path}: split history must be a JSON object")  # noqa: TRY004
    if "corpus_last_session" not in raw:
        return ("it has no corpus_last_session (written before the field existed), "
                "so it cannot be matched to the local parquets")
    built = _parse_split_date(raw["corpus_last_session"], path,
                              "corpus_last_session").strftime("%Y-%m-%d")
    local = _local_last_session(data_dir)
    if local is None:
        return (f"there is no local {SESSION_FILE} (or it has no bars) to match its "
                f"corpus_last_session {built} against")
    if local != built:
        return (f"it was built on the corpus session {built} but the local {SESSION_FILE} "
                f"ends {local} (the file and the parquets are from different syncs)")
    return None


def corpus_split_events(symbols, data_dir: str) -> dict:
    """Events from the corpus ``_splits.json``, keyed by the run's symbols."""
    from helpers.rule_based_universe import SPLITS_FILE, load_corpus_splits
    from services.parquet_service import _find_parquet

    path = os.path.join(data_dir, SPLITS_FILE)
    if not os.path.exists(path):
        logger.warning("whole-share sizing: no %s in %s, so shares are floored on "
                       "split-adjusted prices (names that later reverse-split can be refused; "
                       "counted as zero_size_adjusted_scale, #509)", SPLITS_FILE, data_dir)
        return {}
    def _refuse(why):
        # {} (a source consulted, no history): every symbol keeps the adjusted
        # floor (unless a raw print gives its scale) and each refusal it
        # causes is counted as zero_size_adjusted_scale.
        logger.warning("whole-share sizing: not using %s in %s: %s. Shares are floored on "
                       "split-adjusted prices unless a raw_low / Low_raw print gives the "
                       "as-traded scale (names that later reverse-split can be refused; "
                       "counted as zero_size_adjusted_scale, #509). Re-sync the corpus so the "
                       "file and the parquets match.", SPLITS_FILE, data_dir, why)
        return {}

    def _stamp():
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size

    stamp = _stamp()
    why = corpus_session_mismatch(path, data_dir)
    if why is not None:
        return _refuse(why)
    events, known = load_corpus_splits(data_dir)
    coverage_start, since_cov, verified_from = _coverage_fields(path)
    # The file is read three times (the session check, the events, the
    # coverage fields); a sync replacing it in between would pair a checked
    # session with unchecked events.
    if _stamp() != stamp:
        return _refuse("it changed while it was being read")
    # Security IDs compared case-insensitively: the parquet lookup is, and on a
    # case-insensitive filesystem it hands back the spelling it was asked for.
    ev_u = {k.upper(): v for k, v in events.items()}
    known_u = None if known is None else {k.upper() for k in known}
    since_u = {k.upper() for k in since_cov}
    # One directory listing for the run: a symbol that IS a corpus stem maps
    # directly; only other spellings (BRK-B -> BRK.B) go through the parquet
    # resolver, which lists the corpus and may warn on every call.
    stems = {os.path.splitext(n)[0].upper() for n in os.listdir(data_dir) if n.endswith(".parquet")}
    out, missing = {}, 0
    for sym in symbols:
        sid = str(sym).upper()
        if sid not in stems:
            found = _find_parquet(sym, data_dir)
            sid = (os.path.splitext(os.path.basename(found))[0] if found else str(sym)).upper()
        # verified_from (when the file has it) is where the writer's check
        # started: a split before it is unverified, so the history applies to
        # fills from there on.
        if known_u is None or sid in known_u:
            out[sym] = {"events": ev_u.get(sid, []), "from": verified_from.get(sid)}
        elif sid in since_u:
            out[sym] = {"events": ev_u.get(sid, []),
                        "from": max(filter(None, (coverage_start, verified_from.get(sid))))}
        else:
            missing += 1
    if missing:
        logger.info("split history: %d of %d symbols have no verified history in %s; they "
                    "keep the adjusted whole-share floor (#509)", missing, len(symbols), SPLITS_FILE)
    return out


def polygon_split_events(symbols, config: dict) -> dict:
    """Events from Polygon's split reference (cached per symbol)."""
    from services.polygon_service import get_splits, price_basis_day

    out, failed = {}, []
    for sym in symbols:
        basis = price_basis_day(sym)
        events = get_splits(sym, config, fresh_since=basis)
        if events is None:
            failed.append(sym)
            continue
        if basis is not None:
            # Only the splits the loaded prices are rebased for.
            events = [e for e in events if e[0] <= basis]
        out[sym] = {"events": events, "from": POLYGON_COVERAGE_START}
    if failed:
        logger.warning("split history unavailable for %d symbol(s) (%s%s); they keep the "
                       "adjusted whole-share floor (#509)", len(failed), ", ".join(failed[:5]),
                       "..." if len(failed) > 5 else "")
    return out
