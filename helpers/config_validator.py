# helpers/config_validator.py
"""
Config validation helpers — unknown-key warnings and forward-test-mode checks.

Public API
----------
validate_config(config: dict) -> list[str]
    Returns a list of warning messages for unrecognised keys.
    Each message includes a "did you mean?" suggestion if a close match exists.

    Empty list means valid.

validate_stop_loss_configs(config: dict) -> list[str]
    Errors (not warnings) for stop_loss_configs the engine cannot run.

validate_price_adjustment(config: dict) -> list[str]
    Errors for a price_adjustment value no data service understands.

validate_intraday_config(config: dict) -> list[str]
validate_comparison_tickers(config: dict) -> list[str]
    Additional structural validators.

This is the single canonical home for all config validation. (The former
config_validators.py duplicate was removed; everything lives here.)
"""

import difflib
import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Known valid config keys — the canonical allowlist.
# Update this set when adding new config keys to config.py.
# ---------------------------------------------------------------------------

KNOWN_KEYS: set[str] = {
    # SECTION 32: Target-weight portfolio strategies (#487)
    "portfolio_strategy",
    "portfolio_settlement",
    "portfolio_settlement_rules",
    "portfolio_rebalance_band",
    "portfolio_cost_bps",
    "portfolio_symbol_map",
    "portfolio_benchmark_ticker",
    "portfolio_benchmark_cost_bps",
    "portfolio_allow_price_only",
    "portfolio_allow_benchmark_substitution",
    # SECTION 1: Data Provider
    "data_provider",
    "polygon_max_retries",
    "polygon_api_secret_name",  # PR #187: added — was triggering "unknown key" warning
    "csv_data_dir",
    # Databento (#609)
    "databento_api_secret_name",
    "databento_dataset",
    "databento_futures_dataset",
    "databento_max_cost_usd",
    # --- Rule-based point-in-time universe (a private strategies repo, #70) ---
    "universe_min_price",
    "universe_price_basis",   # "adjusted" (default) | "split_unadjusted" (#508)
    "universe_min_dollar_volume",
    "universe_min_bars",
    "universe_top_n",
    "universe_adv_window",
    "universe_exclude_prefixes",
    "universe_exclude_symbols",
    "universe_exclude_etfs",
    "universe_rebase",        # "annual" (default) | "quarterly" | "monthly" | "none"
    "universe_span_cache",
    "parquet_data_dir",
    "parquet_bare_index_files",  # True = I:VIX may read a bare VIX.parquet as the index (#521)
    "merged_data_root",
    # SECTION 2: Backtest Period & Capital
    "start_date",
    "end_date",
    "initial_capital",
    # SECTION 3: Timeframe
    "timeframe",
    "timeframe_multiplier",
    "trading_hours_per_day",
    # SECTION 4: Price Adjustment & Benchmarks
    "price_adjustment",
    "benchmark_symbol",
    "comparison_tickers",
    # SECTION 5: File Output
    "save_individual_trades",
    # SECTION 6: Filtering
    "mc_score_min_to_show_in_summary",
    "min_calmar_to_show_in_summary",
    "min_pandl_to_show_in_summary",
    "max_acceptable_drawdown",
    "min_performance_vs_spy",
    "min_performance_vs_qqq",
    "save_only_filtered_trades",
    "show_qqq_losers",
    # SECTION 7: Portfolio Settings
    "portfolios",
    "min_bars_required",
    # SECTION 8: Allocation & Execution
    "allocation_per_trade",
    "max_pct_adv",
    "execution_time",
    "roc_thresholds",
    # SECTION 9: Stop Loss
    "stop_loss_configs",
    # SECTION 10: Monte Carlo
    "min_trades_for_mc",
    "num_mc_simulations",
    # SECTION 11: Walk-Forward Analysis
    "wfa_split_ratio",
    "wfa_folds",
    "wfa_min_fold_trades",
    # SECTION 12: Trading Costs
    "slippage_pct",
    "commission_per_share",
    "risk_free_rate",
    # SECTION 13: Stress Testing
    "noise_injection_pct",
    # SECTION 14: Strategy Selection
    "strategies",
    # SECTION 15: Sensitivity Sweep
    "sensitivity_sweep_enabled",
    "sensitivity_sweep_pct",
    "sensitivity_sweep_steps",
    "sensitivity_sweep_min_val",
    # SECTION 16: Rolling Metrics
    "rolling_sharpe_window",
    # SECTION 17: Short Selling
    "htb_rate_annual",
    "short_margin_requirement",
    # SECTION 18: MC Sampling
    "mc_sampling",
    "mc_block_size",
    "random_seed",
    # SECTION 18b: Smoothness verdict profile
    "smoothness_profile",
    # SECTION 19: Volume Impact
    "volume_impact_coeff",
    # SECTION 20: ML Export
    "export_ml_features",
    # SECTION 21: Verbose Summary Table
    "verbose_output",
    # SECTION 22: Realized-Only Reporting
    "exclude_open_positions",
    # SECTION 23: Survivorship Bias
    "include_delisted",
    "delisting_price_assumption",
    "parquet_delisting_dates",   # opt-in parquet delisting adapter (Phase 0A)
    "parquet_terminal_dates",    # authoritative terminal dates for that adapter (Phase 0A/0B hook)
    "identity_safe_loading",     # exact security-key loads, no PIT successor alias (Phase 0A)
    "delisted_symbols_file",
    # SECTION 24: Data Quality
    "data_quality_checks",
    "data_quality_threshold",
    "strict_data_quality",
    # SECTION 25: Position Sizing
    "position_sizing_method",
    "kelly_fraction",
    "target_risk_per_trade",
    "max_portfolio_heat",
    "fixed_contracts_per_trade",
    "risk_pct_per_trade",
    "max_contracts_cap",
    "risk_pct_capped_max_notional_pct",
    # PIT and merged-data screening
    "pit_enforce_daily",
    "pit_warmup_days",
    "pit_exit_buffer_days",
    "pit_coverage_tolerance_days",
    "sp500_pit_path",
    # Instrument metadata (equities / futures)
    "instruments",
    # Sub-bar (intraday) resolution
    "intrabar_resolution",
    "stop_gap_fill",
    "stop_gap_fill_armed_trail",
    "gap_below_stop_on_entry",
    "time_stop",
    "risk_per_trade",
    "entry_bar_stop_check",
    "open_exec_same_bar_reentry_guard",
    "intrabar_timeframe",
    "intrabar_multiplier",
    "intrabar_parquet_source",
    # Futures maintenance margin
    "maintenance_margin_pct",
    # SECTION 30: Cross-sectional rotation (issue #294)
    "rotation",
    "max_position_pct",
    # SECTION 31: Simulation workers (#414)
    "max_workers",
    # SECTION 27: Deterministic Entry Queue
    "entry_priority",
    "entry_random_seed",
    "entry_trigger",
    "entry_score_ascending",
    "max_new_positions_per_bar",
    "max_new_risk_per_bar",
    "log_entry_candidates",
    "shadow_skipped_candidates",
    "shadow_horizon_bars",
    "nq100_pit_path",
    # Merged Norgate+Polygon provider (merged_data_root registered in SECTION 1)
    "merged_quality_filter_enabled",
    "merged_exclude_statuses",
    "merged_min_avg_dollar_volume",
    # S3
    "s3_reports_bucket",
    "upload_to_s3",
}



