"""Offline Databento client for end-to-end tests (#609). Makes no network calls.

``install()`` swaps ``services.databento_service._get_client`` for a fake whose
``timeseries.get_range`` returns GENUINE DBN bytes (deterministic random-walk
bars, 1e-9 fixed-point prices), decoded by the real ``DBNStore``. So a full
``main.main()`` run exercises the real decode path, the request/cost/clamp
logic and the engine, without spending anything.

Every API call is appended as one JSON line to ``$DATABENTO_FAKE_LOG``, so the
test can assert on what the engine actually asked Databento for.
"""

from __future__ import annotations

import json
import os
import zlib

import numpy as np
import pandas as pd

# Real first days per dataset (live metadata, 2026-12-15). EQUS.SUMMARY's start
# is what makes the provider clamp early start dates in a real run.
AVAILABLE_START = {
    "EQUS.SUMMARY": "2024-07-02T00:00:00.000000000Z",
    "XNAS.ITCH": "2018-05-01T00:00:00.000000000Z",
    "GLBX.MDP3": "2010-06-06T00:00:00.000000000Z",
}
# Like the real API: published through today (00:00 UTC), never the future.
AVAILABLE_END = pd.Timestamp.now(tz="UTC").normalize().isoformat()
_NS_DAY = 86_400_000_000_000


def _log(kind: str, **kw) -> None:
    path = os.environ.get("DATABENTO_FAKE_LOG")
    if not path:
        return
    rec = {"call": kind}
    for k, v in kw.items():
        rec[k] = list(v) if isinstance(v, (list, tuple)) else str(v)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _bars(symbol: str, start, end, schema: str, dataset: str = "") -> pd.DataFrame:
    if schema != "ohlcv-1d":
        raise ValueError(f"fake serves ohlcv-1d only, got {schema}")
    idx = pd.bdate_range(pd.Timestamp(start), pd.Timestamp(end) - pd.Timedelta("1ns"), tz="UTC")
    rng = np.random.default_rng(zlib.crc32(symbol.encode()))
    base = 50.0 * (1 + zlib.crc32(symbol.encode()) % 10)
    close = base * np.exp(np.cumsum(rng.normal(0.0004, 0.015, len(idx))))
    open_ = close * (1 + rng.normal(0, 0.003, len(idx)))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, len(idx))))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, len(idx))))
    vol = rng.integers(2_000_000, 8_000_000, len(idx))
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": vol}, index=idx)
    if dataset == "GLBX.MDP3":
        # Globex reopens Sunday evening UTC: a small extra bar the day before each Monday.
        sun = df[df.index.dayofweek == 0].copy()
        sun.index = sun.index - pd.Timedelta(days=1)
        sun["high"], sun["low"], sun["close"] = sun["open"] * 1.001, sun["open"] * 0.999, sun["open"]
        sun["volume"] //= 50
        df = pd.concat([df, sun[sun.index >= pd.Timestamp(start)]]).sort_index()
    return df


def _dbn_store(symbol: str, start, end, schema: str, dataset: str):
    import databento as db
    import databento_dbn as dbn

    df = _bars(symbol, start, end, schema, dataset)
    t0 = int(pd.Timestamp(start).value)
    meta = dbn.Metadata(dataset=dataset, start=t0, stype_in=dbn.SType.RAW_SYMBOL,
                        stype_out=dbn.SType.INSTRUMENT_ID, schema=dbn.Schema.OHLCV_1D,
                        symbols=[symbol], end=int(pd.Timestamp(end).value))
    buf = bytearray(meta.encode())
    fx = lambda x: int(round(float(x) * 1e9))  # noqa: E731
    for ts, r in df.iterrows():
        buf += bytes(dbn.OHLCVMsg(dbn.RType.OHLCV_1D, 1, 1, int(ts.value),
                                  fx(r.open), fx(r.high), fx(r.low), fx(r.close), int(r.volume)))
    return db.DBNStore.from_bytes(bytes(buf))


def _check_range(kw) -> None:
    """422 like the real API when a request isn't clamped to the dataset's range."""
    start, end = pd.Timestamp(kw["start"]), pd.Timestamp(kw["end"])
    if start < pd.Timestamp(AVAILABLE_START[kw["dataset"]]):
        raise RuntimeError(f"422 data_start_before_available_start: {start}")
    if end > pd.Timestamp(AVAILABLE_END):
        raise RuntimeError(f"422 data_end_after_available_end: {end}")


class _Metadata:
    def get_dataset_range(self, dataset):
        _log("get_dataset_range", dataset=dataset)
        rng = {"start": AVAILABLE_START[dataset], "end": AVAILABLE_END}
        return {**rng, "schema": {"ohlcv-1d": dict(rng)}}

    def get_cost(self, **kw):
        _log("get_cost", **kw)
        # The real API also 422s here; the service must have clamped first.
        _check_range(kw)
        return float(os.environ.get("DATABENTO_FAKE_COST", "0.01"))


class _Timeseries:
    def get_range(self, **kw):
        _log("get_range", **kw)
        _check_range(kw)
        (symbol,) = kw["symbols"]
        return _dbn_store(symbol, kw["start"], kw["end"], kw["schema"], kw["dataset"])


class FakeHistorical:
    def __init__(self):
        self.metadata = _Metadata()
        self.timeseries = _Timeseries()


def install(cache_dir: str | None = None) -> None:
    """Route the service to the fake; optionally redirect the price cache.

    Always pass ``cache_dir`` in a main.py run: otherwise fake bars would be
    written to the real data_cache/ under real Databento keys and served to a
    genuine run for 24 hours.
    """
    from services import databento_service as svc
    svc._get_client = lambda config: FakeHistorical()
    if cache_dir:
        import helpers.caching as caching
        os.makedirs(cache_dir, exist_ok=True)
        caching.CACHE_DIR = cache_dir
