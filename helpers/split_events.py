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
  A security's events are used only when its parquet's split stamp (in the
  file's metadata; data repo ``scripts/split_stamp.py``) matches its whole
  event list -- the latest ex-date and ratio, the count, the product of all
  ratios and a signature of every (ex-date, ratio): a ``_splits.json`` and
  parquets from different builds (a partial sync, a weekend build and the
  next morning's) are a full split ratio apart for a security that split in
  between, and the stamp, written with the bars, shows exactly which files
  disagree. Those fall back, each on its own; the rest are used. (The file's
  ``corpus_last_session`` is not checked: one corpus-wide SPY date cannot say
  which files a partial sync updated, and it does not change over a weekend.)
  A security verified never to have split carries an explicit no-split stamp;
  a file with NO stamp has an unknown basis and falls back too, so an
  unstamped corpus gives no history for any security.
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

None either when a bar spans several sessions (weekly, monthly, daily with a
``timeframe_multiplier`` above 1, or intraday bars longer than 8 hours): a
split inside the bar has no single as-of-fill factor, so those runs keep the
adjusted floor.

A symbol without events keeps the adjusted floor; a refusal that causes is
counted as ``zero_size_adjusted_scale`` in the run's sizing diagnostics.

Only fetched when the run sizes in whole units (``fixed_risk``, or an
``integer_units`` override on an equity): other methods never floor, so the
lookup would cost API calls for nothing.
"""
from __future__ import annotations

import json
import logging
import math
import os

logger = logging.getLogger(__name__)

#: Polygon's split reference is complete from here (dense from 2003; its
#: grouped daily bars start 2003-09-10). The data repo's writer uses the same date.
POLYGON_COVERAGE_START = "2003-09-10"


#: Timeframes whose bar spans several sessions: a split inside the bar has
#: no single "as of the fill" factor, so whole as-traded sizing is not used.
MULTI_SESSION_TIMEFRAMES = ("W", "M")


def is_multi_session(config: dict) -> bool:
    """True when one bar spans several sessions: weekly or monthly bars, daily
    bars with a ``timeframe_multiplier`` above 1 (QA session 19), or intraday
    bars longer than 8 hours (H x 9+, MIN x 481+), which can run from one
    session's post-market into the next pre-market (QA session 21)."""
    tf = str(config.get("timeframe", "D")).strip().upper()
    if tf in MULTI_SESSION_TIMEFRAMES:
        return True
    try:
        mult = int(config.get("timeframe_multiplier", 1) or 1)
    except (TypeError, ValueError):
        mult = 1
    # Intraday bars longer than 8 hours can cross an overnight too.
    return (tf == "D" and mult > 1) or (tf == "H" and mult > 8) or (tf == "MIN" and mult > 480)


def _is_cash_equity(symbol, config: dict) -> bool:
    """A cash-funded equity: the only instrument a split scale applies to
    (``portfolio_simulations._splits_apply``)."""
    from helpers import instruments as _inst
    inst = _inst.resolve_instrument(symbol, config)
    return inst.asset_class == _inst.EQUITY and inst.margin_mode == _inst.CASH_FULL


def _integer_unit_equities(config: dict) -> set:
    """Symbols with an ``integer_units`` override on a cash-funded equity:
    the only ones a non-``fixed_risk`` run floors to whole shares (a futures
    override would only cost API calls for a scale the engine never uses)."""
    overrides = ((config.get("instruments") or {}).get("overrides") or {})
    if not any(isinstance(o, dict) and o.get("integer_units") for o in overrides.values()):
        return set()
    from helpers import instruments as _inst
    return {sym for sym, o in overrides.items()
            if isinstance(o, dict) and o.get("integer_units")
            and _inst.resolve_instrument(sym, config).asset_class == _inst.EQUITY
            and _inst.resolve_instrument(sym, config).margin_mode == _inst.CASH_FULL}


def needs_split_events(config: dict) -> bool:
    """True when the run floors a size to whole units (#509): ``fixed_risk``,
    or any instrument override with ``integer_units`` on an equity (forced to
    whole shares, it floors under every method). Never when a bar spans several
    sessions (:func:`is_multi_session`)."""
    if is_multi_session(config):
        return False
    if str(config.get("position_sizing_method", "fixed")).strip().lower() == "fixed_risk":
        return True
    return bool(_integer_unit_equities(config))


def get_split_events(symbols, config: dict) -> dict | None:
    """``{symbol: {"events": [(ex, ratio), ...], "from": day | None}}`` for the
    symbols with a usable split history (see the module docstring), or ``None``
    when no split source applies to this run (then nothing is counted as
    ``zero_size_adjusted_scale``: the prices are already as-traded, or the
    method does not floor)."""
    if not needs_split_events(config):
        return None
    if str(config.get("position_sizing_method", "fixed")).strip().lower() != "fixed_risk":
        # Only the integer-unit equity overrides floor: look up only those
        # (QA session 18 -- one Polygon call per symbol otherwise).
        wanted = {str(s).upper() for s in _integer_unit_equities(config)}
        symbols = [s for s in symbols if str(s).upper() in wanted]
    else:
        # fixed_risk floors every symbol, but only a cash-funded equity has a
        # split scale (futures never do): look up only those (QA session 22).
        symbols = [s for s in symbols if _is_cash_equity(s, config)]
    from helpers.data_provider import configured_provider
    provider = configured_provider(config)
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


#: Parquet key-value metadata key of a corpus file's split stamp (data repo
#: ``scripts/split_stamp.py``): ``{"security", "ex", "ratio", "n", "cum", "sig"}``
#: for the split events its stored bars are adjusted for (the latest ex-date
#: and its ratio, the number of events, the product of all their ratios, and
#: :func:`event_signature` of the whole list); ``"ex": null, "ratio": 1,
#: "n": 0, "cum": 1, "sig": event_signature([])`` when none is recorded. No
#: key = unknown.
STAMP_KEY = b"july.split_basis"


def read_split_stamp(path: str) -> dict | None:
    """The parquet's split stamp, or ``None`` (no file, no stamp, unreadable)."""
    import pyarrow.parquet as pq

    try:
        raw = (pq.read_schema(path).metadata or {}).get(STAMP_KEY)
        stamp = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):     # ArrowInvalid is a ValueError
        return None
    return stamp if isinstance(stamp, dict) else None


def latest_split(events) -> tuple[str, float] | None:
    """``(ex, ratio)`` of the latest ex-date in ``[(ex, ratio), ...]`` (the
    ratio multiplied over every split that day), or ``None``."""
    if not events:
        return None
    ex = max(e for e, _ in events)
    ratio = 1.0
    for e, r in events:
        if e == ex:
            ratio *= r
    return ex, ratio


def event_signature(events) -> str:
    """SHA-256 (hex, first 32) of the sorted ``(ex, ratio)`` pairs, the ratio
    to 12 significant digits -- the data repo's ``split_stamp.event_signature``.
    Identifies the whole event list: an earlier split listed later, revised,
    or moved to another day changes it."""
    import hashlib

    text = "|".join(f"{ex}:{ratio:.12g}" for ex, ratio in sorted((str(e)[:10], float(r)) for e, r in events))
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def stamp_mismatch(sid: str, events, stamp, stem: str | None = None) -> str | None:
    """Why the parquet's stamp does not describe the bars ``events`` assume,
    or ``None`` when it does. No stamp is unknown: never a match. ``stem`` is
    the file's name as listed: the writer stamps it verbatim, so it must
    match exactly (two files differing only by case are two securities on a
    case-sensitive filesystem)."""
    from services.parquet_service import CHANGED_WHILE_LOADED

    want = latest_split(events)
    if stamp == CHANGED_WHILE_LOADED:
        return "its file changed while its bars were being loaded"
    if stamp is None:
        return "no split stamp (its split basis is unknown)"
    ex, ratio, n, cum = (stamp.get(k) for k in ("ex", "ratio", "n", "cum"))

    def _num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    sec_ok = (stamp.get("security") == stem) if stem is not None else \
        (str(stamp.get("security", "")).upper() == sid)
    if not sec_ok or not (ex is None or isinstance(ex, str)) or not isinstance(stamp.get("sig"), str) \
            or not (_num(ratio) and _num(cum) and isinstance(n, int) and not isinstance(n, bool)) \
            or (ex is None and (ratio != 1 or n != 0 or cum != 1 or stamp["sig"] != event_signature([]))):
        return f"its split stamp is not this security's ({stamp!r})"
    if ex is None:
        return None if want is None else \
            f"stamp behind: no split recorded for its bars, _splits.json's latest split is {want[0]}"
    if want is None:
        return f"stamp ahead: its bars are adjusted for a {ex} split _splits.json does not list"
    if ex != want[0] or not math.isclose(ratio, want[1], rel_tol=1e-9):
        side = "behind" if ex < want[0] else "ahead" if ex > want[0] else "different"
        return f"stamp {side}: its bars are on the {ex} split, _splits.json's latest is {want[0]}"
    want_cum = math.prod(r for _, r in events)
    if n != len(events) or not math.isclose(cum, want_cum, rel_tol=1e-9):
        # An earlier split listed (or revised) after the bars were stamped.
        return (f"stamp different: its bars reflect {n} split(s) (product {cum:.6g}), "
                f"_splits.json lists {len(events)} (product {want_cum:.6g})")
    if stamp["sig"] != event_signature(events):
        # Anything else in the list changed: an earlier split moved to
        # another day (same ratio, count and product) after the bars were stamped.
        return ("stamp different: its bars reflect a different split list than "
                "_splits.json's (an earlier split listed, revised or moved since)")
    return None


def corpus_split_events(symbols, data_dir: str) -> dict:
    """Events from the corpus ``_splits.json``, keyed by the run's symbols.

    A verified security's events are used only when its parquet's split stamp
    matches its whole event list (:func:`stamp_mismatch`): the stamp is written
    into the file with the bars it describes, so it says exactly which splits
    THOSE bars are adjusted for, whichever sync they came from. The stamp is
    the one recorded when the run loaded the bars
    (:func:`services.parquet_service.loaded_split_stamp`), so a sync between
    the load and this check cannot vouch for bars already in memory. A mismatch
    (a stamp behind or ahead of the file, or none) falls back for that
    security only -- the adjusted floor, unless a raw print gives its scale,
    with refusals counted as ``zero_size_adjusted_scale``.
    """
    from helpers.rule_based_universe import SPLITS_FILE, load_corpus_splits
    from services.parquet_service import _find_parquet, loaded_split_stamp

    path = os.path.join(data_dir, SPLITS_FILE)
    if not os.path.exists(path):
        logger.warning("whole-share sizing: no %s in %s, so shares are floored on "
                       "split-adjusted prices (names that later reverse-split can be refused; "
                       "counted as zero_size_adjusted_scale, #509)", SPLITS_FILE, data_dir)
        return {}

    def _file_stamp():
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size

    before = _file_stamp()
    events, known = load_corpus_splits(data_dir)
    coverage_start, since_cov, verified_from = _coverage_fields(path)
    # Read twice (the events, the coverage fields): a sync replacing the file
    # in between would mix two builds.
    if _file_stamp() != before:
        logger.warning("whole-share sizing: %s in %s changed while it was being read; not using "
                       "it (shares are floored on split-adjusted prices unless a raw_low / Low_raw "
                       "print gives the scale; counted as zero_size_adjusted_scale, #509)",
                       SPLITS_FILE, data_dir)
        return {}
    # Security IDs compared case-insensitively: the parquet lookup is, and on a
    # case-insensitive filesystem it hands back the spelling it was asked for.
    ev_u = {k.upper(): v for k, v in events.items()}
    known_u = None if known is None else {k.upper() for k in known}
    since_u = {k.upper() for k in since_cov}
    # One directory listing for the run: a symbol that IS a corpus stem maps
    # directly; only other spellings (BRK-B -> BRK.B) go through the parquet
    # resolver, which lists the corpus and may warn on every call.
    names = {os.path.splitext(n)[0].upper(): n for n in os.listdir(data_dir) if n.endswith(".parquet")}
    out, missing, stale = {}, 0, []
    for sym in symbols:
        sid = str(sym).upper()
        fname = names.get(sid)
        if fname is None:
            found = _find_parquet(sym, data_dir)
            fname = os.path.basename(found) if found else None
            sid = (os.path.splitext(fname)[0] if fname else str(sym)).upper()
            # On a case-insensitive filesystem the resolver returns the name as
            # requested (brk.b.parquet); the stamp check needs it as listed.
            fname = names.get(sid, fname)
        if sid in since_u:
            # Checked first: with no `known` key (every other security then
            # counts as known) it must still be gated at coverage_start
            # (QA session 22).
            frm = max(filter(None, (coverage_start, verified_from.get(sid))))
        elif known_u is None or sid in known_u:
            # verified_from (when the file has it) is where the writer's check
            # started: a split before it is unverified, so the history applies
            # to fills from there on.
            frm = verified_from.get(sid)
        else:
            missing += 1
            continue
        evs = ev_u.get(sid, [])
        stamp = None
        if fname:
            # The stamp the bars in memory were loaded with (a sync after the
            # load must not vouch for them); a file not loaded here is read now.
            fpath = os.path.join(data_dir, fname)
            loaded, stamp = loaded_split_stamp(fpath)
            if not loaded:
                stamp = read_split_stamp(fpath)
        why = stamp_mismatch(sid, evs, stamp, stem=os.path.splitext(fname)[0] if fname else None)
        if why is not None:
            stale.append(f"{sym} ({why})")
            continue
        out[sym] = {"events": evs, "from": frm}
    if stale:
        logger.warning("whole-share sizing: %d symbol(s) whose parquet is not on the split basis %s "
                       "lists keep the adjusted whole-share floor unless a raw_low / Low_raw print "
                       "gives the scale (refusals counted as zero_size_adjusted_scale, #509); "
                       "re-sync the corpus: %s%s", len(stale), SPLITS_FILE, "; ".join(stale[:5]),
                       "; ..." if len(stale) > 5 else "")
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
