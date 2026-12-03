"""
tests/test_main_parquet_index_deps.py

#521 / PR #522 review: the Parquet reader resolved ``I:VIX`` to the
``$VIX`` index file when it was called directly. But ``main.py``'s
comparison/dependency loop called ``normalize_ticker(symbol, "parquet")``
first, which strips ``I:``. So the reader got a bare ``VIX``, which isn't
index-prefixed, and loaded ``VIX.parquet``: VIX the stock (187.09 on
2023-11-14 against 14.16 for the index). ``I:TNX`` loaded the bare stock
the same way.

These tests go through ``main.main()``, not the reader. The folder holds BOTH
spellings: a bare file with stock-like prices and a ``$`` file with index
prices. The tests capture the series the backtester keeps for each
dependency symbol. They stop the run right after the dependency fetch, by
making ``_pick_reference_df`` (its first consumer) record its input and
raise, so no simulation runs.

Synthetic data only. No network.
"""
from __future__ import annotations

import sys
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import main as main_mod

_DATES = pd.bdate_range("2023-11-01", "2023-11-30")

# (bare-stock close, index close). The bare file must never be what a
# dependency symbol resolves to.
_VIX_STOCK, _VIX_INDEX = 187.09, 14.16
_TNX_STOCK, _TNX_INDEX = 52.50, 4.45


def _ohlcv(close: float) -> pd.DataFrame:
    n = len(_DATES)
    c = np.full(n, close)
    df = pd.DataFrame({"Open": c, "High": c, "Low": c, "Close": c,
                       "Volume": np.full(n, 1_000)}, index=_DATES)
    df.index.name = "Date"
    return df


@pytest.fixture
def corpus(tmp_path):
    d = tmp_path / "parquet"
    d.mkdir()
    _ohlcv(_VIX_STOCK).to_parquet(d / "VIX.parquet")
    _ohlcv(_VIX_INDEX).to_parquet(d / "$VIX.parquet")
    _ohlcv(_TNX_STOCK).to_parquet(d / "TNX.parquet")
    _ohlcv(_TNX_INDEX).to_parquet(d / "$TNX.parquet")
    _ohlcv(100.0).to_parquet(d / "SPY.parquet")
    return d


class _StopAfterFetch(Exception):
    pass


def _run_main_capture_windows(tmp_path, monkeypatch, corpus, tickers, extra=None):
    """Run main.main() under the parquet provider and return the per-symbol
    windows it built from the dependency fetch."""
    captured = {}

    def _capture(windows):
        captured.update(windows)
        raise _StopAfterFetch()

    overrides = {
        "data_provider": "parquet",
        "parquet_data_dir": str(corpus),
        "parquet_bare_index_files": False,
        "start_date": "2023-11-01",
        "end_date": "2023-11-30",
        "comparison_tickers": tickers,
        "portfolios": {"Synthetic": ["SPY"]},
    }
    overrides.update(extra or {})
    monkeypatch.chdir(tmp_path)  # run folder + logs land in tmp, not the repo
    monkeypatch.setattr(sys, "argv", ["main.py"])
    with patch.dict("config.CONFIG", overrides), \
            patch.object(main_mod, "_pick_reference_df", _capture):
        main_mod.main()
    assert captured, "main() never reached the dependency consumer; the test is vacuous"
    return captured


_DEPS = [
    {"symbol": "SPY", "role": "both", "label": "SPY"},
    {"symbol": "I:VIX", "role": "dependency"},
    {"symbol": "I:TNX", "role": "dependency"},
]


class TestMainLoadsIndexNotBareStock:
    def test_i_vix_dependency_is_the_index(self, tmp_path, monkeypatch, corpus):
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, _DEPS)
        assert "I:VIX" in w
        close = w["I:VIX"]["Close"]
        assert (close == _VIX_INDEX).all(), (
            f"I:VIX loaded {close.iloc[0]} (the bare VIX stock is {_VIX_STOCK}); "
            f"main.py must not strip I: before the parquet reader (#521)")
        nov14 = close[close.index.normalize().tz_localize(None) == pd.Timestamp("2023-11-14")]
        assert len(nov14) == 1 and nov14.iloc[0] == _VIX_INDEX

    def test_i_tnx_dependency_is_the_index(self, tmp_path, monkeypatch, corpus):
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, _DEPS)
        assert "I:TNX" in w
        close = w["I:TNX"]["Close"]
        assert (close == _TNX_INDEX).all(), (
            f"I:TNX loaded {close.iloc[0]} (the bare TNX stock is {_TNX_STOCK}) (#521)")

    def test_caret_spelling_is_the_index_too(self, tmp_path, monkeypatch, corpus):
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, [
            {"symbol": "SPY", "role": "both", "label": "SPY"},
            {"symbol": "^VIX", "role": "dependency"},
        ])
        assert (w["^VIX"]["Close"] == _VIX_INDEX).all()

    def test_bare_symbol_still_loads_the_bare_file(self, tmp_path, monkeypatch, corpus):
        """An unprefixed request means the file as named: unchanged."""
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, [
            {"symbol": "SPY", "role": "both", "label": "SPY"},
            {"symbol": "VIX", "role": "benchmark", "label": "VIXSTOCK"},
        ])
        assert (w["VIX"]["Close"] == _VIX_STOCK).all()

    def test_no_dollar_file_and_no_opt_in_fails_closed(self, tmp_path, monkeypatch, corpus):
        """Without $VIX and without parquet_bare_index_files, I:VIX is absent
        from the windows; the bare stock is never used in its place."""
        (corpus / "$VIX.parquet").unlink()
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, _DEPS)
        assert "I:VIX" not in w
        assert (w["I:TNX"]["Close"] == _TNX_INDEX).all()

    def test_bare_opt_in_reaches_the_reader_through_main(self, tmp_path, monkeypatch, corpus):
        """parquet_bare_index_files=True (the CSV-convention folder) still works
        through main.py when there is no $ file."""
        (corpus / "$VIX.parquet").unlink()
        w = _run_main_capture_windows(tmp_path, monkeypatch, corpus, _DEPS,
                                      extra={"parquet_bare_index_files": True})
        assert (w["I:VIX"]["Close"] == _VIX_STOCK).all()


class TestOtherProvidersStillNormalised:
    """Only parquet skips main.py's pre-normalisation. The other providers
    still get the provider spelling they got before."""

    @pytest.mark.parametrize("provider,expected", [
        ("yahoo", "^VIX"), ("polygon", "I:VIX"), ("csv", "VIX"), ("norgate", "$VIX"),
    ])
    def test_fetch_symbol(self, provider, expected):
        assert main_mod._comparison_fetch_symbol("I:VIX", provider) == expected

    def test_parquet_fetch_symbol_is_unchanged(self):
        for s in ("I:VIX", "$I:VIX", "^VIX", "$VIX", "VIX", "I:TNX"):
            assert main_mod._comparison_fetch_symbol(s, "parquet") == s
            assert main_mod._comparison_fetch_symbol(s, "PARQUET") == s
