"""Phase 0A: identity-safe loading and the parquet delisting adapter
(zachisit/july-backtester-private-strategies-2#2).

Synthetic corpora in ``tmp_path``; expectations are hand-computed. Every test
of a new mode also pins the default behaviour it must not change.
"""
from pathlib import Path

import pandas as pd
import pytest

import helpers.point_in_time as pit
from helpers.pit_enforcement import _yaml_change_intervals
from helpers.rule_based_universe import parse_security
from helpers.survivorship import (
    PARQUET_ACTIVE, PARQUET_DATA_ENDED, PARQUET_DELISTED, PARQUET_MISSING,
    PARQUET_TERMINAL_UNVERIFIED, get_delisting_dates, parquet_delisting_records,
)
from services.parquet_service import get_price_data


def _write(corpus: Path, name: str, index, close=50.0, lower=False):
    corpus.mkdir(parents=True, exist_ok=True)
    cols = ("open", "high", "low", "close", "volume") if lower else ("Open", "High", "Low", "Close", "Volume")
    df = pd.DataFrame({c: (close if c.lower() != "volume" else 1e6) for c in cols}, index=pd.DatetimeIndex(index))
    df.index.name = "Datetime"
    df.to_parquet(corpus / f"{name}.parquet")


def _cfg(corpus, **kw):
    return {"parquet_data_dir": str(corpus), **kw}


SAFE = {"identity_safe_loading": True}


# ---------------------------------------------------------------------------
# services/parquet_service.py
# ---------------------------------------------------------------------------

class TestParquetIdentitySafe:
    @pytest.fixture
    def corpus(self, tmp_path):
        c = tmp_path / "corpus"
        _write(c, "CB", pd.bdate_range("2016-01-15", "2016-03-31"), close=100.0)       # ACE/Chubb Ltd
        _write(c, "CB-201601", pd.bdate_range("2015-01-02", "2016-01-14"), close=7.0)  # Chubb Corp
        _write(c, "XYZ-201001", pd.bdate_range("2009-01-02", "2010-01-15"))            # only a dated file
        _write(c, "BRK.B", pd.bdate_range("2015-01-02", "2015-03-31"))
        return c

    def test_bare_ticker_falls_back_to_a_dated_file_by_default(self, corpus):
        assert get_price_data("XYZ", "2000-01-01", None, _cfg(corpus)) is not None

    def test_identity_safe_refuses_the_dated_fallback(self, corpus):
        assert get_price_data("XYZ", "2000-01-01", None, _cfg(corpus, **SAFE)) is None

    def test_identity_safe_loads_exactly_the_named_security(self, corpus):
        old = get_price_data("CB-201601", "2000-01-01", None, _cfg(corpus, **SAFE))
        new = get_price_data("CB", "2000-01-01", None, _cfg(corpus, **SAFE))
        assert old["Close"].unique().tolist() == [7.0] and str(old.index[-1].date()) == "2016-01-14"
        assert new["Close"].unique().tolist() == [100.0] and str(new.index[0].date()) == "2016-01-15"

    def test_identity_safe_refuses_share_class_respelling(self, corpus):
        assert get_price_data("BRK-B", "2000-01-01", None, _cfg(corpus)) is not None   # default
        assert get_price_data("BRK-B", "2000-01-01", None, _cfg(corpus, **SAFE)) is None
        assert get_price_data("BRK.B", "2000-01-01", None, _cfg(corpus, **SAFE)) is not None


# ---------------------------------------------------------------------------
# src/data/unified_market_data_provider.py ("merged")
# ---------------------------------------------------------------------------

class TestMergedProviderIdentitySafe:
    def test_exact_read_does_not_pick_a_namesake(self, tmp_path):
        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        _write(tmp_path, "XYZ-201001", pd.bdate_range("2009-01-02", "2010-01-15"), lower=True)
        p = UnifiedMarketDataProvider(merged_dir=str(tmp_path))
        assert p.get_price_data("XYZ", "2009-01-01", "2010-12-31") is not None   # default resolves
        assert p.get_price_data_exact("XYZ", "2009-01-01", "2010-12-31") is None
        assert p.get_price_data_exact("XYZ-201001", "2009-01-01", "2010-12-31") is not None

    def test_interval_concatenation_is_refused(self):
        from src.data.unified_market_data_provider import get_price_data_for_intervals
        with pytest.raises(ValueError, match="identity_safe_loading"):
            get_price_data_for_intervals("XYZ", [("2009-01-01", "2010-01-01")], config=SAFE)


