# tests/test_pit_523_rename_tenure.py
"""#523: corpus renames honour the renaming company's tenure of the old ticker.

``_renames.json`` (zachisit/july-backtester-norgate-data#60/#61) records
``old_since`` on every rename: the day the renaming company took OLD. Three
wrong-company swaps followed from reading it as an undated ``{old: new}`` map:

* BBBY  -- ``BBBY -> NXH`` is Beyond Inc.'s 2026 rename of a ticker it took in
  2025. 2004-2023 BBBY is Bed Bath & Beyond (``BBBYQ-202309``), not NXH.
* VIP   -- ``GREE -> VIP`` made a bare ``VIP.parquet`` holding Greenidge. NQ100's
  2013-2015 VIP is VimpelCom (``VEON``); the bare file must not win before 2026.
* chains -- ``A -> B`` then ``B -> C`` only moves A's file when the same company
  still held B (norgate-data#61 review).

A corpus that predates ``old_since`` must resolve exactly as before, and warn
once per load.
"""

import json
import logging
from pathlib import Path

import pandas as pd
import pytest

import helpers.point_in_time as pit
from helpers.point_in_time import (
    build_membership_schedule,
    build_ticker_candidate_map,
    pit_members_on,
    resolve_security_id,
)
from helpers.rule_based_universe import parse_security


@pytest.fixture
def renames(tmp_path):
    """Write a _renames.json and load it the way the resolver does."""
    def load(entries):
        corpus = tmp_path / "renames_corpus"
        corpus.mkdir(parents=True, exist_ok=True)
        (corpus / "_renames.json").write_text(json.dumps(entries))
        return pit.load_corpus_renames({"data_provider": "parquet", "parquet_data_dir": str(corpus)})
    return load


def _map(rows):
    return build_ticker_candidate_map(pd.DataFrame(
        [{"security": s, "ticker": parse_security(s)[0], "delisted": parse_security(s)[1],
          "first_bar": pd.Timestamp(f), "last_bar": pd.Timestamp(l), "n_bars": 1}
         for s, f, l in rows]).set_index("security"))


def _bbby_entry(old_since=True):
    e = {"old": "BBBY", "new": "NXH", "date": "2026-08-17", "old_last_bar": "2026-08-14"}
    if old_since:
        e["old_since"] = "2025-08-29"
    return e


def _bbby_map():
    return _map([
        ("NXH", "2002-05-30", "2026-11-13"),          # Overstock -> Beyond, back-filled
        ("BBBYQ-202309", "1992-06-05", "2023-09-29"),  # Bed Bath & Beyond
    ])


def _vip_entries(old_since=True):
    es = [{"old": "GREE", "new": "VIP", "date": "2026-07-24"}]
    if old_since:
        for e in es:
            e["old_since"] = None
    return es


def _vip_map():
    return _map([
        ("VIP", "2000-01-03", "2026-11-13"),    # Greenidge, back-filled through Support.com
        ("VEON", "1996-11-15", "2026-11-13"),   # VimpelCom -> VEON
    ])


class TestBBBY:

    def test_2010_bbby_does_not_resolve_to_nxh(self, renames):
        sec, _ = resolve_security_id("BBBY", "2010-06-30", _bbby_map(),
                                     corpus_renames=renames([_bbby_entry()]))
        assert sec == "BBBYQ-202309"

    def test_without_the_override_2010_bbby_is_unresolved_not_wrong(self, renames, monkeypatch):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY", raising=False)
        sec, _ = resolve_security_id("BBBY", "2010-06-30", _bbby_map(),
                                     corpus_renames=renames([_bbby_entry()]))
        assert sec is None

    def test_2026_bbby_is_beyond_and_resolves_to_nxh(self, renames):
        sec, _ = resolve_security_id("BBBY", "2026-01-02", _bbby_map(),
                                     corpus_renames=renames([_bbby_entry()]))
        assert sec == "NXH"

    def test_override_covers_both_roster_spells(self, renames):
        m = _bbby_map()
        r = renames([_bbby_entry()])
        for day in ("2004-01-02", "2016-12-19", "2017-07-26"):
            assert resolve_security_id("BBBY", day, m, corpus_renames=r)[0] == "BBBYQ-202309"


