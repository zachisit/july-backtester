# tests/test_split_events_509.py
"""Where #509's split history comes from: the corpus ``_splits.json`` (parquet
runs) or Polygon's split reference (Polygon runs, cached). No network."""
import json
import math
import os
import sys
import time

import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from helpers import split_events as se
from services import polygon_service as poly


def _bars(path, days):
    pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1.0},
                 index=pd.DatetimeIndex(days, tz="UTC", name="Datetime")).to_parquet(path)


def _set_stamp(path, stamp):
    import pyarrow.parquet as pq
    t = pq.read_table(path)
    md = dict(t.schema.metadata or {})
    if stamp is None:
        md.pop(se.STAMP_KEY, None)
    else:
        md[se.STAMP_KEY] = json.dumps(stamp).encode()
    pq.write_table(t.replace_schema_metadata(md), path)


def _corpus(tmp_path, doc=None, stems=("AAA", "BBB", "CCC", "WB-200812"),
            spy_days=("2024-01-01", "2024-01-02"), stamps=None):
    """A corpus as the data repo's daily job leaves it: each file with events
    is stamped with its latest one (split_stamp.py), unless ``stamps``
    ({stem: stamp | None}) says otherwise."""
    for stem in stems:
        _bars(tmp_path / f"{stem}.parquet", ["2024-01-02"])
    if spy_days is not None:
        _bars(tmp_path / "SPY.parquet", list(spy_days))
    if doc is not None:
        (tmp_path / "_splits.json").write_text(json.dumps(doc))
        for stem in stems:
            entry = (doc.get("files") or {}).get(stem) or {"events": []}
            evs = [(e["ex"], e["split_to"] / e["split_from"]) for e in entry["events"]]
            ex, ratio = se.latest_split(evs) or (None, 1.0)      # None: the no-split stamp
            _set_stamp(tmp_path / f"{stem}.parquet", {"security": stem, "ex": ex, "ratio": ratio,
                                                      "n": len(evs), "cum": math.prod(r for _, r in evs),
                                                      "sig": se.event_signature(evs)})
    for stem, stamp in (stamps or {}).items():
        _set_stamp(tmp_path / f"{stem}.parquet", stamp)
    return str(tmp_path)


_DOC = {
    "version": 1, "through": "2026-12-03", "corpus_last_session": "2024-01-02",
    "known": ["AAA", "WB-200812"],
    "coverage_start": "2003-09-10", "known_since_coverage": ["BBB"],
    "files": {"AAA": {"events": [{"ex": "2025-01-02", "split_from": 10, "split_to": 1}]},
              "BBB": {"events": [{"ex": "2014-06-09", "split_from": 1, "split_to": 7}]}},
}


def test_corpus_known_since_coverage_and_unknown(tmp_path):
    d = _corpus(tmp_path, _DOC)
    out = se.corpus_split_events(["AAA", "BBB", "CCC", "WB-200812"], d)
    assert out["AAA"] == {"events": [("2025-01-02", 0.1)], "from": None}
    assert out["BBB"] == {"events": [("2014-06-09", 7.0)], "from": "2003-09-10"}
    assert out["WB-200812"] == {"events": [], "from": None}        # known, never split
    assert "CCC" not in out                                      # unverified: no history


def test_corpus_symbols_resolve_to_their_file(tmp_path):
    d = _corpus(tmp_path, _DOC)
    assert se.corpus_split_events(["aaa"], d)["aaa"]["events"] == [("2025-01-02", 0.1)]


def test_corpus_file_without_known_treats_every_security_as_known(tmp_path):
    doc = {k: v for k, v in _DOC.items() if k not in ("known", "known_since_coverage", "coverage_start")}
    out = se.corpus_split_events(["AAA", "CCC"], _corpus(tmp_path, doc))
    assert out["CCC"] == {"events": [], "from": None}


def test_corpus_missing_file_is_empty_and_warns(tmp_path, caplog):
    out = se.corpus_split_events(["AAA"], _corpus(tmp_path))
    assert out == {}
    assert "zero_size_adjusted_scale" in caplog.text


@pytest.mark.parametrize("bad", [
    {"known_since_coverage": "BBB"},
    {"known_since_coverage": ["BBB"], "coverage_start": "2003-9-10"},
    {"known_since_coverage": ["BBB"], "coverage_start": None},
])
def test_corpus_bad_coverage_fields_raise(tmp_path, bad):
    with pytest.raises(ValueError):
        se.corpus_split_events(["AAA"], _corpus(tmp_path, {**_DOC, **bad}))


def test_only_fixed_risk_runs_fetch(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(se, "corpus_split_events", lambda *a: calls.append(a) or {"X": 1})
    monkeypatch.setattr(se, "polygon_split_events", lambda *a: calls.append(a) or {"Y": 1})
    base = {"data_provider": "parquet", "parquet_data_dir": str(tmp_path)}
    assert se.get_split_events(["X"], {**base, "position_sizing_method": "fixed"}) is None
    assert se.get_split_events(["X"], {**base, "position_sizing_method": "fixed_risk"}) == {"X": 1}
    pol = {"data_provider": "polygon", "position_sizing_method": "fixed_risk"}
    assert se.get_split_events(["Y"], {**pol, "price_adjustment": "total_return"}) == {"Y": 1}
    # Unadjusted Polygon bars are already as-traded; other providers have no source.
    assert se.get_split_events(["Y"], {**pol, "price_adjustment": "none"}) is None
    assert se.get_split_events(["Y"], {"data_provider": "yahoo", "position_sizing_method": "fixed_risk"}) is None
    assert len(calls) == 2


def test_polygon_events_start_at_coverage_and_skip_failures(monkeypatch):
    monkeypatch.setattr(poly, "get_splits", lambda s, c=None, **kw: None if s == "BAD" else [("2020-08-31", 4.0)])
    out = se.polygon_split_events(["AAPL", "BAD"], {})
    assert out == {"AAPL": {"events": [("2020-08-31", 4.0)], "from": se.POLYGON_COVERAGE_START}}


# --- services.polygon_service.get_splits -----------------------------------------

class _Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.exceptions.HTTPError(f"{self.status_code} for url ...?apiKey=SECRET123")

    def json(self):
        return self.body


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    from helpers import caching
    monkeypatch.setattr(caching, "CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("POLYGON_API_KEY", "SECRET123")
    return tmp_path


def test_get_splits_paginates_and_caches(cache_dir, monkeypatch):
    pages = [
        {"results": [{"execution_date": "2014-06-09", "split_from": 1, "split_to": 7}],
         "next_url": "https://api.polygon.io/v3/reference/splits?cursor=2"},
        {"results": [{"execution_date": "2020-08-31", "split_from": 1, "split_to": 4},
                     {"execution_date": "2000-06-21", "split_from": 1, "split_to": 2}]},
    ]
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, dict(params or {})))
        return _Resp(pages[len(calls) - 1])
    monkeypatch.setattr(poly.SESSION, "get", fake_get)
    out = poly.get_splits("AAPL")
    assert out == [("2000-06-21", 2.0), ("2014-06-09", 7.0), ("2020-08-31", 4.0)]
    assert calls[0][1]["ticker"] == "AAPL" and calls[1][0].endswith("cursor=2")
    assert all(c[1].get("apiKey") == "SECRET123" for c in calls)
    # Cached: no second request inside the TTL.
    assert poly.get_splits("AAPL") == out and len(calls) == 2