# ---------------------------------------------------------------------------
# helpers/point_in_time.py + pit_enforcement.py: no successor alias
# ---------------------------------------------------------------------------

def _map(rows):
    return pit.build_ticker_candidate_map(pd.DataFrame(
        [{"security": s, "ticker": parse_security(s)[0], "delisted": parse_security(s)[1],
          "first_bar": pd.Timestamp(f), "last_bar": pd.Timestamp(l), "n_bars": 1}
         for s, f, l in rows]).set_index("security"))


def _write_nq_yaml(repo: Path, year: int, members, changes: str = "{}"):
    path = repo / "src" / "nasdaq_100_ticker_history" / f"n100-ticker-changes-{year}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = "\n".join(f"  - {m}" for m in members)
    path.write_text(f"year: {year}\ntickers_on_Jan_1:\n{listed}\nchanges: {changes}\n", encoding="utf-8")
    return path.parent


class TestPitIdentitySafe:
    def test_normalise_skips_the_undated_alias(self):
        assert pit.normalise_pit_ticker("CHK") == "EXE"            # default: successor
        assert pit.normalise_pit_ticker("CHK", identity_safe=True) == "CHK"
        assert pit.normalise_pit_ticker("brk.b", identity_safe=True) == "BRK-B"  # spelling only

    def test_parquet_resolution_skips_the_alias(self):
        m = _map([("RTX", "1990-01-02", "2026-09-28")])           # UTX history back-filled into RTX
        assert pit.resolve_security_id("UTX", "2015-06-30", m)[0] == "RTX"
        assert pit.resolve_security_id("UTX", "2015-06-30", m, identity_safe=True)[0] is None

    def test_schedule_keeps_roster_tickers_for_other_providers(self, tmp_path):
        _write_nq_yaml(tmp_path / "nq", 2015, ["UTX", "AAPL"])
        base = {"data_provider": "yahoo", "nq100_pit_path": str(tmp_path / "nq")}
        default = pit.build_membership_schedule("nq100", "2015-01-02", "2015-12-31", base)
        safe = pit.build_membership_schedule("nq100", "2015-01-02", "2015-12-31", {**base, **SAFE})
        assert pit.pit_members_on(default, "2015-06-01") == frozenset({"RTX", "AAPL"})
        assert pit.pit_members_on(safe, "2015-06-01") == frozenset({"UTX", "AAPL"})
        assert pit.tickers_union_for_period("nq100", "2015-01-02", "2015-12-31", {**base, **SAFE}) \
            == ["AAPL", "UTX"]

    def test_membership_spells_key_on_the_roster_ticker(self, tmp_path):
        yaml_dir = _write_nq_yaml(tmp_path / "nq", 2015, ["UTX"],
                                  changes="{'2015-06-01': {'union': [], 'difference': [UTX]}}")
        args = ("2015-01-02", "2015-12-31", yaml_dir, "n100-ticker-changes")
        default = _yaml_change_intervals(*args, seed_year=2015)
        safe = _yaml_change_intervals(*args, seed_year=2015, identity_safe=True)
        spell = [(pd.Timestamp("2015-01-02"), pd.Timestamp("2015-06-01"))]
        assert default == {"RTX": spell}
        assert safe == {"UTX": spell}


# ---------------------------------------------------------------------------
# helpers/survivorship.py: parquet delisting adapter
# ---------------------------------------------------------------------------