class TestVIP:

    def test_2014_vip_resolves_to_veon_not_the_recycled_bare_file(self, renames):
        sec, _ = resolve_security_id("VIP", "2014-06-30", _vip_map(),
                                     corpus_renames=renames(_vip_entries()))
        assert sec == "VEON"

    def test_vip_after_the_rename_is_greenidge(self, renames):
        sec, _ = resolve_security_id("VIP", "2026-09-30", _vip_map(),
                                     corpus_renames=renames(_vip_entries()))
        assert sec == "VIP"

    def test_roster_naming_new_a_few_days_before_the_rename_still_resolves(self, renames):
        # index dates can lead the first bar under the new ticker (lag window)
        sec, _ = resolve_security_id("VIP", "2026-07-20", _vip_map(),
                                     corpus_renames=renames(_vip_entries()))
        assert sec == "VIP"


class TestTenureWindow:

    def test_row_a_few_days_after_the_rename_date_resolves_to_new(self, renames):
        # OLD's file was deleted on merge; the index dated the change 4 days late
        m = _map([("NEW", "1990-01-02", "2026-09-28")])
        r = renames([{"old": "OLD", "new": "NEW", "date": "2026-05-21", "old_since": None}])
        assert resolve_security_id("OLD", "2026-05-25", m, corpus_renames=r)[0] == "NEW"

    def test_row_well_after_the_rename_date_does_not_follow_it(self, renames):
        m = _map([("NEW", "1990-01-02", "2026-09-28")])
        r = renames([{"old": "OLD", "new": "NEW", "date": "2026-05-21", "old_since": None}])
        assert resolve_security_id("OLD", "2026-07-01", m, corpus_renames=r)[0] is None

    def test_null_old_since_has_no_lower_bound(self, renames):
        m = _map([("BNY", "1990-01-02", "2026-09-28")])
        r = renames([{"old": "BK", "new": "BNY", "date": "2026-05-21", "old_since": None}])
        assert resolve_security_id("BK", "1995-06-30", m, corpus_renames=r)[0] == "BNY"


class TestOverrideTargetStaysUndated:

    def test_cbs_2010_follows_psky_to_its_current_file(self, renames):
        # CBS -> PSKY is a reviewed override; PSKY was renamed SKYD in 2026.
        # The override target is a security identity, so its lookup is undated.
        m = _map([("SKYD", "1990-01-02", "2026-11-13")])
        r = renames([{"old": "PSKY", "new": "SKYD", "date": "2026-10-06", "old_since": None}])
        assert resolve_security_id("CBS", "2010-06-30", m, corpus_renames=r)[0] == "SKYD"

    def test_override_target_follows_even_a_bounded_rename(self, renames, monkeypatch):
        # Even if the target's rename were bounded, step 0 still follows the file.
        monkeypatch.setitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "OLDCO",
                            [("2004-01-01", "2026-12-31", "MID")])
        m = _map([("FINAL", "1990-01-02", "2026-11-13")])
        r = renames([{"old": "MID", "new": "FINAL", "date": "2026-10-06",
                            "old_since": "2015-01-02"}])
        assert resolve_security_id("OLDCO", "2010-06-30", m, corpus_renames=r)[0] == "FINAL"


class TestChains:

    def _entries(self, b_old_since):
        return [{"old": "AAA", "new": "BBB", "date": "2010-03-01", "old_since": None},
                {"old": "BBB", "new": "CCC", "date": "2020-06-01", "old_since": b_old_since}]

    def test_recycled_intermediate_ticker_is_not_followed(self, renames):
        # a different company took BBB in 2018 and renamed it CCC in 2020
        m = _map([("BBB", "1990-01-02", "2026-09-28"), ("CCC", "2018-05-01", "2026-09-28")])
        r = renames(self._entries("2018-05-01"))
        assert resolve_security_id("AAA", "2009-06-30", m, corpus_renames=r)[0] == "BBB"
        assert r["AAA"] == "BBB"          # the undated forward map applies the same check

    def test_same_holder_chain_is_followed(self, renames):
        m = _map([("CCC", "1990-01-02", "2026-09-28")])
        r = renames(self._entries("2010-03-01"))
        assert resolve_security_id("AAA", "2009-06-30", m, corpus_renames=r)[0] == "CCC"
        assert r["AAA"] == "CCC"

    def test_null_old_since_on_the_later_hop_is_followed(self, renames):
        r = renames(self._entries(None))
        assert r["AAA"] == "CCC"


