# helpers/simulations.py

import pandas as pd
import numpy as np
from config import CONFIG

def calculate_advanced_metrics(pnl_list, portfolio_timeline, duration_list, initial_capital=None):
    """Trade and equity-curve metrics for one simulation.

    ``initial_capital`` (#612): the account value before the first bar in
    ``portfolio_timeline``. When given, the first bar's return is measured
    against it, the running peak starts at it, and Calmar's annual return is
    final equity / initial_capital. It is never added to the curve, so bar
    counts and the span stay those of the end-of-bar observations. ``None``
    keeps the curve-only behaviour, for curves that already start at the
    starting balance (rotation).
    """
    metrics = {"max_drawdown": 0, "profit_factor": 0, "win_rate": 0, "sharpe_ratio": 0, "calmar_ratio": 0, "avg_trade_duration": 0}
    if not pnl_list: return metrics
    
    wins = [p for p in pnl_list if p > 0]
    losses = [p for p in pnl_list if p < 0]
    
    metrics["win_rate"] = len(wins) / len(pnl_list) if pnl_list else 0
    if losses:
        metrics["profit_factor"] = sum(wins) / abs(sum(losses))
    elif wins:
        metrics["profit_factor"] = np.inf
    else:
        metrics["profit_factor"] = 0
    
    if duration_list:
        metrics["avg_trade_duration"] = np.mean(duration_list)

    if not portfolio_timeline.empty and len(portfolio_timeline) > 1:
        bar_returns = portfolio_timeline.pct_change()
        if initial_capital is not None:
            bar_returns.iloc[0] = portfolio_timeline.iloc[0] / initial_capital - 1
        bar_returns = bar_returns.dropna()
        if len(bar_returns) > 1:
            from helpers.timeframe_utils import get_bars_per_year
            bars_per_year = get_bars_per_year(CONFIG)
            rf_per_bar = (1 + CONFIG.get("risk_free_rate", 0.05)) ** (1 / bars_per_year) - 1
            excess_returns = bar_returns - rf_per_bar
            metrics["sharpe_ratio"] = (excess_returns.mean() / excess_returns.std()) * np.sqrt(bars_per_year) if excess_returns.std() > 0 else 0
        
        running_peak = portfolio_timeline.expanding(min_periods=1).max()
        if initial_capital is not None:
            running_peak = running_peak.clip(lower=initial_capital)
        drawdown = (portfolio_timeline - running_peak) / running_peak
        metrics["max_drawdown"] = abs(drawdown.min())
        
        duration_years = (portfolio_timeline.index[-1] - portfolio_timeline.index[0]).days / 365.25
        if duration_years > 0:
            start_value = portfolio_timeline.iloc[0] if initial_capital is None else initial_capital
            annual_return = (portfolio_timeline.iloc[-1] / start_value) ** (1 / duration_years) - 1
            metrics["calmar_ratio"] = annual_return / metrics["max_drawdown"] if metrics["max_drawdown"] > 0 else np.inf

        # --- Recovery time ---
        # For each drawdown trough, find how many calendar days until equity returns to the prior peak.
        metrics["max_recovery_days"] = None
        metrics["avg_recovery_days"] = None
        in_drawdown = portfolio_timeline < running_peak
        recovery_days_list = []
        i = 0
        tl_vals = portfolio_timeline.values
        tl_idx  = portfolio_timeline.index
        n = len(tl_vals)
        while i < n:
            if in_drawdown.iloc[i]:
                # Find trough start
                dd_start = i
                # Scan forward until recovery (equity >= peak at dd_start) or end of series
                peak_val = running_peak.iloc[dd_start]
                j = dd_start + 1
                while j < n and tl_vals[j] < peak_val:
                    j += 1
                if j < n:  # full recovery found
                    days = (tl_idx[j] - tl_idx[dd_start]).days
                    if days > 0:
                        recovery_days_list.append(days)
                i = j + 1
            else:
                i += 1
        if recovery_days_list:
            metrics["max_recovery_days"] = int(max(recovery_days_list))
            metrics["avg_recovery_days"] = round(float(np.mean(recovery_days_list)), 1)
    else:
        metrics["max_recovery_days"] = None
        metrics["avg_recovery_days"] = None

    return metrics


def calculate_rolling_sharpe(portfolio_timeline, window=126, risk_free_rate=None):
    """Compute the rolling annualised Sharpe ratio over a sliding window.

    Parameters
    ----------
    portfolio_timeline : pd.Series
        Daily equity curve (index = dates, values = portfolio value).
    window : int
        Rolling window in trading days. Default 126 (~6 months).
    risk_free_rate : float or None
        Annual risk-free rate. Defaults to ``CONFIG["risk_free_rate"]`` (0.05).

    Returns
    -------
    pd.Series of rolling Sharpe values.  The first ``window - 1`` entries are
    NaN (insufficient history).  Windows with zero excess-return std are NaN
    (not inf).
    """
    if risk_free_rate is None:
        risk_free_rate = float(CONFIG.get("risk_free_rate", 0.05))
    from helpers.timeframe_utils import get_bars_per_year
    bars_per_year = get_bars_per_year(CONFIG)
    rf_per_bar = (1.0 + risk_free_rate) ** (1.0 / bars_per_year) - 1.0
    bar_returns = portfolio_timeline.pct_change()
    excess = bar_returns - rf_per_bar
    roll_mean = excess.rolling(window=window, min_periods=window).mean()
    roll_std  = excess.rolling(window=window, min_periods=window).std()
    return roll_mean / roll_std.replace(0, float("nan")) * (bars_per_year ** 0.5)