class TestParquetDelistingAdapter:
    END = "2008-06-30"

    @pytest.fixture
    def corpus(self, tmp_path):
        from helpers.target_weight_portfolio import xnys_sessions
        c = tmp_path / "corpus"
        sessions = xnys_sessions("2008-05-01", self.END)
        _write(c, "BSC-200805", sessions[sessions <= "2008-05-30"])        # dated: terminated
        _write(c, "LIVE", sessions)                                         # to the corpus end
        _write(c, "STALE", sessions[sessions <= "2008-05-15"])             # bare file stops early
        gappy = sessions.delete([5, 6, 7])                                  # 3 sessions missing
        _write(c, "GAPPY", gappy)
        return c

    def _records(self, corpus):
        syms = ["BSC-200805", "LIVE", "STALE", "GAPPY", "NOPE"]
        return parquet_delisting_records(syms, _cfg(corpus), corpus_end=self.END)

    def test_statuses(self, corpus):
        # Round-2 #1 (deliberate change): the dated file proves BSC ended, not
        # when, so without metadata it is terminal_date_unverified (was
        # "delisted" with its last bar as the date).
        r = self._records(corpus)
        assert {s: v["status"] for s, v in r.items()} == {
            "BSC-200805": PARQUET_TERMINAL_UNVERIFIED, "LIVE": PARQUET_ACTIVE,
            "STALE": PARQUET_DATA_ENDED, "GAPPY": PARQUET_ACTIVE, "NOPE": PARQUET_MISSING}
        assert [s for s, v in r.items() if v["is_terminal"]] == ["BSC-200805"]

    def test_terminal_date_and_stamp(self, corpus):
        bsc = self._records(corpus)["BSC-200805"]
        assert bsc["terminal_date"] is None and bsc["last_bar"] == "2008-05-30"
        assert bsc["stamp"] == "200805" and bsc["stamp_consistent"] is True
        # June 2008 has 21 sessions after the last bar.
        assert bsc["sessions_after_last_bar"] == 21
        # Authoritative metadata that agrees with the file gives the date.
        meta = parquet_delisting_records(["BSC-200805"], _cfg(corpus), corpus_end=self.END,
                                         terminal_dates={"BSC-200805": "2008-05-30"})["BSC-200805"]
        assert meta["status"] == PARQUET_DELISTED and meta["terminal_date"] == "2008-05-30"

    def test_stale_and_gap_counts(self, corpus):
        r = self._records(corpus)
        # 2008-05-16..05-30: 10 sessions (Memorial Day 05-26 closed) + 21 in June.
        assert r["STALE"]["sessions_after_last_bar"] == 31 and r["STALE"]["terminal_date"] is None
        assert r["GAPPY"]["gap_sessions"] == 3 and r["GAPPY"]["max_gap_sessions"] == 3
        assert r["LIVE"]["gap_sessions"] == 0 and r["LIVE"]["sessions_after_last_bar"] == 0

    def test_get_delisting_dates_is_opt_in(self, corpus):
        syms = ["BSC-200805", "LIVE", "STALE"]
        assert get_delisting_dates(syms, "parquet", _cfg(corpus)) == {}        # default unchanged
        on = get_delisting_dates(syms, "parquet", _cfg(corpus, parquet_delisting_dates=True))
        assert on == {}                       # round-2 #1: a dated file alone gives no date
        meta = {"BSC-200805": "2008-05-30"}
        on = get_delisting_dates(syms, "parquet", _cfg(corpus, parquet_delisting_dates=True,
                                                       parquet_terminal_dates=meta))
        assert on == {"BSC-200805": "2008-05-30"}                               # STALE is not a delisting


# ===========================================================================
# PR #574 audit regressions (zachisit/july-backtester#574)
# ===========================================================================

