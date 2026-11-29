# tests/test_pit_407_review.py
"""Regression tests for the #407 review of the PIT -> parquet resolver.

Each class pins one finding, measured against the real corpus and rosters
(2004-01-01 .. 2026-09-28) and reproduced here on a synthetic corpus:

* share classes  -- the corpus spells them ``BRK.B.parquet``; every pit:sp500
  run aborted because the resolver only looked for ``BRK-B``;
* alias-then-tenure -- ``SYMC`` was aliased to ``GEN`` first, and the tenure
  rule then picked whoever held ``GEN`` in 2008 (GenOn), a silent swap;
* overrides     -- explicit dated mappings win, but are validated, never trusted;
* date lag      -- index dates can sit a few days outside a security's bars;
* YAML booleans -- an unquoted ``ON`` in the NQ100 rosters parsed as ``True``,
  so ON Semiconductor became the ticker ``TRUE`` (TrueCar);
* forced-exit intervals -- keyed by security, not roster ticker.
"""

from pathlib import Path

import pandas as pd
import pytest

import helpers.point_in_time as pit
from helpers.rule_based_universe import parse_security
from helpers.point_in_time import (
    PitResolutionError,
    SecuritySchedule,
    build_membership_schedule,
    build_ticker_candidate_map,
    load_roster_yaml,
    pit_members_on,
    resolve_security_id,
    security_intervals,
)


def _write_parquet(corpus: Path, name: str, start: str, end: str):
    corpus.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range(start, end, freq="B")
    df = pd.DataFrame({"Open": 50.0, "High": 50.5, "Low": 49.5, "Close": 50.0,
                       "Volume": 1_000_000.0}, index=idx)
    df.index.name = "Datetime"
    df.to_parquet(corpus / f"{name}.parquet")


def _write_nq_yaml(repo: Path, year: int, members, changes: str = "{}", quote=False):
    path = repo / "src" / "nasdaq_100_ticker_history" / f"n100-ticker-changes-{year}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = "\n".join(f"  - '{m}'" if quote else f"  - {m}" for m in members)
    path.write_text(f"year: {year}\ntickers_on_Jan_1:\n{listed}\nchanges: {changes}\n",
                    encoding="utf-8")


def _cfg(tmp_path, start, end, provider="parquet"):
    return {"data_provider": provider, "parquet_data_dir": str(tmp_path / "corpus"),
            "nq100_pit_path": str(tmp_path / "nq_repo"), "start_date": start, "end_date": end}


def _map(rows):
    return build_ticker_candidate_map(pd.DataFrame(
        [{"security": s, "ticker": parse_security(s)[0], "delisted": parse_security(s)[1],
          "first_bar": pd.Timestamp(f), "last_bar": pd.Timestamp(l), "n_bars": 1}
         for s, f, l in rows]).set_index("security"))


class TestShareClasses:
    """The corpus names share classes with a dot; rosters may use either."""

    @pytest.mark.parametrize("roster", ["BRK.B", "BRK-B"])
    def test_dot_named_file_resolves_from_either_spelling(self, tmp_path, roster):
        _write_parquet(tmp_path / "corpus", "BRK.B", "1996-05-09", "2026-09-28")
        _write_nq_yaml(tmp_path / "nq_repo", 2010, [roster], quote=True)
        cfg = _cfg(tmp_path, "2010-01-04", "2010-12-31")
        schedule = build_membership_schedule("nq100", "2010-01-04", "2010-12-31", cfg)
        assert pit_members_on(schedule, "2010-06-01") == frozenset({"BRK.B"})

    def test_a_genuine_hyphenated_ticker_is_not_rewritten(self):
        m = _map([("BRK-A", "1990-01-02", "2026-09-28")])
        assert resolve_security_id("BRK-A", "2010-06-01", m)[0] == "BRK-A"


class TestRawTickerBeforeAlias:
    """SYMC (Symantec) must not become GEN-201212 (GenOn) via the GEN alias."""

    def _m(self):
        return _map([
            ("GEN", "1990-01-02", "2026-09-28"),          # Gen Digital, back-filled with Symantec
            ("GEN-201212", "2006-01-03", "2012-12-14"),   # GenOn Energy held GEN until 2012
        ])

    def test_symc_resolves_to_the_live_back_filled_file(self):
        assert resolve_security_id("SYMC", "2008-06-30", self._m())[0] == "GEN"

    def test_a_raw_gen_in_2008_still_means_genon(self):
        # The roster ticker IS evidence: GEN in 2008 was GenOn.
        assert resolve_security_id("GEN", "2008-06-30", self._m())[0] == "GEN-201212"