def validate_config(config: dict) -> list[str]:
    """
    Check config dict for keys not in the known allowlist.

    For each unknown key, uses difflib to suggest the closest known key
    if the match is close enough (cutoff 0.6).

    Parameters
    ----------
    config : dict
        The CONFIG dictionary from config.py.

    Returns
    -------
    list[str]
        List of warning message strings. Empty if all keys are valid.
    """
    warnings = []

    for key in config:
        if key not in KNOWN_KEYS:
            # Find close matches for a "did you mean?" suggestion
            close = difflib.get_close_matches(key, KNOWN_KEYS, n=1, cutoff=0.6)
            if close:
                msg = f"WARNING: unrecognised config key '{key}' -- did you mean '{close[0]}'?"
            else:
                msg = f"WARNING: unrecognised config key '{key}'"
            warnings.append(msg)
            logger.warning(msg)

    # Value-level check for the smoothness_profile enum: a typo here would
    # otherwise degrade silently to the equity profile at run time. The valid
    # set is derived from the profile registry so new profiles auto-extend it.
    sp = config.get("smoothness_profile")
    if sp is not None and not isinstance(sp, dict):
        from helpers.smoothness_profiles import SMOOTHNESS_PROFILES, AUTO
        valid = {AUTO, *SMOOTHNESS_PROFILES.keys()}
        if str(sp).lower() not in valid:
            options = "', '".join(sorted(valid))
            msg = (f"WARNING: smoothness_profile '{sp}' is not a known profile "
                   f"(expected one of '{options}') -- will fall back to the equity profile")
            warnings.append(msg)
            logger.warning(msg)

    # Value-level check for universe_rebase. Registering the key in KNOWN_KEYS
    # without its DOMAIN left a gap: a plausible typo like "yearly" passes
    # validation, then raises ValueError inside build_rule_schedule, which
    # main.py's `except Exception: continue` turns into one ERROR line and a
    # SILENTLY DROPPED PORTFOLIO. Catching it here fails at startup instead,
    # where it is attributable. Same precedent as smoothness_profile above.
    ur = config.get("universe_rebase")
    if ur is not None:
        from helpers.rule_based_universe import REBASE_FREQUENCIES
        valid_ur = {"none", *REBASE_FREQUENCIES.keys()}
        if str(ur).lower() not in valid_ur:
            options = "', '".join(sorted(valid_ur))
            msg = (f"WARNING: universe_rebase '{ur}' is not a known frequency "
                   f"(expected one of '{options}') -- any rule: portfolio will "
                   f"be DROPPED at run time with a single ERROR line")
            warnings.append(msg)
            logger.warning(msg)

    # Value-level check for universe_price_basis (#508). resolve_universe
    # raises ValueError on a bad value, which main.py turns into one ERROR line
    # and a DROPPED rule: portfolio -- the same trap as universe_rebase above.
    # The split-unadjusted basis also needs the corpus's _splits.json once the
    # screen is on; a missing file raises at resolve time, so say so up front.
    upb = config.get("universe_price_basis")
    if upb is not None:
        import os
        from helpers.rule_based_universe import (
            PRICE_BASES, PRICE_BASIS_SPLIT_UNADJUSTED, SPLITS_FILE, resolve_parquet_dir)
        if upb not in PRICE_BASES:
            options = "', '".join(PRICE_BASES)
            msg = (f"WARNING: universe_price_basis {upb!r} is not a known basis "
                   f"(expected one of '{options}') -- any rule: portfolio will "
                   f"be DROPPED at run time with a single ERROR line")
            warnings.append(msg)
            logger.warning(msg)
        elif upb == PRICE_BASIS_SPLIT_UNADJUSTED:
            mp = config.get("universe_min_price")
            if isinstance(mp, (int, float)) and not isinstance(mp, bool) and mp > 0:
                split_path = os.path.join(resolve_parquet_dir(config), SPLITS_FILE)
                if not os.path.exists(split_path):
                    msg = (f"WARNING: universe_price_basis='split_unadjusted' with "
                           f"universe_min_price={mp} needs split history at "
                           f"'{split_path}', which does not exist -- any rule: "
                           f"portfolio will be DROPPED at run time with a single ERROR line")
                    warnings.append(msg)
                    logger.warning(msg)

    # Rotation sub-keys (#491 review item 6). KNOWN_KEYS covers only the top-level
    # "rotation" key, so a typo such as "rebalance_shedule" silently ran the 21-bar
    # stride. Unknown sub-keys and a rebalance_schedule that can never be valid are
    # reported here, at config load (also under --dry-run).
    rot = config.get("rotation")
    if isinstance(rot, dict):
        from helpers.rotation import validate_rotation_config
        for msg in validate_rotation_config(rot):
            warnings.append(msg)
            logger.warning(msg)

    # Value-level checks for the position-sizing numerics (#385). These four
    # are read via CONFIG.get(key, default) deep inside the entry loop in
    # helpers/position_sizing.py, so a bad value does not surface as a config
    # error -- it surfaces as a TypeError thrown per-symbol mid-backtest, or
    # worse, as a NEGATIVE share count that the engine then trades.
    #
    #   max_contracts_cap: None            -> TypeError in min(units, cap)
    #   fixed_contracts_per_trade: None    -> TypeError in float(None)
    #   fixed_contracts_per_trade: -3      -> a -3 contract position, silently
    #
    # Same precedent as the two enum checks above: catch it at startup where it
    # is attributable to the key the user set.
    # `None` is a legal "off" switch only where the sizer implements one. For
    # the other three it is the input that raises. Spelled out per key rather
    # than shared, because the original version of this loop asserted a single
    # consequence ("a zero or NEGATIVE position size") for four keys with four
    # different failure modes -- and was measurably wrong for one of them.
    for _key, _none_means_off in (("risk_pct_per_trade", False),
                                  ("max_contracts_cap", False),
                                  ("risk_pct_capped_max_notional_pct", True),
                                  ("fixed_contracts_per_trade", False)):
        if _key not in config:
            continue
        _val = config[_key]
        if _val is None:
            if _none_means_off:
                continue
            msg = (f"WARNING: {_key} must be a positive number, got None "
                   f"-- position sizing will raise mid-backtest")
            warnings.append(msg)
            logger.warning(msg)
        elif isinstance(_val, bool) or not isinstance(_val, (int, float)):
            msg = (f"WARNING: {_key} must be a positive number, got "
                   f"{_val!r} -- position sizing will raise mid-backtest")
            warnings.append(msg)
            logger.warning(msg)
        elif _val == 0 and _key == "risk_pct_capped_max_notional_pct":
            # 0 is a ceiling of zero, so it takes no position at all. It used to
            # mean the OPPOSITE -- the sizer's guard was a bare truthiness test,
            # so 0.0 skipped the ceiling and produced the same size as 1.0 --
            # and this warning used to claim it produced "a zero or NEGATIVE
            # position size", which was wrong about a value that was also wrong
            # in the code. Both now say the same thing. `None` disables it.
            # (@shardul0701 on #390.)
            msg = (f"WARNING: {_key} = 0 is a ceiling of zero and takes NO "
                   f"position -- use None to disable the ceiling instead")
            warnings.append(msg)
            logger.warning(msg)
        elif _val <= 0:
            msg = (f"WARNING: {_key} must be a positive number, got {_val!r} "
                   f"-- this produces a zero or NEGATIVE position size")
            warnings.append(msg)
            logger.warning(msg)

    # The max_portfolio_heat == risk_pct_per_trade knife-edge (#385, #550).
    # Until #550 this was a systematic cliff: the heat gate was shown
    # notional(SLIPPED entry) x stop_fraction(RAW entry), so a position risking
    # exactly 1.000% presented as 1.0005% and a 1% cap rejected every one.
    # #550 measures sizing and heat from the same slipped fill, so the
    # presented risk now equals the sized risk -- which is exactly the cap, so
    # admission is decided by float rounding. Still no headroom, still worth a
    # warning; the `(1 + slippage_pct)` margin is kept as a conservative band.
    _rp = config.get("risk_pct_per_trade")
    _heat = config.get("max_portfolio_heat")
    _slip = config.get("slippage_pct", 0.0)
    if (config.get("position_sizing_method") == "risk_pct_capped"
            and isinstance(_rp, (int, float)) and not isinstance(_rp, bool)
            and isinstance(_heat, (int, float)) and not isinstance(_heat, bool)
            and isinstance(_slip, (int, float)) and _rp > 0 and _heat > 0
            and _heat <= _rp * (1.0 + _slip)):
        msg = ("WARNING: max_portfolio_heat "
               f"({_heat}) <= risk_pct_per_trade ({_rp}) x (1 + slippage_pct) "
               f"-- no headroom: risk_pct_capped sizes each equity position to "
               f"the heat cap itself, so float rounding decides whether it is "
               f"admitted and entries can be rejected silently")
        warnings.append(msg)
        logger.warning(msg)

    # Value-level check for entry_trigger. The engine runs "level" ONLY for an
    # exact "level" and "edge" for everything else (#401), so a typo can no
    # longer silently select the old behaviour -- but someone who meant "level"
    # and typed "levle" still gets edge without being told. Same precedent as
    # universe_rebase and smoothness_profile above.
    mw = config.get("max_workers")
    if mw is not None and (isinstance(mw, bool) or not isinstance(mw, int) or mw < 1):
        msg = (f"WARNING: max_workers {mw!r} is not a positive integer or None "
               f"-- the run will ignore it and use min(cpu_count(), tasks)")
        warnings.append(msg)
        logger.warning(msg)

    # None means "unset" here as for every other key, and the engine runs an
    # unset/None entry_trigger as the shipped default "edge" -- no warning due.
    et = config.get("entry_trigger")
    if et is not None and str(et).strip().lower() not in {"level", "edge"}:
        msg = (f"WARNING: entry_trigger '{et}' is not a known mode "
               f"(expected 'level' or 'edge') -- the run will fall back to "
               f"'edge', i.e. entry only on the TRANSITION into the signal value")
        warnings.append(msg)
        logger.warning(msg)

    # Unknown stop types (#548 added signal_column to the known set). The
    # engine runs an unknown type as no stop, so a typo silently drops it.
    _stops = config.get("stop_loss_configs")
    for _i, _sc in enumerate([_stops] if isinstance(_stops, dict) else (_stops or [])):
        if isinstance(_sc, dict) and _sc.get("type", "none") not in KNOWN_STOP_TYPES:
            _st = _sc.get("type")
            _close = difflib.get_close_matches(str(_st), KNOWN_STOP_TYPES, n=1, cutoff=0.6)
            _hint = f" -- did you mean '{_close[0]}'?" if _close else ""
            msg = (f"WARNING: stop_loss_configs[{_i}] has unknown stop type {_st!r}{_hint} "
                   f"-- the engine will run it as no stop")
            warnings.append(msg)
            logger.warning(msg)

    # gap_below_stop_on_entry (#499): only "exit_at_open" opts out of the
    # default; anything else runs as "skip", so say so instead of guessing.
    gm = config.get("gap_below_stop_on_entry")
    if gm is not None and str(gm).strip().lower() not in {"skip", "exit_at_open", "ignore"}:
        msg = (f"WARNING: gap_below_stop_on_entry '{gm}' is not a known mode "
               f"(expected 'skip', 'exit_at_open' or 'ignore') -- the run will fall back to 'skip'")
        warnings.append(msg)
        logger.warning(msg)

    return warnings