class TestPreTenureCorpus:
    """A _renames.json without old_since behaves exactly as before #523."""

    def _write(self, tmp_path, entries):
        corpus = tmp_path / "corpus"
        corpus.mkdir(parents=True, exist_ok=True)
        (corpus / "_renames.json").write_text(json.dumps(entries))
        return {"data_provider": "parquet", "parquet_data_dir": str(corpus)}

    def test_undated_file_keeps_todays_resolution(self, renames, tmp_path, monkeypatch):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY", raising=False)
        r = pit.load_corpus_renames(self._write(tmp_path, [_bbby_entry(old_since=False)]
                                                + _vip_entries(old_since=False)))
        assert dict(r) == {"BBBY": "NXH", "GREE": "VIP"}
        # today's (wrong) answers, unchanged until the corpus is backfilled
        assert resolve_security_id("BBBY", "2010-06-30", _bbby_map(), corpus_renames=r)[0] == "NXH"
        assert resolve_security_id("VIP", "2014-06-30", _vip_map(), corpus_renames=r)[0] == "VIP"

    def test_undated_chains_follow_unconditionally_as_before(self, renames, tmp_path):
        r = pit.load_corpus_renames(self._write(tmp_path, [
            {"old": "A", "new": "B", "date": "2026-05-01"},
            {"old": "B", "new": "C", "date": "2020-07-01"}]))   # even an earlier hop
        assert r["A"] == "C"

    def test_warns_once_per_load_not_per_resolve(self, renames, tmp_path, caplog):
        cfg = self._write(tmp_path, [_bbby_entry(old_since=False)])
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        r = pit.load_corpus_renames(cfg)
        m = _bbby_map()
        for day in ("2010-06-30", "2012-06-29", "2026-01-02"):
            resolve_security_id("BBBY", day, m, corpus_renames=r)
        warned = [rec for rec in caplog.records if "old_since" in rec.getMessage()]
        assert len(warned) == 1

    def test_backfilled_file_does_not_warn(self, renames, tmp_path, caplog):
        cfg = self._write(tmp_path, [_bbby_entry()])
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        pit.load_corpus_renames(cfg)
        assert not [rec for rec in caplog.records if "old_since" in rec.getMessage()]


def _write_parquet(corpus: Path, name: str, start: str, end: str):
    corpus.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range(start, end, freq="B")
    df = pd.DataFrame({"Open": 50.0, "High": 50.5, "Low": 49.5, "Close": 50.0,
                       "Volume": 1_000_000.0}, index=idx)
    df.index.name = "Datetime"
    df.to_parquet(corpus / f"{name}.parquet")


def test_end_to_end_schedule_uses_the_dated_renames(tmp_path):
    corpus = tmp_path / "corpus"
    _write_parquet(corpus, "VIP", "2010-01-04", "2016-12-30")
    _write_parquet(corpus, "VEON", "2010-01-04", "2016-12-30")
    (corpus / "_renames.json").write_text(json.dumps(_vip_entries()))
    path = tmp_path / "nq_repo" / "src" / "nasdaq_100_ticker_history" / "n100-ticker-changes-2014.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("year: 2014\ntickers_on_Jan_1:\n  - 'VIP'\nchanges: {}\n", encoding="utf-8")
    cfg = {"data_provider": "parquet", "parquet_data_dir": str(corpus),
           "nq100_pit_path": str(tmp_path / "nq_repo"),
           "start_date": "2014-01-02", "end_date": "2014-12-31"}
    schedule = build_membership_schedule("nq100", "2014-01-02", "2014-12-31", cfg)
    assert pit_members_on(schedule, "2014-06-30") == frozenset({"VEON"})


