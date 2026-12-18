"""Calendar-date boundaries on local bars, through the provider factory."""

from datetime import date, datetime

import pandas as pd
import pytest

from config import CONFIG
from services import get_data_service


def _bars(index, closes):
    prices = pd.DataFrame({name: closes for name in ("Open", "High", "Low", "Close")}, index=index)
    prices["Volume"] = 1000
    prices.index.name = "Datetime"
    return prices


@pytest.fixture(params=["csv", "parquet"])
def read_bars(request, tmp_path, monkeypatch):
    provider = request.param
    monkeypatch.setitem(CONFIG, "data_provider", provider)

    def read(bars, start, end, timeframe="MIN"):
        if provider == "csv":
            bars.to_csv(tmp_path / "TEST.csv", date_format="%Y-%m-%dT%H:%M:%S.%f%z")
        else:
            bars.to_parquet(tmp_path / "TEST.parquet")
        config = {"timeframe": timeframe, f"{provider}_data_dir": str(tmp_path)}
        return get_data_service()("TEST", start, end, config)

    return read


@pytest.fixture
def intraday_bars():
    index = pd.to_datetime(
        ["2026-12-01 20:55", "2026-12-02 14:30", "2026-12-02 20:55",
         "2026-12-02 23:59:59.999999", "2026-12-03 00:00"],
        format="ISO8601", utc=True,
    )
    return _bars(index, [100, 102, 105, 105, 110])


@pytest.mark.parametrize("end", [
    pytest.param("2026-12-02", id="padded"),
    pytest.param("2026-12-2", id="unpadded"),
    pytest.param("2026-12-02 ", id="trailing-space"),
    pytest.param("2026/12/02", id="slashes"),
    pytest.param("20261202", id="compact"),
    pytest.param(date(2026, 12, 2), id="date"),
    pytest.param(datetime(2026, 12, 2), id="datetime"),
    pytest.param(pd.Timestamp("2026-12-02"), id="timestamp"),
    pytest.param("2026-12-02T14:30", id="with-time"),
    pytest.param(pd.Timestamp("2026-12-01 22:00", tz="America/New_York"), id="next-date-in-utc"),
])
def test_final_utc_date_includes_last_fractional_second(read_bars, intraday_bars, end):
    result = read_bars(intraday_bars, "2026-12-01", end)
    assert result is not None
    assert result["Close"].tolist() == [100, 102, 105, 105]
    assert result.index.tolist() == intraday_bars.index[:4].tolist()


@pytest.mark.parametrize(("end", "expected_rows"), [
    pytest.param("2026-12-02", [1, 2, 3], id="single-session"),
    pytest.param(None, [1, 2, 3, 4], id="open-end"),
    pytest.param("9999-12-31", [1, 2, 3, 4], id="distant-end"),
    pytest.param(pd.Timestamp.max, [1, 2, 3, 4], id="max-nanosecond-timestamp"),
])
def test_window_starts_on_requested_date(read_bars, intraday_bars, end, expected_rows):
    result = read_bars(intraday_bars, "2026-12-02", end)
    assert result is not None
    assert result.index.tolist() == intraday_bars.index[expected_rows].tolist()


@pytest.mark.parametrize(("zone", "hour"), [
    pytest.param("UTC", 0, id="utc-midnight"),
    pytest.param("UTC", 21, id="session-close"),
    pytest.param("America/New_York", 0, id="exchange-midnight"),
])
def test_daily_end_bar_is_included(read_bars, zone, hour):
    index = pd.date_range("2026-12-01", periods=3, tz=zone) + pd.Timedelta(hours=hour)
    result = read_bars(_bars(index, [100, 105, 110]), "2026-12-01", "2026-12-02", timeframe="D")
    assert result is not None
    assert result["Close"].tolist() == [100, 105]
    assert result.index.normalize().tolist() == index[:2].tz_convert("UTC").normalize().tolist()
