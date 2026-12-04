# tests/test_universe_price_basis_508.py
"""#508: as-of-date basis for the rule-universe ``universe_min_price`` screen.

The corpus stores retrospectively ADJUSTED closes, so a nominal price floor on
them is look-ahead (#474). ``universe_price_basis="split_unadjusted"`` rebuilds
the price that actually traded on the bar date::

    close_asof(D) = close_adj(D) x product of split ratios executed AFTER D

from the corpus side file ``_splits.json``. All data here is synthetic
(``tmp_path``); nothing reads the real corpus or the network.
"""

import json
import logging

import pandas as pd
import pytest

import helpers.rule_based_universe as rbu
from helpers.config_validator import KNOWN_KEYS, validate_config
from helpers.rule_based_universe import (
    DEFAULTS,
    PRICE_BASES,
    SPLITS_FILE,
    build_rule_schedule,
    load_corpus_splits,
    resolve_universe,
    unsplit_factor,
)


def _write(path, name, start, end, price=50.0, volume=1_000_000, closes=None):
    idx = pd.date_range(start, end, freq="B")
    close = pd.Series(float(price), index=idx) if closes is None else closes.reindex(idx)
    df = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99,
                       "Close": close, "Volume": float(volume)}, index=idx)
    df.index.name = "Datetime"
    df.to_parquet(path / f"{name}.parquet")


def _splits(path, files, known=None, through=None):
    body = {"version": 1, "files": {
        sec: {"events": [{"ex": ex, "split_from": f, "split_to": t} for ex, f, t in evs]}
        for sec, evs in files.items()}}
    if known is not None:
        body["known"] = list(known)
    if through is not None:
        body["through"] = through
    (path / SPLITS_FILE).write_text(json.dumps(body))


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    monkeypatch.setattr(rbu, "_ADJUSTED_PRICE_WARNED", set())
    monkeypatch.setattr(rbu, "_SPLIT_BASIS_NOTED", set())
    monkeypatch.setattr(rbu, "_SPLITS_CACHE", {})


@pytest.fixture
def corpus(tmp_path):
    """
    * WINNER - adjusted close $1.00 throughout; a 10-for-1 split on 2018-01-02
      means it really traded at $10 before then (the AAPL/NVDA shape).
    * REVERSE - adjusted close $20; a 1-for-10 reverse split on 2018-01-02
      means it really traded at $2 before then (a genuine penny name).
    * PLAIN - $50, never split.
    * RU-200506 / RU - ticker reuse: the split belongs to the later RU only.
    """
    tmp_path = tmp_path / "corpus"
    tmp_path.mkdir()
    _write(tmp_path, "WINNER", "2005-01-03", "2024-12-31", price=1.0, volume=50_000_000)
    _write(tmp_path, "REVERSE", "2005-01-03", "2024-12-31", price=20.0, volume=3_000_000)
    _write(tmp_path, "PLAIN", "2005-01-03", "2024-12-31", price=50.0, volume=3_000_000)
    _write(tmp_path, "RU-200506", "2000-01-03", "2005-06-30", price=1.0, volume=50_000_000)
    _write(tmp_path, "RU", "2000-01-03", "2024-12-31", price=1.0, volume=50_000_000)
    _splits(tmp_path, {"WINNER": [("2018-01-02", 1, 10)],
                       "REVERSE": [("2018-01-02", 10, 1)],
                       "RU": [("2018-01-02", 1, 10)]})
    return tmp_path


def _cfg(corpus, **over):
    cfg = {"parquet_data_dir": str(corpus), "universe_min_bars": 100}
    cfg.update(over)
    return cfg


SPLIT = dict(universe_min_price=5.0, universe_price_basis="split_unadjusted")