def test_get_splits_cache_expires(cache_dir, monkeypatch):
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp({"results": []}))
    assert poly.get_splits("ZZZ") == []
    path = poly._splits_cache_path("ZZZ")
    old = time.time() - 25 * 3600
    os.utime(path, (old, old))
    calls = []
    monkeypatch.setattr(poly.SESSION, "get",
                        lambda *a, **k: calls.append(1) or _Resp({"results": []}))
    poly.get_splits("ZZZ")
    assert calls == [1]


def test_get_splits_failure_is_unknown_not_cached_and_redacted(cache_dir, monkeypatch, caplog):
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp({}, status=500))
    assert poly.get_splits("FAIL") is None
    assert not os.path.exists(poly._splits_cache_path("FAIL"))
    assert "SECRET123" not in caplog.text and "apiKey=***" in caplog.text


def test_get_splits_without_a_key_is_unknown(cache_dir, monkeypatch):
    monkeypatch.delenv("POLYGON_API_KEY")
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("no request without a key"))
    assert poly.get_splits("NOKEY") is None


# --- main.py wiring ------------------------------------------------------------------

def test_init_worker_carries_split_events():
    import main
    ev = {"X": {"events": [], "from": None}}
    main.init_worker({}, {}, {}, {"X": None}, split_events_for_worker=ev)
    assert main.split_events_global is ev
    main.init_worker({}, {}, {}, {"X": None})
    assert main.split_events_global is None


def test_get_splits_reads_a_legacy_unguarded_cache_name(cache_dir, monkeypatch):
    # A reserved-name symbol cached under its bare spelling is still a hit
    # (the read goes through resolve_existing, like every read path).
    d = cache_dir / "splits"
    d.mkdir()
    (d / "CON.json").write_text('[["2020-01-02", 0.5]]')
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    assert poly.get_splits("CON") == [("2020-01-02", 0.5)]


