"""
Platform-default configuration for july-backtester.

Edit the values below before running.  Every key is documented; do NOT rename
or remove keys — the engine validates against a known allowlist in
helpers/config_validator.py and will warn on typos.

Research-specific presets (e.g. config_weekly_rsi.py) should NOT be committed
to the repo. Keep experiment configs locally and copy values into this file
temporarily when reproducing an experiment, then restore before committing.
"""
import os
from datetime import datetime

CONFIG = {
    # ============================================================
    # SECTION 1: DATA PROVIDER
    # ============================================================
    # "polygon" | "norgate" | "yahoo" | "csv" | "parquet" | "databento"
    # databento: set DATABENTO_API_KEY in .env and price_adjustment="none"
    # (its bars are unadjusted). Optional keys: databento_dataset,
    # databento_futures_dataset, databento_max_cost_usd (cap on a run's TOTAL spend, default 5.0).
    # polygon_api_secret_name: name of the env-var / .env key that holds the key.
    "data_provider": "polygon",
    "polygon_api_secret_name": "POLYGON_API_KEY",
    # Retries (exponential backoff, honours Retry-After) on HTTP 429/5xx per request. 0 = off.
    "polygon_max_retries": 5,
    # Only used when data_provider = "csv":
    "csv_data_dir": "csv_data",
    # Only used when data_provider = "merged" — root of the built unified
    # Norgate+Polygon store (see src/data/unified_market_data_provider.py).
    # Empty string / unset falls back to data/market_data/merged/. Build the
    # store with `python scripts/build_merged_dataset.py` before switching to
    # "merged"; the provider raises at startup if this path doesn't exist.
    "merged_data_root": os.environ.get("MERGED_DATA_ROOT", ""),

    # ============================================================
    # SECTION 2: BACKTEST PERIOD & CAPITAL
    # ============================================================
    "start_date": "2004-01-01",
    # Today, so runs reach the latest available bar. For a fixed end, use a date
    # such as "2025-12-31", or pass --end for one run.
    "end_date": datetime.now().strftime("%Y-%m-%d"),
    "initial_capital": 100000.0,

    # ============================================================
    # SECTION 3: TIMEFRAME
    # ============================================================
    # "D" = daily  |  "W" = weekly  |  "M" = monthly
    # "H" = hourly  |  "MIN" = minute-level
    "timeframe": "D",
    "timeframe_multiplier": 1,

    # ============================================================
    # SECTION 4: PRICE ADJUSTMENT & BENCHMARKS
    # ============================================================
    # comparison_tickers drives which symbols are downloaded alongside your
    # portfolio.  role="benchmark" → buy-and-hold return column in summary.
    # role="dependency" → available to strategies (spy_df, vix_df).
    # role="both" → benchmark + dependency.
    # A strategy that needs other symbols declares them itself with
    # @register_strategy(extra_symbols={"efa": "EFA"}): fetched only when that
    # strategy is selected, never added here (#569).
    # Use split/dividend-adjusted prices by default. "none" returns raw bars and
    # creates phantom jump trades across splits (e.g. AMZN 20-for-1).
    "price_adjustment": "total_return",
    "benchmark_symbol": "SPY",
    "comparison_tickers": [
        {"symbol": "SPY",   "role": "both"},
        {"symbol": "QQQ",   "role": "benchmark"},
        {"symbol": "I:VIX", "role": "dependency"},
        {"symbol": "I:TNX", "role": "dependency"},
    ],

    # ============================================================
    # SECTION 5: FILE OUTPUT
    # ============================================================
    "save_individual_trades": True,

    # ============================================================
    # SECTION 6: SUMMARY FILTERING
    # ============================================================
    # Strategies below these thresholds are omitted from the printed table.
    # Platform default: show everything (-9999 = no filter). Tighten once you
    # know which strategies are worth following.
    "mc_score_min_to_show_in_summary": -9999,
    "min_pandl_to_show_in_summary": -9999,
    "max_acceptable_drawdown": 1.0,
    "min_performance_vs_spy": -9999.0,
    "min_performance_vs_qqq": -9999.0,
    "save_only_filtered_trades": False,
    "show_qqq_losers": True,

    # ============================================================
    # SECTION 7: PORTFOLIO
    # ============================================================
    # A single ticker:        {"My Run": ["AAPL"]}
    # Pre-built JSON list:    {"Nasdaq 100": "nasdaq_100.json"}
    # PIT universe:           {"NQ100 PIT": "pit:nq100"}  or  "pit:sp500"
    # Norgate watchlist:      {"My WL": "norgate:WatchlistName"}
    "min_bars_required": 200,
    "portfolios": {
        "My Symbols": ["AAPL"],
    },

    # ============================================================
    # SECTION 8: ALLOCATION & EXECUTION
    # ============================================================
    "allocation_per_trade": 0.10,   # fraction of equity per position
    "max_pct_adv": 0.05,            # max order size as % of 20-day avg daily volume
    "execution_time": "open",       # "open" = next-day open fill
    # Under "open", entries are sized (and heat-checked) from equity marked at
    # the fill bar's Open: held positions at that Open, or the prior Close when
    # it is missing (#494). Before 1.17.0 the held book was marked at the Close.
    "roc_thresholds": [0.0, 0.5],

    # ============================================================
    # SECTION 9: STOP LOSS
    # ============================================================
    # {"type": "none"} | {"type": "percentage", "value": 0.05}
    # | {"type": "atr", "multiplier": 2.0}
    # | {"type": "signal_bar", "buffer": 0.005, "bars_back": 0}
    #     Structural stop at the SIGNAL bar's extreme rather than a distance from
    #     entry: long stops under that bar's Low, short stops above its High.
    #     "buffer" (fraction, default 0.0) pads the level away from the printed
    #     extreme so noise doesn't graze it. Static — it does not trail.
    #     "bars_back" (default 0) walks the anchor further back: 1 = the bar
    #     BEFORE the trigger, for setups that defend the level preceding the
    #     reversal bar rather than the reversal bar itself.
    # | {"type": "signal_column", "column": "StopPrice"}
    #     Strategy-supplied stop (issue #548): the strategy returns the level in
    #     the named column next to Signal, set on the ENTRY SIGNAL bar (NaN
    #     elsewhere; later values are ignored). Long: below that bar's Close;
    #     short: above it. Missing / NaN / wrong-side -> no trade, counted as
    #     no_signal_column_stop with a WARNING. Same price scale as the frame
    #     the strategy received (no adjustment applied). "column" is required.
    #     fixed_risk / risk_pct_capped size from it (SECTION 25).
    # Also: {"type": "signal_bar_low", ...} (raw-low structural stop with an
    #     optional ATR trail, issue #501; see the "fixed_risk" block in SECTION 25
    #     and docs/README_full.md), "points" and "trailing_atr". The session-count
    #     "time_stop" and the entry-day "gap_below_stop_on_entry" are set in
    #     SECTION 28.
    "stop_loss_configs": [
        {"type": "none"},
    ],

    # ============================================================
    # SECTION 10: MONTE CARLO
    # ============================================================
    "min_trades_for_mc": 50,
    "num_mc_simulations": 1000,

    # ============================================================
    # SECTION 11: WALK-FORWARD ANALYSIS
    # ============================================================
    "wfa_split_ratio": 0.80,        # 0.80 = 80% IS / 20% OOS; None = disabled
    "wfa_folds": None,              # None = rolling WFA disabled; int >=2 = folds
    "wfa_min_fold_trades": 5,

    # ============================================================
    # SECTION 12: TRADING COSTS
    # ============================================================
    "slippage_pct": 0.0005,         # 5 bps flat bid/ask spread per trade
    "commission_per_share": 0.002,  # $0.002 per share
    "risk_free_rate": 0.05,         # annual, used in Sharpe (US T-bill proxy)

    # ============================================================
    # SECTION 13: STRESS TESTING
    # ============================================================
    "noise_injection_pct": 0.0,     # 0.0 = disabled; 0.01 = ±1% price noise

    # ============================================================
    # SECTION 14: STRATEGY SELECTION
    # ============================================================
    # "all" = run every registered plugin.
    # Or a list of exact names: ["RSI Mean Reversion (14/30)", "MACD Crossover"]
    "strategies": "all",

    # ============================================================
    # SECTION 15: SENSITIVITY SWEEP
    # ============================================================
    "sensitivity_sweep_enabled": False,
    "sensitivity_sweep_pct": 0.20,
    "sensitivity_sweep_steps": 2,
    "sensitivity_sweep_min_val": 2,

    # ============================================================
    # SECTION 16: ROLLING SHARPE
    # ============================================================
    "rolling_sharpe_window": 126,   # trading days; 0 or None = disable

    # ============================================================
    # SECTION 17: SHORT SELLING BORROW COST
    # ============================================================
    "htb_rate_annual": 0.0,         # 0.0 = disabled (long-only default); set to e.g. 0.02 for short strategies
    # Equity short buying power (#430): each open equity short reserves
    # notional * this fraction of cash as collateral, released on cover. New
    # entries (long or short) can only use cash minus the reserved collateral,
    # so 0.5 with allocation_per_trade=0.10 caps the short book near 2x gross.
    # 0.0 = legacy behaviour (shorts reserve nothing; unbounded gross leverage).
    "short_margin_requirement": 0.5,

    # ============================================================
    # SECTION 18: MONTE CARLO SAMPLING
    # ============================================================
    "mc_sampling": "iid",           # "iid" = independent; "block" = block-bootstrap;
                                    # "auto" = block for a concentrated_futures smoothness
                                    # profile, else iid (calibrates the MC "DD-Understated"
                                    # verdict for single-instrument regime-dependent strategies)
    "mc_block_size": None,          # None = auto floor(sqrt(N))
    "random_seed": None,            # None = unseeded (legacy: MC / bootstrap p-value / noise differ
                                    # run to run). An int (e.g. 42) makes MC scores, the edge p-value
                                    # and noise injection reproducible; seeds are derived per
                                    # portfolio+strategy / symbol, independent of worker assignment (#439)

    # ============================================================
    # SECTION 18b: CURVE-SMOOTHNESS VERDICT PROFILE
    # ============================================================
    # Which threshold set the SMOOTH/ACCEPTABLE/ROUGH verdict is judged against
    # (see helpers/smoothness_profiles.py). The equity thresholds assume a
    # steadily-compounding, many-name book; a concentrated / event-driven
    # strategy (e.g. a single-instrument futures breakout) structurally trips
    # them even when working as intended.
    #   "auto"                 -> derive per strategy from the portfolio's
    #                             instrument asset class (futures -> looser
    #                             "concentrated_futures" profile, else "equity").
    #   "equity"               -> force the legacy equity thresholds.
    #   "concentrated_futures" -> force the looser concentrated profile.
    "smoothness_profile": "auto",

    # ============================================================
    # SECTION 19: VOLUME-BASED MARKET IMPACT
    # ============================================================
    "volume_impact_coeff": 0.0,     # 0.0 = disabled; 0.1 = mild institutional

    # ============================================================
    # SECTION 20: MISC OUTPUT
    # ============================================================
    "export_ml_features": False,

    # ============================================================
    # SECTION 24: DETERMINISTIC ENTRY QUEUE (#160)
    # ============================================================
    # Controls the order in which symbols are evaluated for entry when multiple
    # signals fire on the same bar and capital can only fill a subset.
    # "alphabetical" (default) — A→Z, reproducible and Alpaca-replicable
    # "signal_date"            — earlier-signalling symbols get priority. On
    #                            daily bars every same-bar signal shares one
    #                            signal_date, so ties fall through to the symbol:
    #                            it is effectively ALPHABETICAL on same-bar ties.
    # "random_seed"            — a different shuffle every bar, seeded from
    #                            (entry_random_seed, date): reproducible for a
    #                            given seed; run several seeds for a sensitivity
    #                            distribution (#412)
    # "score"                  — by the strategy's per-bar `entry_score` column
    #                            at the signal bar (#500); see the keys below
    "entry_priority": "alphabetical",
    "entry_random_seed": 42,

    # Whether a bar qualifies as an ENTRY at all.
    # "edge" (default)  — enter only on the transition INTO the entry state,
    #                     matching how the live scanner triggers
    #                     (`last == 1 and prev != 1`).
    # "level"           — enter on any bar whose signal reads the entry value.
    #                     Strategies emitting a forward-filled state series make
    #                     every hold bar entry-eligible under this mode.
    #
    # DEFAULT FLIPPED TO "edge" (#401). Under "level" a forward-filled state
    # series re-entered on the SAME BAR a stop closed the position (under
    # execution_time="open" the open_exec_same_bar_reentry_guard, #483, now
    # refuses that re-entry; "close" runs are not guarded) — measured
    # 2 trades where the strategy emitted one decision — and WHICH bar gets
    # taken becomes a function of book size. 29 of 50 functions in
    # helpers/indicators.py forward-fill, so the default library is hold-state
    # and was exposed by default. This key is read ONCE PER RUN, so opting
    # individual strategies in was never expressible; the only two options were
    # "everyone" or "nobody", and "nobody" meant stable-but-wrong numbers.
    #
    # TWO CONSEQUENCES OF "edge" BEYOND THE LATE-ENTRY FIX, both intended:
    #   * A STOPPED-OUT POSITION DOES NOT RE-ENTER while the state signal is
    #     still held. Level mode re-enters on the next bar (the series still
    #     reads 1); edge mode waits for a transition that will not come until
    #     the strategy actually re-signals. A live scanner triggering on
    #     `last == 1 and prev != 1` behaves the same way, which is the point —
    #     but on a stopped strategy this moves results more than the capacity
    #     path this option was written for.
    #   * ON A CONTESTED BOOK IT RE-PLANS, IT DOES NOT ONLY SUBTRACT. Skipping
    #     a late entry frees the capital that entry would have consumed, and
    #     that capital goes to whatever else is competing on the bar — so a
    #     surviving trade can change SIZE, and a symbol can end up with MORE
    #     trades than level mode gave it. On the docs/ENTRY_TRIGGER_DELTA.md
    #     book (30 large caps, 2018-2026) that happened for 1 strategy of 130
    #     (+1.7%); totals fell 21%. Net subtraction, but not strictly a filter.
    #
    # ONLY an exact "level" selects level (case/whitespace ignored); any other
    # value runs as "edge" -- None silently (it means unset), a typo with a
    # config_validator warning.
    # A held -2 (hold-state SHORT) holds the short: -2 is not a cover signal.
    # Asymmetry to know: -2 exits a long, but 1 does not cover a short, so a
    # direct -2 -> 1 stays short; a flip needs a -1 bar in between.
    "entry_trigger": "edge",
    # Score priority + per-bar limits (issue #500). entry_priority="score" takes
    # a bar's entries in order of the strategy's `entry_score` column (read at
    # the signal bar), descending unless entry_score_ascending=True, ties
    # alphabetical. No entry_score column -> the run fails (no silent fallback).
    "entry_score_ascending": False,
    # Per-bar caps on NEW entries, applied after cash / ADV / heat in priority
    # order; a candidate that fails is skipped and the next one is tried.
    "max_new_positions_per_bar": None,   # int, or None = no limit
    "max_new_risk_per_bar": None,        # fraction of equity: sum of shares*(entry-stop)
    # Candidate audit log: every signalled entry with its score, whether it was
    # taken and why not (cash | heat | bar_risk | bar_count | adv | zero_size | duplicate_symbol
    # | same_bar_reentry | pit | gap_below_stop). Saved as *_entry_candidates.csv.
    "log_entry_candidates": False,
    # Shadow outcome for budget-skipped candidates (needs log_entry_candidates):
    # each is re-run alone through the same engine. Slow on busy universes.
    "shadow_skipped_candidates": False,
    "shadow_horizon_bars": 260,

    # ============================================================
    # SECTION 21: VERBOSE SUMMARY TABLE
    # ============================================================
    # When False (default), terminal summary tables show a compact
    # 7-column view: Strategy, P&L (%), vs. SPY (B&H), Sharpe,
    # Max DD, MC Score, WFA Verdict.
    # When True, two more tables are printed: Extended Metrics and Robustness
    # (benchmark columns beyond the first depend on the benchmarks configured).
    # Override at runtime with: python main.py --verbose
    "verbose_output": False,
    "exclude_open_positions": False,
    "upload_to_s3": False,
    "s3_reports_bucket": "",

    # ============================================================
    # SECTION 23: SURVIVORSHIP BIAS
    # ============================================================
    # Include delisted/failed companies in backtests to avoid survivorship bias.
    # Only Norgate and Polygon support delisting data.
    # Yahoo and CSV providers will log a warning if enabled.
    "include_delisted": False,

    # How to price force-closed positions when a stock is delisted:
    # "last_close" — use the last known Close price (default, realistic)
    # "zero" — assume total loss (conservative, stress-test scenario)
    "delisting_price_assumption": "last_close",

    # Opt-in parquet delisting adapter (Phase 0A).
    # True = get_delisting_dates() audits the corpus: a dated TICKER-YYYYMM
    # file proves the security TERMINATED but not WHEN (a file can be
    # truncated inside its stamp month, PR #574 round-2), so it gets a date
    # only when parquet_terminal_dates (below) confirms one that the file's
    # last bar agrees with. Otherwise it is "terminal_date_unverified" (no
    # date; survivorship.parquet_delisting_report()["unverified"]). A live
    # file that just stops early (stale or missing bars) is never a delisting.
    # False keeps parquet runs exactly as before (no delisting dates). Must be
    # True or False (a string is a config error).
    "parquet_delisting_dates": False,
    # Authoritative terminal dates for parquet security keys: None, a dict
    # {"BSC-200805": "2008-05-30"}, or a .json/.csv path (columns
    # security_key, terminal_date). The hook for the Phase 0B terminal-event
    # ledger; the ONLY source of a parquet delisting date
    # (survivorship.load_terminal_dates).
    "parquet_terminal_dates": None,

    # Identity-safe loading (Phase 0A). True = a symbol
    # is a security key: parquet/merged load exactly the file of that name (no
    # dated-file fallback, respelling or per-spell concatenation) and PIT
    # rosters skip the undated PIT_TICKER_NORMALISATION successor aliases
    # (CHK->EXE, UTX->RTX, ...) and any undated (legacy) _renames.json hop.
    # Members that then fail to resolve abort the run. Must be True or False.
    "identity_safe_loading": False,

    # Optional path to a JSON file of historically delisted symbols to merge
    # into the universe when include_delisted=True. Same format as nasdaq_100.json.
    # Relative paths resolve from tickers_to_scan/. Set to None to disable.
    # Without this, the universe still only contains surviving stocks even when
    # include_delisted=True — setting this is required for true survivorship
    # bias correction.
    # Example: "delisted_symbols_file": "nasdaq_100_delisted.json"
    "delisted_symbols_file": None,

    # ============================================================
    # SECTION 24: DATA QUALITY VALIDATION
    # ============================================================
    # Pre-flight data quality checks before backtest runs.
    # Detects: missing bars, price jumps, OHLC violations, negative prices, zero volume
    "data_quality_checks": True,

    # Minimum quality score (0-100) to proceed with backtest in strict mode
    "data_quality_threshold": 80,

    # When True, fail fast if any symbol has score < threshold
    # When False (default), log warnings and continue
    "strict_data_quality": False,

    # ============================================================
    # SECTION 25: POSITION SIZING
    # ============================================================
    # Position sizing method: "fixed", "kelly", "vol_parity", "risk_parity",
    # "risk_pct_capped", "fixed_contracts", "fixed_risk"
    "position_sizing_method": "fixed",

    # Fixed method: % of equity per trade (used by "fixed" method)
    # Already defined in SECTION 8, but listed here for reference
    # "allocation_per_trade": 0.10,

    # Kelly Criterion: fraction of full Kelly to use (conservative)
    # Full Kelly can be very aggressive, so we use 25% by default
    "kelly_fraction": 0.25,

    # Volatility/Risk Parity: target risk per trade (2% of equity)
    # This is the $ amount you're willing to lose if the trade hits your stop
    "target_risk_per_trade": 0.02,

    # Portfolio heat limit: max total $ risk across all open positions
    # 0.10 = 10% of equity can be at risk simultaneously
    # 1.0 = no limit (allow full portfolio risk)
    "max_portfolio_heat": 0.10,

    # --- "fixed_risk" method (issue #501) ---------------------------------
    # shares = floor(min(risk_per_trade * equity / (entry - stop),
    #                    max_position_pct * equity / entry))
    # The stop is the one the position actually gets (same resolver), and
    # entry - stop is measured from the slipped fill, on both sides (#550), but
    # BEFORE volume market impact. This needs a stop type that yields a level:
    # percentage, points, atr, signal_bar, signal_bar_low, signal_column (#548:
    # the strategy's own StopPrice column), trailing_atr. No stop / stop at or
    # above entry -> no trade.
    # max_position_pct (SECTION 30) is shared with rotation: a per-position
    # notional cap as a fraction of equity. Default 1.0 = no cap beyond cash.
    "risk_per_trade": 0.005,

    # --- "risk_pct_capped" method (issue #385) ---------------------------
    # These three existed only in config_validator.KNOWN_KEYS, so the
    # CONFIG.get(..., default) in helpers/position_sizing.py always applied
    # and a user had no documented dial. Listed here with their real defaults.
    # With a signal_bar_low or signal_column stop (#548) the distance comes from
    # the same resolver that sets the position's stop, as for fixed_risk.

    # Fraction of CURRENT equity to risk per trade, measured through the
    # actual stop distance: from the slipped fill the trade records to the stop
    # level it is given (#550), the same resolver fixed_risk uses. Measured
    # BEFORE volume market impact (volume_impact_coeff), which moves the fill
    # after sizing. Unlike target_risk_per_trade (used by vol_parity /
    # risk_parity, which derive their own distance), this budget is subject to
    # the ceiling described below.
    "risk_pct_per_trade": 0.01,

    # Hard ceiling on the CONTRACT count. Applies to MARGINED instruments
    # (futures) only -- it is a contract count, and applying it to a fractional
    # share count was a unit error that pinned equities at a flat 20 shares
    # regardless of price, stop width or account size (#385). The integer
    # floor() travels with it and is gated the same way.
    "max_contracts_cap": 20,

    # Notional ceiling for risk_pct_capped on UNMARGINED instruments
    # (equities), as a fraction of equity. 1.0 = no leverage. None = disabled.
    # 0.0 warns and takes no position; it does not abort the run. Use None to disable.
    #
    # This is deliberately NOT allocation_per_trade. Required notional is
    # risk_pct_per_trade / stop_frac of equity, so an allocation ceiling of
    # 0.10 would bind for any stop tighter than 10% -- nearly all of them --
    # and deliver ~0.2-0.5% against a configured 1%, which is the same defect
    # the cap gating removes, wearing a different number.
    #
    # At the 1.0 default this rarely changes the size HELD: on a long-only book
    # cash <= equity, so the pre-existing cash clamp is at least as tight. What
    # it changes is WHEN -- it clamps before the portfolio heat check, so heat
    # sees the position that will actually be held. It binds on size below 1.0,
    # or when unrealized short losses leave cash above equity.
    "risk_pct_capped_max_notional_pct": 1.0,

    # NOTE: max_portfolio_heat == risk_pct_per_trade leaves no headroom. Since
    # #550 the heat gate sees exactly the risk the position is sized to, which
    # then equals the cap, so float rounding decides admission. Leave a margin
    # (e.g. heat 0.011 for a 1% budget). The config validator warns.

    # Constant contract count for position_sizing_method="fixed_contracts".
    "fixed_contracts_per_trade": 1,

    # ============================================================
    # SECTION 26: POINT-IN-TIME (PIT) MEMBERSHIP ENFORCEMENT
    # ============================================================
    # Only relevant for PIT portfolios ("pit:nq100" / "pit:sp500").
    # Each symbol is gated to its index-membership (pit_enforce_daily is the enable
    # flag, currently always-on for PIT portfolios):
    # spells: warm-up bars (kept for indicator continuity) and gap bars (while it
    # was out of the index) stay in the frame but are NEVER traded.
    # _pit_force_exit marks the last available member bar when no timely post-leave
    # bar exists, so the simulator can close at Close instead of waiting.
    "pit_enforce_daily": True,
    "pit_warmup_days": 400,              # pre-start calendar days for symbols/dependency indicators
    "pit_exit_buffer_days": 10,          # grace-period bars after index removal
    "pit_coverage_tolerance_days": 7,

    # --- PIT Data Repo Paths (optional) ---
    # Absolute paths to local clones of the PIT ticker-history repos.
    # Leave as "" to use NQ100_DATA_ROOT / SP500_DATA_ROOT, then S3-synced
    # rosters beside parquet_data_dir, then bundled point_in_time folders.
    #   NQ100 -- https://github.com/shardul0701/NQ100-Survivorship-bias-data-2004-2026
    #   SP500 -- https://github.com/shardul0701/SP500-Survivorship-bias-data-2004-2026
    "nq100_pit_path": "",
    "sp500_pit_path": "",

    # ============================================================
    # SECTION 27: INSTRUMENT METADATA (equities / futures)
    # ============================================================
    # Per-symbol trading metadata resolved by helpers/instruments.py. Equities are
    # the default and reproduce prior behaviour exactly (point_value=1, full-notional
    # cash, per-share commission, %-slippage). Futures opt in either via a contract-
    # month ticker (e.g. "ESM6") or an explicit override below.
    "instruments": {
        # "future" makes EVERY symbol in the portfolio a futures contract; leave as
        # "equity" for mixed/equity runs and opt individual symbols in via overrides.
        "default_asset_class": "equity",

        # Futures defaults (used for any resolved futures instrument):
        "futures_initial_margin_pct": 0.10,   # fraction of notional posted at entry
        "futures_commission_per_contract": 2.50,  # $ per contract, one side
        "futures_slippage_ticks": 1.0,        # slippage in ticks per fill

        # Optional per-root overrides of the built-in seed tables:
        # "point_values": {"ES": 50.0, "NQ": 20.0},
        # "tick_sizes":   {"ES": 0.25, "NQ": 0.25},

        # Per-symbol session length (issue #270). `trading_hours_per_day`
        # (SECTION 26) is one process-wide number, so a book mixing equities
        # (6.5h RTH) with 24h futures gets the wrong bars-per-day for one side
        # of it -- which feeds the 20-day ADV window used by max_pct_adv and
        # volume_impact_coeff. Two ways to fix a mixed book, both opt-in so
        # existing runs are untouched:
        #   1. per-symbol, via an override below:
        #      {"asset_class": "future", "session_hours": 23}
        #      (spell out asset_class -- see the override note below)
        #   2. blanket, from each instrument's calendar (NYSE 6.5, CME_ETH 23):
        # "session_hours_from_calendar": True,

        # Explicit per-symbol overrides. Each dict may set "asset_class" and any
        # Instrument field (point_value, tick_size, initial_margin_pct, ...).
        #
        # An override dict is authoritative for asset class: the contract-month
        # auto-detection that would otherwise recognise "ESM6" as a future is
        # only consulted when a symbol has NO override. So always spell out
        # "asset_class": "future" when overriding a futures symbol -- omitting
        # it silently resolves the symbol as a cash equity (point_value 1.0,
        # cash_full margin, fractional units, borrow charged, NYSE calendar).
        # "overrides": {
        #     "NQ":  {"asset_class": "future", "point_value": 20.0, "tick_size": 0.25},
        #     "SI":  {"asset_class": "equity"},  # keep the Silvergate ticker as equity
        #     "ESM6": {"asset_class": "future", "session_hours": 23},  # 23h CME session
        # },
        "overrides": {},
    },

    # ============================================================
    # SECTION 28: SUB-BAR (INTRADAY) RESOLUTION
    # ============================================================
    # When True AND finer-resolution bars are supplied to the engine, stop fills are
    # resolved against the intraday series (a gap through the stop fills at the worse
    # sub-bar open instead of optimistically at the stop level). Opt-in; requires
    # 1-min data availability, so it is off by default.
    "intrabar_resolution": False,
    # Coarse (non-intrabar) stop fills (issue #425). "open" = a bar that OPENS beyond
    # the stop (gap-through) fills at the worse open: min(Open, stop) long,
    # max(Open, stop) short. "level" = legacy, always fill at the stop level.
    # Sub-bar data (intrabar_resolution) still overrides when present.
    "stop_gap_fill": "open",
    # Sleeve A parity: an ARMED trailing_atr trail fills at the exact trail level
    # (gap or not). Set "open" to apply stop_gap_fill to armed trails too.
    "stop_gap_fill_armed_trail": "level",
    # Entry-day gap through the initial stop (issue #499). A structural stop
    # (atr / signal_bar / signal_bar_low / signal_column) is fixed before the fill; when the fill (the open under
    # execution_time="open") is already AT OR BEYOND it, the stop was gapped
    # through before it could rest. "skip" (default) = no trade, counted in
    # sizing_diagnostics as skipped_gap_below_stop. "exit_at_open" = take the
    # entry and stop out at the same fill, ExitReason "Stop Loss (gap, <type>)".
    # "ignore" = legacy pre-#499 behaviour (enter anyway; a signal_bar level
    # above the fill is not armed, an atr level above it fires on the fill bar).
    # Any stop that fills worse than its level is also labelled
    # "Stop Loss (gap, <type>)" in the trade log (#511; was "Stop Loss (gap)").
    "gap_below_stop_on_entry": "skip",
    # Session-count time stop (issue #501). None = off. {"sessions": N, "exit":
    # "next_open"} exits at the open of session N+1 after entry (the entry bar is
    # session 1); "close" exits at the close of session N. A stop hit earlier
    # wins. Counts the symbol's own trading sessions, not calendar days.
    # ExitReason "Time Stop". A "time_stop" key inside a stop_loss_configs entry
    # overrides this for that stop config only.
    "time_stop": None,
    # Fill-bar stop check (issue #426). Under execution_time="open" the entry fills at
    # the bar Open, so that bar's Low (High for shorts) is live against the initial
    # stop: a breach closes the trade on the fill bar. False = legacy (first stop
    # check on the NEXT bar). No effect under execution_time="close".
    "entry_bar_stop_check": True,
    # Same-bar re-entry guard (#401 follow-up). Under execution_time="open" an
    # entry fills at the bar Open, before any intrabar exit. True = a symbol
    # closed this bar by a stop, margin call or last-close PIT liquidation
    # cannot be re-entered (either side) at this bar's open, which would be a
    # fill booked while the old position was still held. Exits that fill at
    # the open (strategy exit / cover) do not block. False = legacy. No effect
    # under execution_time="close".
    "open_exec_same_bar_reentry_guard": True,
    # Finer-resolution timeframe fetched per symbol when intrabar_resolution is on.
    "intrabar_timeframe": "MIN",     # "MIN" | "H"
    "intrabar_multiplier": 1,        # e.g. 5 for 5-minute sub-bars

    # ============================================================
    # SECTION 29: FUTURES MAINTENANCE MARGIN
    # ============================================================
    # Force-liquidate a futures position when posted margin + unrealized P&L falls
    # below notional * maintenance_margin_pct (logged as ExitReason "Margin Call").
    # 0.0 = disabled (default). Set below the instrument's initial_margin_pct, e.g.
    # 0.07 with a 0.10 initial. Equities (cash_full) are never margin-called.
    "maintenance_margin_pct": 0.0,
    # Reserved — the data-quality screen (provider.filter_universe) is NOT yet
    # wired into the backtest path; these merged_quality_filter_* keys are inert
    # until a future PR. See helpers/pit_enforcement.py "Integration status".
    "merged_quality_filter_enabled": True,
    "merged_exclude_statuses": [
        "insufficient_history", "review_no_patch", "identity_review", "flagged",
    ],
    "merged_min_avg_dollar_volume": 0.0,  # opt-in liquidity floor (0 = off)

    # ============================================================
    # SECTION 30: CROSS-SECTIONAL ROTATION (issue #294)
    # ============================================================
    # First-class rotation mechanism (helpers/rotation.py). A rotation strategy
    # is "a ranking function + this config": the framework owns top-N selection,
    # weighting, rebalance/trim/add mechanics and all cost/accounting (reusing
    # helpers/instruments.py); the plugin supplies only the ranking (the alpha).
    # Gates are plugin arguments, not keys here: @register_rotation(regime_gate=...)
    # liquidates on False; entry_gate=... (#517) keeps holdings but buys nothing
    # new on False. See helpers/rotation.run_rotation.
    # DISABLED by default -> existing runs are completely unaffected.
    "rotation": {
        "enabled": False,          # master switch for the rotation capability
        "rank_strategy": None,     # name of a @register_rotation plugin to run
        "top_n": 5,                # number of names held at once
        "rebalance_days": 21,      # forced rebalance interval (trading days); read only
                                   #   when rebalance_schedule is None
        "rebalance_schedule": None,  # None = every rebalance_days bars (default) |
                                   #   "month_end" | "quarter_end" (last trading day of
                                   #   Mar/Jun/Sep/Dec) | explicit list of signal dates
                                   #   (a date with no time = that whole day: snaps to the
                                   #   day's last bar, also on intraday data).
                                   #   Non-default schedules hold CASH until the first
                                   #   scheduled fill. See helpers/rotation.build_rebalance_dates
        "weighting": "equal",      # "equal" (1/top_n) | "fixed_alloc" (allocation_per_trade)
        "sell_buffer_rank": 0,     # hysteresis: keep a holding while its rank
                                   #   <= top_n + sell_buffer_rank (reduces churn)
        "drift_trim_pct": 0.0,     # trim a position only when its weight drifts
                                   #   more than this fraction above target (0 = always)
        "gate_cadence": None,      # when the regime gate is evaluated: None = signal dates
                                   #   only (default, unchanged) | "daily" = every bar,
                                   #   acting only on a change: off -> liquidate at the next
                                   #   Open; back on -> re-rank that bar, re-form at the next
                                   #   Open. No change = no trades. No hysteresis:
                                   #   the gate should debounce itself if it can flap.
                                   #   See run_rotation(regime_gate)
        # Idle cash return (#516) — mutually exclusive, both off by default:
        "cash_rate_annual": 0.0,   # fixed annual rate on idle cash, compounded per
                                   #   trading day as (1+annual)**(1/252)-1
        "cash_sweep_symbol": None, # idle cash follows this instrument's close-to-close
                                   #   return; its frame must be in data and it is
                                   #   removed from the tradeable universe
    },

    # Scale-invariant RELATIVE position cap (issue #293): the largest fraction of
    # equity any single rotation position may hold. 1.0 = no binding cap. There is
    # deliberately NO absolute-dollar cap default — a dollar cap is scale-dependent
    # and silently changes behaviour when initial_capital changes.
    "max_position_pct": 1.0,

    # ============================================================
    # SECTION 31: SIMULATION WORKERS (#414)
    # ============================================================
    # Upper bound on the simulation pool. Every worker receives its own copy of
    # the portfolio's price data, so peak memory is roughly
    # (workers + 1) x portfolio_data: on a wide universe (e.g. rule:us_liquid_500,
    # 2004-2026) four workers can exhaust a 16 GB machine. None (default) keeps
    # min(cpu_count(), number of tasks); 1 runs every task serially in one
    # invocation, keeping the combined summary. CLI: --workers N.
    "max_workers": None,

    # ============================================================
    # SECTION 32: TARGET-WEIGHT PORTFOLIO STRATEGIES (#487)
    # ============================================================
    # Fully funded multi-asset baskets (helpers/target_weight_portfolio.py),
    # e.g. "VIX eVRP Dual (SGOV funded)". None (default) = the normal
    # single-asset run; nothing below is read. A name runs that
    # @register_target_weight plugin INSTEAD of `portfolios`/`strategies`.
    # CLI: --portfolio-strategy "<name>". See docs/TARGET_WEIGHT_PORTFOLIOS.md.
    "portfolio_strategy": None,
    # "settled_only" = purchases use settled cash only (stricter than Reg T);
    # "gfv_aware"    = Reg T cash account: risk buys may use unsettled proceeds,
    #                  but those shares are never sold before the funds settle;
    # "immediate"    = same-open reuse of sale proceeds (upper bound, can commit
    #                  good-faith violations; not executable).
    # Every run reports all three; this picks the headline series.
    "portfolio_settlement": "settled_only",
    # [effective_date, lag_sessions] rules: T+2, then T+1 from 2024-05-28.
    "portfolio_settlement_rules": [["1900-01-01", 2], ["2024-05-28", 1]],
    "portfolio_rebalance_band": None,       # None = the strategy's registered band
    "portfolio_cost_bps": None,             # e.g. {"VIXY": 20, "SVXY": 20, "SGOV": 5}; None = strategy's
    "portfolio_symbol_map": {},             # provider ticker remap, e.g. {"vix": "$VIX"}
    "portfolio_benchmark_ticker": "SPY",    # buy-and-hold comparison (cash sleeve is always shown)
    "portfolio_benchmark_cost_bps": 5.0,    # one-time entry cost on the benchmark
    # Funded baskets need total-return prices (the cash sleeve's yield arrives as
    # distributions). Polygon's adjusted=true is split-only, so a Polygon run is
    # refused unless this is True; the report then labels the run price-only.
    "portfolio_allow_price_only": False,
    # A benchmark whose data would come from a different ticker (via
    # portfolio_symbol_map, or a signal role with the benchmark's name) is
    # refused unless this is True; the run then warns and the report flags it.
    "portfolio_allow_benchmark_substitution": False,
    # Signed target weights (opt-in). False = long-only cash account (unchanged).
    # True = margin account: a negative weight is a short (proceeds credited to
    # cash), financed at borrow fee minus rebate on short notional, daily
    # (1+annual)**(1/252)-1. Longs must still sum to <= 1 (no margin loan).
    # See docs/TARGET_WEIGHT_PORTFOLIOS.md "Signed target weights".
    "portfolio_allow_short": False,
    "portfolio_short_borrow_fee": 0.0025,   # annual borrow fee on short notional (GC, liquid ETFs)
    "portfolio_short_rebate_rate": 0.0,     # annual rebate on short notional, or "cash_sleeve"
                                            #   (sleeve's daily return minus the spread below)
    "portfolio_short_rebate_spread": 0.0,   # annual, subtracted only in "cash_sleeve" mode
    "portfolio_max_gross_leverage": None,   # cap on TARGET sum(|w|); rows above it are scaled down
}