class TestAsTradedScreen:
    def test_split_after_D_screens_on_as_traded_price(self, corpus):
        """The acceptance test: a $1 adjusted / $10 as-traded name passes a $5
        floor on the as-traded basis and fails it on the adjusted one."""
        assert "WINNER" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        assert "WINNER" not in resolve_universe(
            "2015-06-30", _cfg(corpus, universe_min_price=5.0))

    def test_reverse_split_after_D_exposes_real_penny_name(self, corpus):
        """$20 adjusted, $2 as traded: the adjusted screen keeps it, the as-traded
        screen removes it (the penny names #475 let back in)."""
        assert "REVERSE" not in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        assert "REVERSE" in resolve_universe(
            "2015-06-30", _cfg(corpus, universe_min_price=5.0))

    def test_split_on_or_before_D_is_not_unadjusted(self, corpus):
        """After the split the stored close IS the traded price; nothing to undo."""
        for d in ("2018-01-02", "2019-06-28"):
            members = resolve_universe(d, _cfg(corpus, **SPLIT))
            assert "WINNER" not in members        # $1 as traded
            assert "REVERSE" in members           # $20 as traded

    def test_never_split_name_unchanged(self, corpus):
        assert "PLAIN" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_splits_keyed_by_security_not_ticker(self, corpus):
        """RU's 2018 split must not un-adjust RU-200506 (a different company)."""
        members = resolve_universe("2004-06-30", _cfg(corpus, **SPLIT))
        assert "RU" in members
        assert "RU-200506" not in members

    def test_dollar_volume_unaffected_by_basis(self, corpus):
        """Only the price screen moves; dollar-volume ranking is as stored."""
        cfg = dict(universe_top_n=10, universe_min_price=0.5)
        a = resolve_universe("2015-06-30", _cfg(corpus, **cfg))
        b = resolve_universe("2015-06-30",
                             _cfg(corpus, universe_price_basis="split_unadjusted", **cfg))
        assert a == b


class TestNoLookAhead:
    def test_split_after_D_does_not_change_eligibility_except_via_unadjustment(self, tmp_path):
        """Two worlds with the same traded prices up to D. In world B the stock
        splits 10-for-1 after D, so its stored (adjusted) history is divided by
        10. On the as-traded basis membership on D is identical in both worlds;
        on the adjusted basis it is not (that difference is the look-ahead)."""
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir(), b.mkdir()
        _write(a, "X", "2005-01-03", "2024-12-31", price=8.0, volume=5_000_000)
        _splits(a, {})
        _write(b, "X", "2005-01-03", "2024-12-31", price=0.8, volume=50_000_000)
        _splits(b, {"X": [("2020-03-02", 1, 10)]})
        for d in ("2010-06-30", "2015-06-30", "2020-02-28"):
            assert resolve_universe(d, _cfg(a, **SPLIT)) == \
                resolve_universe(d, _cfg(b, **SPLIT)) == ["X"]
        assert resolve_universe("2015-06-30", _cfg(b, universe_min_price=5.0)) == []

    def test_bars_after_D_are_not_read(self, corpus, tmp_path):
        """Truncating every file at D changes nothing on D."""
        cut = tmp_path / "cut"
        cut.mkdir()
        for name in ("WINNER", "REVERSE", "PLAIN", "RU-200506", "RU"):
            df = pd.read_parquet(corpus / f"{name}.parquet")
            df.loc[df.index <= "2015-06-30"].to_parquet(cut / f"{name}.parquet")
        (cut / SPLITS_FILE).write_text((corpus / SPLITS_FILE).read_text())
        assert resolve_universe("2015-06-30", _cfg(corpus, **SPLIT)) == \
            resolve_universe("2015-06-30", _cfg(cut, **SPLIT))

    def test_factor_uses_bar_date_not_as_of(self, tmp_path):
        """The close comes from the last bar <= D. A split that executes between
        that bar and D (the name was halted) must still be undone: the bar
        traded before it, at the pre-split price."""
        idx = pd.date_range("2005-01-03", "2024-12-31", freq="B")
        idx = idx[(idx < "2015-06-22") | (idx > "2015-06-30")]     # halted
        df = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0,
                           "Volume": 50_000_000.0}, index=idx)
        df.index.name = "Datetime"
        df.to_parquet(tmp_path / "HALT.parquet")
        _splits(tmp_path, {"HALT": [("2015-06-25", 1, 10)]})
        # last bar <= 2015-06-30 is 2015-06-19, which traded at $10
        assert resolve_universe("2015-06-30", _cfg(tmp_path, **SPLIT)) == ["HALT"]

    def test_unsplit_factor_matches_definition(self):
        ev = [("2010-01-04", 2.0), ("2015-01-05", 3.0), ("2020-01-06", 0.5)]
        assert unsplit_factor(ev, "2009-12-31") == pytest.approx(3.0)
        assert unsplit_factor(ev, "2010-01-04") == pytest.approx(1.5)   # on D: done
        assert unsplit_factor(ev, "2016-01-04") == pytest.approx(0.5)
        assert unsplit_factor(ev, "2021-01-04") == 1.0
        assert unsplit_factor([], "2021-01-04") == 1.0
        assert unsplit_factor(ev, pd.Timestamp("2009-12-31", tz="UTC")) == pytest.approx(3.0)