class TestAuditRenamesIdentitySafe:
    """Audit #3: identity-safe resolution refuses undated ``_renames.json``
    mappings and chains with an unbounded hop."""

    def test_legacy_undated_rename_is_refused(self):
        m = _map([("NXH", "1990-01-02", "2026-09-28")])     # history back-filled into NXH
        legacy = pit.CorpusRenames([{"old": "BBBY", "new": "NXH", "date": "2026-01-01"}])
        assert pit.resolve_security_id("BBBY", "2000-01-03", m, corpus_renames=legacy)[0] == "NXH"
        assert pit.resolve_security_id("BBBY", "2000-01-03", m, corpus_renames=legacy,
                                       identity_safe=True)[0] is None

    def test_plain_dict_renames_are_undated_and_refused(self):
        m = _map([("NXH", "1990-01-02", "2026-09-28")])
        assert pit.resolve_security_id("BBBY", "2000-01-03", m, corpus_renames={"BBBY": "NXH"})[0] == "NXH"
        assert pit.resolve_security_id("BBBY", "2000-01-03", m, corpus_renames={"BBBY": "NXH"},
                                       identity_safe=True)[0] is None

    def test_dated_same_security_relocation_is_kept(self):
        m = _map([("BNY", "1990-01-02", "2026-09-28")])
        dated = pit.CorpusRenames([{"old": "BK", "new": "BNY", "date": "2026-05-21", "old_since": None}])
        assert pit.resolve_security_id("BK", "2010-06-30", m, corpus_renames=dated,
                                       identity_safe=True)[0] == "BNY"

    def test_chain_with_an_unbounded_hop_is_refused(self):
        m = _map([("CCC", "1990-01-02", "2026-09-28")])
        chain = pit.CorpusRenames([
            {"old": "AAA", "new": "BBB", "date": "2020-01-02", "old_since": None},   # dated
            {"old": "BBB", "new": "CCC", "date": "2022-01-03"},                      # legacy hop
        ])
        assert pit.resolve_security_id("AAA", "2010-06-30", m, corpus_renames=chain)[0] == "CCC"
        assert pit.resolve_security_id("AAA", "2010-06-30", m, corpus_renames=chain,
                                       identity_safe=True)[0] is None

    def test_fully_dated_chain_is_kept(self):
        m = _map([("CCC", "1990-01-02", "2026-09-28")])
        chain = pit.CorpusRenames([
            {"old": "AAA", "new": "BBB", "date": "2020-01-02", "old_since": None},
            {"old": "BBB", "new": "CCC", "date": "2022-01-03", "old_since": None},
        ])
        assert pit.resolve_security_id("AAA", "2010-06-30", m, corpus_renames=chain,
                                       identity_safe=True)[0] == "CCC"

    def test_override_target_does_not_follow_a_legacy_rename(self):
        # Step 0's reviewed override BBBY -> BBBYQ-202309, then a legacy
        # (undated) storage rename of that file.
        m = _map([("BBBYQ-202309", "1992-06-04", "2023-09-29"), ("ZZZ", "1992-06-04", "2023-09-29")])
        legacy = pit.CorpusRenames([{"old": "BBBYQ-202309", "new": "ZZZ", "date": "2024-01-02"}])
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=legacy)[0] == "ZZZ"
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=legacy,
                                       identity_safe=True)[0] is None
        dated = pit.CorpusRenames([{"old": "BBBYQ-202309", "new": "ZZZ", "date": "2024-01-02",
                                    "old_since": None}])
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=dated,
                                       identity_safe=True)[0] == "ZZZ"

    def test_plain_dict_rename_of_the_override_target_is_refused(self):
        # Issue #594 (M09): the same rename as a plain dict, which has no dates.
        # 2010-06-30 is inside BBBY's override window (2004-01-01 to 2023-09-29),
        # so step 0 runs. The plain-dict test above uses 2000-01-03, before it.
        m = _map([("BBBYQ-202309", "1992-06-04", "2023-09-29"), ("ZZZ", "1992-06-04", "2023-09-29")])
        plain = {"BBBYQ-202309": "ZZZ"}
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=plain)[0] == "ZZZ"
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames=plain,
                                       identity_safe=True)[0] is None
        # A plain dict that does not rename the override target leaves it alone.
        assert pit.resolve_security_id("BBBY", "2010-06-30", m, corpus_renames={"OTHER": "ZZZ"},
                                       identity_safe=True)[0] == "BBBYQ-202309"