class TestPARA:
    """norgate-data#53: bare PARA.parquet is BNZI's 2026 rename, not Paramount Global."""

    def _m(self):
        return _map([("PARA", "2021-02-12", "2026-11-13"),    # Banzai, back-filled
                     ("SKYD", "1990-06-14", "2026-11-13")])   # CBS -> ... -> Paramount Skydance

    def _r(self, renames):
        return renames([{"old": "BNZI", "new": "PARA", "date": "2026-08-07", "old_since": None},
                        {"old": "PSKY", "new": "SKYD", "date": "2026-10-06", "old_since": None}])

    def test_2023_para_is_paramount_global(self, renames):
        assert resolve_security_id("PARA", "2023-06-30", self._m(),
                                   corpus_renames=self._r(renames))[0] == "SKYD"

    def test_without_the_override_2023_para_is_unresolved_not_the_recycled_file(self, renames, monkeypatch):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "PARA", raising=False)
        assert resolve_security_id("PARA", "2023-06-30", self._m(),
                                   corpus_renames=self._r(renames))[0] is None


# ---------------------------------------------------------------------------
# Loop-back chains: follow hops in date order, as norgate-data's reference does
# ---------------------------------------------------------------------------

def _no_hang(fn, seconds=5):
    """Run *fn*; fail instead of hanging if it loops (SIGALRM where available)."""
    import signal

    if not hasattr(signal, "SIGALRM"):
        return fn()

    def _boom(signum, frame):
        raise AssertionError(f"did not terminate within {seconds}s")

    old = signal.signal(signal.SIGALRM, _boom)
    signal.alarm(seconds)
    try:
        return fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


class TestLoopBackChains:
    """``A -> E``, ``E -> A``, ``A -> B``: one company that went back to its old
    ticker and renamed again. Hops are taken in date order (each later than the
    last), which is what ends the chain; revisiting A is not a cycle."""

    def _entries(self):
        return [{"old": "AAA", "new": "EEE", "date": "2010-01-04", "old_since": None},
                {"old": "EEE", "new": "AAA", "date": "2015-01-05", "old_since": "2010-01-04"},
                {"old": "AAA", "new": "BBB", "date": "2020-01-06", "old_since": "2015-01-05"}]

    def test_loop_back_chain_resolves_to_the_final_ticker(self, renames):
        r = renames(self._entries())
        assert r.successor_on("AAA", pd.Timestamp("2009-06-30"), 0) == "BBB"
        m = _map([("BBB", "1995-01-03", "2026-11-13")])
        assert resolve_security_id("AAA", "2009-06-30", m, corpus_renames=r)[0] == "BBB"

    def test_intermediate_dates(self, renames):
        r = renames(self._entries())
        assert r.successor_on("EEE", pd.Timestamp("2012-06-29"), 0) == "BBB"   # while it was EEE
        assert r.successor_on("AAA", pd.Timestamp("2012-06-29"), 0) is None    # AAA was free then
        assert r.successor_on("AAA", pd.Timestamp("2017-06-30"), 0) == "BBB"   # back under AAA
        assert r.successor_on("AAA", pd.Timestamp("2021-06-30"), 0) is None    # AAA free again
        assert r["AAA"] == "BBB" and r["EEE"] == "BBB"                         # undated forward map

    def test_same_date_loop_terminates(self, renames):
        r = renames([{"old": "AAA", "new": "BBB", "date": "2020-01-06", "old_since": None},
                     {"old": "BBB", "new": "AAA", "date": "2020-01-06", "old_since": None}])
        assert _no_hang(lambda: r.successor_on("AAA", pd.Timestamp("2019-06-28"), 0)) == "BBB"
        assert _no_hang(lambda: r["AAA"]) == "BBB"

    def test_backwards_dated_loop_terminates(self, renames):
        r = renames([{"old": "AAA", "new": "BBB", "date": "2020-01-06", "old_since": None},
                     {"old": "BBB", "new": "AAA", "date": "2012-01-03", "old_since": None},
                     {"old": "AAA", "new": "BBB", "date": "2008-01-02", "old_since": None}])
        # BBB -> AAA (2012), then the only strictly later AAA hop (2020) -> BBB; stop
        assert _no_hang(lambda: r.successor_on("BBB", pd.Timestamp("2010-06-30"), 0)) == "BBB"
        # AAA -> BBB (2020); BBB -> AAA is dated earlier, so it is never followed
        assert _no_hang(lambda: r.successor_on("AAA", pd.Timestamp("2015-06-30"), 0)) == "BBB"

    def test_undated_loop_still_stops_on_the_visited_ticker(self, renames):
        r = renames([{"old": "AAA", "new": "BBB", "date": "2020-01-06"},
                     {"old": "BBB", "new": "AAA", "date": "2021-01-04"}])
        assert _no_hang(lambda: (r["AAA"], r["BBB"])) == ("AAA", "BBB")