class TestDefaultUnchanged:
    def test_default_basis_is_adjusted(self):
        assert DEFAULTS["universe_price_basis"] == "adjusted"
        assert DEFAULTS["universe_min_price"] == 0.0

    @pytest.mark.parametrize("over", [{}, {"universe_min_price": 5.0}, {"universe_top_n": 2}])
    def test_adjusted_basis_ignores_split_file(self, corpus, tmp_path, over):
        """Existing configs resolve byte-identically whether or not _splits.json
        exists and whether or not the default basis is spelled out."""
        bare = tmp_path / "bare"
        bare.mkdir()
        for p in corpus.glob("*.parquet"):
            (bare / p.name).write_bytes(p.read_bytes())
        for d in ("2004-06-30", "2015-06-30", "2019-06-28"):
            ref = resolve_universe(d, _cfg(bare, **over))
            assert resolve_universe(d, _cfg(corpus, **over)) == ref
            assert resolve_universe(d, _cfg(corpus, universe_price_basis="adjusted", **over)) == ref
            assert resolve_universe(d, _cfg(corpus, universe_price_basis=None, **over)) == ref

    def test_schedule_unchanged(self, corpus):
        a = build_rule_schedule("rule:us_all", "2004-01-02", "2020-01-02", _cfg(corpus))
        b = build_rule_schedule("rule:us_all", "2004-01-02", "2020-01-02",
                                _cfg(corpus, universe_price_basis="adjusted"))
        assert a == b

    def test_split_basis_without_threshold_is_a_noop(self, tmp_path, corpus):
        """With the screen off the basis does nothing, and needs no file."""
        (corpus / SPLITS_FILE).unlink()
        assert resolve_universe("2015-06-30", _cfg(corpus, universe_price_basis="split_unadjusted")) \
            == resolve_universe("2015-06-30", _cfg(corpus))

    def test_adjusted_basis_still_warns(self, corpus, caplog):
        with caplog.at_level(logging.WARNING):
            resolve_universe("2015-06-30", _cfg(corpus, universe_min_price=5.0))
        assert [r for r in caplog.records if "ADJUSTED closes" in r.getMessage()]
        # ... via the shared absolute-price-floor check, too
        assert [r for r in caplog.records if "absolute price floor" in r.getMessage()]

    def test_split_basis_does_not_warn_look_ahead(self, corpus, caplog):
        with caplog.at_level(logging.WARNING):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        msgs = [r.getMessage() for r in caplog.records]
        assert not [m for m in msgs if "ADJUSTED closes" in m or "absolute price floor" in m]


class TestValidation:
    @pytest.mark.parametrize("bad", ["Adjusted", "split-unadjusted", "raw", "", 1, True,
                                     ["adjusted"]])
    def test_invalid_basis_raises(self, corpus, bad):
        with pytest.raises(ValueError, match="universe_price_basis"):
            resolve_universe("2015-06-30", _cfg(corpus, universe_price_basis=bad))

    @pytest.mark.parametrize("ok", PRICE_BASES)
    def test_valid_basis_accepted(self, corpus, ok):
        resolve_universe("2015-06-30", _cfg(corpus, universe_price_basis=ok))

    def test_key_is_known(self):
        assert "universe_price_basis" in KNOWN_KEYS
        assert validate_config({"universe_price_basis": "adjusted"}) == []

    def test_validator_warns_on_unknown_basis(self):
        w = validate_config({"universe_price_basis": "raw"})
        assert len(w) == 1 and "universe_price_basis" in w[0] and "DROPPED" in w[0]

    def test_validator_warns_on_missing_split_file(self, tmp_path):
        w = validate_config({"universe_price_basis": "split_unadjusted",
                             "universe_min_price": 1.0, "parquet_data_dir": str(tmp_path)})
        assert len(w) == 1 and SPLITS_FILE in w[0]

    def test_validator_quiet_when_file_present_or_screen_off(self, corpus, tmp_path):
        assert validate_config({"universe_price_basis": "split_unadjusted",
                                "universe_min_price": 1.0,
                                "parquet_data_dir": str(corpus)}) == []
        assert validate_config({"universe_price_basis": "split_unadjusted",
                                "parquet_data_dir": str(tmp_path)}) == []