# Stop types the engines implement ({"type": ...} in stop_loss_configs).
KNOWN_STOP_TYPES = frozenset({
    "none", "percentage", "points", "atr", "trailing_atr", "signal_bar",
    "signal_bar_low", "signal_column",
})


#: Opt-in switches that must be real booleans (PR #574 audit #10): a string
#: like "false" is truthy and would silently switch the mode ON.
BOOLEAN_FLAGS = ("identity_safe_loading", "parquet_delisting_dates")


def config_flag(config: dict | None, key: str) -> bool:
    """``config[key]`` as a strict boolean (absent or ``None`` = False).

    Raises ``ValueError`` for anything that is not ``True``/``False``
    (``"false"``, ``0``, ``1``, ...), so a mistyped value can never enable or
    disable a mode by truthiness. ``numpy.bool_`` is accepted.
    """
    value = (config or {}).get(key)
    if value is None:
        return False
    if isinstance(value, bool) or type(value).__name__ == "bool_":
        return bool(value)
    raise ValueError(f"config '{key}' must be True or False, got {value!r} "
                     f"({type(value).__name__})")


def validate_price_adjustment(config: dict) -> list[str]:
    """Errors for a ``price_adjustment`` that is not a known convention (#303).

    The data services compare it with ``== "total_return"``, so a typo used to
    fall through to as-traded prices without a word.
    """
    value = config.get("price_adjustment")
    if value is None:
        return []
    from helpers.corporate_actions import require_known_convention
    try:
        require_known_convention(value)
    except ValueError as exc:
        logger.error(str(exc))
        return [str(exc)]
    return []