class TestAuditDelistingAdapter:
    """Audit #4 (truncated dated files) and #9 (stamp / corpus_end inputs)."""

    END = "2008-06-30"

    @pytest.fixture
    def corpus(self, tmp_path):
        from helpers.target_weight_portfolio import xnys_sessions
        c = tmp_path / "corpus"
        sessions = xnys_sessions("2008-03-03", self.END)
        _write(c, "BSC-200805", sessions[sessions <= "2008-04-30"])      # May bars missing
        _write(c, "OK-200805", sessions[sessions <= "2008-05-30"])
        _write(c, "BAD-200813", sessions[sessions <= "2008-05-30"])      # month 13
        _write(c, "LIVE", sessions)
        return c

    def test_truncated_dated_file_is_not_a_delisting_date(self, corpus):
        syms = ["BSC-200805", "OK-200805"]
        on = get_delisting_dates(syms, "parquet", _cfg(corpus, parquet_delisting_dates=True))
        assert on == {}                       # round-2 #1: no metadata, no date for either
        # Even an authoritative 05-30 for BSC is refused: its file stops in April.
        meta = {"BSC-200805": "2008-05-30", "OK-200805": "2008-05-30"}
        on = get_delisting_dates(syms, "parquet", _cfg(corpus, parquet_delisting_dates=True,
                                                       parquet_terminal_dates=meta))
        assert on == {"OK-200805": "2008-05-30"}

    def test_metadata_two_sessions_after_a_truncated_file_is_a_conflict(self, corpus):
        # Issue #594 (M11): BSC's last bar, 2008-04-30, is 2 sessions before the
        # confirmed 2008-05-02, so the lag check (at most 5) passes. Only the
        # stamp check refuses the date: the last bar is not in May, the stamp month.
        from helpers.survivorship import PARQUET_TERMINAL_CONFLICT, parquet_delisting_report
        meta = {"BSC-200805": "2008-05-02"}
        rep = parquet_delisting_report(["BSC-200805"], _cfg(corpus), corpus_end=self.END,
                                       terminal_dates=meta)
        assert rep["dates"] == {}
        bsc = rep["inconsistent"]["BSC-200805"]
        assert bsc["status"] == PARQUET_TERMINAL_CONFLICT and bsc["terminal_date"] is None
        on = get_delisting_dates(["BSC-200805"], "parquet", _cfg(corpus, parquet_delisting_dates=True,
                                                                 parquet_terminal_dates=meta))
        assert on == {}

    def test_truncated_dated_file_is_reported_as_inconsistent(self, corpus):
        from helpers.survivorship import PARQUET_STAMP_INCONSISTENT, parquet_delisting_report
        rep = parquet_delisting_report(["BSC-200805", "OK-200805", "LIVE"], _cfg(corpus),
                                       corpus_end=self.END)
        assert rep["dates"] == {}                                   # round-2 #1
        assert set(rep["unverified"]) == {"OK-200805"}
        bsc = rep["inconsistent"]["BSC-200805"]
        assert bsc["status"] == PARQUET_STAMP_INCONSISTENT and bsc["is_terminal"] is False
        assert bsc["terminal_date"] is None and bsc["last_bar"] == "2008-04-30"
        assert bsc["stamp"] == "200805" and bsc["stamp_consistent"] is False
        assert set(rep["inconsistent"]) == {"BSC-200805"}

    def test_invalid_month_stamp_is_rejected(self, corpus):
        from helpers.survivorship import PARQUET_INVALID_STAMP, parquet_delisting_report
        rep = parquet_delisting_report(["BAD-200813"], _cfg(corpus), corpus_end=self.END)
        assert rep["dates"] == {}
        assert rep["inconsistent"]["BAD-200813"]["status"] == PARQUET_INVALID_STAMP
        assert get_delisting_dates(["BAD-200813"], "parquet",
                                   _cfg(corpus, parquet_delisting_dates=True)) == {}

    def test_tz_aware_corpus_end_is_normalised(self, corpus):
        syms = ["OK-200805", "LIVE"]
        naive = parquet_delisting_records(syms, _cfg(corpus), corpus_end=self.END)
        aware = parquet_delisting_records(syms, _cfg(corpus), corpus_end=pd.Timestamp(self.END, tz="UTC"))
        assert aware == naive
        ny = parquet_delisting_records(syms, _cfg(corpus),
                                       corpus_end=pd.Timestamp("2008-06-30 20:00", tz="America/New_York"))
        assert ny == naive


class TestAuditMergedProviderInstance:
    """Audit #7: the public instance methods honour identity_safe_loading."""

    @pytest.fixture
    def provider(self, tmp_path):
        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        _write(tmp_path, "XYZ-201001", pd.bdate_range("2009-01-02", "2010-01-15"), lower=True)
        return UnifiedMarketDataProvider(merged_dir=str(tmp_path))

    def test_instance_get_price_data_with_config(self, provider):
        assert provider.get_price_data("XYZ", "2009-01-01", "2010-12-31") is not None   # default
        assert provider.get_price_data("XYZ", "2009-01-01", "2010-12-31", config=SAFE) is None
        assert provider.get_price_data("XYZ-201001", "2009-01-01", "2010-12-31", config=SAFE) is not None

    def test_instance_raw_prices_with_config(self, provider):
        assert provider.get_raw_price_data("XYZ", "2009-01-01", "2010-12-31", config=SAFE) is None

    def test_instance_interval_loading_with_config(self, provider):
        assert provider.get_price_data_for_intervals("XYZ", [("2009-06-01", "2009-12-31")]) is not None
        with pytest.raises(ValueError, match="identity_safe_loading"):
            provider.get_price_data_for_intervals("XYZ", [("2009-06-01", "2009-12-31")], config=SAFE)

    def test_identity_safe_provider_guards_every_loader(self, tmp_path):
        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        _write(tmp_path, "XYZ-201001", pd.bdate_range("2009-01-02", "2010-01-15"), lower=True)
        p = UnifiedMarketDataProvider(merged_dir=str(tmp_path), identity_safe=True)
        assert p.get_price_data("XYZ", "2009-01-01", "2010-12-31") is None
        assert p.get_raw_price_data("XYZ", "2009-01-01", "2010-12-31") is None
        assert p.get_with_provenance("XYZ", "2009-01-01", "2010-12-31") is None
        assert p.get_execution_price("XYZ", "2009-06-01") is None
        assert p.load_prices(["XYZ", "XYZ-201001"], "2009-01-01", "2010-12-31").keys() == {"XYZ-201001"}
        assert p.load_required_asset("XYZ") is None
        assert p.quality_status("XYZ") is None
        with pytest.raises(ValueError, match="identity_safe_loading"):
            p.get_price_data_for_intervals("XYZ", [("2009-06-01", "2009-12-31")])
        assert p.get_price_data("XYZ-201001", "2009-01-01", "2010-12-31") is not None


