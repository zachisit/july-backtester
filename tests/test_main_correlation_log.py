"""#608: main.py must not say the correlation matrix was saved when no file was
written. Goes through main.main() on a synthetic CSV folder."""
import sys
import logging
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import main as main_mod
from helpers.indicators import sma_crossover_logic


def _sma_logic(df, **kwargs):  # the engine also passes symbol=
    return sma_crossover_logic(df, fast=kwargs["fast"], slow=kwargs["slow"])


def _sma(fast, slow):
    return {"logic": _sma_logic, "dependencies": [],
            "params": {"fast": fast, "slow": slow}}


@pytest.mark.parametrize("strategies, written", [
    ({"SMA 20/50": _sma(20, 50)}, False),
    ({"SMA 20/50": _sma(20, 50), "SMA 10/100": _sma(10, 100)}, True),
])
def test_correlation_log_matches_the_file(tmp_path, monkeypatch, caplog, strategies, written):
    caplog.set_level(logging.INFO)
    dates = pd.bdate_range("2018-01-01", periods=1500)
    close = 100 + 20 * np.sin(np.arange(len(dates)) / 80)
    data = tmp_path / "csv"
    data.mkdir()
    frame = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                          "Close": close, "Volume": 1_000_000}, index=dates)
    for symbol in ("AAA", "SPY"):
        frame.to_csv(data / f"{symbol}.csv", index_label="Date")
    monkeypatch.chdir(tmp_path)  # the run folder lands in tmp
    monkeypatch.setattr(sys, "argv", ["main.py"])
    with patch.dict("config.CONFIG", {
        "data_provider": "csv", "csv_data_dir": str(data),
        "start_date": "2019-01-01", "end_date": "2023-09-29",
        "portfolios": {"One": ["AAA"]},
        "comparison_tickers": [{"symbol": "SPY", "role": "both", "label": "SPY"}],
        "stop_loss_configs": [{"type": "none"}], "max_workers": 1,
    }), patch.object(main_mod, "get_active_strategies", return_value=strategies):
        main_mod.main()

    log = caplog.text
    files = list(tmp_path.rglob("*_strategy_correlation.csv"))
    assert bool(files) is written
    assert ("Correlation matrix saved" in log) is written
    assert ("Correlation matrix skipped" in log) is not written
