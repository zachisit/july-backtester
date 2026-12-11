"""
Regression tests: calculate_sortino_ratio() downside deviation must average
the squared shortfall over ALL observations (above-MAR bars contribute 0),
not over only the below-MAR bars.

Standard definition (Sortino & Price):
    DD = sqrt( mean( min(r - MAR, 0) ** 2 ) )   # mean over all N bars
"""
import numpy as np
import pandas as pd
import pytest

from trade_analyzer import calculations


def _textbook_sortino(returns, mar_daily, periods):
    shortfall = np.minimum(returns - mar_daily, 0.0)
    dd = np.sqrt((shortfall ** 2).mean())
    return (returns.mean() - mar_daily) / dd * np.sqrt(periods)


def test_sortino_hand_computed_one_loss_in_four_bars():
    # rf=0 -> MAR=0.  Mean = +0.01.  Shortfalls = [0, 0, 0, -0.02].
    # DD = sqrt(0.0004 / 4) = 0.01  ->  daily Sortino = 1.0
    r = pd.Series([0.02, 0.02, 0.02, -0.02])
    got = calculations.calculate_sortino_ratio(r, 0.0, 252)
    assert got == pytest.approx(np.sqrt(252), rel=1e-9)


def test_sortino_matches_textbook_with_nonzero_mar():
    rng = np.random.default_rng(7)
    r = pd.Series(rng.normal(0.0006, 0.01, 500))
    rf = 0.05
    mar_daily = (1 + rf) ** (1 / 252) - 1
    got = calculations.calculate_sortino_ratio(r, rf, 252)
    assert got == pytest.approx(_textbook_sortino(r, mar_daily, 252), rel=1e-9)


def test_sortino_with_extra_winning_bars_matches_textbook():
    base = [0.01, -0.02, 0.015, -0.01, 0.02]
    padded = pd.Series(base + [0.01] * 20)
    got = calculations.calculate_sortino_ratio(padded, 0.0, 252)
    assert got == pytest.approx(_textbook_sortino(padded, 0.0, 252), rel=1e-9)

def test_sortino_hand_computed_with_positive_mar():
    # trading_days=1 -> MAR per period equals rf exactly (1% here).
    # returns: +3%, -1%, +2%, -3%  -> mean = +0.25%, excess over MAR = -0.75%
    # shortfalls vs MAR: [0, -2%, 0, -4%] -> squares sum = 0.0020
    # DD = sqrt(0.0020 / 4) = sqrt(0.0005) = 0.0223606797749979
    # Sortino = -0.0075 / 0.0223606797749979 = -0.33541019662496845
    r = pd.Series([0.03, -0.01, 0.02, -0.03])
    got = calculations.calculate_sortino_ratio(r, 0.01, 1)
    assert got == pytest.approx(-0.33541019662496845, rel=1e-9)


def test_sortino_all_bars_above_mar_is_inf():
    r = pd.Series([0.01, 0.02, 0.03])
    assert calculations.calculate_sortino_ratio(r, 0.0, 252) == np.inf


def test_sortino_too_few_bars_is_nan():
    assert np.isnan(calculations.calculate_sortino_ratio(pd.Series(dtype=float), 0.0, 252))
    assert np.isnan(calculations.calculate_sortino_ratio(pd.Series([0.01]), 0.0, 252))


def test_sortino_constant_zero_returns_is_nan():
    r = pd.Series([0.0, 0.0, 0.0, 0.0])
    assert np.isnan(calculations.calculate_sortino_ratio(r, 0.0, 252))


def test_sortino_ignores_nan_bars():
    r = pd.Series([0.02, 0.02, 0.02, -0.02])
    with_nan = pd.Series([0.02, np.nan, 0.02, 0.02, -0.02])
    assert calculations.calculate_sortino_ratio(with_nan, 0.0, 252) == pytest.approx(
        calculations.calculate_sortino_ratio(r, 0.0, 252), rel=1e-9)