class TestAuditConfigFlags:
    """Audit #10: the two flags must be real booleans."""

    @pytest.mark.parametrize("key", ["identity_safe_loading", "parquet_delisting_dates"])
    @pytest.mark.parametrize("bad", ["false", "true", "", 0, 1, 0.0, [True]])
    def test_non_booleans_are_errors(self, key, bad):
        from helpers.config_validator import validate_boolean_flags
        errors = validate_boolean_flags({key: bad})
        assert len(errors) == 1 and key in errors[0] and "True or False" in errors[0]

    @pytest.mark.parametrize("key", ["identity_safe_loading", "parquet_delisting_dates"])
    def test_booleans_and_absence_are_fine(self, key):
        from helpers.config_validator import validate_boolean_flags
        assert validate_boolean_flags({key: True}) == []
        assert validate_boolean_flags({key: False}) == []
        assert validate_boolean_flags({}) == []
        assert validate_boolean_flags({key: None}) == []      # None = unset, as for every key

    def test_loaders_refuse_a_string_flag(self, tmp_path):
        _write(tmp_path / "c", "XYZ", pd.bdate_range("2009-01-02", "2009-02-27"))
        with pytest.raises(ValueError, match="identity_safe_loading"):
            get_price_data("XYZ", "2009-01-01", None, _cfg(tmp_path / "c", identity_safe_loading="false"))
        with pytest.raises(ValueError, match="parquet_delisting_dates"):
            get_delisting_dates(["XYZ"], "parquet", _cfg(tmp_path / "c", parquet_delisting_dates="false"))
        with pytest.raises(ValueError, match="identity_safe_loading"):
            pit.identity_safe_loading({"identity_safe_loading": 1})


class TestAuditListingCache:
    """Audit performance note: one directory listing per batch, not per symbol."""

    def test_identity_safe_batch_lists_the_corpus_once(self, tmp_path, monkeypatch):
        import os as _os

        import services.parquet_service as ps
        c = tmp_path / "corpus"
        for name in ("AAA", "BBB", "CCC"):
            _write(c, name, pd.bdate_range("2009-01-02", "2009-01-30"))
        calls = []
        real = _os.listdir
        monkeypatch.setattr(ps.os, "listdir", lambda d: calls.append(d) or real(d))
        ps._DIR_NAMES.clear()
        for name in ("AAA", "BBB", "CCC", "NOPE"):
            get_price_data(name, "2009-01-01", None, _cfg(c, **SAFE))
        assert calls.count(str(c)) == 1

    def test_a_new_file_is_seen(self, tmp_path):
        import time
        c = tmp_path / "corpus"
        _write(c, "AAA", pd.bdate_range("2009-01-02", "2009-01-30"))
        assert get_price_data("NEW", "2009-01-01", None, _cfg(c, **SAFE)) is None
        time.sleep(0.01)
        _write(c, "NEW", pd.bdate_range("2009-01-02", "2009-01-30"))
        assert get_price_data("NEW", "2009-01-01", None, _cfg(c, **SAFE)) is not None


# ===========================================================================
# PR #574 round-2 review (zachisit/july-backtester#574)
# ===========================================================================