class TestOverrides:

    def test_override_beats_the_tenure_heuristic(self):
        # ES 2009-2013: the tenure rule picks EnergySolutions (ES-201305); the
        # roster member was Northeast Utilities, now Eversource (live ES).
        m = _map([("ES", "1990-01-02", "2026-09-28"), ("ES-201305", "2008-11-14", "2013-05-24")])
        assert resolve_security_id("ES", "2011-06-30", m)[0] == "ES"

    def test_override_whose_target_has_no_bars_fails_instead_of_guessing(self, monkeypatch):
        monkeypatch.setitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "ZZZ",
                            [("2004-01-01", "2026-12-31", "ZZZQ-202001")])
        m = _map([("ZZZ", "1990-01-02", "2026-09-28")])   # a raw match exists...
        assert resolve_security_id("ZZZ", "2010-06-30", m)[0] is None   # ...but is not used

    def test_override_outside_its_window_does_not_apply(self):
        m = _map([("ES", "1990-01-02", "2026-09-28"), ("ES-201305", "2008-11-14", "2013-05-24")])
        # after the window, ordinary resolution: only live ES covers 2020
        assert resolve_security_id("ES", "2020-06-30", m)[0] == "ES"

    def test_retired_override_target_follows_corpus_storage_rename(self, monkeypatch):
        monkeypatch.setitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "OLD",
                            [("2004-01-01", "2026-12-31", "MIDDLE")])
        m = _map([("FINAL", "1990-01-02", "2026-09-28")])
        assert resolve_security_id(
            "OLD", "2010-06-30", m, corpus_renames={"MIDDLE": "FINAL"}
        )[0] == "FINAL"

    def test_retired_override_target_still_fails_when_renamed_file_has_no_bars(self, monkeypatch):
        monkeypatch.setitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "OLD",
                            [("2004-01-01", "2026-12-31", "MIDDLE")])
        m = _map([("FINAL", "2020-01-02", "2026-09-28")])
        assert resolve_security_id(
            "OLD", "2010-06-30", m, corpus_renames={"MIDDLE": "FINAL"}
        )[0] is None

    def test_jc_penney_uses_its_bankruptcy_security(self):
        m = _map([("CPPRQ-202102", "1990-01-02", "2021-02-01")])
        assert resolve_security_id("JCP", "2010-06-30", m)[0] == "CPPRQ-202102"

    def test_atge_devry_tenure_uses_the_delisted_devry_security(self):
        # ATGE's 2009-2012 S&P tenure was DeVry (traded as DV until 2017-05-23);
        # bare DV is DoubleVerify, which must never be picked for those dates.
        m = _map([("DV-201705", "2003-09-10", "2017-05-23"), ("DV", "2021-04-21", "2026-09-28")])
        assert resolve_security_id("ATGE", "2010-06-30", m)[0] == "DV-201705"

    def test_atge_override_without_the_devry_file_fails_closed(self):
        m = _map([("DV", "2021-04-21", "2026-09-28")])
        assert resolve_security_id("ATGE", "2010-06-30", m)[0] is None

    def test_every_override_window_is_ordered_and_names_a_security(self):
        for ticker, windows in pit.PIT_PARQUET_SECURITY_OVERRIDES.items():
            for start, end, target in windows:
                assert pd.Timestamp(start) < pd.Timestamp(end), ticker
                assert target and target == target.strip(), ticker


class TestDateLag:

    def test_single_candidate_a_few_days_out_resolves(self):
        m = _map([("NEWCO", "2015-06-08", "2026-09-28")])
        assert resolve_security_id("NEWCO", "2015-06-03", m)[0] == "NEWCO"

    def test_outside_the_window_aborts(self):
        m = _map([("NEWCO", "2015-06-30", "2026-09-28")])
        assert resolve_security_id("NEWCO", "2015-06-03", m)[0] is None

    def test_two_nearby_candidates_abort(self):
        m = _map([("XY-201506", "2010-01-04", "2015-06-01"), ("XY", "2015-06-08", "2026-09-28")])
        assert resolve_security_id("XY", "2015-06-04", m)[0] is None


