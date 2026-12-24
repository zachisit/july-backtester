"""profit_factor when no trade has a loss: all-zero P&L is not a perfect score."""
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from helpers.simulations import calculate_advanced_metrics


def _flat_curve(n=50):
    idx = pd.date_range("2020-01-01", periods=n, freq="B")
    return pd.Series([100000.0] * n, index=idx)


def test_all_zero_pnl_trades_profit_factor_is_not_inf():
    m = calculate_advanced_metrics([0.0, 0.0], _flat_curve(), [1, 1])
    assert m["profit_factor"] == 0


def test_wins_without_losses_is_still_inf():
    m = calculate_advanced_metrics([10.0, 5.0], _flat_curve(), [1, 1])
    assert m["profit_factor"] == np.inf


def test_wins_and_losses_ratio_unchanged():
    m = calculate_advanced_metrics([10.0, -5.0], _flat_curve(), [1, 1])
    assert m["profit_factor"] == 2.0