# Verbatim copy of the reference semantics: zachisit/july-backtester-norgate-data
# scripts/renames.py::entry_problems and ::successor_on at norgate-data@328ab110
# (PR #61). Do not edit; the cross-check below asserts the resolver agrees with it.

def _ref_entry_problems(e: dict) -> list[str]:
    tag = f"{e.get('old')} -> {e.get('new')}"
    if "old_since" not in e:
        return [f"{tag}: no old_since (the date the company took {e.get('old')}); "
                f"without it consumers map every earlier use of {e.get('old')} to {e.get('new')}"]
    since = e["old_since"]
    if since is None:
        return []
    try:
        ok = isinstance(since, str) and len(since) == 10 and str(pd.Timestamp(since).date()) == since
    except (ValueError, TypeError):
        ok = False
    if not ok:
        return [f"{tag}: old_since {since!r} is not a YYYY-MM-DD date"]
    if since >= str(e.get("date", "")):
        return [f"{tag}: old_since {since} is not before the rename date {e.get('date')}"]
    return []


def _ref_successor_on(entries: list[dict], ticker: str, when) -> str | None:
    day = str(pd.Timestamp(when).date())
    hits = []
    for e in entries:
        if e["old"].upper() != ticker.upper():
            continue
        problems = _ref_entry_problems(e)
        if problems:
            raise ValueError("; ".join(problems))
        if (e["old_since"] is None or e["old_since"] <= day) and day < e["date"]:
            hits.append(e)
    if not hits:
        return None
    if len(hits) > 1:
        raise ValueError(f"{ticker} on {day} matches {len(hits)} renames: {[h['new'] for h in hits]}")
    target, since = hits[0]["new"], hits[0]["date"]
    while True:
        later = []
        for e in entries:
            if e["old"].upper() != target.upper() or e["date"] <= since:
                continue
            problems = _ref_entry_problems(e)
            if problems:
                raise ValueError("; ".join(problems))
            if e["old_since"] is None or e["old_since"] <= since:
                later.append(e)
        if not later:
            return target
        later.sort(key=lambda e: e["date"])
        target, since = later[0]["new"], later[0]["date"]


def _ref_or_refused(entries, ticker, when):
    try:
        return _ref_successor_on(entries, ticker, when)
    except ValueError:            # overlapping tenures: the resolver refuses (None)
        return None


def _synthetic_chains(n, seed=523):
    import random

    rng = random.Random(seed)
    tickers = ["AAA", "BBB", "CCC", "DDD", "EEE"]
    dates = [f"{y}-06-01" for y in range(2004, 2027, 2)]
    out = [
        # hand-written shapes first: loop-back, same-holder, recycled, same-date, backwards
        [{"old": "AAA", "new": "EEE", "date": "2010-06-01", "old_since": None},
         {"old": "EEE", "new": "AAA", "date": "2014-06-01", "old_since": "2010-06-01"},
         {"old": "AAA", "new": "BBB", "date": "2020-06-01", "old_since": "2014-06-01"}],
        [{"old": "AAA", "new": "BBB", "date": "2010-06-01", "old_since": None},
         {"old": "BBB", "new": "CCC", "date": "2020-06-01", "old_since": "2018-06-01"}],
        [{"old": "AAA", "new": "BBB", "date": "2010-06-01", "old_since": None},
         {"old": "BBB", "new": "AAA", "date": "2010-06-01", "old_since": None}],
        [{"old": "AAA", "new": "BBB", "date": "2020-06-01", "old_since": None},
         {"old": "BBB", "new": "AAA", "date": "2012-06-01", "old_since": None},
         {"old": "AAA", "new": "BBB", "date": "2008-06-01", "old_since": None}],
    ]
    while len(out) < n:
        chain = []
        for _ in range(rng.randint(1, 6)):
            old, new = rng.sample(tickers, 2)
            di = rng.randrange(1, len(dates))
            since = None if rng.random() < 0.4 else dates[rng.randrange(0, di)]
            chain.append({"old": old, "new": new, "date": dates[di], "old_since": since})
        out.append(chain)
    return out