def test_get_splits_drops_announced_future_splits(cache_dir, monkeypatch):
    body = {"results": [{"execution_date": "2020-08-31", "split_from": 1, "split_to": 4},
                        {"execution_date": "2999-01-02", "split_from": 10, "split_to": 1}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    assert poly.get_splits("FUT") == [("2020-08-31", 4.0)]


def test_integer_unit_override_also_fetches():
    cfg = {"position_sizing_method": "fixed", "instruments": {"overrides": {"X": {"integer_units": True}}}}
    assert se.needs_split_events(cfg) is True
    # A futures symbol's integer_units override fetches nothing.
    fut = {"position_sizing_method": "fixed",
           "instruments": {"overrides": {"MESM6": {"asset_class": "futures", "integer_units": True}}}}
    assert se.needs_split_events(fut) is False
    # A margined equity override is outside the fix: nothing to fetch for it.
    marg = {"position_sizing_method": "fixed",
            "instruments": {"overrides": {"X": {"asset_class": "equity", "margin_mode": "initial_margin",
                                                "integer_units": True}}}}
    assert se.needs_split_events(marg) is False
    assert se.needs_split_events({"position_sizing_method": "fixed"}) is False


def test_polygon_needs_an_explicit_total_return():
    # Same default as polygon_service: a missing price_adjustment is unadjusted bars.
    assert se.get_split_events(["Y"], {"data_provider": "polygon", "position_sizing_method": "fixed_risk"}) is None


class _Clock:
    def __init__(self, iso):
        import datetime as _dt
        self._now = _dt.datetime.fromisoformat(iso)

    def __call__(self, tz=None):
        # tz=None: local wall time, as datetime.now() and fromtimestamp() use.
        return self._now.astimezone(tz) if tz is not None else self._now.astimezone().replace(tzinfo=None)


def test_future_filter_uses_the_exchange_date_and_applies_on_every_read(cache_dir, monkeypatch):
    import datetime as _dt
    body = {"results": [{"execution_date": "2026-12-04", "split_from": 10, "split_to": 1}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))

    class Fake(_dt.datetime):
        clock = None

        @classmethod
        def now(cls, tz=None):
            return cls.clock(tz)
    monkeypatch.setattr(poly, "datetime", Fake)
    # 23:30 ET on 12-03 (04:30 UTC on 12-04): not executed yet on the exchange.
    Fake.clock = _Clock("2026-12-04T04:30:00+00:00")
    assert poly.get_splits("ZZ") == []
    # The cache file was written "then" (9.5h before the next read: fresh).
    t0 = _dt.datetime.fromisoformat("2026-12-04T04:30:00+00:00").timestamp()
    os.utime(poly._splits_cache_path("ZZ"), (t0, t0))
    # A cached read before it executes is filtered too (the file keeps it).
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    assert poly.get_splits("ZZ") == []
    # Next morning, same (fresh) cache: it has executed -- returned on read.
    Fake.clock = _Clock("2026-12-04T14:00:00+00:00")
    assert poly.get_splits("ZZ") == [("2026-12-04", 0.1)]
    # A fresh fetch ON the execution day includes it (executed today).
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    assert poly.get_splits("YY") == [("2026-12-04", 0.1)]


def test_verified_from_is_the_usable_start(tmp_path):
    doc = {**_DOC, "verified_from": {"AAA": "2004-02-27", "BBB": "2003-09-30", "WB-200812": "1990-01-31"}}
    out = se.corpus_split_events(["AAA", "BBB", "WB-200812"], _corpus(tmp_path, doc))
    assert out["AAA"]["from"] == "2004-02-27"
    assert out["BBB"]["from"] == "2003-09-30"          # later than coverage_start
    assert out["WB-200812"]["from"] == "1990-01-31"


def test_bad_verified_from_raises(tmp_path):
    with pytest.raises(ValueError):
        se.corpus_split_events(["AAA"], _corpus(tmp_path, {**_DOC, "verified_from": {"AAA": "2004-2-27"}}))
    with pytest.raises(ValueError):
        se.corpus_split_events(["AAA"], _corpus(tmp_path, {**_DOC, "verified_from": ["AAA"]}))


def test_direct_stems_skip_the_parquet_resolver(tmp_path, monkeypatch):
    # One listing per run: a symbol that is a corpus stem never calls the
    # resolver (which lists the corpus and can warn per call); another
    # spelling still resolves through it.
    import services.parquet_service as pq
    d = _corpus(tmp_path, {**_DOC, "known": ["AAA", "BRK.B"]}, stems=("AAA", "BRK.B"))
    calls = []
    real = pq._find_parquet
    monkeypatch.setattr(pq, "_find_parquet", lambda s, dd: calls.append(s) or real(s, dd))
    out = se.corpus_split_events(["AAA", "aaa", "BRK-B"], d)
    assert calls == ["BRK-B"]
    assert set(out) == {"AAA", "aaa", "BRK-B"}


# --- the split stamp: each file's own basis must match _splits.json (data #66) ---

def _st(sid, ex, ratio, n=None, cum=None, events=None):
    if ex is None:
        return {"security": sid, "ex": None, "ratio": ratio, "n": 0 if n is None else n,
                "cum": 1.0 if cum is None else cum, "sig": se.event_signature(events or [])}
    return {"security": sid, "ex": ex, "ratio": ratio, "n": 1 if n is None else n,
            "cum": ratio if cum is None else cum,
            "sig": se.event_signature(events if events is not None else [(ex, ratio)])}


def test_matching_stamps_use_the_file(tmp_path, caplog):
    out = se.corpus_split_events(["AAA", "BBB", "WB-200812"], _corpus(tmp_path, _DOC))
    assert out["AAA"]["events"] == [("2025-01-02", 0.1)]
    assert out["BBB"]["events"] == [("2014-06-09", 7.0)]
    assert out["WB-200812"]["events"] == []                 # never split: the no-split stamp
    assert "not on the split basis" not in caplog.text


def test_a_stamp_behind_falls_back_for_that_security_only(tmp_path, caplog):
    # A partial sync: AAA's parquet is the old one, re-based only to an earlier
    # split; the file lists a newer one. BBB is current and still used.
    # (Same ratio as the file's latest, on an earlier day: the ex-date decides.)
    d = _corpus(tmp_path, _DOC, stamps={"AAA": _st("AAA", "2019-03-01", 0.1)})
    out = se.corpus_split_events(["AAA", "BBB"], d)
    assert "AAA" not in out and out["BBB"]["events"] == [("2014-06-09", 7.0)]
    assert "stamp behind" in caplog.text and "zero_size_adjusted_scale" in caplog.text


def test_a_stamp_ahead_falls_back(tmp_path, caplog):
    # Today's parquet (re-based for a split today) with yesterday's file.
    d = _corpus(tmp_path, _DOC, stamps={"AAA": _st("AAA", "2026-12-03", 2.0)})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "stamp ahead" in caplog.text


@pytest.mark.parametrize("stamp", [
    _st("WB-200812", None, 2.0),
    _st("WB-200812", None, True),
    _st("WB-200812", None, 1.0, n=1),
    _st("WB-200812", None, 1.0, cum=2.0),
    {**_st("WB-200812", None, 1.0), "sig": None},
    {**_st("WB-200812", None, 1.0), "sig": "0" * 32},             # well-formed, wrong
    {"security": "WB-200812", "ex": None, "ratio": 1.0},             # no n / cum
    {"security": "WB-200812", "ex": None},
])
def test_a_malformed_no_split_stamp_falls_back(tmp_path, stamp):
    d = _corpus(tmp_path, _DOC, stamps={"WB-200812": stamp})
    assert "WB-200812" not in se.corpus_split_events(["WB-200812"], d)


def test_a_stamp_on_a_security_the_file_says_never_split_falls_back(tmp_path, caplog):
    d = _corpus(tmp_path, _DOC, stamps={"WB-200812": _st("WB-200812", "2026-12-03", 0.1)})
    assert "WB-200812" not in se.corpus_split_events(["WB-200812"], d)
    assert "does not list" in caplog.text


def test_weekend_build_pair_is_caught_both_ways(tmp_path):
    # Sunday's and Monday's builds share SPY's last bar (Friday); only Monday's
    # re-bases a Monday split. The stamp tells them apart either way.
    monday = {**_DOC, "through": "2026-12-07", "files": {**_DOC["files"], "AAA": {"events": [
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1},
        {"ex": "2026-12-07", "split_from": 1, "split_to": 2}]}}}
    # Monday's file over Sunday's parquet (stamped to the 2025 split): AAA falls back.
    for sub in ("a", "b", "c"):
        (tmp_path / sub).mkdir()
    d = _corpus(tmp_path / "a", monday, stamps={"AAA": _st("AAA", "2025-01-02", 0.1)})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    # Sunday's file over Monday's parquet (stamped to the Monday split): AAA falls back.
    d = _corpus(tmp_path / "b", _DOC, stamps={"AAA": _st("AAA", "2026-12-07", 2.0)})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    # The matching pair is used.
    out = se.corpus_split_events(["AAA"], _corpus(tmp_path / "c", monday))
    assert out["AAA"]["events"] == [("2025-01-02", 0.1), ("2026-12-07", 2.0)]


def test_no_stamp_falls_back(tmp_path, caplog):
    # A file written before stamps existed, or by a writer that changed its
    # basis without proof: unknown, even for a security the file says never
    # split (data #66 QA session 1).
    d = _corpus(tmp_path, _DOC, stamps={"AAA": None, "WB-200812": None})
    out = se.corpus_split_events(["AAA", "BBB", "WB-200812"], d)
    assert set(out) == {"BBB"}
    assert "no split stamp" in caplog.text


def test_a_no_split_stamp_with_events_falls_back(tmp_path, caplog):
    d = _corpus(tmp_path, _DOC, stamps={"AAA": _st("AAA", None, 1.0)})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "no split recorded" in caplog.text


@pytest.mark.parametrize("stamp", [
    _st("BBB", "2025-01-02", 0.1),            # another security's stamp
    {"ex": "2025-01-02", "ratio": 0.1},        # no security
    _st("AAA", "2025-01-02", "0.1"),           # ratio not a number
    _st("AAA", "2025-01-02", True),
    _st("AAA", 20250102, 0.1),                 # ex not a string
    _st("AAA", None, 0.1),                     # no-split stamp must have ratio 1
    _st("AAA", "2025-01-02", 0.2),             # same day, different ratio
])
def test_a_stamp_that_does_not_describe_this_file_falls_back(tmp_path, stamp):
    d = _corpus(tmp_path, _DOC, stamps={"AAA": stamp})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)


