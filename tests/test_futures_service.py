# tests/test_futures_service.py
"""
Unit tests for services/futures_service.py — the Polygon /futures/v1 fetcher.

All network calls are mocked. Verifies the SignalDeck-derived gotchas:
  - resolution mapping (timeframe/multiplier -> Polygon resolution string)
  - window_start parsed as a NANOSECOND epoch
  - settlement_price preferred over close, but <= 0 falls back to close
  - next_url pagination re-attaches the apiKey
  - duplicate / out-of-order bars deduped and sorted
  - missing API key raises; empty results -> None
"""

import os
import sys
from unittest.mock import MagicMock, call, patch

import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from services import futures_service as fs


def _ns(date_str):
    return int(pd.Timestamp(date_str, tz="UTC").value)  # nanosecond epoch


def _resp(results, next_url=None, status="OK"):
    r = MagicMock()
    r.raise_for_status.return_value = None
    r.json.return_value = {"status": status, "results": results, "next_url": next_url}
    return r


_CFG = {"timeframe": "D", "timeframe_multiplier": 1}


class TestResolution:
    @pytest.mark.parametrize("tf,mult,expected", [
        ("D", 1, "1session"), ("H", 1, "1hour"), ("H", 4, "4hour"), ("MIN", 1, "1min"),
    ])
    def test_resolution_map(self, tf, mult, expected):
        assert fs._resolution({"timeframe": tf, "timeframe_multiplier": mult}) == expected

    def test_unknown_multiplier_falls_back_to_base(self):
        assert fs._resolution({"timeframe": "D", "timeframe_multiplier": 7}) == "1session"


class TestApiKey:
    def test_missing_key_raises(self, monkeypatch):
        monkeypatch.delenv("POLYGON_API_KEY", raising=False)
        with pytest.raises(ValueError):
            fs.get_price_data("ESM6", "2023-01-01", "2023-02-01", _CFG)


@pytest.mark.parametrize("start", ["2026-12-01", "2026-12-1"])
@pytest.mark.parametrize("end, upper", [
    ("2026-12-02", {"window_start.lt": "2026-12-03"}),
    ("2026-12-2", {"window_start.lt": "2026-12-03"}),
    ("2026-12- 2", {"window_start.lt": "2026-12-03"}),
    ("2026-12-03", {"window_start.lt": "2026-12-04"}),
    ("2026-12-31", {"window_start.lt": "2027-01-01"}),
    ("2028-2-29", {"window_start.lt": "2028-03-01"}),
    (pd.Timestamp("2026-12-02 19:30-05:00"), {"window_start.lt": "2026-12-04"}),
    (None, {}),
    ("9999-12-31", {}),
    (1796691600000000000, {"window_start.lte": "1796691600000000000"}),
    (100000000000000000, {"window_start.lte": "100000000000000000"}),
    (1796691600000000001, {"window_start.lte": "1796691600000000001"}),
    ("1796691600000000001", {"window_start.lte": "1796691600000000001"}),
])
def test_polygon_futures_window_bounds(monkeypatch, start, end, upper):
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    with patch.object(fs.requests, "get", return_value=_resp([])) as get:
        fs.get_price_data("ESZ6", start, end, {"timeframe": "H"})
    params = get.call_args.kwargs["params"]
    bounds = {k: v for k, v in params.items() if k.startswith("window_start")}
    assert bounds == {"window_start.gte": "2026-12-01", **upper}