class TestMissingSplitHistory:
    def test_missing_file_raises(self, corpus):
        (corpus / SPLITS_FILE).unlink()
        with pytest.raises(FileNotFoundError, match=SPLITS_FILE):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    @pytest.mark.parametrize("text", ["{not json", "[]", '{"files": []}', '{"version": 1}'])
    def test_unreadable_file_raises(self, corpus, text):
        (corpus / SPLITS_FILE).write_text(text)
        with pytest.raises(ValueError, match="split history"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    @pytest.mark.parametrize("f,t", [(0, 10), (1, 0), (-1, 10), (1, float("nan"))])
    def test_bad_ratio_raises(self, corpus, f, t):
        _splits(corpus, {"WINNER": [("2018-01-02", f, t)]})
        with pytest.raises(ValueError, match="WINNER"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    # --- #538 review: missing dates and malformed coverage metadata --------

    def _raw(self, corpus, body):
        (corpus / SPLITS_FILE).write_text(json.dumps(body))

    @pytest.mark.parametrize("ex", ["NaT", "nat", "", "  ", "nan", None, "not-a-date",
                                    20180102, 1.5, ["2018-01-02"]])
    def test_missing_or_bad_ex_date_raises_through_resolver(self, corpus, ex):
        """Shardul's probe: a $1 adjusted name with a 10-for-1 event whose ex date
        is NaT was admitted at a $5 floor. It must raise, naming the security
        and the field, instead of changing membership."""
        self._raw(corpus, {"version": 1, "files": {"WINNER": {"events": [
            {"ex": ex, "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match=r"WINNER.*'ex'"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        with pytest.raises(ValueError, match=r"WINNER.*'ex'"):
            load_corpus_splits(str(corpus))

    # --- #538 re-review: strict YYYY-MM-DD calendar dates --------------------

    @pytest.mark.parametrize("ex", [
        "2018-01-02T12:00:00", "2018-01-02 12:00", "2018-01-02T00:00:00",
        "2018-01-02T00:00:00Z", "2018-01-02+00:00",        # time components
        "today", "now", "yesterday", "tomorrow",            # relative words
        "12:00", "00:00:00",                                # time-only
        "2018/01/02", "01/02/2018", "20180102", "2018-1-2", "2 Jan 2018",
        "Jan 2, 2018", " 2018-01-02", "2018-01-02 ", "2018-02-30", "2018-13-01",
        "\uff12\uff10\uff11\uff18-01-02",              # non-ASCII digits
    ])
    def test_non_calendar_ex_date_raises(self, corpus, ex):
        """Only an exact calendar date in strict YYYY-MM-DD form is accepted:
        no time component, relative word, time-only value or other format."""
        self._raw(corpus, {"version": 1, "files": {"WINNER": {"events": [
            {"ex": ex, "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match=r"WINNER.*'ex'"):
            load_corpus_splits(str(corpus))
        with pytest.raises(ValueError, match=r"WINNER.*'ex'"):
            resolve_universe("2018-01-02", _cfg(corpus, **SPLIT))

    @pytest.mark.parametrize("through", ["2017-12-29T23:59:59", "today", "12:00",
                                         "2017/12/29", "20171229"])
    def test_non_calendar_through_raises(self, corpus, through):
        self._raw(corpus, {"version": 1, "through": through, "files": {"WINNER": {
            "events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match="'through'"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_same_day_timestamp_ex_cannot_admit_on_split_day(self, corpus):
        """Shardul's regression: a 10-for-1 with ex "2018-01-02T12:00:00" sorted
        after the midnight 2018-01-02 bar, so the split already in that close
        was reversed and a $1 name passed a $5 floor on the split day. It must
        be rejected instead of changing membership."""
        self._raw(corpus, {"version": 1, "files": {"WINNER": {"events": [
            {"ex": "2018-01-02T12:00:00", "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match=r"WINNER.*'ex'.*2018-01-02T12:00:00"):
            resolve_universe("2018-01-02", _cfg(corpus, **SPLIT))

    def test_canonical_same_day_split_leaves_bar_untouched(self, corpus):
        """A split executing ON the bar date is already in that bar's traded
        close, so it is not reversed: WINNER stays at $1 and fails $5 on the
        split day, and is $10 (passes) on the bar before."""
        self._raw(corpus, {"version": 1, "files": {"WINNER": {"events": [
            {"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        assert "WINNER" not in resolve_universe("2018-01-02", _cfg(corpus, **SPLIT))
        assert "WINNER" in resolve_universe("2017-12-29", _cfg(corpus, **SPLIT))

    def test_events_carry_the_validated_date(self, corpus):
        self._raw(corpus, {"version": 1, "through": "2018-01-02", "files": {"WINNER": {
            "events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        events, _ = load_corpus_splits(str(corpus))
        assert events == {"WINNER": [("2018-01-02", 10.0)]}   # ex == through is kept

    @pytest.mark.parametrize("through", ["NaT", "", "nan", "garbage", 20171229])
    def test_missing_or_bad_through_raises_through_resolver(self, corpus, through):
        """A NaT 'through' made the cutoff comparison always False, so a split
        after the cutoff was still undone. A supplied 'through' must be a date."""
        self._raw(corpus, {"version": 1, "through": through, "files": {"WINNER": {
            "events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match="'through'"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_null_through_means_no_cutoff(self, corpus):
        self._raw(corpus, {"version": 1, "through": None, "files": {"WINNER": {
            "events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        assert "WINNER" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    @pytest.mark.parametrize("known", ["WINNER", {"WINNER": True}, 7, True,
                                       ["WINNER", 7], ["WINNER", ""], [None]])
    def test_malformed_known_raises_through_resolver(self, corpus, known):
        """'known': "WINNER" used to load as five one-letter IDs and silently
        route every real security through the adjusted fallback."""
        self._raw(corpus, {"version": 1, "known": known, "files": {"WINNER": {
            "events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        with pytest.raises(ValueError, match="'known'"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_known_array_of_ids_is_accepted(self, corpus):
        self._raw(corpus, {"version": 1, "known": ["WINNER", "PLAIN"], "files": {
            "WINNER": {"events": [{"ex": "2018-01-02", "split_from": 1, "split_to": 10}]}}})
        _, known = load_corpus_splits(str(corpus))
        assert known == frozenset({"WINNER", "PLAIN"})
        assert "WINNER" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    @pytest.mark.parametrize("entry", [["2018-01-02"], "WINNER", 3,
                                       {"events": "2018-01-02"}, {"events": {"ex": "x"}}])
    def test_malformed_entry_or_events_raises(self, corpus, entry):
        self._raw(corpus, {"version": 1, "files": {"WINNER": entry}})
        with pytest.raises(ValueError, match="WINNER"):
            resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_security_outside_known_falls_back_and_warns(self, corpus, caplog):
        """A 'known' list that omits a security means its history is unknown: it
        is screened on its adjusted close and the run says so, naming it."""
        _splits(corpus, {"REVERSE": [("2018-01-02", 10, 1)]},
                known=["REVERSE", "PLAIN", "RU", "RU-200506"])
        with caplog.at_level(logging.WARNING, logger="helpers.rule_based_universe"):
            members = resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        assert "WINNER" not in members            # adjusted $1 < $5
        assert "REVERSE" not in members           # known: as-traded $2
        hits = [r.getMessage() for r in caplog.records if "known" in r.getMessage()]
        assert len(hits) == 1 and "WINNER" in hits[0] and "1 securities" in hits[0]

    def test_recorded_events_outside_known_still_fall_back(self, corpus, caplog):
        """Recorded events do not make a security 'known': its history may be
        partial, so outside a present 'known' list it is screened on the
        adjusted close and named in the warning, not partially un-adjusted."""
        _splits(corpus, {"WINNER": [("2018-01-02", 1, 10)],
                         "REVERSE": [("2018-01-02", 10, 1)]},
                known=["REVERSE", "PLAIN", "RU", "RU-200506"])
        with caplog.at_level(logging.WARNING, logger="helpers.rule_based_universe"):
            members = resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        assert "WINNER" not in members            # adjusted $1, not as-traded $10
        assert "REVERSE" not in members           # known: as-traded $2
        hits = [r.getMessage() for r in caplog.records if "known" in r.getMessage()]
        assert len(hits) == 1 and "WINNER" in hits[0] and "1 securities" in hits[0]

    def test_no_known_list_means_absent_is_never_split(self, corpus):
        _splits(corpus, {})
        assert "PLAIN" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        assert "WINNER" not in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_events_after_through_are_ignored(self, corpus):
        """Prices adjusted through 2017 do not reflect a 2018 split yet."""
        _splits(corpus, {"WINNER": [("2018-01-02", 1, 10)]}, through="2017-12-29")
        events, _ = load_corpus_splits(str(corpus))
        assert events == {}
        assert "WINNER" not in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))

    def test_cache_invalidated_when_file_changes(self, corpus):
        assert "WINNER" in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))
        _splits(corpus, {"WINNER": [("2018-01-02", 1, 2), ("2019-01-02", 1, 1.5)]})
        # $1 x 2 x 1.5 = $3 < $5 (different size -> new cache key)
        assert "WINNER" not in resolve_universe("2015-06-30", _cfg(corpus, **SPLIT))


def test_config_snapshot_records_resolved_basis():
    from main import build_config_snapshot
    rec = build_config_snapshot({})["_resolved_defaults"]["rule_based_universe"]
    assert rec["universe_price_basis"] == "adjusted"
    rec = build_config_snapshot({"universe_price_basis": "split_unadjusted"})[
        "_resolved_defaults"]["rule_based_universe"]
    assert rec["universe_price_basis"] == "split_unadjusted"
