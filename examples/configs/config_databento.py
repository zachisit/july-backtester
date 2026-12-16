# examples/configs/config_databento.py
"""
CONFIG EXAMPLE: Databento Data Provider
=======================================
Backtests a small US equity basket on Databento's official consolidated daily
bars (dataset EQUS.SUMMARY).

Databento is PAY-PER-USE. Every request is priced first (a free call), and
"databento_max_cost_usd" caps the run's total spend. This example (5 symbols, ~2.5 years of
daily bars) costs well under $0.01, and repeat runs within 24h come from the
local cache at no cost.

How to use:
    1. pip install -r requirements.txt          (installs the databento client)
    2. Add your key to .env in the project root:
           DATABENTO_API_KEY=db-xxxxxxxxxxxxxxxxxxxxxxxxxxxxx
    3. Copy this file to the project root as config.py:
           cp examples/configs/config_databento.py config.py
    4. Check the setup without fetching anything:
           python main.py --dry-run
    5. Run it:
           python main.py

Things to know:
    - Bars are UNADJUSTED (as traded), so price_adjustment must be "none".
      The run stops at startup otherwise. Split days show as price jumps.
    - Official daily stock bars start 2024-07-02. Earlier start dates are moved
      forward with a warning.
    - Index tickers (I:VIX, I:TNX) are not available. Strategies that depend
      on them are skipped, so this example leaves them out of comparison_tickers.
    - Futures: use Databento continuous symbols such as "ES.c.0" (front month,
      not back-adjusted) or contract months such as "ESH7".
"""

from datetime import datetime

CONFIG = {
    # --- Data Provider ---
    "data_provider": "databento",
    "price_adjustment": "none",          # required: Databento bars are unadjusted
    "databento_max_cost_usd": 5.0,       # cap on this run's TOTAL Databento spend (USD)
    # Optional overrides (defaults shown):
    # "databento_api_secret_name": "DATABENTO_API_KEY",
    # "databento_dataset": None,          # None = EQUS.SUMMARY daily / XNAS.ITCH intraday
    # "databento_futures_dataset": "GLBX.MDP3",

    # --- Backtest Period ---
    "start_date": "2024-07-02",           # first day of EQUS.SUMMARY
    "end_date": datetime.now().strftime("%Y-%m-%d"),
    "pit_warmup_days": 0,                 # no Databento daily bars before the start

    # --- Capital ---
    "initial_capital": 100000.0,

    # --- What to Test ---
    "portfolios": {
        "Databento Mega Caps": ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"],
    },

    # --- Benchmarks (no index tickers: Databento does not serve them) ---
    "benchmark_symbol": "SPY",
    "comparison_tickers": [
        {"symbol": "SPY", "role": "both"},
        {"symbol": "QQQ", "role": "benchmark"},
    ],

    # --- Timeframe ---
    "timeframe": "D",
    "timeframe_multiplier": 1,

    # --- Position Sizing ---
    "allocation_per_trade": 0.10,
    "max_pct_adv": 0.05,

    # --- Execution ---
    "execution_time": "open",

    # --- Stop Loss ---
    "stop_loss_configs": [
        {"type": "none"},
    ],

    # --- Costs ---
    "slippage_pct": 0.0005,
    "commission_per_share": 0.002,
    "risk_free_rate": 0.05,

    # --- Monte Carlo ---
    "min_trades_for_mc": 50,
    "num_mc_simulations": 1000,
    "mc_sampling": "iid",
    "mc_block_size": None,

    # --- Walk-Forward Analysis ---
    "wfa_split_ratio": 0.80,
    "wfa_folds": None,
    "wfa_min_fold_trades": 5,

    # --- Output ---
    "save_individual_trades": True,
    "save_only_filtered_trades": False,
    "upload_to_s3": False,

    # --- Filters (show everything) ---
    "mc_score_min_to_show_in_summary": -9999,
    "min_pandl_to_show_in_summary": -9999,
    "max_acceptable_drawdown": 1.0,
    "min_performance_vs_spy": -9999,
    "min_performance_vs_qqq": -9999,
    "show_qqq_losers": False,

    # --- Strategy Selection ---
    # Short history: pick strategies whose indicators warm up quickly.
    "strategies": ["SMA Crossover (20d/50d)", "MACD Crossover (12/26/9)"],

    # --- Extras ---
    "sensitivity_sweep_enabled": False,
    "noise_injection_pct": 0.0,
    "export_ml_features": False,
    "rolling_sharpe_window": 126,
    "volume_impact_coeff": 0.0,
    "htb_rate_annual": 0.02,
    "min_bars_required": 100,
}