def test_chain_following_agrees_with_norgate_data_reference(renames):
    queries = [pd.Timestamp(f"{y}-{md}") for y in range(2003, 2028) for md in ("01-15", "06-01", "09-15")]
    checked = disagreements = 0
    for chain in _synthetic_chains(400):
        r = renames(chain)
        for t in ("AAA", "BBB", "CCC", "DDD", "EEE"):
            for q in queries:
                want = _ref_or_refused(chain, t, q)
                got = _no_hang(lambda: r.successor_on(t, q, 0))
                checked += 1
                if got != want:
                    disagreements += 1
                    assert got == want, (chain, t, str(q.date()))
    assert checked > 100_000 and disagreements == 0


# ---------------------------------------------------------------------------
# A present but malformed old_since is a corrupt record: refused, not unbounded
# (Shardul's #524 review). Missing key = pre-#60 format (unbounded, as today);
# null = "no earlier holder" (unbounded by design); anything else that is not a
# YYYY-MM-DD date before ``date`` is what norgate-data's entry_problems()
# refuses, and the resolver refuses it too.
# ---------------------------------------------------------------------------

_BAD_OLD_SINCE = ["2025-8-29x", "2025-08-29T00:00:00", "garbage", "", 20250829,
                  "2026-08-17", "2026-09-01"]   # last two: not before the rename date


def _malformed_warnings(caplog):
    return [rec for rec in caplog.records if "malformed" in rec.getMessage()]


