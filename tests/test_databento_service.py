"""Tests for services/databento_service.py (#609).

``_spy_store()`` builds genuine DBN bytes with the real encoder (four SPY
ohlcv-1d records, 2024-01-02..05, prices at 1e-9 fixed point), so these tests
drive the REAL ``DBNStore.to_df`` decode path. Only the network client is
faked; nothing here calls Databento.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

db = pytest.importorskip("databento")

from services import databento_service as svc  # noqa: E402

def _spy_store():
    """Four genuine DBN ohlcv-1d records: open p, high p+2, low p-2, close p+0.5."""
    import databento_dbn as dbn

    t0 = int(pd.Timestamp("2024-01-02", tz="UTC").value)
    day = 86_400_000_000_000
    meta = dbn.Metadata(dataset="EQUS.SUMMARY", start=t0, stype_in=dbn.SType.RAW_SYMBOL,
                        stype_out=dbn.SType.INSTRUMENT_ID, schema=dbn.Schema.OHLCV_1D,
                        symbols=["SPY"], end=t0 + 5 * day)
    buf = bytearray(meta.encode())
    fx = lambda x: int(round(x * 1e9))  # noqa: E731
    for i, p in enumerate(EXPECTED_OPEN):
        buf += bytes(dbn.OHLCVMsg(dbn.RType.OHLCV_1D, 1, 15144, t0 + i * day,
                                  fx(p), fx(p + 2), fx(p - 2), fx(p + 0.5), 1_000_000 + i))
    return db.DBNStore.from_bytes(bytes(buf))

EXPECTED_OPEN = [470.0, 468.5, 467.25, 472.1]


def _cfg(**over):
    cfg = {"timeframe": "D", "timeframe_multiplier": 1, "price_adjustment": "none"}
    cfg.update(over)
    return cfg


def _fake_client(cost=0.01, store=None, raise_on_range=None,
                 avail=("2018-05-01T00:00:00.000000000Z", "2030-01-01T00:00:00.000000000Z")):
    client = MagicMock()
    client.metadata.get_cost.return_value = cost
    # Shape of the real get_dataset_range response (per-schema ranges).
    rng = {"start": avail[0], "end": avail[1]}
    client.metadata.get_dataset_range.return_value = {
        **rng, "schema": {s: dict(rng) for s in ("ohlcv-1d", "ohlcv-1h", "ohlcv-1m")}}
    if raise_on_range is not None:
        client.timeseries.get_range.side_effect = raise_on_range
    else:
        client.timeseries.get_range.return_value = (
            store if store is not None else _spy_store())
    return client


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """Every test gets an empty cache dir; nothing touches the real data_cache/."""
    import helpers.caching as caching
    monkeypatch.setattr(caching, "CACHE_DIR", str(tmp_path / "cache"))
    (tmp_path / "cache").mkdir()
    svc._range_cache.clear()
    svc._warned.clear()
    svc.reset_run_spend()
    return tmp_path / "cache"


@pytest.fixture
def client():
    c = _fake_client()
    with patch.object(svc, "_get_client", return_value=c):
        yield c


# ---------------------------------------------------------------------------
# Decode / output contract
# ---------------------------------------------------------------------------

class TestOutputContract:
    def test_columns_and_values(self, client):
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
        # Fixed-point 1e-9 prices must come back as real dollars.
        assert df["Open"].tolist() == pytest.approx(EXPECTED_OPEN)
        assert df["High"].tolist() == pytest.approx([p + 2 for p in EXPECTED_OPEN])
        assert df["Volume"].tolist() == [1_000_000, 1_000_001, 1_000_002, 1_000_003]
        assert all(str(t) == "float64" for t in df.dtypes)

    def test_index_is_utc_midnight_named_datetime(self, client):
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert isinstance(df.index, pd.DatetimeIndex)
        assert str(df.index.tz) == "UTC"
        assert df.index.name == "Datetime"
        assert (df.index == df.index.normalize()).all()
        assert df.index[0] == pd.Timestamp("2024-01-02", tz="UTC")

    def test_end_date_is_inclusive_and_trims(self, client):
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-04", _cfg())
        assert df.index[-1] == pd.Timestamp("2024-01-04", tz="UTC")
        assert len(df) == 3

    def test_request_arguments(self, client):
        svc.get_price_data("SPY", "2024-01-01", "2024-01-04", _cfg())
        kw = client.timeseries.get_range.call_args.kwargs
        assert kw["dataset"] == "EQUS.SUMMARY"
        assert kw["schema"] == "ohlcv-1d"
        assert kw["stype_in"] == "raw_symbol"
        assert kw["symbols"] == ["SPY"]
        assert kw["start"] == pd.Timestamp("2024-01-01", tz="UTC")
        # Databento's end is exclusive: midnight after the inclusive end date.
        assert kw["end"] == pd.Timestamp("2024-01-05", tz="UTC")
        # The cost check must price exactly the same request.
        assert client.metadata.get_cost.call_args.kwargs == kw

    def test_empty_response_returns_none(self):
        empty = MagicMock()
        empty.to_df.return_value = pd.DataFrame()
        with patch.object(svc, "_get_client", return_value=_fake_client(store=empty)):
            assert svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg()) is None

    def test_window_with_no_bars_returns_none(self, client):
        assert svc.get_price_data("SPY", "2023-01-01", "2023-12-31", _cfg()) is None

    def test_api_error_returns_none(self):
        boom = _fake_client(raise_on_range=RuntimeError("422 symbology"))
        with patch.object(svc, "_get_client", return_value=boom):
            assert svc.get_price_data("NOPE", "2024-01-01", "2024-01-31", _cfg()) is None

    def test_duplicate_timestamps_deduped_with_warning(self, caplog):
        idx = pd.DatetimeIndex(["2024-01-02", "2024-01-02", "2024-01-03"], tz="UTC", name="ts_event")
        raw = pd.DataFrame({"open": [1.0, 2.0, 3.0], "high": [1.0, 2.0, 3.0], "low": [1.0, 2.0, 3.0],
                            "close": [1.0, 2.0, 3.0], "volume": [1, 2, 3]}, index=idx)
        store = MagicMock(); store.to_df.return_value = raw
        with patch.object(svc, "_get_client", return_value=_fake_client(store=store)):
            df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert len(df) == 2 and df["Close"].iloc[0] == 2.0
        assert "duplicate timestamps" in caplog.text


# ---------------------------------------------------------------------------
# Guards a user must hit loudly
# ---------------------------------------------------------------------------

class TestGuards:
    def test_total_return_equity_refused(self, client):
        with pytest.raises(svc.DatabentoAdjustmentError, match="unadjusted"):
            svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(price_adjustment="total_return"))
        client.timeseries.get_range.assert_not_called()
        client.metadata.get_cost.assert_not_called()

    def test_missing_price_adjustment_defaults_to_refusal(self, client):
        cfg = _cfg(); del cfg["price_adjustment"]
        with pytest.raises(svc.DatabentoAdjustmentError):
            svc.get_price_data("SPY", "2024-01-01", "2024-01-31", cfg)

    def test_futures_allowed_under_total_return(self, client):
        svc.get_price_data("ES.c.0", "2024-01-01", "2024-01-31", _cfg(price_adjustment="total_return"))
        client.timeseries.get_range.assert_called_once()

    def test_cost_ceiling_refuses_before_download(self):
        pricey = _fake_client(cost=12.50)
        with patch.object(svc, "_get_client", return_value=pricey):
            with pytest.raises(svc.DatabentoCostLimitError, match=r"\$12.50"):
                svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        pricey.timeseries.get_range.assert_not_called()

    def test_cost_ceiling_is_configurable(self):
        pricey = _fake_client(cost=12.50)
        with patch.object(svc, "_get_client", return_value=pricey):
            df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(databento_max_cost_usd=20))
        assert df is not None

    def test_cap_is_a_run_total_not_per_request(self):
        # Review #2: $2 requests never exceed a $5 cap alone, but three of them do.
        c = _fake_client(cost=2.0)
        with patch.object(svc, "_get_client", return_value=c):
            svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
            svc.get_price_data("AAPL", "2024-01-01", "2024-01-31", _cfg())
            with pytest.raises(svc.DatabentoCostLimitError, match=r"already spent"):
                svc.get_price_data("MSFT", "2024-01-01", "2024-01-31", _cfg())
        assert c.timeseries.get_range.call_count == 2

    def test_cache_hits_do_not_count_toward_the_cap(self):
        c = _fake_client(cost=3.0)
        with patch.object(svc, "_get_client", return_value=c):
            for _ in range(3):
                svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert c.timeseries.get_range.call_count == 1

    def test_failed_download_is_not_counted(self):
        c = _fake_client(cost=3.0, raise_on_range=RuntimeError("503"))
        with patch.object(svc, "_get_client", return_value=c):
            assert svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg()) is None
        ok = _fake_client(cost=3.0)
        with patch.object(svc, "_get_client", return_value=ok):
            assert svc.get_price_data("AAPL", "2024-01-01", "2024-01-31", _cfg()) is not None

    def test_refusals_share_one_base_class(self):
        for cls in (svc.DatabentoCostLimitError, svc.DatabentoAdjustmentError, svc.DatabentoSymbolError):
            assert issubclass(cls, svc.DatabentoRefusal)

    @pytest.mark.parametrize("sym", ["NG.c.0", "ZZZZ.c.0", "6E.v.0"])
    def test_unknown_futures_root_refused_before_any_call(self, sym):
        # Review #4: these used to be fetched as futures and sized at $1/point.
        with patch.object(svc, "_get_client") as gc:
            with pytest.raises(svc.DatabentoSymbolError, match="point_values"):
                svc.get_price_data(sym, "2024-01-01", "2024-01-31", _cfg())
        gc.assert_not_called()

    def test_unknown_root_with_full_spec_is_allowed(self, client):
        cfg = _cfg(instruments={"overrides": {"NG.c.0": {"asset_class": "future"}},
                                "point_values": {"NG": 10000}, "tick_sizes": {"NG": 0.001}})
        svc.get_price_data("NG.c.0", "2024-01-01", "2024-01-31", cfg)
        from helpers.instruments import resolve_instrument
        assert resolve_instrument("NG.c.0", cfg).point_value == 10000

    def test_spec_without_tick_size_refused(self):
        # Review #3: it inherited a 0.25 tick, so 1-tick slippage on NG cost $2,500/side.
        cfg = _cfg(instruments={"overrides": {"NG.c.0": {"asset_class": "future"}},
                                "point_values": {"NG": 10000}})
        with pytest.raises(svc.DatabentoSymbolError, match="tick_sizes"):
            svc.build_request("NG.c.0", cfg)

    def test_known_roots_need_no_config(self):
        for sym in ("ES.c.0", "NQ.v.0", "CL.n.1", "GC.c.0", "ESM6"):
            assert svc.build_request(sym, _cfg())["asset"] == "future"

    def test_override_without_point_value_still_refused(self):
        cfg = _cfg(instruments={"overrides": {"NG.c.0": {"asset_class": "future"}}})
        with pytest.raises(svc.DatabentoSymbolError):
            svc.build_request("NG.c.0", cfg)

    def test_cost_check_failure_returns_none_without_download(self):
        c = _fake_client(); c.metadata.get_cost.side_effect = RuntimeError("401")
        with patch.object(svc, "_get_client", return_value=c):
            assert svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg()) is None
        c.timeseries.get_range.assert_not_called()

    @pytest.mark.parametrize("sym", ["I:VIX", "$I:TNX", "^GSPC", "$VIX"])
    def test_index_symbols_decline_without_network(self, sym, caplog):
        with patch.object(svc, "_get_client") as gc:
            assert svc.get_price_data(sym, "2024-01-01", "2024-01-31", _cfg()) is None
        gc.assert_not_called()
        assert "does not serve index" in caplog.text

    def test_unsupported_timeframe_raises(self):
        with pytest.raises(ValueError, match="Unsupported timeframe"):
            svc.build_request("SPY", _cfg(timeframe="Q"))

    def test_missing_key_raises(self, monkeypatch):
        monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
        monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None, raising=False)
        svc._client_cache.clear()
        with pytest.raises(RuntimeError, match="DATABENTO_API_KEY"):
            svc._get_client(_cfg())

    def test_custom_secret_name(self, monkeypatch):
        monkeypatch.setenv("MY_DB_KEY", "db-test-key-123")
        svc._client_cache.clear()
        with patch("databento.Historical") as hist:
            svc._get_client(_cfg(databento_api_secret_name="MY_DB_KEY"))
        hist.assert_called_once_with("db-test-key-123")


# ---------------------------------------------------------------------------
# Request routing
# ---------------------------------------------------------------------------

class TestBuildRequest:
    @pytest.mark.parametrize("tf,schema,dataset", [
        ("D", "ohlcv-1d", "EQUS.SUMMARY"),
        ("W", "ohlcv-1d", "EQUS.SUMMARY"),
        ("M", "ohlcv-1d", "EQUS.SUMMARY"),
        ("H", "ohlcv-1h", "XNAS.ITCH"),
        ("MIN", "ohlcv-1m", "XNAS.ITCH"),
    ])
    def test_equity_schema_and_dataset(self, tf, schema, dataset):
        req = svc.build_request("AAPL", _cfg(timeframe=tf))
        assert (req["schema"], req["dataset"], req["stype_in"], req["asset"]) == \
               (schema, dataset, "raw_symbol", "equity")

    def test_equity_dataset_override(self):
        assert svc.build_request("AAPL", _cfg(databento_dataset="XNYS.PILLAR"))["dataset"] == "XNYS.PILLAR"

    @pytest.mark.parametrize("sym", ["ES.c.0", "NQ.v.0", "CL.n.1"])
    def test_continuous_futures(self, sym):
        req = svc.build_request(sym, _cfg())
        assert (req["dataset"], req["stype_in"], req["asset"]) == ("GLBX.MDP3", "continuous", "future")

    def test_contract_month_futures(self):
        req = svc.build_request("ESM6", _cfg())
        assert (req["dataset"], req["stype_in"], req["asset"]) == ("GLBX.MDP3", "raw_symbol", "future")

    def test_override_asset_class_future(self):
        cfg = _cfg(instruments={"overrides": {"MES": {"asset_class": "future"}}})
        assert svc.build_request("MES", cfg)["asset"] == "future"

    @pytest.mark.parametrize("sym", ["es.c.0", "ES.C.0"])
    def test_continuous_symbology_is_case_sensitive(self, sym):
        # Databento rejects these spellings; don't route them as continuous.
        assert not svc.is_continuous_symbol(sym)

    def test_dotted_equity_not_mistaken_for_continuous(self):
        assert svc.build_request("BRK.B", _cfg())["asset"] == "equity"


# ---------------------------------------------------------------------------
# PR #610 review 1 (elajeff): runs that finished, looked fine and weren't
# ---------------------------------------------------------------------------

def _dbn_daily(rows, dataset="GLBX.MDP3"):
    """Genuine DBN daily bars. rows: (date, instrument_id, open, high, low, close, volume)."""
    import databento_dbn as dbn

    ts = [int(pd.Timestamp(r[0], tz="UTC").value) for r in rows]
    meta = dbn.Metadata(dataset=dataset, start=min(ts), stype_in=dbn.SType.RAW_SYMBOL,
                        stype_out=dbn.SType.INSTRUMENT_ID, schema=dbn.Schema.OHLCV_1D,
                        symbols=["X"], end=max(ts) + 86_400_000_000_000)
    buf = bytearray(meta.encode())
    for t, (_, iid, *ohlc, vol) in zip(ts, rows):
        buf += bytes(dbn.OHLCVMsg(dbn.RType.OHLCV_1D, 1, iid, t,
                                  *[int(round(p * 1e9)) for p in ohlc], vol))
    return db.DBNStore.from_bytes(bytes(buf))


def _get(rows, symbol="ES.c.0", start="2024-01-01", end="2024-01-31", avail_end="2030-01-01", **cfg):
    c = _fake_client(store=_dbn_daily(rows), avail=("2010-06-06T00:00:00Z", f"{avail_end}T00:00:00Z"))
    with patch.object(svc, "_get_client", return_value=c):
        return svc.get_price_data(symbol, start, end, _cfg(**cfg))


# Fri 5, Sun 7, Mon 8, Tue 9 January 2024.
_FRI = ("2024-01-05", 1, 100.0, 105.0, 99.0, 104.0, 1000)
_SUN = ("2024-01-07", 1, 103.0, 110.0, 102.0, 109.0, 20)
_MON = ("2024-01-08", 1, 109.0, 109.5, 101.0, 107.0, 900)
_TUE = ("2024-01-09", 1, 107.0, 108.0, 106.0, 106.5, 800)


class TestSundayBars:
    def test_sunday_is_merged_into_monday(self):
        df = _get([_FRI, _SUN, _MON, _TUE])
        assert [str(d.date()) for d in df.index] == ["2024-01-05", "2024-01-08", "2024-01-09"]
        # Sunday's open and high, Monday's low and close, both volumes.
        assert df.loc["2024-01-08"].tolist() == [103.0, 110.0, 101.0, 107.0, 920.0]
        assert df.loc["2024-01-05"].tolist() == [100.0, 105.0, 99.0, 104.0, 1000.0]
        assert df.index.name == "Datetime" and str(df.index.tz) == "UTC"

    def test_sunday_end_date_drops_the_unfinished_session(self):
        df = _get([_FRI, _SUN], end="2024-01-07")
        assert [str(d.date()) for d in df.index] == ["2024-01-05"]

    def test_sunday_dropped_when_monday_is_not_published_yet(self):
        df = _get([_FRI, _SUN], end="2024-01-08", avail_end="2024-01-08")
        assert [str(d.date()) for d in df.index] == ["2024-01-05"]

    def test_partly_published_monday_is_not_a_finished_bar(self):
        # Dataset published to 00:30 on Monday, with no Monday bar yet.
        c = _fake_client(store=_dbn_daily([_FRI, _SUN]),
                         avail=("2010-06-06T00:00:00Z", "2024-01-08T00:30:00Z"))
        with patch.object(svc, "_get_client", return_value=c):
            df = svc.get_price_data("ES.c.0", "2024-01-01", "2024-01-31", _cfg())
        assert [str(d.date()) for d in df.index] == ["2024-01-05"]

    def test_sunday_kept_as_monday_when_monday_has_no_trades(self):
        df = _get([_FRI, _SUN, _TUE])
        assert df.loc["2024-01-08"].tolist() == list(_SUN[2:])

    def test_roll_between_sunday_and_monday_is_not_mixed(self):
        # The new contract trades 50 points higher; merging would invent a 60-point range.
        rolled = [(d, 2, *[p + 50 for p in ohlc], v) for d, _, *ohlc, v in (_MON, _TUE)]
        df = _get([_FRI, _SUN, *rolled])
        assert df.loc["2024-01-08"].tolist() == [159.0, 159.5, 151.0, 157.0, 900.0]
        assert len(df) == 3

    def test_month_end_sunday_counts_in_the_new_month(self):
        # Sunday 31 March 2024 is the start of Monday 1 April's session.
        rows = [("2024-03-28", 1, 100.0, 101.0, 99.0, 100.0, 1000),
                ("2024-03-31", 1, 200.0, 201.0, 199.0, 200.0, 10),
                ("2024-04-01", 1, 200.0, 202.0, 198.0, 201.0, 1000)]
        df = _get(rows, start="2024-03-01", end="2024-04-30", timeframe="M")
        assert df["Close"].tolist() == [100.0, 201.0] and df["High"].tolist() == [101.0, 202.0]

    def test_equities_are_left_alone(self):
        df = _get([_FRI, _SUN, _MON], symbol="SPY")
        assert len(df) == 3


def _intraday_client(rows):
    """rows: (timestamp, instrument_id, open, high, low, close) as 1-minute bars."""
    raw = pd.DataFrame([r[1:] for r in rows], columns=["instrument_id", "open", "high", "low", "close"],
                       index=pd.DatetimeIndex([pd.Timestamp(r[0], tz="UTC") for r in rows]))
    store = MagicMock(); store.to_df.return_value = raw.assign(volume=10)
    return _fake_client(store=store)


class TestSundayStopWithSubBars:
    """The daily bar counts Sunday as Monday, so the sub-bars the stop check walks must too."""

    _MINUTES = [("2024-01-05 15:00", 1, 100.0, 101.0, 99.0, 100.0),
                ("2024-01-07 23:00", 1, 98.0, 98.0, 97.0, 97.0),
                ("2024-01-07 23:30", 1, 97.0, 97.0, 94.0, 96.0),    # hits a 95 stop
                ("2024-01-08 00:00", 1, 97.0, 111.0, 96.0, 110.0),  # then rallies
                ("2024-01-09 00:00", 1, 110.0, 112.0, 109.0, 111.0)]

    def _sub_bars(self, rows, symbol="ES.c.0", **over):
        import main
        cfg = _cfg(data_provider="databento", start_date="2024-01-01", end_date="2024-01-31", **over)
        with patch.object(svc, "_get_client", return_value=_intraday_client(rows)), \
             patch.object(main, "get_data_service", return_value=svc.get_price_data):
            return main._build_intrabar_data({symbol: None}, cfg)[symbol]

    def test_sunday_sub_bars_belong_to_monday_in_order(self):
        from helpers.intrabar import window_bars
        bars = self._sub_bars(self._MINUTES)
        fri, mon, tue = (pd.Timestamp(d, tz="UTC") for d in ("2024-01-05", "2024-01-08", "2024-01-09"))
        assert window_bars(bars, fri, mon)["Low"].tolist() == [99.0]
        assert window_bars(bars, mon, tue)["Low"].tolist() == [97.0, 94.0, 96.0]

    def test_engine_takes_the_sunday_stop(self):
        import helpers.portfolio_simulations as ps
        rows = [(d, 1, *p, 100_000) for d, p in [
            ("2024-01-03", (100.0, 101.0, 99.0, 100.0)), ("2024-01-04", (100.0, 101.0, 99.0, 100.0)),
            ("2024-01-05", (100.0, 101.0, 99.0, 100.0)), ("2024-01-07", (98.0, 98.0, 94.0, 96.0)),
            ("2024-01-08", (97.0, 111.0, 96.0, 110.0)), ("2024-01-09", (110.0, 112.0, 109.0, 111.0)),
            ("2024-01-10", (111.0, 112.0, 110.0, 111.0))]]
        daily = _get(rows).assign(ATR_14=5.0)
        stop = {"type": "trailing_atr", "stop_mult": 1.0, "trail_mult": 1.0, "t1_mult": 1.0,
                "floor": "breakeven"}
        with patch.dict(ps.CONFIG, {"intrabar_resolution": True, "execution_time": "open",
                                    "slippage_pct": 0.0, "commission_per_share": 0.0,
                                    "max_portfolio_heat": 9.0}):
            res = ps.run_portfolio_simulation(
                {"ES.c.0": daily}, {"ES.c.0": pd.Series(1, index=daily.index)}, 10_000_000.0, 0.05,
                daily, None, None, stop, intrabar_data={"ES.c.0": self._sub_bars(self._MINUTES)})
        first = res["trade_log"][0]
        assert first["ExitDate"].startswith("2024-01-08") and first["ExitPrice"] < 95.1, first

    @pytest.mark.parametrize("symbol,start,warmup,expected", [
        ("ES.c.0", "2024-01-08", 400, "2024-01-07"),   # Monday: its daily bar holds Sunday
        ("ES.c.0", "2024-01-08", 0, "2024-01-08"),     # no warm-up: the daily bar has no Sunday
        ("ES.c.0", "2024-01-09", 400, "2024-01-09"),
        ("SPY", "2024-01-08", 400, "2024-01-08"),
    ])
    def test_monday_start_also_fetches_sunday_evening(self, symbol, start, warmup, expected):
        import main
        seen = []
        cfg = _cfg(data_provider="databento", start_date=start, end_date="2024-01-31",
                   pit_warmup_days=warmup)
        with patch.object(main, "get_data_service", return_value=lambda s, a, b, c: seen.append(a)):
            main._build_intrabar_data({symbol: None}, cfg)
        assert seen == [expected]

    def test_rolled_sunday_sub_bars_are_dropped(self):
        rows = [(ts, 1 if ts < "2024-01-08" else 2, *p) for ts, _, *p in self._MINUTES]
        assert self._sub_bars(rows)["Low"].tolist() == [99.0, 96.0, 109.0]

    @pytest.mark.parametrize("over", [{"timeframe": "H"}, {"symbol": "SPY"}])
    def test_other_runs_keep_sunday_timestamps(self, over):
        bars = self._sub_bars(self._MINUTES, **over)
        assert pd.Timestamp("2024-01-07 23:00", tz="UTC") in bars.index

    def test_not_shared_with_a_plain_intraday_cache(self):
        self._sub_bars(self._MINUTES)
        with patch.object(svc, "_get_client", return_value=_intraday_client(self._MINUTES)):
            plain = svc.get_price_data("ES.c.0", "2024-01-01", "2024-01-31", _cfg(timeframe="MIN"))
        assert pd.Timestamp("2024-01-07 23:00", tz="UTC") in plain.index


class TestReusedContractCode:
    _ROWS = [("2016-03-01", 10, 2000.0, 2010.0, 1990.0, 2005.0, 1000),
             ("2016-03-02", 10, 2005.0, 2010.0, 1990.0, 2000.0, 1000),
             ("2025-06-02", 77, 6900.0, 6910.0, 6890.0, 6905.0, 1000)]

    def test_two_contracts_under_one_code_refused(self, _isolated_cache):
        with pytest.raises(svc.DatabentoSymbolError, match="reused every ten years") as exc:
            _get(self._ROWS, symbol="ESH6", start="2004-01-01", end="2026-01-31")
        assert "2016-03-01 to 2016-03-02; 2025-06-02 to 2025-06-02" in str(exc.value)
        assert list(_isolated_cache.iterdir()) == []

    def test_one_contract_passes(self):
        assert len(_get(self._ROWS[:2], symbol="ESH6", start="2016-01-01", end="2016-12-31")) == 2

    def test_continuous_symbols_may_span_contracts(self):
        assert len(_get(self._ROWS, start="2016-01-01", end="2026-01-31")) == 3

    def test_equities_are_not_checked(self):
        assert len(_get(self._ROWS, symbol="SPY", start="2016-01-01", end="2026-01-31")) == 3


class TestEquityWarnings:
    def test_single_venue_daily_dataset_warns_once(self, client, caplog):
        cfg = _cfg(databento_dataset="XNAS.ITCH")
        for sym in ("SPY", "AAPL"):
            svc.get_price_data(sym, "2024-01-01", "2024-01-31", cfg)
        assert caplog.text.count("not Databento's official consolidated daily dataset") == 1
        assert "closes up to ~7% off" in caplog.text

    @pytest.mark.parametrize("cfg", [{}, {"timeframe": "MIN"}])
    def test_default_datasets_do_not_warn(self, client, caplog, cfg):
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(**cfg))
        assert "official consolidated" not in caplog.text

    def test_unadjusted_prices_warned_once_even_from_cache(self, client, caplog):
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        svc.get_price_data("AAPL", "2024-01-01", "2024-01-31", _cfg())
        assert caplog.text.count("splits and dividends are NOT applied") == 1
        svc._warned.clear(); caplog.clear()   # a new run, served from the cache
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert client.timeseries.get_range.call_count == 2
        assert "splits and dividends are NOT applied" in caplog.text

    def test_futures_do_not_warn(self, client, caplog):
        svc.get_price_data("ES.c.0", "2024-01-01", "2024-01-31", _cfg())
        assert "NOT applied" not in caplog.text


# ---------------------------------------------------------------------------
# Resampling for multipliers / weekly / monthly
# ---------------------------------------------------------------------------

def _minute_store(n=10):
    idx = pd.date_range("2024-01-02 14:30", periods=n, freq="1min", tz="UTC", name="ts_event")
    raw = pd.DataFrame({"open": range(n), "high": [x + 0.5 for x in range(n)],
                        "low": [x - 0.5 for x in range(n)], "close": [x + 0.25 for x in range(n)],
                        "volume": [10] * n}, index=idx).astype(float)
    store = MagicMock(); store.to_df.return_value = raw
    return store


class TestResample:
    def test_five_minute_bars(self):
        with patch.object(svc, "_get_client", return_value=_fake_client(store=_minute_store())):
            df = svc.get_price_data("AAPL", "2024-01-02", "2024-01-02",
                                    _cfg(timeframe="MIN", timeframe_multiplier=5))
        assert len(df) == 2
        first = df.iloc[0]
        assert (first.Open, first.High, first.Low, first.Close, first.Volume) == (0, 4.5, -0.5, 4.25, 50)
        assert df.index[0] == pd.Timestamp("2024-01-02 14:30", tz="UTC")  # intraday time kept

    def test_one_minute_passthrough(self):
        with patch.object(svc, "_get_client", return_value=_fake_client(store=_minute_store())):
            df = svc.get_price_data("AAPL", "2024-01-02", "2024-01-02", _cfg(timeframe="MIN"))
        assert len(df) == 10

    def test_weekly_from_daily(self, client):
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(timeframe="W"))
        assert len(df) == 1
        assert df["Open"].iloc[0] == pytest.approx(470.0)
        assert df["Close"].iloc[0] == pytest.approx(472.6)
        assert df["Volume"].iloc[0] == 4_000_006
        # Labelled with the week's last real bar, not the next week's (look-ahead guard).
        assert df.index[0] == pd.Timestamp("2024-01-05", tz="UTC")

    def test_monthly_from_daily(self, client):
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(timeframe="M"))
        assert len(df) == 1 and df.index[0] == pd.Timestamp("2024-01-05", tz="UTC")

    @pytest.mark.parametrize("tf", ["W", "M"])
    def test_partial_final_period_survives_end_trim(self, client, tf):
        # QA finding: labelled Friday/month-end, a period running past end_date
        # was trimmed away entirely (a Thursday end lost its whole week).
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-04", _cfg(timeframe=tf))
        assert len(df) == 1
        assert df.index[0] == pd.Timestamp("2024-01-04", tz="UTC")
        assert df["Close"].iloc[0] == pytest.approx(467.75)   # Jan 4 close, no Jan 5 leak
        assert df["Volume"].iloc[0] == 3_000_003


# ---------------------------------------------------------------------------
# Clamping to the dataset's available range (live finding: Databento 422s
# any request outside it, which made end_date=today return nothing)
# ---------------------------------------------------------------------------

class TestClamp:
    def _run(self, start, end, avail):
        c = _fake_client(avail=avail)
        with patch.object(svc, "_get_client", return_value=c):
            df = svc.get_price_data("SPY", start, end, _cfg())
        return c, df

    def test_end_after_available_is_capped(self):
        c, df = self._run("2024-01-01", "2024-01-31",
                          ("2018-05-01T00:00:00Z", "2024-01-04T00:00:00Z"))
        kw = c.timeseries.get_range.call_args.kwargs
        assert kw["end"] == pd.Timestamp("2024-01-04", tz="UTC")
        assert c.metadata.get_cost.call_args.kwargs["end"] == kw["end"]
        assert df is not None

    def test_start_before_available_is_raised_with_one_warning(self, caplog):
        c, _ = self._run("2004-01-01", "2024-01-31",
                         ("2024-01-03T00:00:00Z", "2030-01-01T00:00:00Z"))
        assert c.timeseries.get_range.call_args.kwargs["start"] == pd.Timestamp("2024-01-03", tz="UTC")
        with patch.object(svc, "_get_client", return_value=c):
            svc.get_price_data("AAPL", "2004-01-01", "2024-01-31", _cfg())
        assert caplog.text.count("are clamped") == 1   # once per dataset, not per symbol

    def test_window_entirely_outside_returns_none_without_spend(self):
        c, df = self._run("2010-01-01", "2012-12-31",
                          ("2018-05-01T00:00:00Z", "2030-01-01T00:00:00Z"))
        assert df is None
        c.metadata.get_cost.assert_not_called()
        c.timeseries.get_range.assert_not_called()

    def test_per_schema_range_is_used(self):
        c = _fake_client()
        c.metadata.get_dataset_range.return_value = {
            "start": "2010-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z",
            "schema": {"ohlcv-1d": {"start": "2024-01-03T00:00:00Z", "end": "2030-01-01T00:00:00Z"}}}
        with patch.object(svc, "_get_client", return_value=c):
            svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert c.timeseries.get_range.call_args.kwargs["start"] == pd.Timestamp("2024-01-03", tz="UTC")

    def test_window_wholly_before_dataset_warns_once(self, caplog):
        # Review #3: this used to say "clamped" and then return nothing at DEBUG level.
        for sym in ("SPY", "AAPL"):
            c, df = self._run("2023-01-02", "2024-06-28",
                              ("2024-07-02T00:00:00Z", "2030-01-01T00:00:00Z"))
            assert df is None
            c.timeseries.get_range.assert_not_called()
        assert caplog.text.count("has no data in the requested window") == 1
        assert "2024-07-02" in caplog.text
        assert "clamped" not in caplog.text  # review #4: not two contradicting warnings

    def test_range_lookup_cached_per_dataset_schema(self):
        c = _fake_client()
        with patch.object(svc, "_get_client", return_value=c):
            svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
            svc.get_price_data("AAPL", "2024-01-01", "2024-01-31", _cfg())
        assert c.metadata.get_dataset_range.call_count == 1

    def test_range_lookup_failure_returns_none(self):
        c = _fake_client(); c.metadata.get_dataset_range.side_effect = RuntimeError("503")
        with patch.object(svc, "_get_client", return_value=c):
            assert svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg()) is None
        c.timeseries.get_range.assert_not_called()


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------

class TestCaching:
    def test_second_call_is_a_free_cache_hit(self, client, _isolated_cache):
        a = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        b = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert client.timeseries.get_range.call_count == 1
        assert client.metadata.get_cost.call_count == 1   # no second billing check
        pd.testing.assert_frame_equal(a, b, check_freq=False)
        assert str(b.index.tz) == "UTC"

    def test_cache_file_cannot_collide_with_polygon(self, client, _isolated_cache):
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        names = [p.name for p in _isolated_cache.iterdir()]
        assert names == ["DATABENTO-EQUS.SUMMARY-SPY_2024-01-01_2024-01-31_dbn-D_1.parquet"]

    def test_polygon_cache_file_is_not_read(self, client, _isolated_cache):
        from helpers.caching import set_cached_data
        poison = pd.DataFrame({c: [999.0] for c in ["Open", "High", "Low", "Close", "Volume"]},
                              index=pd.DatetimeIndex(["2024-01-02"], tz="UTC", name="Datetime"))
        set_cached_data(poison, "SPY", "2024-01-01", "2024-01-31", "day", 1)
        set_cached_data(poison, "SPY", "2024-01-01", "2024-01-31", "D", 1)
        df = svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert df["Open"].iloc[0] == pytest.approx(470.0)

    def test_timeframes_cached_separately(self, client, _isolated_cache):
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg(timeframe="W"))
        assert client.timeseries.get_range.call_count == 2

    def test_refusals_are_not_cached(self, _isolated_cache):
        with patch.object(svc, "_get_client", return_value=_fake_client(cost=99)):
            with pytest.raises(svc.DatabentoCostLimitError):
                svc.get_price_data("SPY", "2024-01-01", "2024-01-31", _cfg())
        assert list(_isolated_cache.iterdir()) == []


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

class TestWiring:
    def test_factory_returns_databento_fetcher(self):
        import services
        with patch.dict(services.CONFIG, {"data_provider": "databento"}):
            assert services.get_data_service() is svc.get_price_data

    def test_caching_wrapper_factory_returns_databento_unwrapped(self):
        # services/services.py used to reference an undefined fetcher for databento
        # (NameError on first call) and would have double-cached under generic keys.
        import services.services as wrapper
        with patch.dict(wrapper.CONFIG, {"data_provider": "databento"}):
            assert wrapper.get_data_service() is svc.get_price_data

    def test_unknown_provider_message_lists_databento(self):
        import services
        with patch.dict(services.CONFIG, {"data_provider": "nope"}):
            with pytest.raises(ValueError, match="databento"):
                services.get_data_service()

    def test_ticker_normalizer_keeps_index_spelling(self, caplog):
        from helpers.ticker_normalizer import normalize_ticker
        assert normalize_ticker("I:VIX", "databento") == "I:VIX"
        assert normalize_ticker("SPY", "databento") == "SPY"
        assert "Unknown data provider" not in caplog.text

    def test_config_keys_known(self):
        from helpers.config_validator import KNOWN_KEYS
        for k in ("databento_api_secret_name", "databento_dataset",
                  "databento_futures_dataset", "databento_max_cost_usd"):
            assert k in KNOWN_KEYS

    def test_survivorship_warns_not_unknown(self, caplog):
        from helpers.survivorship import get_delisting_dates
        assert get_delisting_dates(["AAPL"], "databento", {}) == {}
        assert "does not support delisting" in caplog.text


# ---------------------------------------------------------------------------
# main.py S1 guard (subprocess, same harness as tests/test_main_cli.py)
# ---------------------------------------------------------------------------

class TestContinuousFuturesInstrument:
    """QA finding: ES.c.0 resolved as an equity with point_value 1."""

    def test_resolves_as_future_with_real_point_value(self):
        from helpers.instruments import resolve_instrument, parse_root
        inst = resolve_instrument("ES.c.0", {})
        assert inst.asset_class == "future" and inst.point_value == 50.0
        assert parse_root("NQ.v.0") == "NQ" and parse_root("ES.c.0") == "ES"

    def test_matches_contract_month_instrument(self):
        from helpers.instruments import resolve_instrument
        a, b = resolve_instrument("ES.c.0", {}), resolve_instrument("ESM6", {})
        assert (a.point_value, a.tick_size, a.margin_mode, a.calendar) == \
               (b.point_value, b.tick_size, b.margin_mode, b.calendar)

    @pytest.mark.parametrize("sym", ["BRK.B", "es.c.0", "ZZZZ.c.0"])
    def test_non_matches_stay_equity(self, sym):
        from helpers.instruments import resolve_instrument
        assert resolve_instrument(sym, {}).asset_class == "equity"


class TestRefusalsAreNeverSwallowed:
    """Review #3: every fetch path must stop the run on a Databento refusal."""

    def _refusing_fetcher(self, *a, **k):
        raise svc.DatabentoCostLimitError("over the cap")

    def test_extra_symbols_reraises_refusal(self):
        from helpers.extra_symbols import fetch_extra_symbols
        cfg = {"data_provider": "databento", "start_date": "2024-07-02", "end_date": "2024-12-31",
               "pit_warmup_days": 0}
        with pytest.raises(svc.DatabentoCostLimitError):
            fetch_extra_symbols({"S": {"efa": "EFA"}}, cfg, self._refusing_fetcher)

    def test_extra_symbols_still_tolerates_ordinary_errors(self):
        from helpers.extra_symbols import fetch_extra_symbols
        cfg = {"data_provider": "databento", "start_date": "2024-07-02", "end_date": "2024-12-31",
               "pit_warmup_days": 0}
        def broken(*a, **k):
            raise RuntimeError("503")
        dfs, failed = fetch_extra_symbols({"S": {"efa": "EFA"}}, cfg, broken)
        assert dfs == {} and failed == ["EFA"]

    def test_intrabar_fetch_exits_on_refusal(self):
        import main
        cfg = {"data_provider": "databento", "start_date": "2024-07-02", "end_date": "2024-12-31"}
        with patch.dict(main.CONFIG, {"data_provider": "databento"}), \
             patch.object(main, "get_data_service", return_value=self._refusing_fetcher):
            with pytest.raises(SystemExit) as exc:
                main._build_intrabar_data({"AAPL": None}, cfg)
        assert exc.value.code == 1


