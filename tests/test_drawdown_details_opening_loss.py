# tests/test_drawdown_details_opening_loss.py
"""
The report's drawdown periods are measured from $0, the profit before the
first trade, so a losing first trade is already a drawdown (#679).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import pytest

from trade_analyzer._pdf_v3 import _plot_worst_drawdowns
from trade_analyzer.calculations import calculate_drawdown_details
from trade_analyzer.report_generator import generate_drawdown_summary


def _details(profits):
    dates = pd.Series(pd.bdate_range("2024-01-02", periods=len(profits)))
    return calculate_drawdown_details(pd.Series(profits, dtype=float).cumsum(), dates)


@pytest.mark.parametrize("profits, trough_index", [
    ([-5000, 1000, 1000, 6000], 0),
    ([-3000, -2000, 1000, 6000], 1),
])
def test_opening_loss_that_recovers_is_one_period_from_zero(profits, trough_index):
    amount, percent, max_amount, max_percent, periods = _details(profits)

    assert max_amount == 5000.0
    assert max_percent == 100.0
    assert amount.iloc[0] == -profits[0]
    assert percent.tolist() == [100.0, 100.0, 100.0, 0.0]

    assert len(periods) == 1
    row = periods.iloc[0]
    assert (row["Start_Index"], row["Trough_Index"], row["End_Index"]) == (0, trough_index, 3)
    assert (row["Peak_Value"], row["Trough_Value"], row["DD_Amount"]) == (0.0, -5000.0, 5000.0)
    assert row["Start_Date"] == pd.Timestamp("2024-01-02")
    assert row["End_Date"] == pd.Timestamp("2024-01-05")


def test_opening_loss_that_never_recovers_stays_open():
    _, _, max_amount, _, periods = _details([-5000, 1000, -2000, 1000])

    assert max_amount == 6000.0
    assert len(periods) == 1
    row = periods.iloc[0]
    assert (row["Start_Index"], row["Trough_Index"]) == (0, 2)
    assert (row["Peak_Value"], row["DD_Amount"], row["End_Value"]) == (0.0, 6000.0, -5000.0)
    assert pd.isna(row["End_Index"]) and pd.isna(row["End_Date"])


def test_winning_first_trade_keeps_its_table():
    """The expected values come from the code before #679."""
    amount, percent, max_amount, max_percent, periods = _details(
        [5000, -1000, 500, 6000, -9000, -4000, 1000, 500])

    assert amount.tolist() == [0, 1000, 500, 0, 9000, 13000, 12000, 11500]
    assert percent.tolist() == pytest.approx([0, 20, 10, 0, 9000 / 105, 100, 100, 100])
    assert (max_amount, max_percent) == (13000.0, 100.0)

    ts = pd.Timestamp
    expected = pd.DataFrame({
        "Start_Index": [0, 3], "Trough_Index": [1, 5], "End_Index": [3.0, None],
        "Peak_Value": [5000.0, 10500.0], "Trough_Value": [4000.0, -2500.0],
        "End_Value": [10500.0, -1000.0],
        "Start_Date": [ts("2024-01-02"), ts("2024-01-05")],
        "Trough_Date": [ts("2024-01-03"), ts("2024-01-09")],
        "End_Date": [ts("2024-01-05"), pd.NaT],
        "DD_Amount": [1000.0, 13000.0], "Duration_Trades": [3, 5],
        "Recovery_Trades": [2.0, None], "Duration_Days": [3, 6],
        "Recovery_Days": [2.0, None],
    })
    pd.testing.assert_frame_equal(periods, expected, check_dtype=False)


@pytest.mark.parametrize("profits, end, duration", [
    ([-5000, 1000, 1000, 6000], "2024-01-05", "3"),
    ([-5000, 1000, 1000, 1000], "Ongoing", "3"),
])
def test_report_lists_the_opening_loss(profits, end, duration):
    _, _, _, max_percent, periods = _details(profits)

    _, text = generate_drawdown_summary(periods, max_percent, 4.0)

    assert text.splitlines()[-1].split() == [
        "2024-01-02", "2024-01-02", end, duration, "5,000.00", "0.00"]
    assert "Max System Drawdown (Based on Equity %):      4.00%" in text


def test_pdf_shades_an_opening_loss():
    _, _, _, _, periods = _details([-5000, 1000, 1000, 6000])
    equity = pd.Series(
        [95_000.0, 96_000.0, 97_000.0, 103_000.0],
        index=pd.bdate_range("2024-01-02", periods=4))

    fig, ax = plt.subplots()
    try:
        _plot_worst_drawdowns(ax, equity, periods)
        assert len(ax.patches) == 1
    finally:
        plt.close(fig)