def test_same_day_splits_are_one_stamp(tmp_path):
    doc = {**_DOC, "files": {**_DOC["files"], "AAA": {"events": [
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1},
        {"ex": "2025-01-02", "split_from": 1, "split_to": 3}]}}}
    out = se.corpus_split_events(["AAA"], _corpus(tmp_path, doc))
    assert len(out["AAA"]["events"]) == 2
    d = _corpus(tmp_path, doc, stamps={"AAA": _st("AAA", "2025-01-02", 0.1)})   # one of the two
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    d = _corpus(tmp_path, doc, stamps={"AAA": _st("AAA", "2025-01-02", 3.0)})   # the other
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert se.latest_split([("2025-01-02", 0.1), ("2025-01-02", 3.0), ("2020-01-02", 2.0)]) == \
        ("2025-01-02", pytest.approx(0.3))


def test_a_boolean_ratio_is_not_a_number():
    # JSON true is not a ratio, even against a 1:1 event.
    st = _st("AAA", "2025-01-02", True)
    assert se.stamp_mismatch("AAA", [("2025-01-02", 1.0)], st) is not None
    assert se.stamp_mismatch("AAA", [("2025-01-02", 1.0)], _st("AAA", "2025-01-02", 1)) is None


def test_a_garbled_or_unreadable_stamp_is_none(tmp_path):
    import pyarrow.parquet as pq
    path = tmp_path / "X.parquet"
    _bars(path, ["2024-01-02"])
    t = pq.read_table(path)
    for raw in (b"not json", b"[1]"):
        pq.write_table(t.replace_schema_metadata({**t.schema.metadata, se.STAMP_KEY: raw}), path)
        assert se.read_split_stamp(str(path)) is None
    (tmp_path / "Y.parquet").write_bytes(b"not a parquet")
    assert se.read_split_stamp(str(tmp_path / "Y.parquet")) is None
    assert se.read_split_stamp(str(tmp_path / "missing.parquet")) is None


def test_a_mismatched_stamp_counts_refusals_as_zero_size_adjusted_scale(tmp_path):
    # Fallback for that security is a consulted source with no history: a
    # 27,000 adjusted bar is refused on the adjusted floor and counted.
    from test_asof_whole_shares_509 import _diag, _flat, _run
    doc = {**_DOC, "known": ["REV", "OK"], "known_since_coverage": [],
           "files": {"REV": {"events": [{"ex": "2025-01-02", "split_from": 900, "split_to": 1}]}}}
    d = _corpus(tmp_path, doc, stems=("REV", "OK"), stamps={"REV": None})
    events = se.corpus_split_events(["OK", "REV"], d)
    assert set(events) == {"OK"}
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]}, split_events=events)
    assert [t["Symbol"] for t in res["trade_log"]] == ["OK"]
    assert _diag(res, "zero_size_adjusted_scale") == 1
    # Stamped: REV is sized on its as-traded scale.
    _set_stamp(tmp_path / "REV.parquet", _st("REV", "2025-01-02", 1 / 900))
    events = se.corpus_split_events(["OK", "REV"], d)
    res = _run({"OK": _flat(50.0), "REV": _flat(27_000.0)},
               {"OK": [1, 0, 0, 0, 0, 0], "REV": [1, 0, 0, 0, 0, 0]}, split_events=events)
    assert sorted(t["Symbol"] for t in res["trade_log"]) == ["OK", "REV"]


def test_corpus_last_session_is_not_a_gate(tmp_path):
    # Any SPY date, or none: the per-file stamps decide.
    out = se.corpus_split_events(["AAA"], _corpus(tmp_path, {**_DOC, "corpus_last_session": "1999-01-04"},
                                                  spy_days=None))
    assert out["AAA"]["events"] == [("2025-01-02", 0.1)]


def test_538_reader_accepts_the_new_envelope(tmp_path):
    # #538's load_corpus_splits (the universe screen) ignores unknown keys.
    from helpers.rule_based_universe import load_corpus_splits
    events, known = load_corpus_splits(_corpus(tmp_path, _DOC))
    assert events["AAA"] == [("2025-01-02", 0.1)]
    assert known == frozenset({"AAA", "WB-200812"})