class TestYamlBooleans:

    def test_unquoted_on_stays_a_ticker(self):
        data = load_roster_yaml("year: 2023\ntickers_on_Jan_1:\n  - ON\n  - T\n  - NO\n  - YES\n"
                                "changes:\n  2023-06-20:\n    union:\n      - ON\n")
        assert data["tickers_on_Jan_1"] == ["ON", "T", "NO", "YES"]
        assert data["year"] == 2023                                  # ints still parse
        assert str(next(iter(data["changes"]))) == "2023-06-20"      # dates still parse

    @pytest.mark.parametrize("provider", ["parquet", "yahoo"])
    def test_on_semiconductor_is_not_true(self, tmp_path, provider):
        pit._load_year_yaml_cached.cache_clear()
        _write_parquet(tmp_path / "corpus", "ON", "2000-05-01", "2026-09-28")
        _write_nq_yaml(tmp_path / "nq_repo", 2023, ["ON"])           # unquoted, as in the real file
        cfg = _cfg(tmp_path, "2023-01-03", "2023-12-29", provider=provider)
        schedule = build_membership_schedule("nq100", "2023-01-03", "2023-12-29", cfg)
        assert pit_members_on(schedule, "2023-06-01") == frozenset({"ON"})


class TestSecurityIntervals:

    def test_one_roster_ticker_two_securities_keep_separate_spells(self):
        # IR is Ingersoll-Rand plc (now TT) until 2020, then the new Ingersoll Rand.
        schedule = SecuritySchedule(
            [("2018-01-02", frozenset({"TT"})),
             ("2020-03-02", frozenset({"IR"})),
             ("2022-06-01", frozenset())],
            {"TT": {"IR"}, "IR": {"IR"}})
        spells = security_intervals(schedule, "2026-09-28")
        assert spells == {
            "TT": [(pd.Timestamp("2018-01-02"), pd.Timestamp("2020-03-02"))],
            "IR": [(pd.Timestamp("2020-03-02"), pd.Timestamp("2022-06-01"))],
        }

    def test_still_a_member_runs_to_the_end_date(self):
        schedule = SecuritySchedule([("2020-01-02", frozenset({"AAPL"}))])
        assert security_intervals(schedule, "2026-09-28") == {
            "AAPL": [(pd.Timestamp("2020-01-02"), pd.Timestamp("2026-09-28"))]}

    def test_parquet_schedule_records_its_roster_tickers(self, tmp_path):
        _write_parquet(tmp_path / "corpus", "GEN", "1990-01-02", "2026-09-28")
        _write_nq_yaml(tmp_path / "nq_repo", 2010, ["SYMC"], quote=True)
        cfg = _cfg(tmp_path, "2010-01-04", "2010-12-31")
        schedule = build_membership_schedule("nq100", "2010-01-04", "2010-12-31", cfg)
        assert isinstance(schedule, SecuritySchedule)
        assert schedule.roster_tickers == {"GEN": {"SYMC"}}


def test_unresolvable_member_still_aborts(tmp_path):
    """Nothing here weakens abort-on-absence."""
    _write_parquet(tmp_path / "corpus", "AAPL", "1990-01-02", "2026-09-28")
    _write_nq_yaml(tmp_path / "nq_repo", 2010, ["AAPL", "GHOST"], quote=True)
    cfg = _cfg(tmp_path, "2010-01-04", "2010-12-31")
    with pytest.raises(PitResolutionError) as exc:
        build_membership_schedule("nq100", "2010-01-04", "2010-12-31", cfg)
    assert {f[0] for f in exc.value.failures} == {"GHOST"}


