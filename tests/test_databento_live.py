"""Live Databento smoke tests (#609).

THESE SPEND MONEY (Databento bills per byte, or draws down account credit).
They never run by accident: both DATABENTO_LIVE=1 and DATABENTO_API_KEY must
be set. Having a key in .env is not enough. Each request is cost-checked and
capped at $0.50. Run deliberately with:

    DATABENTO_LIVE=1 pytest tests/test_databento_live.py -v
"""

from __future__ import annotations

import os

import pandas as pd
import pytest

pytest.importorskip("databento")

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

pytestmark = pytest.mark.skipif(
    os.environ.get("DATABENTO_LIVE") != "1" or not os.environ.get("DATABENTO_API_KEY"),
    reason="paid live test: set DATABENTO_LIVE=1 and DATABENTO_API_KEY to run")

from services import databento_service as svc  # noqa: E402

CFG = {"timeframe": "D", "timeframe_multiplier": 1, "price_adjustment": "none",
       "databento_max_cost_usd": 0.50}


def _check(df, min_rows):
    assert df is not None and len(df) >= min_rows
    assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert str(df.index.tz) == "UTC" and df.index.is_monotonic_increasing
    assert (df["High"] >= df[["Open", "Close"]].max(axis=1) - 1e-9).all()
    assert (df["Low"] <= df[["Open", "Close"]].min(axis=1) + 1e-9).all()
    assert (df["Close"] > 0).all()


def test_spy_daily():
    _check(svc.get_price_data("SPY", "2024-09-03", "2024-09-27", CFG), 15)


def test_aapl_daily():
    _check(svc.get_price_data("AAPL", "2024-09-03", "2024-09-27", CFG), 15)


def test_es_continuous_daily():
    _check(svc.get_price_data("ES.c.0", "2024-09-03", "2024-09-27", CFG), 15)


def test_aapl_one_minute_one_day():
    cfg = dict(CFG, timeframe="MIN")
    df = svc.get_price_data("AAPL", "2024-09-03", "2024-09-03", cfg)
    _check(df, 300)
    assert (df.index != df.index.normalize()).any()


def test_dataset_ranges_reported():
    client = svc._get_client(CFG)
    for ds in ("EQUS.SUMMARY", "XNAS.ITCH", "GLBX.MDP3"):
        rng = client.metadata.get_dataset_range(ds)
        print(ds, rng.get("start"), rng.get("end"))
        assert pd.Timestamp(rng["start"]) < pd.Timestamp("2024-09-03", tz="UTC")
