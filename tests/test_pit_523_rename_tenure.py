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