# --- Polygon: the split history stops at the loaded prices' basis (Codex QA r2) ---

class _PriceResp:
    def __init__(self, body):
        self.content, self.status_code = __import__("orjson").dumps(body), 200

    def raise_for_status(self):
        pass


_BAR = {"t": 1704153600000, "o": 10.0, "h": 10.0, "l": 10.0, "c": 10.0, "v": 1.0}   # 2024-01-02


@pytest.fixture
def basis(monkeypatch):
    monkeypatch.setattr(poly, "_PRICE_BASIS_DAY", {})
    return poly._PRICE_BASIS_DAY


def test_polygon_events_stop_at_the_price_basis(monkeypatch, basis):
    # Prices fetched yesterday evening (basis 2026-12-02) are not rebased for
    # today's 1:10 reverse split; the split list fetched today has it. It is
    # left out, so the share scale matches the prices actually loaded.
    seen = []

    def fake(s, c=None, fresh_since=None):
        seen.append(fresh_since)
        return [("2020-08-31", 4.0), ("2026-12-03", 0.1)]
    monkeypatch.setattr(poly, "get_splits", fake)
    basis["R"] = "2026-12-02"
    out = se.polygon_split_events(["R"], {})
    assert out["R"]["events"] == [("2020-08-31", 4.0)]
    assert seen == ["2026-12-02"]
    # Prices fetched today (after the split executed): the split applies.
    basis["R"] = "2026-12-03"
    assert se.polygon_split_events(["R"], {})["R"]["events"] == [("2020-08-31", 4.0), ("2026-12-03", 0.1)]
    # No prices loaded through get_price_data: the history's own cutoff only.
    basis.clear()
    assert se.polygon_split_events(["R"], {})["R"]["events"] == [("2020-08-31", 4.0), ("2026-12-03", 0.1)]
    assert seen[-1] is None


def test_get_splits_refetches_a_list_older_than_the_prices(cache_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: calls.append(1) or _Resp({"results": []}))
    poly.get_splits("OLD")
    assert calls == [1]
    poly.get_splits("OLD", fresh_since="2000-01-01")          # cached today: a hit
    assert calls == [1]
    poly.get_splits("OLD", fresh_since="2999-01-01")          # prices newer than the list
    assert calls == [1, 1]


def _price_cfg(adj="total_return"):
    return {"timeframe": "D", "timeframe_multiplier": 1, "price_adjustment": adj}


def test_get_price_data_records_the_basis_of_a_cache_hit(cache_dir, monkeypatch, basis):
    # A cache written 20h ago: the basis is the New York date of that write.
    from helpers import caching
    df = pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1.0]},
                      index=pd.DatetimeIndex(["2024-01-02"], tz="UTC", name="Datetime"))
    old = time.time() - 20 * 3600
    for key in ("tr", "raw"):
        caching.set_cached_data(df, "AAA", "2024-01-01", "2024-01-10", "day", 1, key)
        os.utime(os.path.join(str(cache_dir), f"AAA_2024-01-01_2024-01-10_day_1_{key}.parquet"), (old, old))
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    poly.get_price_data("AAA", "2024-01-01", "2024-01-10", _price_cfg())
    assert poly.price_basis_day("AAA") == poly._ny_day(old)
    # Unadjusted bars are as-traded: nothing to match.
    basis.clear()
    poly.get_price_data("AAA", "2024-01-01", "2024-01-10", _price_cfg("none"))
    assert poly.price_basis_day("AAA") is None


def test_get_price_data_records_the_basis_of_a_fetch(cache_dir, monkeypatch, basis):
    monkeypatch.setattr(poly.SESSION, "get",
                        lambda *a, **k: _PriceResp({"status": "OK", "results": [_BAR]}))
    before = poly._ny_day(time.time())
    poly.get_price_data("BBB", "2024-01-01", "2024-01-10", _price_cfg())
    assert poly.price_basis_day("BBB") in (before, poly._ny_day(time.time()))



# --- malformed files, a file replaced mid-read ---

@pytest.mark.parametrize("body", ["5", "null", "[]", '"x"'])
def test_a_non_object_file_is_a_value_error(tmp_path, body):
    d = _corpus(tmp_path)
    (tmp_path / "_splits.json").write_text(body)
    with pytest.raises(ValueError):
        se.corpus_split_events(["AAA"], d)


def test_a_file_replaced_while_it_is_read_is_refused(tmp_path, monkeypatch, caplog):
    from helpers import rule_based_universe as rbu
    d = _corpus(tmp_path, _DOC)
    real = rbu.load_corpus_splits

    def replaced_after_the_check(data_dir):
        out = real(data_dir)
        (tmp_path / "_splits.json").write_text(json.dumps({**_DOC, "through": "2026-12-04"}) + " ")
        return out
    monkeypatch.setattr(rbu, "load_corpus_splits", replaced_after_the_check)
    assert se.corpus_split_events(["AAA"], d) == {}
    assert "changed while it was being read" in caplog.text


def test_the_price_basis_day_is_the_new_york_date():
    # 03:00 UTC on 2024-01-02 is still 2024-01-01 at the exchange.
    epoch = pd.Timestamp("2024-01-02 03:00", tz="UTC").timestamp()
    assert poly._ny_day(epoch) == "2024-01-01"
    assert poly._ny_day(pd.Timestamp("2024-01-02 15:00", tz="UTC").timestamp()) == "2024-01-02"


# --- QA session 14: the stamp the bars were loaded with; resolver names; Polygon attrs ---