@pytest.mark.parametrize("end", [
    "20261202", "2026", 2026, 1796691600000000000.0, 0.0, 1.5,
    "-999999999999999", "0000000000002026", "2026.12", True,
    "abc", "2026-02-30", pd.NaT,
    "-1000000000000000", "-1796691600000000000", "+1796691600000000000",
    1796691600000000, "1796691600000000", "99999999999999999",
])
def test_invalid_futures_end_skips_request(monkeypatch, caplog, end):
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    with patch.object(fs.requests, "get", return_value=_resp([])) as get:
        result = fs.get_price_data("ESZ6", "2026-12-01", end, _CFG)
    assert result is None
    get.assert_not_called()
    assert any(
        record.levelname == "WARNING" and "Invalid futures end date" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("start", [
    None, float("nan"), pd.NaT, "", "None", "abc", "2026-02-30",
    "20261201", 1796083200000000, "-1796083200000000000", 1796083200000000000.0,
])
def test_invalid_futures_start_skips_request(monkeypatch, caplog, start):
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    with patch.object(fs.requests, "get", return_value=_resp([])) as get:
        result = fs.get_price_data("ESZ6", start, "2026-12-02", _CFG)
    assert result is None
    get.assert_not_called()
    assert "Invalid futures start date" in caplog.text


@pytest.mark.parametrize("start", [1796083200000000000, "1796083200000000000"])
def test_nanosecond_futures_start_is_sent(monkeypatch, start):
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    with patch.object(fs.requests, "get", return_value=_resp([])) as get:
        fs.get_price_data("ESZ6", start, None, {"timeframe": "H"})
    assert get.call_args.kwargs["params"]["window_start.gte"] == "1796083200000000000"


@pytest.mark.parametrize("timeframe, resolution, last_bar, expected_index", [
    ("D", "1session", "2026-12-02 21:00", "2026-12-02"),
    ("MIN", "1min", "2026-12-02 23:59", "2026-12-02 23:59"),
])
def test_calendar_end_returns_final_day_bars(monkeypatch, timeframe, resolution,
                                            last_bar, expected_index):
    monkeypatch.setenv("POLYGON_API_KEY", "k")
    rows = [{"window_start": _ns(last_bar), "close": 105},
            {"window_start": _ns("2026-12-03 00:00"), "close": 110}]

    def aggregate_response(url, *, params):
        assert params["resolution"] == resolution
        selected = rows
        if "window_start.lt" in params:
            selected = [r for r in selected if r["window_start"] < _ns(params["window_start.lt"])]
        if "window_start.lte" in params:
            selected = [r for r in selected if r["window_start"] <= _ns(params["window_start.lte"])]
        return _resp(selected)

    monkeypatch.setattr(fs.requests, "get", aggregate_response)
    result = fs.get_price_data("ESZ6", "2026-12-01", "2026-12-02", {"timeframe": timeframe})
    assert result is not None
    assert result.index.tolist() == [pd.Timestamp(expected_index, tz="UTC")]
    assert result["Close"].tolist() == [105]


# (window_start, session_end_date, settlement). 11-26 is Thanksgiving.
_SESSIONS = [
    ("2026-11-25", "2026-11-27", 1), ("2026-11-29", "2026-11-30", 2),
    ("2026-12-03", "2026-12-04", 3), ("2026-12-06", "2026-12-07", 7231.25),
    ("2026-12-07", "2026-12-08", 5), ("2026-12-08", "2026-12-09", 6),
    ("2026-12-09", "2026-12-10", 7053),
]


@pytest.fixture
def session_api(monkeypatch):
    """Polygon's 1session rows, newest first, honouring the request's bounds."""
    monkeypatch.setenv("POLYGON_API_KEY", "k")

    def ns(bound):
        return int(bound) if bound.isdigit() else _ns(bound)

    def get(url, *, params):
        rows = [{"window_start": _ns(opened), "session_end_date": traded,
                 "close": 0.5, "settlement_price": settled}
                for opened, traded, settled in reversed(_SESSIONS)]
        rows = [r for r in rows if r["window_start"] >= ns(params["window_start.gte"])]
        if "window_start.lt" in params:
            rows = [r for r in rows if r["window_start"] < ns(params["window_start.lt"])]
        if "window_start.lte" in params:
            rows = [r for r in rows if r["window_start"] <= ns(params["window_start.lte"])]
        return _resp(rows)

    monkeypatch.setattr(fs.requests, "get", get)


class TestSessionTradeDates:
    """#617: a daily bar was dated by the day its session opened."""

    @pytest.mark.parametrize("start, end, expected", [
        ("2026-12-07", "2026-12-09", ["2026-12-07", "2026-12-08", "2026-12-09"]),
        ("2026-12-7", _ns("2026-12-09"), ["2026-12-07", "2026-12-08", "2026-12-09"]),
        (_ns("2026-12-07"), "2026-12-07", ["2026-12-07"]),
        ("2026-11-27", "2026-11-29", ["2026-11-27"]),       # opened two days earlier
        ("2026-12-09", None, ["2026-12-09", "2026-12-10"]),
        ("2026-12-05", "2026-12-06", None),                 # weekend: no session settles
    ])
    def test_bounds_and_index_use_the_trade_date(self, session_api, start, end, expected):
        df = fs.get_price_data("ESZ6", start, end, _CFG)
        if expected is None:
            assert df is None
            return
        assert [str(d.date()) for d in df.index] == expected
        settled = {traded: price for _, traded, price in _SESSIONS}
        assert df["Close"].tolist() == [settled[d] for d in expected]

    def test_row_without_a_trade_date_keeps_window_start(self, monkeypatch, caplog):
        monkeypatch.setenv("POLYGON_API_KEY", "k")
        rows = [{"window_start": _ns("2026-12-08"), "session_end_date": "2026-12-09", "close": 2},
                {"window_start": _ns("2026-12-07"), "session_end_date": None, "close": 1}]
        monkeypatch.setattr(fs.requests, "get", lambda *a, **k: _resp(rows))
        df = fs.get_price_data("ESZ6", "2026-12-01", "2026-12-09", _CFG)
        assert [str(d.date()) for d in df.index] == ["2026-12-07", "2026-12-09"]
        assert "1 futures session bar(s) have no session_end_date" in caplog.text

    def test_intraday_bars_keep_window_start(self, monkeypatch):
        monkeypatch.setenv("POLYGON_API_KEY", "k")
        rows = [{"window_start": _ns("2026-12-06 23:00"), "session_end_date": "2026-12-07", "close": 1}]
        with patch.object(fs.requests, "get", return_value=_resp(rows)) as get:
            df = fs.get_price_data("ESZ6", "2026-12-06", "2026-12-06", {"timeframe": "H"})
        assert get.call_args.kwargs["params"]["window_start.gte"] == "2026-12-06"
        assert df.index.tolist() == [pd.Timestamp("2026-12-06 23:00", tz="UTC")]


class TestParsing:
    def test_nanosecond_epoch_and_settlement_price(self, monkeypatch):
        monkeypatch.setenv("POLYGON_API_KEY", "k")
        rows = [
            {"window_start": _ns("2023-01-03"), "open": 5000, "high": 5010, "low": 4990,
             "close": 5005, "settlement_price": 5006, "volume": 100},
            {"window_start": _ns("2023-01-04"), "open": 5006, "high": 5020, "low": 5000,
             "close": 5015, "settlement_price": 0, "volume": 120},  # settle<=0 -> use close
        ]
        with patch("services.futures_service.requests.get", return_value=_resp(rows)):
            df = fs.get_price_data("ESM6", "2023-01-01", "2023-02-01", _CFG)
        assert df is not None
        assert list(df.index) == [pd.Timestamp("2023-01-03", tz="UTC"),
                                  pd.Timestamp("2023-01-04", tz="UTC")]
        assert df.loc[pd.Timestamp("2023-01-03", tz="UTC"), "Close"] == 5006  # settlement preferred
        assert df.loc[pd.Timestamp("2023-01-04", tz="UTC"), "Close"] == 5015  # fell back to close

    def test_dedupe_and_sort(self, monkeypatch):
        monkeypatch.setenv("POLYGON_API_KEY", "k")
        rows = [
            {"window_start": _ns("2023-01-05"), "open": 1, "high": 1, "low": 1, "close": 20, "volume": 1},
            {"window_start": _ns("2023-01-03"), "open": 1, "high": 1, "low": 1, "close": 10, "volume": 1},
            {"window_start": _ns("2023-01-05"), "open": 1, "high": 1, "low": 1, "close": 99, "volume": 1},  # dup, keep last
        ]
        with patch("services.futures_service.requests.get", return_value=_resp(rows)):
            df = fs.get_price_data("ESM6", "2023-01-01", "2023-02-01", _CFG)
        assert df.index.is_monotonic_increasing
        assert not df.index.duplicated().any()
        assert df.loc[pd.Timestamp("2023-01-05", tz="UTC"), "Close"] == 99

    def test_empty_results_returns_none(self, monkeypatch):
        monkeypatch.setenv("POLYGON_API_KEY", "k")
        with patch("services.futures_service.requests.get", return_value=_resp([])):
            df = fs.get_price_data("ESM6", "2023-01-01", "2023-02-01", _CFG)
        assert df is None


class TestPagination:
    @pytest.mark.parametrize("end, bound", [
        ("2023-02-01", "window_start.lt"), (_ns("2023-02-01"), "window_start.lte"),
    ])
    def test_next_url_reattaches_apikey(self, monkeypatch, end, bound):
        monkeypatch.setenv("POLYGON_API_KEY", "SECRET")
        next_url = "https://api.polygon.io/futures/v1/aggs/ESM6?cursor=abc"
        page1 = _resp([{"window_start": _ns("2023-01-03"), "open": 1, "high": 1, "low": 1,
                        "close": 10, "volume": 1}], next_url=next_url)
        page2 = _resp([{"window_start": _ns("2023-01-04"), "open": 1, "high": 1, "low": 1,
                        "close": 11, "volume": 1}], next_url=None)
        with patch("services.futures_service.requests.get", side_effect=[page1, page2]) as mock_get:
            df = fs.get_price_data("ESM6", "2023-01-01", end, _CFG)
        assert len(df) == 2
        assert mock_get.call_count == 2
        assert bound in mock_get.call_args_list[0].kwargs["params"]
        assert mock_get.call_args_list[1] == call(next_url, params={"apiKey": "SECRET"})