def validate_boolean_flags(config: dict) -> list[str]:
    """Errors for :data:`BOOLEAN_FLAGS` set to anything but True/False/None."""
    errors = []
    for key in BOOLEAN_FLAGS:
        try:
            config_flag(config, key)
        except ValueError as exc:
            errors.append(str(exc))
            logger.error(str(exc))
    return errors


def validate_stop_loss_configs(config: dict) -> list[str]:
    """Errors for ``stop_loss_configs`` entries the engine cannot run.

    - ``{"type": "signal_column"}`` (#548) must carry a non-empty string
      ``"column"`` naming the strategy column that holds the stop level;
      without it the engine has nothing to read and would take no trades.
    An unknown ``type`` is NOT an error here (the engine runs it as no stop
    and counts ``unsupported_stop_type``); ``validate_config`` warns about it.

    Returns a list of messages; empty means every entry is runnable.
    """
    errors = []
    stops = config.get("stop_loss_configs")
    if stops is None:
        return errors
    if isinstance(stops, dict):
        stops = [stops]
    for i, sc in enumerate(stops):
        if not isinstance(sc, dict):
            errors.append(f"stop_loss_configs[{i}] must be a dict like "
                          f'{{"type": "none"}}, got {sc!r}')
            continue
        if sc.get("type", "none") == "signal_column":
            col = sc.get("column")
            if not isinstance(col, str) or not col.strip():
                errors.append(
                    f"stop_loss_configs[{i}] is a signal_column stop without a "
                    f"'column' key naming the strategy's stop-level column, e.g. "
                    f'{{"type": "signal_column", "column": "StopPrice"}} (#548)')
    for msg in errors:
        logger.error(msg)
    return errors