class TestRound2SameMonthTruncation:
    """Round-2 #1: a dated file proves the security terminated, not when.
    A date is returned only when authoritative metadata (the Phase 0B
    terminal-event ledger hook) confirms it and the last bar agrees."""

    END = "2008-06-30"

    @pytest.fixture
    def corpus(self, tmp_path):
        from helpers.target_weight_portfolio import xnys_sessions
        c = tmp_path / "corpus"
        sessions = xnys_sessions("2008-03-03", self.END)
        _write(c, "BSC-200805", sessions[sessions <= "2008-05-01"])     # truncated INSIDE May
        _write(c, "OK-200805", sessions[sessions <= "2008-05-30"])
        _write(c, "LIVE", sessions)
        return c

    def test_reviewer_case_same_month_truncation_gets_no_date(self, corpus):
        from helpers.survivorship import PARQUET_TERMINAL_UNVERIFIED, parquet_delisting_report
        rep = parquet_delisting_report(["BSC-200805"], _cfg(corpus), corpus_end=self.END)
        assert rep["dates"] == {}
        bsc = rep["records"]["BSC-200805"]
        assert bsc["status"] == PARQUET_TERMINAL_UNVERIFIED
        assert bsc["is_terminal"] is True and bsc["terminal_date"] is None
        assert bsc["last_bar"] == "2008-05-01"          # informational only
        assert set(rep["unverified"]) == {"BSC-200805"}

    def test_complete_looking_dated_file_is_also_unverified(self, corpus):
        # Nothing in the file distinguishes a complete May from a truncated one.
        from helpers.survivorship import PARQUET_TERMINAL_UNVERIFIED
        on = _cfg(corpus, parquet_delisting_dates=True)
        assert get_delisting_dates(["OK-200805", "BSC-200805", "LIVE"], "parquet", on) == {}
        r = parquet_delisting_records(["OK-200805"], _cfg(corpus), corpus_end=self.END)
        assert r["OK-200805"]["status"] == PARQUET_TERMINAL_UNVERIFIED

    def test_metadata_confirms_a_consistent_date(self, corpus):
        from helpers.survivorship import PARQUET_DELISTED, parquet_delisting_report
        meta = {"OK-200805": "2008-05-30", "BSC-200805": "2008-05-30"}
        rep = parquet_delisting_report(["OK-200805", "BSC-200805"], _cfg(corpus),
                                       corpus_end=self.END, terminal_dates=meta)
        assert rep["dates"] == {"OK-200805": "2008-05-30"}
        ok = rep["records"]["OK-200805"]
        assert ok["status"] == PARQUET_DELISTED and ok["terminal_date_source"] == "metadata"
        # BSC's file stops 20 sessions before the confirmed date: the file is
        # truncated, so it conflicts and gets no date either.
        assert "BSC-200805" in rep["inconsistent"] and "BSC-200805" not in rep["dates"]

    @pytest.mark.parametrize("date", ["2008-05-29", "2008-06-30", "2008-07-01"])
    def test_metadata_that_disagrees_with_the_file_is_a_conflict(self, corpus, date):
        # 05-29: bars after the terminal date; 06-30 / 07-01: the file stops
        # long before it (and outside the stamp month).
        from helpers.survivorship import PARQUET_TERMINAL_CONFLICT, parquet_delisting_report
        rep = parquet_delisting_report(["OK-200805"], _cfg(corpus), corpus_end=self.END,
                                       terminal_dates={"OK-200805": date})
        assert rep["dates"] == {}
        assert rep["inconsistent"]["OK-200805"]["status"] == PARQUET_TERMINAL_CONFLICT
        assert rep["inconsistent"]["OK-200805"]["terminal_date_confirmed"] == date

    def test_next_session_after_the_last_bar_is_consistent(self, corpus):
        from helpers.survivorship import parquet_delisting_report
        rep = parquet_delisting_report(["OK-200805"], _cfg(corpus), corpus_end=self.END,
                                       terminal_dates={"OK-200805": "2008-06-02"})
        assert rep["dates"] == {"OK-200805": "2008-06-02"}

    def test_metadata_from_config_and_files(self, corpus, tmp_path):
        import json
        js = tmp_path / "ledger.json"
        js.write_text(json.dumps({"OK-200805": "2008-05-30"}))
        csv = tmp_path / "ledger.csv"
        csv.write_text("security_key,terminal_date\nOK-200805,2008-05-30\n")
        for src in ({"OK-200805": "2008-05-30"}, str(js), str(csv)):
            on = _cfg(corpus, parquet_delisting_dates=True, parquet_terminal_dates=src)
            assert get_delisting_dates(["OK-200805", "BSC-200805"], "parquet", on) == {
                "OK-200805": "2008-05-30"}

    def test_bad_metadata_is_an_error(self, corpus):
        from helpers.survivorship import parquet_delisting_report
        with pytest.raises(ValueError, match="terminal"):
            parquet_delisting_report(["OK-200805"], _cfg(corpus), corpus_end=self.END,
                                     terminal_dates={"OK-200805": "not a date"})
        with pytest.raises(ValueError, match="terminal"):
            parquet_delisting_report(["OK-200805"], _cfg(corpus), corpus_end=self.END,
                                     terminal_dates=42)