def test_the_stamp_is_the_one_the_bars_were_loaded_with(tmp_path, monkeypatch, caplog):
    # A sync between the load and the check rewrites AAA (re-based bars, a new
    # stamp) and _splits.json to match each other: the bars in memory are the
    # OLD ones, so the new file must not vouch for them.
    from services import parquet_service as ps
    monkeypatch.setattr(ps, "_LOADED_SPLIT_STAMPS", {})
    d = _corpus(tmp_path, _DOC)
    cfg = {"parquet_data_dir": d}
    assert ps.get_price_data("AAA", "2024-01-01", "2024-01-31", cfg) is not None
    assert se.corpus_split_events(["AAA"], d)["AAA"]["events"] == [("2025-01-02", 0.1)]
    newer = {**_DOC, "through": "2026-12-05", "files": {**_DOC["files"], "AAA": {"events": [
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1},
        {"ex": "2026-12-04", "split_from": 1, "split_to": 2}]}}}
    (tmp_path / "_splits.json").write_text(json.dumps(newer))
    _set_stamp(tmp_path / "AAA.parquet", _st("AAA", "2026-12-04", 2.0, n=2, cum=0.2,
                                             events=[("2025-01-02", 0.1), ("2026-12-04", 2.0)]))
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "stamp behind" in caplog.text
    # Reloaded: the bars are now the new ones, and so is the stamp.
    ps.get_price_data("AAA", "2024-01-01", "2024-01-31", cfg)
    assert len(se.corpus_split_events(["AAA"], d)["AAA"]["events"]) == 2


def test_a_file_that_changed_while_loading_falls_back(tmp_path, monkeypatch, caplog):
    from services import parquet_service as ps
    monkeypatch.setattr(ps, "_LOADED_SPLIT_STAMPS", {})
    d = _corpus(tmp_path, _DOC)
    path = os.path.join(d, "AAA.parquet")
    before = os.stat(path)
    _set_stamp(tmp_path / "AAA.parquet", _st("AAA", "2025-01-02", 0.1))   # rewritten mid-load
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
    ps._note_loaded_split_stamp(path, before)
    assert ps.loaded_split_stamp(path) == (True, ps.CHANGED_WHILE_LOADED)
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "changed while its bars were being loaded" in caplog.text


@pytest.mark.parametrize("stem, sym", [("BRK.B", "BRK-B"), ("ALTR-201512", "ALTR")])
def test_a_resolved_symbol_reads_its_own_files_stamp(tmp_path, stem, sym):
    doc = {**_DOC, "known": [stem], "known_since_coverage": [],
           "files": {stem: {"events": [{"ex": "2014-06-09", "split_from": 1, "split_to": 2}]}}}
    d = _corpus(tmp_path, doc, stems=(stem,))
    assert se.corpus_split_events([sym], d)[sym]["events"] == [("2014-06-09", 2.0)]
    _set_stamp(tmp_path / f"{stem}.parquet", None)
    assert sym not in se.corpus_split_events([sym], d)


def test_a_stamp_for_a_split_after_through_falls_back(tmp_path):
    # The reader drops events after `through`; a stamp for one is "ahead".
    doc = {**_DOC, "files": {**_DOC["files"], "AAA": {"events": [
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1},
        {"ex": "2026-12-05", "split_from": 1, "split_to": 2}]}}}
    d = _corpus(tmp_path, doc)                 # auto-stamped with the 2026-12-05 split
    assert "AAA" not in se.corpus_split_events(["AAA"], d)


def test_an_index_cache_hit_records_no_basis_and_attrs_are_not_kept(cache_dir, monkeypatch, basis):
    from helpers import caching
    df = pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1.0]},
                      index=pd.DatetimeIndex(["2024-01-02"], tz="UTC", name="Datetime"))
    for sym, key in (("I:VIX", "raw"), ("AAA", "tr")):  # indices are never adjusted
        caching.set_cached_data(df, sym, "2024-01-01", "2024-01-10", "day", 1, key)
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    poly.get_price_data("I:VIX", "2024-01-01", "2024-01-10", _price_cfg())
    assert poly.price_basis_day("I:VIX") is None
    out = poly.get_price_data("AAA", "2024-01-01", "2024-01-10", _price_cfg())
    assert poly.price_basis_day("AAA") is not None
    assert "cache_mtime" not in out.attrs



def test_a_lowercase_symbol_uses_the_stamp_its_bars_were_loaded_with(tmp_path, monkeypatch, caplog):
    # QA session 15: on a case-insensitive filesystem the loader may open
    # aaa.parquet while the reader lists AAA.parquet; one key for both.
    from services import parquet_service as ps
    monkeypatch.setattr(ps, "_LOADED_SPLIT_STAMPS", {})
    d = _corpus(tmp_path, _DOC)
    ps._note_loaded_split_stamp(os.path.join(d, "aaa.parquet") if os.path.exists(os.path.join(d, "aaa.parquet"))
                                else os.path.join(d, "AAA.parquet"), os.stat(os.path.join(d, "AAA.parquet")))
    assert ps.loaded_split_stamp(os.path.join(d, "AAA.parquet"))[0]
    assert ps.loaded_split_stamp(os.path.join(d, "aaa.parquet"))[0]
    assert ps._stamp_key(os.path.join(d, "aaa.parquet")) == ps._stamp_key(os.path.join(d, "AAA.parquet"))
    # A sync after the load: a newer stamp and file. The loaded stamp decides.
    newer = {**_DOC, "through": "2026-12-05", "files": {**_DOC["files"], "AAA": {"events": [
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1},
        {"ex": "2026-12-04", "split_from": 1, "split_to": 2}]}}}
    (tmp_path / "_splits.json").write_text(json.dumps(newer))
    _set_stamp(tmp_path / "AAA.parquet", _st("AAA", "2026-12-04", 2.0))
    assert "aaa" not in se.corpus_split_events(["aaa"], d)
    assert "stamp behind" in caplog.text



