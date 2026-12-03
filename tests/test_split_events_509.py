# tests/test_split_events_509.py
"""Where #509's split history comes from: the corpus ``_splits.json`` (parquet
runs) or Polygon's split reference (Polygon runs, cached). No network."""
import json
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


def _corpus(tmp_path, doc=None, stems=("AAA", "BBB", "CCC", "WB-200812")):
    for stem in stems:
        pd.DataFrame({"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1.0]},
                     index=pd.DatetimeIndex(["2024-01-02"], tz="UTC")).to_parquet(
            tmp_path / f"{stem}.parquet")
    if doc is not None:
        (tmp_path / "_splits.json").write_text(json.dumps(doc))
    return str(tmp_path)


_DOC = {
    "version": 1, "through": "2026-12-03",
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
    monkeypatch.setattr(poly, "get_splits", lambda s, c=None: None if s == "BAD" else [("2020-08-31", 4.0)])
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