class TestCorpusRenames:
    """The corpus's _renames.json (norgate-data#16/#18) resolves retired tickers."""

    def _renames(self, tmp_path, entries):
        (tmp_path / "corpus").mkdir(parents=True, exist_ok=True)
        (tmp_path / "corpus" / "_renames.json").write_text(__import__("json").dumps(entries))

    def test_renamed_ticker_resolves_historically_to_the_merged_file(self, tmp_path):
        # After the repair BNY.parquet holds BK's whole history and BK.parquet is gone.
        _write_parquet(tmp_path / "corpus", "BNY", "1990-01-02", "2026-09-28")
        self._renames(tmp_path, [{"old": "BK", "new": "BNY", "date": "2026-05-21"}])
        _write_nq_yaml(tmp_path / "nq_repo", 2010, ["BK"], quote=True)
        cfg = _cfg(tmp_path, "2010-01-04", "2010-12-31")
        schedule = build_membership_schedule("nq100", "2010-01-04", "2010-12-31", cfg)
        assert pit_members_on(schedule, "2010-06-01") == frozenset({"BNY"})
        # BNY is the storage security ID. The as-of roster identity remains BK;
        # the future ticker was not injected into the historical membership.
        assert schedule.roster_tickers == {"BNY": {"BK"}}

    def test_rename_is_identity_continuity_not_a_forced_exit(self):
        candidates = _map([("BNY", "1990-01-02", "2026-09-28")])
        renames = {"BK": "BNY"}
        failures = []
        roster_tickers = {}
        before = pit.resolve_members_to_securities(
            {"BK"}, "2026-05-20", candidates, failures, roster_tickers, renames
        )
        after = pit.resolve_members_to_securities(
            {"BNY"}, "2026-05-21", candidates, failures, roster_tickers, renames
        )
        schedule = SecuritySchedule(
            [("2026-05-20", before), ("2026-05-21", after)], roster_tickers
        )
        assert failures == []
        assert schedule.roster_tickers == {"BNY": {"BK", "BNY"}}
        assert security_intervals(schedule, "2026-06-30") == {
            "BNY": [(pd.Timestamp("2026-05-20"), pd.Timestamp("2026-06-30"))]
        }

    def test_storage_map_cannot_add_a_company_absent_from_the_roster(self):
        candidates = _map([
            ("BNY", "1990-01-02", "2026-09-28"),
            ("MSFT", "1990-01-02", "2026-09-28"),
        ])
        resolved = pit.resolve_members_to_securities(
            {"MSFT"}, "2010-06-01", candidates, [], corpus_renames={"BK": "BNY"}
        )
        assert resolved == frozenset({"MSFT"})

    def test_chains_are_followed(self, tmp_path):
        self._renames(tmp_path, [{"old": "A", "new": "B", "date": "2026-05-01"},
                                 {"old": "B", "new": "C", "date": "2026-07-01"}])
        assert pit.load_corpus_renames(_cfg(tmp_path, "2010-01-04", "2010-12-31"))["A"] == "C"

    def test_stale_duplicate_maps_to_its_dated_security(self):
        m = _map([("SEE-202604", "1990-01-02", "2026-04-08")])
        assert resolve_security_id("SEE", "2015-06-30", m,
                                   corpus_renames={"SEE": "SEE-202604"})[0] == "SEE-202604"

    def test_no_file_means_no_renames(self, tmp_path):
        assert pit.load_corpus_renames(_cfg(tmp_path, "2010-01-04", "2010-12-31")) == {}

    def test_raw_ticker_still_wins_when_it_has_its_own_file(self):
        # A retired ticker later reused by a new company: dates the new file covers go to it.
        m = _map([("BK", "2027-01-04", "2027-06-30"), ("BNY", "1990-01-02", "2026-09-28")])
        assert resolve_security_id("BK", "2027-03-01", m, corpus_renames={"BK": "BNY"})[0] == "BK"
        assert resolve_security_id("BK", "2010-03-01", m, corpus_renames={"BK": "BNY"})[0] == "BNY"