def validate_intraday_config(config: dict) -> list[str]:
    """
    Validate intraday-specific configuration and warn about potential issues.

    Checks for intraday timeframes (H, MIN) and provides warnings about:
    - Metrics annualization (now supported via get_bars_per_year)
    - WFA compatibility (limited support - splits by calendar days)

    Parameters
    ----------
    config : dict
        The CONFIG dictionary from config.py.

    Returns
    -------
    list[str]
        List of info/warning message strings. Empty if using daily timeframe.
    """
    warnings = []
    timeframe = config.get("timeframe", "D").upper()

    if timeframe in ("H", "MIN"):
        multiplier = config.get("timeframe_multiplier", 1)
        tf_desc = f"{multiplier}{timeframe.lower()}" if multiplier != 1 else timeframe

        warnings.append(
            f"INFO: Intraday backtesting detected (timeframe={tf_desc}). "
            "Metrics (Sharpe, Sortino, HTB fees) are automatically adjusted for bars-per-year. "
            "WFA splits are calculated by bar count for accurate IS/OOS ratios. "
            "Ensure your data provider supports intraday data."
        )

    return warnings


def validate_comparison_tickers(config: dict) -> list[str]:
    """
    Validate comparison_tickers configuration.

    Checks for:
    - Invalid role values (must be "benchmark", "dependency", or "both")
    - VIX used as a benchmark (no sensible B&H return for volatility)
    - No benchmarks defined (nothing to compare against)
    - Missing required keys (symbol, role)

    Parameters
    ----------
    config : dict
        The CONFIG dictionary from config.py.

    Returns
    -------
    list[str]
        List of warning/info message strings. Empty if no issues found.
    """
    warnings = []
    comparison_tickers = config.get("comparison_tickers")

    # If not set, will fall back to legacy — no warnings needed
    if not comparison_tickers:
        return warnings

    if not isinstance(comparison_tickers, list):
        warnings.append(
            "WARNING: comparison_tickers must be a list of dicts. "
            f"Got {type(comparison_tickers).__name__}. Will fall back to legacy defaults."
        )
        return warnings

    valid_roles = {"benchmark", "dependency", "both"}
    has_any_benchmark = False
    volatility_symbols = {"VIX", "I:VIX", "^VIX", "VXN", "I:VXN", "^VXN"}

    for i, entry in enumerate(comparison_tickers):
        if not isinstance(entry, dict):
            warnings.append(
                f"WARNING: comparison_tickers[{i}] is not a dict — will be skipped"
            )
            continue

        symbol = entry.get("symbol")
        role = entry.get("role")

        # Check required keys
        if not symbol:
            warnings.append(
                f"WARNING: comparison_tickers[{i}] missing required 'symbol' key — will be skipped"
            )
            continue

        if not role:
            warnings.append(
                f"WARNING: comparison_tickers[{i}] (symbol='{symbol}') missing required 'role' key — will be skipped"
            )
            continue

        # Validate role
        if role not in valid_roles:
            warnings.append(
                f"WARNING: comparison_tickers[{i}] (symbol='{symbol}') has invalid role '{role}'. "
                f"Must be one of {valid_roles} — will be skipped"
            )
            continue

        # Track if any entry has a benchmark role
        if role in ("benchmark", "both"):
            has_any_benchmark = True

        # Warn if volatility index is used as a benchmark
        if role in ("benchmark", "both") and symbol.upper() in volatility_symbols:
            warnings.append(
                f"WARNING: comparison_tickers[{i}] uses volatility symbol '{symbol}' as a benchmark. "
                "Volatility indices (VIX, VXN) typically do not have sensible buy & hold returns. "
                "Consider using role='dependency' instead."
            )

    # Warn if no benchmarks are defined
    if not has_any_benchmark:
        warnings.append(
            "INFO: No benchmarks defined in comparison_tickers (all entries are role='dependency'). "
            "No 'vs. X (B&H)' columns will appear in summary tables."
        )

    return warnings