class TestMainKeyGuard:
    @pytest.fixture(autouse=True)
    def _no_leftover_run_folders(self):
        """These subprocess runs write output/runs/<run_id>/: remove the ones they create."""
        import shutil
        runs = Path(__file__).resolve().parent.parent / "output" / "runs"
        before = set(runs.iterdir()) if runs.is_dir() else set()
        yield
        after = set(runs.iterdir()) if runs.is_dir() else set()
        for d in after - before:
            shutil.rmtree(d, ignore_errors=True)

    def _run(self, tmp_path, key):
        from tests import _wrapper_harness as harness
        return harness.run_wrapper(
            tmp_path, {"data_provider": "databento", "price_adjustment": "none"},
            ("--dry-run",), env={"DATABENTO_API_KEY": key, "POLYGON_API_KEY": ""})

    def test_missing_key_exits_one_before_dry_run(self, tmp_path):
        r = self._run(tmp_path, "")
        assert r.returncode == 1
        assert "DATABENTO_API_KEY is not set" in r.stdout
        assert "[DRY RUN]" not in r.stdout + r.stderr

    def test_total_return_fails_at_startup(self, tmp_path):
        # QA finding: the refusal used to surface mid-run as FATAL with rc=0.
        from tests import _wrapper_harness as harness
        r = harness.run_wrapper(
            tmp_path, {"data_provider": "databento", "price_adjustment": "total_return"},
            ("--dry-run",), env={"DATABENTO_API_KEY": "db-test-key", "POLYGON_API_KEY": ""})
        assert r.returncode == 1
        assert "serves unadjusted prices" in r.stdout
        assert "[DRY RUN]" not in r.stdout + r.stderr

    def test_cli_only_setup_reaches_dry_run(self, tmp_path):
        # A new user with an untouched config.py: everything from the command line.
        from tests import _wrapper_harness as harness
        r = harness.run_wrapper(
            tmp_path, {}, ("--provider", "databento", "--set", "price_adjustment=none", "--dry-run"),
            env={"DATABENTO_API_KEY": "db-test-key", "POLYGON_API_KEY": ""})
        assert r.returncode == 0, r.stdout + r.stderr
        assert "[DRY RUN]" in r.stderr and "databento" in r.stderr

    def test_cli_provider_without_adjustment_explains_fix(self, tmp_path):
        from tests import _wrapper_harness as harness
        r = harness.run_wrapper(
            tmp_path, {}, ("--provider", "databento", "--dry-run"),
            env={"DATABENTO_API_KEY": "db-test-key", "POLYGON_API_KEY": ""})
        assert r.returncode == 1
        assert "--set price_adjustment=none" in r.stdout

    def test_key_present_reaches_dry_run(self, tmp_path):
        # Also proves the Polygon guard does not fire for a Databento user.
        r = self._run(tmp_path, "db-test-key")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "[DRY RUN]" in r.stderr
        assert "databento" in r.stderr