class TestDatedCorpusRenames:
    """#523: a rename applies only inside the old ticker's tenure.

    ``_renames.json`` entries carry ``old_since`` (norgate-data#60/#61), the day
    the renamed company took OLD. Recycled tickers otherwise hand one company's
    index membership to another.
    """

    # BBBY: Bed Bath & Beyond until 2023 (BBBYQ-202309); Beyond Inc. took BBBY on
    # 2025-08-29 and renamed to NXH on 2026-08-17. NXH holds Beyond's history.
    BBBY = {"old": "BBBY", "new": "NXH", "date": "2026-08-17", "old_since": "2025-08-29"}
    # GREE -> VIP: VIP.parquet is Greenidge. VIP 2013-2015 was VimpelCom, now VEON.
    GREE = {"old": "GREE", "new": "VIP", "date": "2026-07-24", "old_since": None}

    def _renames(self, tmp_path, entries):
        (tmp_path / "corpus").mkdir(parents=True, exist_ok=True)
        (tmp_path / "corpus" / "_renames.json").write_text(__import__("json").dumps(entries))
        return pit.load_corpus_renames(_cfg(tmp_path, "2004-01-02", "2026-11-13"))

    def _m(self):
        return _map([
            ("BBBYQ-202309", "1992-06-05", "2023-09-29"),
            ("NXH", "2002-05-30", "2026-11-13"),
            ("VIP", "2000-07-19", "2026-11-13"),   # Greenidge, incl. its predecessor
            ("VEON", "1996-11-15", "2026-11-13"),
        ])

    def test_bbby_before_beyond_took_the_ticker_is_not_nxh(self, tmp_path):
        renames = self._renames(tmp_path, [self.BBBY])
        assert resolve_security_id("BBBY", "2010-06-30", self._m(),
                                   corpus_renames=renames)[0] == "BBBYQ-202309"

    def test_bbby_rename_alone_no_longer_covers_bed_bath_dates(self, tmp_path, monkeypatch):
        # Without the dated override the member is unresolved -- never NXH.
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY")
        renames = self._renames(tmp_path, [self.BBBY])
        assert resolve_security_id("BBBY", "2010-06-30", self._m(),
                                   corpus_renames=renames)[0] is None

    def test_bbby_inside_beyonds_tenure_is_nxh(self, tmp_path):
        renames = self._renames(tmp_path, [self.BBBY])
        assert resolve_security_id("BBBY", "2026-01-02", self._m(),
                                   corpus_renames=renames)[0] == "NXH"

    def test_vip_before_the_rename_that_created_its_file_is_veon(self, tmp_path):
        renames = self._renames(tmp_path, [self.GREE])
        assert resolve_security_id("VIP", "2014-06-30", self._m(),
                                   corpus_renames=renames)[0] == "VEON"

    def test_vip_after_the_rename_is_the_renamed_file(self, tmp_path):
        renames = self._renames(tmp_path, [self.GREE])
        assert resolve_security_id("VIP", "2026-09-01", self._m(),
                                   corpus_renames=renames)[0] == "VIP"

    def test_vip_through_the_membership_schedule(self, tmp_path):
        _write_parquet(tmp_path / "corpus", "VIP", "2000-07-19", "2026-11-13")
        _write_parquet(tmp_path / "corpus", "VEON", "1996-11-15", "2026-11-13")
        self._renames(tmp_path, [self.GREE])
        _write_nq_yaml(tmp_path / "nq_repo", 2014, ["VIP"], quote=True)
        cfg = _cfg(tmp_path, "2014-01-02", "2014-12-31")
        schedule = build_membership_schedule("nq100", "2014-01-02", "2014-12-31", cfg)
        assert pit_members_on(schedule, "2014-06-30") == frozenset({"VEON"})

    def test_new_ticker_listed_a_few_days_early_still_resolves(self, tmp_path):
        renames = self._renames(tmp_path, [self.GREE])
        assert resolve_security_id("VIP", "2026-07-20", self._m(),
                                   corpus_renames=renames)[0] == "VIP"

    def test_lower_bound_is_strict(self, tmp_path):
        renames = self._renames(tmp_path, [self.BBBY])
        assert renames.successor_on("BBBY", "2025-08-28") is None
        assert renames.successor_on("BBBY", "2025-08-29") == "NXH"

    def test_upper_bound_ends_at_the_rename_date_plus_lag(self, tmp_path):
        renames = self._renames(tmp_path, [self.BBBY])
        assert renames.successor_on("BBBY", "2026-08-16") == "NXH"
        assert renames.successor_on("BBBY", "2026-08-17") is None          # reference rule
        assert renames.successor_on("BBBY", "2026-08-20", lag_days=10) == "NXH"
        assert renames.successor_on("BBBY", "2026-08-27", lag_days=10) is None

    def test_null_old_since_has_no_lower_bound(self, tmp_path):
        renames = self._renames(tmp_path, [{"old": "BK", "new": "BNY", "date": "2026-05-21",
                                            "old_since": None}])
        m = _map([("BNY", "1990-01-02", "2026-09-28")])
        assert resolve_security_id("BK", "1995-06-30", m, corpus_renames=renames)[0] == "BNY"

    def test_later_hops_of_the_same_file_are_unconditional(self, tmp_path):
        # A -> B in 2020; that file (now B) is renamed B -> C in 2024. B's own
        # old_since (2020) does not bound following the A hop from 2010.
        renames = self._renames(tmp_path, [
            {"old": "A", "new": "B", "date": "2020-03-02", "old_since": None},
            {"old": "B", "new": "C", "date": "2024-03-01", "old_since": "2020-03-02"},
        ])
        assert renames.successor_on("A", "2010-06-30") == "C"
        assert renames.successor_on("B", "2010-06-30") is None

    def test_stale_duplicate_with_null_old_since_still_resolves(self, tmp_path):
        renames = self._renames(tmp_path, [{"old": "SEE", "new": "SEE-202604", "date": "2026-04-02",
                                            "old_since": None}])
        m = _map([("SEE-202604", "1990-01-02", "2026-04-08")])
        assert resolve_security_id("SEE", "2015-06-30", m, corpus_renames=renames)[0] == "SEE-202604"
        # Only a rename to a bare ticker creates a bare file; this one hides nothing.
        assert not renames.is_future_rename_target("SEE", "2015-06-30")
        assert not renames.is_future_rename_target("SEE-202604", "2015-06-30")

    def test_old_format_keeps_undated_behaviour_and_warns_once(self, tmp_path, caplog, monkeypatch):
        monkeypatch.delitem(pit.PIT_PARQUET_SECURITY_OVERRIDES, "BBBY")
        old_format = [{k: v for k, v in e.items() if k != "old_since"} for e in (self.BBBY, self.GREE)]
        with caplog.at_level("WARNING", logger="helpers.point_in_time"):
            renames = self._renames(tmp_path, old_format)
            m = self._m()
            # today's behaviour: unbounded rename, and the bare VIP file wins
            assert resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=renames)[0] == "NXH"
            assert resolve_security_id("VIP", "2014-06-30", m, corpus_renames=renames)[0] == "VIP"
            assert resolve_security_id("BBBY", "2012-06-29", m, corpus_renames=renames)[0] == "NXH"
        warnings = [r for r in caplog.records if "old_since" in r.getMessage()]
        assert len(warnings) == 1
        assert "2 of 2" in warnings[0].getMessage()

    def test_backfilled_file_does_not_warn(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="helpers.point_in_time"):
            self._renames(tmp_path, [self.BBBY, self.GREE])
        assert not [r for r in caplog.records if "old_since" in r.getMessage()]

    def test_malformed_old_since_falls_back_to_undated(self, tmp_path, caplog):
        with caplog.at_level("WARNING", logger="helpers.point_in_time"):
            renames = self._renames(tmp_path, [dict(self.BBBY, old_since="2027-01-01")])
        assert renames.successor_on("BBBY", "2010-06-30") == "NXH"
        assert len([r for r in caplog.records if "old_since" in r.getMessage()]) == 1

    def test_plain_dict_renames_keep_the_old_contract(self):
        assert resolve_security_id("BBBY", "2026-01-02", self._m(),
                                   corpus_renames={"BBBY": "NXH"})[0] == "NXH"

    def test_two_renames_covering_one_date_are_ignored_not_guessed(self, tmp_path):
        renames = self._renames(tmp_path, [
            {"old": "X", "new": "Y", "date": "2020-01-02", "old_since": None},
            {"old": "X", "new": "Z", "date": "2022-01-03", "old_since": None},
        ])
        assert renames.successor_on("X", "2019-06-28") is None
        assert renames.successor_on("X", "2021-06-30") == "Z"

    def test_para_before_the_banzai_rename_is_paramount(self, tmp_path):
        # BNZI -> PARA created bare PARA.parquet; Paramount Global's history is
        # PSKY's file, since renamed PSKY -> SKYD.
        renames = self._renames(tmp_path, [
            {"old": "BNZI", "new": "PARA", "date": "2026-08-07", "old_since": None},
            {"old": "PSKY", "new": "SKYD", "date": "2026-10-06", "old_since": None},
        ])
        m = _map([("PARA", "2021-02-12", "2026-11-13"), ("SKYD", "1990-06-14", "2026-11-13")])
        assert resolve_security_id("PARA", "2023-06-30", m, corpus_renames=renames)[0] == "SKYD"
        assert resolve_security_id("PARA", "2026-09-01", m, corpus_renames=renames)[0] == "PARA"