def test_an_earlier_split_listed_later_falls_back(tmp_path, caplog):
    # data #66 QA session 2: Polygon back-lists a split before the latest one.
    # The latest ex and ratio are the same; the count and product are not.
    doc = {**_DOC, "known_since_coverage": [], "known": ["AAA"], "files": {"AAA": {"events": [
        {"ex": "2014-06-09", "split_from": 1, "split_to": 7},
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1}]}}}
    d = _corpus(tmp_path, doc, stamps={"AAA": _st("AAA", "2025-01-02", 0.1)})   # stamped before 2014 was listed
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "stamp different" in caplog.text
    _set_stamp(tmp_path / "AAA.parquet", _st("AAA", "2025-01-02", 0.1, n=2, cum=0.7,
                                             events=[("2014-06-09", 7.0), ("2025-01-02", 0.1)]))
    assert se.corpus_split_events(["AAA"], d)["AAA"]["events"] == [("2014-06-09", 7.0), ("2025-01-02", 0.1)]
    # A revised earlier ratio (same count): the product differs.
    caplog.clear()
    _set_stamp(tmp_path / "AAA.parquet", _st("AAA", "2025-01-02", 0.1, n=2, cum=0.3,
                                             events=[("2014-06-09", 7.0), ("2025-01-02", 0.1)]))
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "product 0.3" in caplog.text


@pytest.mark.parametrize("bad", [{"n": True}, {"n": 1.0}, {"cum": "0.1"}, {"cum": None}, {"n": None}])
def test_a_stamp_with_a_bad_count_or_product_falls_back(tmp_path, bad):
    d = _corpus(tmp_path, _DOC, stamps={"AAA": {**_st("AAA", "2025-01-02", 0.1), **bad}})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)


@pytest.mark.parametrize("stamp", [
    _st("AAA", "2025-01-02", 0.2, n=2, cum=0.7, events=[("2014-06-09", 7.0), ("2025-01-02", 0.1)]),  # latest ratio
    _st("AAA", "2025-01-02", 0.1, n=3, cum=0.7, events=[("2014-06-09", 7.0), ("2025-01-02", 0.1)]),  # count
    _st("AAA", "2025-01-02", 0.1, n=2, cum=0.7, events=[("2014-06-10", 7.0), ("2025-01-02", 0.1)]),  # sig only
])
def test_each_stamp_field_is_checked_on_its_own(tmp_path, stamp):
    doc = {**_DOC, "known_since_coverage": [], "known": ["AAA"], "files": {"AAA": {"events": [
        {"ex": "2014-06-09", "split_from": 1, "split_to": 7},
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1}]}}}
    d = _corpus(tmp_path, doc, stamps={"AAA": stamp})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)



def test_an_earlier_split_moved_to_another_day_falls_back(tmp_path, caplog):
    # Codex QA round 3 on data #66: same ratio, same count, same product,
    # different ex-date of an earlier split: only the signature differs.
    doc = {**_DOC, "known_since_coverage": [], "known": ["AAA"], "files": {"AAA": {"events": [
        {"ex": "2014-06-09", "split_from": 1, "split_to": 7},
        {"ex": "2025-01-02", "split_from": 10, "split_to": 1}]}}}
    d = _corpus(tmp_path, doc, stamps={"AAA": _st("AAA", "2025-01-02", 0.1, n=2, cum=0.7,
                                                  events=[("2014-06-02", 7.0), ("2025-01-02", 0.1)])})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "different split list" in caplog.text


def test_event_signature_matches_the_data_repo():
    # The writer's split_stamp.event_signature, inlined (fixed vectors).
    import hashlib
    evs = [("2024-06-03", 0.1), ("2020-01-02", 2.0), ("2024-06-03", 3.0)]
    text = "|".join(f"{e}:{r:.12g}" for e, r in sorted(evs))
    assert se.event_signature(evs) == hashlib.sha256(text.encode()).hexdigest()[:32]
    assert se.event_signature(evs) == se.event_signature(evs[::-1])
    assert se.event_signature([("2020-01-02", 1 / 10)]) == se.event_signature([("2020-01-02", 0.1)])
    assert se.event_signature([]) == hashlib.sha256(b"").hexdigest()[:32]
    third = [("2021-03-01", 1 / 3)]                     # 12 significant digits, not fewer
    assert se.event_signature(third) == hashlib.sha256(b"2021-03-01:0.333333333333").hexdigest()[:32]


def test_the_stamps_security_must_match_the_listed_stem_exactly(tmp_path):
    # Case-sensitive filesystems can hold aaa.parquet and AAA.parquet as two
    # securities; the writer stamps the stem verbatim.
    d = _corpus(tmp_path, _DOC, stamps={"AAA": {**_st("AAA", "2025-01-02", 0.1), "security": "aaa"}})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert se.stamp_mismatch("AAA", [("2025-01-02", 0.1)], _st("aaa", "2025-01-02", 0.1)) is None   # no stem: case-insensitive
    assert se.stamp_mismatch("AAA", [("2025-01-02", 0.1)], _st("aaa", "2025-01-02", 0.1), stem="AAA") is not None



def test_a_non_string_signature_is_malformed(tmp_path, caplog):
    d = _corpus(tmp_path, _DOC, stamps={"AAA": {**_st("AAA", "2025-01-02", 0.1), "sig": 123}})
    assert "AAA" not in se.corpus_split_events(["AAA"], d)
    assert "not this security's" in caplog.text



def test_a_lowercase_resolved_symbol_is_checked_against_the_listed_stem(tmp_path):
    # QA session 17: on a case-insensitive filesystem the resolver hands back
    # brk.b.parquet for "brk-b"; the stamp says "BRK.B" (the listed stem).
    (tmp_path / "probe").write_text("")
    if not os.path.exists(str(tmp_path / "PROBE")):
        pytest.skip("case-sensitive filesystem: brk-b does not resolve to BRK.B")
    (tmp_path / "probe").unlink()
    doc = {**_DOC, "known": ["BRK.B"], "known_since_coverage": [],
           "files": {"BRK.B": {"events": [{"ex": "2010-01-21", "split_from": 1, "split_to": 50}]}}}
    d = _corpus(tmp_path, doc, stems=("BRK.B",))
    assert se.corpus_split_events(["brk-b"], d)["brk-b"]["events"] == [("2010-01-21", 50.0)]


# --- QA session 18 -------------------------------------------------------------