class TestRound2ListingCacheIdentity:
    """Round-2 #4: the listing caches key on the canonical path plus the
    directory's filesystem identity (st_dev, st_ino) and mtime, so replacing
    the directory or retargeting merged_dir always lists again."""

    @staticmethod
    def _replace_keeping_mtime(path, tmp_path, name):
        import os as _os
        st = _os.stat(path)
        _os.rename(path, tmp_path / f"retired-{name}")       # old inode stays alive
        _write(path, name, pd.bdate_range("2009-01-02", "2009-01-30"), lower=True)
        _os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert _os.stat(path).st_mtime_ns == st.st_mtime_ns
        assert _os.stat(path).st_ino != st.st_ino

    def test_parquet_directory_replaced_with_the_same_mtime(self, tmp_path):
        import services.parquet_service as ps
        c = tmp_path / "corpus"
        _write(c, "AAA", pd.bdate_range("2009-01-02", "2009-01-30"))
        ps._DIR_NAMES.clear()
        assert get_price_data("AAA", "2009-01-01", None, _cfg(c, **SAFE)) is not None
        self._replace_keeping_mtime(c, tmp_path, "BBB")
        assert get_price_data("BBB", "2009-01-01", None, _cfg(c, **SAFE)) is not None
        assert get_price_data("AAA", "2009-01-01", None, _cfg(c, **SAFE)) is None

    def test_merged_dir_replaced_with_the_same_mtime(self, tmp_path):
        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        d = tmp_path / "merged"
        _write(d, "AAA", pd.bdate_range("2009-01-02", "2009-01-30"), lower=True)
        p = UnifiedMarketDataProvider(merged_dir=str(d), identity_safe=True)
        assert p.get_price_data("AAA", "2009-01-01", "2009-12-31") is not None
        self._replace_keeping_mtime(d, tmp_path, "BBB")
        assert p.get_price_data("BBB", "2009-01-01", "2009-12-31") is not None
        assert p.get_price_data("AAA", "2009-01-01", "2009-12-31") is None

    def test_retargeted_merged_dir_with_the_same_mtime(self, tmp_path):
        import os as _os

        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        d1, d2 = tmp_path / "m1", tmp_path / "m2"
        _write(d1, "AAA", pd.bdate_range("2009-01-02", "2009-01-30"), lower=True)
        _write(d2, "BBB", pd.bdate_range("2009-01-02", "2009-01-30"), lower=True)
        st = _os.stat(d1)
        _os.utime(d2, ns=(st.st_atime_ns, st.st_mtime_ns))
        p = UnifiedMarketDataProvider(merged_dir=str(d1), identity_safe=True)
        assert p.get_price_data("AAA", "2009-01-01", "2009-12-31") is not None
        p.merged_dir = str(d2)
        assert p.get_price_data("BBB", "2009-01-01", "2009-12-31") is not None
        assert p.get_price_data("AAA", "2009-01-01", "2009-12-31") is None

    def test_clear_listing_cache_forces_a_fresh_listing(self, tmp_path, monkeypatch):
        import os as _os

        import services.parquet_service as ps
        from src.data.unified_market_data_provider import UnifiedMarketDataProvider
        c = tmp_path / "corpus"
        _write(c, "AAA", pd.bdate_range("2009-01-02", "2009-01-30"), lower=True)
        calls = []
        real = _os.listdir
        monkeypatch.setattr(ps.os, "listdir", lambda d: calls.append(d) or real(d))
        ps.clear_listing_cache()
        get_price_data("AAA", "2009-01-01", None, _cfg(c, **SAFE))
        get_price_data("AAA", "2009-01-01", None, _cfg(c, **SAFE))
        assert len(calls) == 1
        ps.clear_listing_cache()
        get_price_data("AAA", "2009-01-01", None, _cfg(c, **SAFE))
        assert len(calls) == 2
        p = UnifiedMarketDataProvider(merged_dir=str(c), identity_safe=True)
        p.get_price_data("AAA", "2009-01-01", "2009-12-31")       # same directory, cached
        assert len(calls) == 2
        p.clear_listing_cache()
        p.get_price_data("AAA", "2009-01-01", "2009-12-31")
        assert len(calls) == 3