class TestMalformedOldSince:

    def test_shardul_repro_resolves_to_nothing(self):
        r = pit.CorpusRenames([{"old": "BBBY", "new": "NXH", "date": "2026-08-17",
                                "old_since": "2025-8-29x"}])
        assert r.successor_on("BBBY", pd.Timestamp("2010-06-30"), 10) is None

    @pytest.mark.parametrize("bad", _BAD_OLD_SINCE)
    def test_refused_on_every_date(self, bad):
        # Its tenure is unknown, so no date is safe: not 2010 (Bed Bath & Beyond),
        # and not just before the rename either. Left for review.
        r = pit.CorpusRenames([dict(_bbby_entry(), old_since=bad)])
        for day in ("2010-06-30", "2025-12-31", "2026-08-14", "2026-08-20"):
            assert r.successor_on("BBBY", pd.Timestamp(day), 10) is None, day
        assert "BBBY" not in r

    def test_end_to_end_without_the_override_is_unresolved(self, renames, monkeypatch):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY", raising=False)
        r = renames([dict(_bbby_entry(), old_since="2025-8-29x")])
        assert resolve_security_id("BBBY", "2010-06-30", _bbby_map(), corpus_renames=r)[0] is None

    def test_null_old_since_stays_unbounded(self, renames, caplog):
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        r = renames([dict(_bbby_entry(), old_since=None)])
        assert r.successor_on("BBBY", pd.Timestamp("2010-06-30"), 10) == "NXH"
        assert r["BBBY"] == "NXH"
        assert not _malformed_warnings(caplog)

    def test_missing_key_stays_unbounded(self, renames, monkeypatch, caplog):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY", raising=False)
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        # a corrupt record elsewhere in the file does not change the old format
        r = renames([_bbby_entry(old_since=False),
                     {"old": "QQQQ", "new": "ZZZZ", "date": "2020-01-06", "old_since": "bad"}])
        assert r.successor_on("BBBY", pd.Timestamp("2010-06-30"), 10) == "NXH"
        assert resolve_security_id("BBBY", "2010-06-30", _bbby_map(), corpus_renames=r)[0] == "NXH"
        assert r.legacy_count == 1           # the malformed entry is not counted as pre-#60

    def test_malformed_chain_hop_is_not_followed(self, renames):
        # AAA -> BBB is clean; BBB -> CCC has a corrupt bound, so whether the same
        # company still held BBB is unknown. Neither BBB nor CCC is safe.
        r = renames([{"old": "AAA", "new": "BBB", "date": "2010-03-01", "old_since": None},
                     {"old": "BBB", "new": "CCC", "date": "2020-06-01", "old_since": "2010-3-01x"}])
        assert r.successor_on("AAA", pd.Timestamp("2009-06-30"), 0) is None
        assert "AAA" not in r and "BBB" not in r
        m = _map([("BBB", "1990-01-02", "2026-09-28"), ("CCC", "1990-01-02", "2026-09-28")])
        assert resolve_security_id("AAA", "2009-06-30", m, corpus_renames=r)[0] is None

    def test_malformed_hop_dated_before_the_chain_is_ignored(self, renames):
        # The reference only inspects hops dated after the one that put the file
        # under BBB; an earlier corrupt BBB record is not on this file's path.
        r = renames([{"old": "AAA", "new": "BBB", "date": "2010-03-01", "old_since": None},
                     {"old": "BBB", "new": "CCC", "date": "2008-06-02", "old_since": "bad"}])
        assert r.successor_on("AAA", pd.Timestamp("2009-06-30"), 0) == "BBB"

    def test_override_target_with_a_malformed_rename_is_refused(self, renames, monkeypatch):
        monkeypatch.setitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "OLDCO",
                            [("2004-01-01", "2026-12-31", "MID")])
        m = _map([("MID", "1990-01-02", "2026-11-13"), ("FINAL", "1990-01-02", "2026-11-13")])
        r = renames([{"old": "MID", "new": "FINAL", "date": "2026-10-06", "old_since": "2015-1-02"}])
        assert resolve_security_id("OLDCO", "2010-06-30", m, corpus_renames=r)[0] is None

    def test_rule_3_still_screens_a_malformed_renames_target(self, renames):
        # GREE -> VIP made the bare VIP file even if its bound is corrupt; it is
        # still no candidate for 2014 VIP (VimpelCom).
        r = renames([{"old": "GREE", "new": "VIP", "date": "2026-07-24", "old_since": "bad"}])
        assert r.target_since("VIP") == pd.Timestamp("2026-07-24")
        assert resolve_security_id("VIP", "2014-06-30", _vip_map(), corpus_renames=r)[0] == "VEON"

    def test_warns_once_per_load_naming_the_entries(self, renames, caplog):
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        r = renames([dict(_bbby_entry(), old_since="2025-8-29x"),
                     {"old": "GREE", "new": "VIP", "date": "2026-07-24", "old_since": 20250101},
                     {"old": "BK", "new": "BNY", "date": "2026-05-21", "old_since": None}])
        for day in ("2010-06-30", "2026-01-02", "2026-08-20"):
            resolve_security_id("BBBY", day, _bbby_map(), corpus_renames=r)
            resolve_security_id("GREE", day, _vip_map(), corpus_renames=r)
        warned = _malformed_warnings(caplog)
        assert len(warned) == 1
        msg = warned[0].getMessage()
        assert "BBBY -> NXH" in msg and "2025-8-29x" in msg
        assert "GREE -> VIP" in msg and "20250101" in msg
        assert "BK -> BNY" not in msg
        # no pre-#60 warning: every entry has the key
        assert not [rec for rec in caplog.records if "pre norgate-data#60" in rec.getMessage()]

    def test_clean_file_does_not_warn(self, renames, caplog):
        caplog.set_level(logging.WARNING, logger="helpers.point_in_time")
        renames([_bbby_entry(), {"old": "BK", "new": "BNY", "date": "2026-05-21", "old_since": None}])
        assert not _malformed_warnings(caplog)


def test_malformed_entries_agree_with_norgate_data_reference():
    """Where the reference raises on a corrupt record, the resolver returns None."""
    import random

    rng = random.Random(5241)
    queries = [pd.Timestamp(f"{y}-{md}") for y in range(2003, 2028) for md in ("01-15", "09-15")]
    checked = refused = 0
    for chain in _synthetic_chains(300, seed=5240):
        chain = [dict(e, old_since=rng.choice(_BAD_OLD_SINCE)) if rng.random() < 0.25 else e
                 for e in chain]
        r = pit.CorpusRenames(chain)
        for t in ("AAA", "BBB", "CCC", "DDD", "EEE"):
            for q in queries:
                want = _ref_or_refused(chain, t, q)
                got = _no_hang(lambda: r.successor_on(t, q, 0))
                checked += 1
                refused += want is None
                assert got == want, (chain, t, str(q.date()))
    assert checked > 10_000 and refused > 0