def test_get_splits_counts_a_repeated_split_once(cache_dir, monkeypatch):
    # Polygon repeats some splits; applied twice, a 1:10 became 1:100.
    body = {"results": [{"execution_date": "2020-05-04", "split_from": 10, "split_to": 1},
                        {"execution_date": "2020-05-04", "split_from": 10, "split_to": 1},
                        {"execution_date": "2014-06-09", "split_from": 1, "split_to": 7}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    assert poly.get_splits("DUP") == [("2014-06-09", 7.0), ("2020-05-04", 0.1)]


def test_get_splits_with_two_ratios_on_one_day_is_unknown(cache_dir, monkeypatch, caplog):
    body = {"results": [{"execution_date": "2020-05-04", "split_from": 10, "split_to": 1},
                        {"execution_date": "2020-05-04", "split_from": 1, "split_to": 2}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    assert poly.get_splits("CONF") is None
    assert "different ratios on one day" in caplog.text
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    assert poly.get_splits("CONF") is None                            # the cached list is checked too


def test_a_cached_list_with_repeats_is_deduplicated_on_read(cache_dir, monkeypatch):
    d = cache_dir / "splits"
    d.mkdir()
    (d / "OLD.json").write_text('[["2020-05-04", 0.1], ["2020-05-04", 0.1]]')
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    assert poly.get_splits("OLD") == [("2020-05-04", 0.1)]


@pytest.mark.parametrize("tf, mult", [("W", 1), ("M", 1), ("w", 1), ("D", 2), ("D", "5"), ("H", 9), ("H", 24),
                                      ("MIN", 481), ("MIN", 1440)])
def test_multi_session_runs_use_no_split_source(tf, mult, monkeypatch):
    monkeypatch.setattr(se, "polygon_split_events", lambda *a: pytest.fail("no lookup on a multi-session bar"))
    cfg = {"data_provider": "polygon", "price_adjustment": "total_return",
           "position_sizing_method": "fixed_risk", "timeframe": tf, "timeframe_multiplier": mult}
    assert se.get_split_events(["X"], cfg) is None


@pytest.mark.parametrize("tf, mult", [("D", 1), ("D", None), ("H", 4), ("H", 8), ("MIN", 5), ("MIN", 480)])
def test_single_session_bars_still_use_the_history(tf, mult):
    assert se.is_multi_session({"timeframe": tf, "timeframe_multiplier": mult}) is False


def test_an_integer_unit_override_looks_up_only_its_symbols(monkeypatch):
    seen = []
    monkeypatch.setattr(se, "polygon_split_events", lambda syms, c: seen.append(list(syms)) or {})
    cfg = {"data_provider": "polygon", "price_adjustment": "total_return", "position_sizing_method": "fixed",
           "instruments": {"overrides": {"REV": {"integer_units": True}}}}
    se.get_split_events(["AAA", "REV", "ZZZ"], cfg)
    assert seen == [["REV"]]
    seen.clear()
    se.get_split_events(["AAA", "REV"], {**cfg, "position_sizing_method": "fixed_risk"})
    assert seen == [["AAA", "REV"]]                                   # fixed_risk floors every symbol



def test_a_conflict_on_an_announced_split_keeps_the_executed_history(cache_dir, monkeypatch):
    # QA session 19: an announcement listed at two ratios is in no stored
    # price; the executed history stays usable.
    body = {"results": [{"execution_date": "2014-06-09", "split_from": 1, "split_to": 7},
                        {"execution_date": "2999-01-05", "split_from": 10, "split_to": 1},
                        {"execution_date": "2999-01-05", "split_from": 20, "split_to": 1}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    assert poly.get_splits("ANN") == [("2014-06-09", 7.0)]
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: pytest.fail("cache hit expected"))
    assert poly.get_splits("ANN") == [("2014-06-09", 7.0)]           # and from the cache



def test_a_conflict_after_the_price_basis_keeps_the_history(cache_dir, monkeypatch, basis):
    # QA session 20: prices fetched yesterday; today's split, listed at two
    # ratios, is in no stored price, so the 2014 history stays usable.
    import datetime as _dt
    from zoneinfo import ZoneInfo
    today = _dt.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    body = {"results": [{"execution_date": "2014-06-09", "split_from": 1, "split_to": 7},
                        {"execution_date": today, "split_from": 10, "split_to": 1},
                        {"execution_date": today, "split_from": 20, "split_to": 1}]}
    monkeypatch.setattr(poly.SESSION, "get", lambda *a, **k: _Resp(body))
    basis["XYZ"] = "2000-01-03" if today <= "2014-06-09" else (pd.Timestamp(today) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    assert se.polygon_split_events(["XYZ"], {})["XYZ"]["events"] == [("2014-06-09", 7.0)]
    # With prices fetched today, the conflict is in them: unknown.
    basis.clear()
    (cache_dir / "splits").mkdir(exist_ok=True)
    for f in (cache_dir / "splits").iterdir():
        f.unlink()
    assert se.polygon_split_events(["XYZ"], {}) == {}



def test_known_since_coverage_is_gated_even_without_a_known_key(tmp_path):
    # QA session 22: with no `known` key every other security counts as
    # known, but one in known_since_coverage still waits for coverage_start.
    doc = {k: v for k, v in _DOC.items() if k != "known"}
    out = se.corpus_split_events(["BBB", "CCC"], _corpus(tmp_path, doc))
    assert out["BBB"]["from"] == "2003-09-10"
    assert out["CCC"]["from"] is None


def test_fixed_risk_looks_up_only_cash_equities(monkeypatch):
    seen = []
    monkeypatch.setattr(se, "polygon_split_events", lambda syms, c: seen.append(list(syms)) or {})
    cfg = {"data_provider": "polygon", "price_adjustment": "total_return", "position_sizing_method": "fixed_risk",
           "instruments": {"overrides": {"MYFUT": {"asset_class": "future"},
                                         "MARG": {"asset_class": "equity", "margin_mode": "initial_margin"}}}}
    se.get_split_events(["ESM6", "MYFUT", "MARG", "AAPL"], cfg)
    assert seen == [["AAPL"]]
