# CLAUDE.md — july-backtester

@AGENTS.md

> **GH POSTING RULE — NON-NEGOTIABLE**: Never pass comment/issue/review text as a shell argument. Use `python3 scripts/gh_post.py` for every GitHub comment, review, issue creation, and issue-body edit. `gh issue comment --body "..."` and `gh api -f body=@file` are FORBIDDEN — both have silently destroyed real comments in this project. See [Posting to GitHub](#posting-to-github).

## What This Is
Python backtesting engine for US equities. Tests 20+ technical strategies across single symbols or large portfolios (Nasdaq, S&P 500, etc.) with Monte Carlo robustness scoring.

## Entry Points
- `main.py` — runs all entries in `portfolios`; a single-ticker basket like `"My Symbols": ["AAPL"]` replaces the old single-asset mode
- `main.py --name "run-name"` — optional prefix for report folder and S3 path
- `main.py --portfolio-strategy "<name>"` — run a fully funded **target-weight** basket (`@register_target_weight`, e.g. `"VIX eVRP Dual (SGOV funded)"`) instead of `portfolios` × `strategies`; see "Target-Weight Portfolio Strategies" below
- `main.py --verbose` — print two additional tables beneath the default Core Performance table: Extended Metrics (RS(avg/min/last), MaxRcvry, AvgRcvry, Calmar, PF, WinRate, Trades, Expct(R), SQN) and Robustness (OOS P&L, WFA Verdict, RollWFA, Corr, MC, MC Score). Default output shows Core Performance only. `--verbose` / `--no-verbose` override the `verbose_output` config key at runtime; with neither flag the config value is used (`resolve_verbose` in `helpers/cli_config.py`).

## Versioning

The app version lives in **`version.py`** at the project root (`__version__ = "x.y.z"`). This is the single source of truth — update it whenever a release goes out. It surfaces via `python main.py --version`.

**On every release:** bump `version.py` to the new version string before merging to `main`.

## Key Files
```
version.py                         # Single source of truth for the app version — bump on every release
config.py                          # All settings — edit this before running
main.py                            # Single entry point (--name, --verbose, --dry-run, --init)
helpers/indicators.py              # All strategy signal logic — do not touch
helpers/registry.py                # Strategy registry: register_strategy decorator, load_strategies, get_active_strategies
helpers/extra_symbols.py           # Per-strategy extra_symbols (#569): validate, collect for selected strategies, fetch, snapshot record
helpers/simulations.py             # Single-asset trade simulation engine
helpers/portfolio_simulations.py   # Multi-asset portfolio simulation engine
helpers/monte_carlo.py             # Monte Carlo resampling (Do-Not-Touch); legacy scoring kept for mc_score_legacy
helpers/mc_scoring.py              # MC scoring v2 (analyze_mc_results_v2): bootstrap edge test + closed-trade DD realism
helpers/summary.py                 # Report generation, S3 upload; dynamic benchmark columns via _build_benchmark_columns(); _get_t1_cols()/_get_t2_cols()/_T3_COLS/_VERBOSE_SHORT_NAMES control tiered table layout; _print_table() handles all bordered terminal output
helpers/wfa.py                     # Walk-Forward Analysis (get_split_date, split_trades, evaluate_wfa)
helpers/wfa_rolling.py             # Rolling multi-fold WFA (get_fold_dates, evaluate_rolling_wfa)
helpers/ml_export.py               # ML trade feature export (export_trade_features)
helpers/sensitivity.py             # Parameter sensitivity sweep (build_param_grid, label_for_params, is_sweep_enabled)
helpers/regime.py                  # VIX regime heatmap (build_regime_heatmap, print_regime_heatmap, classify_vix_regime)
helpers/target_weight_portfolio.py # Fully funded multi-asset target-weight engine: settled-cash NAV ledger, band rebalance, costs (#487)
helpers/target_weight_runner.py    # --portfolio-strategy run: fetch/validate sessions, benchmarks, run artifacts (#487)
trade_analyzer/portfolio_report.py # NAV-based portfolio tearsheet report.py dispatches to via <Strategy>.portfolio.json (#487)
helpers/point_in_time.py           # Point-in-time index universe resolver for portfolios like "pit:nq100" and "pit:sp500"
helpers/rule_based_universe.py     # Survivorship-free universe from the delisted-inclusive Parquet corpus ("rule:top500") — needs no index membership
helpers/init_wizard.py             # First-time setup wizard invoked via python main.py --init
helpers/correlation.py             # Strategy correlation matrix (run_correlation_analysis, compute_avg_correlations)
helpers/caching.py                 # Local Parquet cache (24h TTL)
helpers/aws_utils.py               # S3 upload helper (upload_file_to_s3); reads API key from env or .env via get_secret
helpers/redaction.py               # redact_api_key(): masks apiKey= in text before it is logged; urllib3 log filter (#578)
helpers/timeframe_utils.py         # Converts '200d' -> bar count for given timeframe
custom_strategies/                 # Plugin directory — drop *.py files here to add strategies
custom_strategies/sma_crossovers.py  # Active strategies: SMA Crossover (20d/50d) and (50d/200d)
services/services.py               # Data provider factory (caching wrapper)
services/polygon_service.py        # Polygon.io REST API
services/norgate_service.py        # Norgate Data local API
services/yahoo_service.py          # Yahoo Finance via yfinance (no API key)
services/csv_service.py            # Local CSV files ({csv_data_dir}/{SYMBOL}.csv)
services/databento_service.py      # Databento historical API (#609): unadjusted bars, cost-capped, cached
tickers_to_scan/                   # JSON ticker lists (nasdaq_100.json, sp-500.json, etc.)
scripts/                           # One-off diagnostic and utility scripts (NOT part of the pipeline)
scripts/debug_data.py              # Compares Polygon vs Yahoo SPY data; run with: python scripts/debug_data.py
scripts/build_research_index.py    # Consolidates all output/runs/ summaries + llm_verdict.json into output/research_index.csv
scripts/gh_post.py                 # REQUIRED for all GitHub comments/reviews/issues — posts then verifies content landed intact (see "Posting to GitHub")
```

## Posting to GitHub

**Always:**

```bash
python3 scripts/gh_post.py comment   --repo O/R --number 302 --file reply.md
python3 scripts/gh_post.py review    --repo O/R --number 302 --file r.md [--event APPROVE]
python3 scripts/gh_post.py create    --repo O/R --title "..." --file body.md [--label backlog]
python3 scripts/gh_post.py edit-body --repo O/R --number 109 --file body.md
```

> **Portability:** the script is **stdlib-only** and has **no `rtk` dependency** — it runs under any Python 3 with no venv and no pip install, so remote contributors are not blocked. Its only external requirement is the GitHub CLI (`gh`), and if that is missing or unauthenticated it says so with install/login instructions rather than a traceback. If you work on this machine, prefix `rtk` per the RTK rule above; everyone else runs it as written.

Write the body to a file first (the scratchpad is fine), then pass `--file`.

| Exit | Meaning | What to do |
|---|---|---|
| `0` | posted **and** verified byte-for-byte | nothing |
| `1` | **nothing was posted** (bad usage, `gh` missing/unauthenticated, API rejected it) | fix and re-run |
| `2` | **posted, but not confirmed intact** — content mismatched, *or* it landed and the read-back failed | open the printed URL and check. **Do not just re-run** — it posted |

The `2` case covers "posted but unverifiable", not only "mangled". Re-running on a `2` is how you get a duplicate comment on top of the one already live.

`--file` is required except for `review --event APPROVE`, where a bodyless approve is allowed (there is nothing to verify).

**Never:**

| Forbidden | Why |
|---|---|
| `gh issue comment --body "...\`path\`..."` | The shell runs command substitution **before `gh` sees it**. Backticks and `$(...)` are executed. This stripped file paths out of a real comment on #292 and created a stray file named `cash` |
| `gh api -f body=@file` | `-f` sends the value **literally** — it posted `@C:/Users/.../gh_comment_106.md` as a comment body and the real reply was never sent |

Both failures are **silent**: `gh` exits 0 and prints a URL. Nothing tells you the content was destroyed. That is why the tool verifies by reading the comment back rather than trusting the exit code.

`--body-file` alone is *not* sufficient as a rule — the second failure above came from someone already trying to pass a file. Use the script; it removes the inline-body option entirely and checks the result.

**Cross-repo refs:** a bare `#123` in a private-repo comment resolves against the *private* repo. When referring to a public issue from the private repo (or vice versa) always write it fully qualified: `zachisit/july-backtester#302`.

## Scripts Directory

`scripts/` houses temporary, diagnostic, and utility scripts that are not part of the main backtesting pipeline. Scripts here must add the project root to `sys.path` using `os.path.dirname(os.path.dirname(os.path.abspath(__file__)))` (one extra `dirname` level vs scripts at the root). Put any new debug tools, one-off data inspectors, or utility helpers here rather than at the project root.

## Config Quick Reference
```python
"data_provider": "polygon"         # or "norgate", "yahoo", "csv"
"csv_data_dir": "csv_data"         # only used when data_provider = "csv"
"polygon_api_secret_name": "POLYGON_API_KEY"  # AWS secret name OR .env key
"polygon_max_retries": 5           # retries on HTTP 429/5xx w/ backoff + Retry-After; 0 = off
"start_date": "2004-01-01"
"initial_capital": 100000.0
"timeframe": "D"                   # D, H, MIN, W, M
"timeframe_multiplier": 1          # e.g. 5 for 5-min bars
"portfolios": {"My Symbols": ["AAPL"]}             # single ticker (replaces old symbols_to_test)
"portfolios": {"Nasdaq 100": "nasdaq_100.json"}  # pre-built JSON list
"portfolios": {"Nasdaq 100 PIT": "pit:nq100"}    # point-in-time members as of start_date
"portfolios": {"S&P 500 PIT": "pit:sp500"}       # requires PIT YAML files or SP500_DATA_ROOT
"allocation_per_trade": 0.10       # 10% equity per position
"position_sizing_method": "fixed"  # "fixed"|"kelly"|"vol_parity"|"risk_parity"|"risk_pct_capped"|"fixed_contracts"|"fixed_risk"
"risk_per_trade": 0.005           # fixed_risk: fraction of equity risked per trade through the real stop (#501)
"fixed_contracts_per_trade": 1     # contracts/trade when position_sizing_method="fixed_contracts"
"trading_hours_per_day": 6.5       # session hours for annualization; set 24 for 24h futures
"stop_loss_configs": [{"type": "none"}]  # or {"type":"percentage","value":0.05}; also atr, points, signal_bar, signal_bar_low (#501), trailing_atr
"time_stop": None                # {"sessions": N, "exit": "next_open"|"close"}; ExitReason "Time Stop" (#501)
"gap_below_stop_on_entry": "skip"  # fill already through an atr/signal_bar/signal_bar_low stop: "skip" | "exit_at_open" | "ignore" (legacy) (#499)
"entry_priority": "alphabetical"  # also "signal_date" | "random_seed" | "score" (strategy's entry_score column, #500)
"max_new_positions_per_bar": None  # per-bar cap on new entries; max_new_risk_per_bar caps summed shares*(entry-stop) as a fraction of equity (#500)
"portfolio_strategy": None       # name of a @register_target_weight plugin; runs the target-weight engine instead of portfolios x strategies (#487)
"identity_safe_loading": False   # True = a symbol is a security key: parquet/merged load exactly that file (no TICKER-YYYYMM fallback, respelling or per-spell concat; every merged-provider loader, per instance or per-call config) and PIT rosters skip the undated PIT_TICKER_NORMALISATION aliases (CHK->EXE) and undated/legacy _renames.json hops; unresolvable members then abort (Phase 0A). Must be a real bool ("false" is an error)
"parquet_delisting_dates": False # True = get_delisting_dates(..., "parquet") audits the corpus: a dated TICKER-YYYYMM file proves the security TERMINATED, not the date ("terminal_date_unverified", no date, last_bar informational; a file can be truncated inside its stamp month). A date is returned only when parquet_terminal_dates confirms it and the file agrees (else "terminal_date_conflict"); a live file that stops early is NOT a delisting; never an inferred date. Must be a real bool (Phase 0A; PR #574 round-2)
"parquet_terminal_dates": None   # authoritative {security_key: date} dict or .json/.csv path (security_key, terminal_date): the only source of a parquet delisting date; hook for the Phase 0B terminal-event ledger (survivorship.load_terminal_dates)
"slippage_pct": 0.0005
"commission_per_share": 0.002
"min_trades_for_mc": 50
"min_bars_required": 200        # min bars INSIDE start_date..end_date; plain lists drop shorter symbols, pit:/rule:/include_delisted keep them (#433)
"pit_warmup_days": 400           # calendar days fetched before start_date so indicators are warm; 0 = off (#433)
"num_mc_simulations": 1000
"max_workers": None              # cap the simulation pool (--workers N); each worker copies portfolio_data, so wide universes may need 1-2 (#414)
"wfa_split_ratio": 0.80          # 0.80 = 80% IS / 20% OOS; None or 0 = disabled
"wfa_folds": None                # None = rolling WFA disabled; int >= 2 = number of folds
"wfa_min_fold_trades": 5         # min IS and OOS trades per fold; N/A folds are never scored
"export_ml_features": False      # True = write ml_features.parquet after the run (requires pyarrow)
"verbose_output": False          # True = print Extended Metrics + Robustness tables; --verbose / --no-verbose override at runtime
"noise_injection_pct": 0.0       # 0.0 = disabled (default, stress testing is opt-in). Set to e.g. 0.01 for ±1% stress test.
"risk_free_rate": 0.05           # annual, used in Sharpe calculation (default 5% — US T-bill proxy)
"sensitivity_sweep_enabled": False  # opt-in parameter fragility sweep
"sensitivity_sweep_pct": 0.20    # ±20% per step
"sensitivity_sweep_steps": 2     # 2 steps each side → 5 values per param
"sensitivity_sweep_min_val": 2   # floor for generated positive-int values (prevents SMA period = 0); floats and ints <= 0 are not floored
"rolling_sharpe_window": 126     # rolling Sharpe window in trading days; 0 or None = disable
"entry_trigger": "edge"          # "edge" (default, #401) = enter only on the transition INTO the entry value; "level" = any bar reading it
"htb_rate_annual": 0.0           # annual hard-to-borrow rate debited daily on short positions; 0.0 = off (e.g. 0.02 easy-to-borrow)
"short_margin_requirement": 0.5  # equity short collateral as fraction of notional, reserved from buying power (#430); 0.0 = legacy unbounded shorts
"mc_sampling": "iid"             # "iid" = independent; "block" = block-bootstrap; "auto" = block for concentrated_futures profile else iid
"mc_block_size": None            # block size for block-bootstrap; None = auto floor(sqrt(N))
"random_seed": None              # None = unseeded (legacy); int (e.g. 42) = reproducible MC, bootstrap p-value and noise injection (#439); CLI: --seed
"smoothness_profile": "auto"     # smoothness-verdict thresholds: "auto"|"equity"|"concentrated_futures"
"volume_impact_coeff": 0.0       # square-root market impact coefficient; 0.0 = disabled
"stop_gap_fill": "open"          # "open" = stop gapped through fills at the bar Open (min/max with stop); "level" = legacy fill at stop level (#425)
"stop_gap_fill_armed_trail": "level"  # "open" also applies gap fills to an ARMED trailing_atr trail (default keeps Sleeve A exact-level parity)
"entry_bar_stop_check": True  # execution_time="open": a fill-bar Low (High for shorts) breaching the initial stop closes the trade on the fill bar; False = legacy next-bar check (#426)
"open_exec_same_bar_reentry_guard": True  # execution_time="open": a symbol closed this bar by a stop / margin call / last-close PIT exit cannot be re-entered (either side) at this bar's open; at-open exits don't block; False = legacy (#401 follow-up)
"rotation": {"rebalance_schedule": None}  # rotation signal dates: None = every rebalance_days bars (default, unchanged) | "month_end" | "quarter_end" (last trading day of Mar/Jun/Sep/Dec) | [explicit dates; a date with no time snaps to that day's last bar]; non-default schedules hold cash until the first fill; rebalance_days is read only by the default stride; malformed schedules raise, unknown rotation sub-keys warn; see helpers/rotation.build_rebalance_dates. `rotation.gate_cadence`: None = regime gate on signal dates only (default, unchanged) | "daily" = gate every bar, trade only on a state change (off -> liquidate next Open; on -> re-rank, re-form next Open; no hysteresis, so the gate should debounce itself if it can flap); unknown values raise
```

## Architecture Notes

**Multiprocessing design:** `init_worker` passes large DataFrames (SPY, VIX, TNX, portfolio data) into each worker process as globals at pool creation time. Tasks are small tuples — they do NOT contain DataFrames. Do not change this pattern; it avoids pickling large objects.

**Signal convention:** Strategy functions return a DataFrame with a `Signal` column: `1` = enter/hold long, `-1` = exit/flat, `0` = no change.

**Caching:** `helpers/caching.py` stores Parquet files in `data_cache/` keyed by `{symbol}_{start}_{end}_{timeframe}_{multiplier}.parquet`. Polygon files end in `_tr` (`price_adjustment: "total_return"`) or `_raw` before `.parquet` (#558). TTL is 24h. Delete the folder to force a fresh fetch.

**API key resolution order** (in `helpers/aws_utils.py`): environment variable → `.env` file. No AWS Secrets Manager.

**Data fetcher signature:** `fetcher(symbol, start_date, end_date, config) -> pd.DataFrame | None`. Columns must be `Open, High, Low, Close, Volume` with a `Datetime` index.

**Dynamic benchmark columns:** `helpers/summary.py` uses `_build_benchmark_columns(benchmark_returns)` to generate column names, display names, format specs, and short names dynamically from the `benchmark_returns` dict passed to summary functions. This allows summary reports to display arbitrary benchmark tickers (not just hardcoded SPY/QQQ). All 4 summary functions (`generate_per_portfolio_summary`, `generate_single_asset_summary_report`, `generate_final_summary`, `generate_portfolio_summary_report`) accept a `benchmark_returns` dict parameter (e.g., `{"SPY": 0.12, "QQQ": 0.15, "XLF": 0.08}`) and dynamically build result keys like `vs_spy_benchmark`, `vs_qqq_benchmark`, `vs_xlf_benchmark`. The first benchmark appears in Table 1 (Core Performance), remaining benchmarks appear in Table 2 (Extended Metrics). Filtering logic supports backward compatibility: the first two benchmarks respect `min_performance_vs_spy` and `min_performance_vs_qqq` config keys; additional benchmarks default to `-9999.0` threshold (show all).

**Datetime index normalization (Phase 4 of #55):** All data providers return `pd.DatetimeIndex` regardless of timeframe. Daily data (`timeframe="D"`) is normalized to midnight timestamps (00:00:00 UTC) via `.normalize()` to ensure consistent datetime handling across timeframes. Intraday data (`timeframe="H"` or `"MIN"`) preserves hour/minute precision. Trade logs store `EntryDate` and `ExitDate` as ISO 8601 strings (`.isoformat()`) supporting both date-only (`"2024-01-15"`) and datetime (`"2024-01-15T10:30:00"`) formats. WFA functions convert these strings to `pd.Timestamp` for chronological comparisons, ensuring robust datetime handling for mixed daily/intraday backtests.

## Rule-Based Point-in-Time Universe (`"rule:..."`)

A survivorship-free investable set derived from **observable liquidity**, requiring **no index-membership data**. Membership history is the vendor-locked part of PIT (`norgatedata.index_constituent_timeseries()` needs a Windows-only Norgate Data Updater); this sidesteps it.

```python
"portfolios": {"US Liquid 500": "rule:us_liquid_500"}   # or "rule:top250"
```

```
universe(D) = { s : s has bars on D
                and close(s, D)             >= universe_min_price   (default 0 = off, #474)
                and dollar_volume_20d(s, D) >= universe_min_dollar_volume
                and history(s, D)           >= universe_min_bars }
```
capped to `universe_top_n` by dollar volume.

**Why it is survivorship-free:** the Parquet corpus carries **36,684 securities, 20,911 of them delisted**, named `TICKER-YYYYMM` — Bear Stearns is `BSC-200805`, Lehman `LEHMQ-201203`, Enron `ENRNQ-200411`. They are present with the dates they failed and drop out on their real last bar. Verified: `BSC-200805` **is** in the 2007-06-29 universe and **is not** in the 2008-12-31 one. The later-delisted share of a top-500 universe decays 45.0% (2004) → 32.8% (2008) → 20.2% (2015) → 1.0% (2024) — the correct signature.

**Why there is no look-ahead in bar selection:** every screen reads only bars `<= D`. The bar *values* are retrospectively adjusted, which is why the price screen is off by default and why dollar volume carries a residual look-ahead (see the price-screen note below).

**The universe is re-based periodically, not resolved once.** `universe(D)` is date-varying, but resolving it a single time at `start_date` and freezing it introduces a **start-date selection bias** of the same shape as the survivorship bug this feature removes, pointing the other way — the set can only shrink as names delist, so nothing can ever enter it. A 2004–2024 run frozen at 2004 never trades NVDA, TSLA, META or GOOGL, because none were top-500-liquidity names in 2004.

`build_rule_schedule(spec, start, end, config)` therefore resolves at evenly-spaced dates and returns `(union, schedule)` — the **same pair shape** the `pit:` branch produces, so it reuses the existing per-bar membership masking (`pit_members_on`) with no engine change. The union is what gets fetched; the schedule is what keeps it causal, gating a name out of the tradeable set before it qualified.

| `universe_rebase` | Resolutions over 20y | Note |
|---|---|---|
| `"annual"` **(default)** | 21 | tractable; closes most of the gap |
| `"quarterly"` | 81 | finer, ~4× the cost |
| `"monthly"` | 241 | rarely worth it |
| `"none"` | 1 | **frozen at `start_date` — logs a warning; the biased behaviour, kept reachable for A/B** |

Per-bar resolution is deliberately *not* offered: `resolve_universe` costs ~10s/date because it reopens real Parquet files, so ~5,000 trading days is ~14 hours just to build the schedule. `pit:`'s per-bar mask is cheap only because it reads pre-existing membership YAML rather than price data. The span index is built **once** and reused across re-base dates — rebuilding it per date multiplies the expensive part by `len(dates)`.

**Config keys:** `universe_min_price` (**0.0 = off**, #474), `universe_price_basis` (`"adjusted"` | `"split_unadjusted"`, #508), `universe_min_dollar_volume` (1e6), `universe_min_bars` (252), `universe_top_n` (None), `universe_adv_window` (20), `universe_exclude_prefixes` (`("$", "#")`), `universe_exclude_symbols` (`()`), `universe_rebase` (`"annual"`), `universe_span_cache` (unset = next to the corpus; see Performance below).

**The price screen is off by default (#474).** The corpus stores only retrospectively *adjusted* prices (Norgate total-return, then Polygon split-adjusted) and no as-traded close or split history, so `close(s, D)` depends on splits and dividends **after** D. A `$5` screen on it is look-ahead: it removed 15 of the 2005 top-500 (AAPL at an adjusted $0.95, NVDA $0.18, AMZN $2.23, ...), 14 in 2010, 8 in 2015 and 0 in 2024; a re-base on a crash date is worse (62 of the top-500 on 2009-03-02). Those are mostly future split winners, so AAPL first entered `rule:us_liquid_500` in 2008 and NVDA in 2020. **Cost of turning it off:** the dollar-volume screen removes the illiquid tail, not every penny name. `rule:us_all` (and a large `universe_top_n`) now admits genuine sub-$1 and bankrupt names the old screen excluded correctly (2024-01-02: 396 passing names under $5, 27 under $1). A correct as-of screen needs the split history to un-adjust each close: see `universe_price_basis` below (#508). An explicit `universe_min_price > 0` still applies and logs a `WARNING` once per threshold; it must be a finite number >= 0 (`ValueError` otherwise). **Residual look-ahead:** total-return adjustment scales price by the cumulative dividend factor but not volume, so early dollar volume is understated by up to that factor. That moves names across `universe_min_dollar_volume` and, under `universe_top_n`, changes membership itself, not only ranking.

**As-of price basis (#508).** `universe_price_basis` picks the close `universe_min_price` is compared against. `"adjusted"` (**default**) is the stored close: unchanged behaviour, look-ahead, warns when the screen is on. `"split_unadjusted"` screens `close_asof(B) = close_adj(B) × Π ratio(splits executed after B)`, where B is the last bar <= D: the price that actually traded on B. It needs the corpus side file `_splits.json` next to `_dividends.json` (`{"version": 1, "through": "YYYY-MM-DD", "known": [...], "files": {"<security id>": {"events": [{"ex": "YYYY-MM-DD", "split_from": 1, "split_to": 10}]}}}`), keyed by **security ID** (`WB-200812`, not `WB`) so a reused ticker's splits never touch the earlier company. The math is `helpers/corporate_actions.split_adjustment_factor` under `ADJUSTED_TO_TODAY`; a split executing ON B is already in B's traded price and is not undone; events after `through` are ignored. **Missing history is explicit:** with the screen on (`universe_min_price > 0`), an absent or malformed `_splits.json` raises (no silent fallback to the adjusted look-ahead; `validate_config` warns at startup). Malformed means, among other things, an `ex` date (or a supplied `through`) that is not an exact calendar date in strict `YYYY-MM-DD` form (missing, `NaT`, a time component such as `2018-01-02T12:00:00`, relative or time-only text such as `today`/`12:00`, or any other format; the validated midnight date is what the cutoff and factor use), or a supplied `known` that is not an array of non-empty security-ID strings: the loader raises `ValueError` naming the security and field, because `pd.Timestamp` accepts `"NaT"` (every comparison False), intra-day times (a same-day timestamp sorts after the midnight bar and reverses a split already in its close) and runtime-relative text (#538 review). Partial files are supported only through `known`: a security outside it is screened on its adjusted close with one `WARNING` per resolve naming the count. **Use on a real run only with complete, security-ID-keyed split history**; the adjusted default stays until the corpus writer lands. **It reverses SPLITS only:** dividend adjustment stays in the price and can still move a name across the floor. With `universe_min_price = 0` the basis is a no-op and needs no file. Dollar volume is unchanged (split-invariant). **Residuals, not fixed:** dividend adjustment stays in the price (long-history payers sit slightly below as-traded, so keep the floor low, e.g. $1); the total-return volume residual above; and the engine's `raw_low`/`Low_raw` gap for `signal_bar_low` stops (#501). Nothing in this repo writes `_splits.json` yet: `scripts/update_market_data.py` pulls Polygon splits only from `PATCH_START` into `data/market_data/polygon_raw/`, a different store from the `parquet_data_dir` corpus.

**Three traps this handles, each of which silently corrupts results:**
1. **`Datetime` is not column 0** (order is `Open, High, Low, Close, Volume, Datetime` — it is the pandas index). Locating it by position reads float OHLC as nanosecond timestamps and yields **1970** dates. It is located by *name*.
2. **`$` and `#` prefixes are not investable.** 1,160 index series (`$NYA`, `$DJITR`) and 455 breadth series (`#NYSEAD`) carry price and volume columns, so no liquidity screen rejects them — and they out-rank everything on notional dollar volume. Before this filter a top-100 universe came back as *almost entirely indices*. Excluded by default.
3. **Ticker reuse.** `WB` is Wachovia (`WB-200812`) until 2008 and Weibo (`WB`) from 2014; `V` was Vivendi (`V-200608`) before Visa (`V`). Resolution is by **security ID**, never bare ticker — which also sidesteps `parquet_service`'s ambiguous `_multi_` bare-ticker fallback, since `WB-200812.parquet` matches exactly.

**Performance:** a metadata-only span index over all 36,684 securities builds in **~8.5s**, cached to `<parquet_data_dir>/../.span_index_<hash of the corpus path>.parquet` and rebuilt when the corpus changes; universe resolution is then ~10s per date. `universe_span_cache` (unset = that path) takes another path, or `False` for no cache. If the file cannot be written the run warns and carries on.

**What it is NOT:** the S&P 500, Russell, or any index. If a thesis depends on index membership *itself* — reconstitution flow, inclusion effects, benchmark-relative mandates — this does not substitute. **Results produced on this universe must say so.**

**ETFs are excluded by default** (`universe_exclude_etfs: True`). An unfiltered liquidity-ranked universe is materially ETFs — measured on the real corpus:

| As of | top-100 | top-500 |
|---|---|---|
| 2004 | 4.0% | 2.6% |
| 2010 | 24.0% | 13.6% |
| 2020 | 26.0% | 19.0% |
| 2024 | 21.0% | 16.6% |

A stock-selection strategy holding SPY is partly holding the benchmark it's measured against, and no metric reveals it. Set `universe_exclude_etfs: False` to keep them.

**Why a list and not a classifier.** The corpus carries no `securitytype` field. A statistical classifier was tried and **does not work** — recorded so it isn't re-attempted. R² of daily returns vs SPY, on 89 known ETFs vs 52 known stocks: threshold 0.80 catches 34.8% of ETFs at 0% false positives; threshold 0.50 catches 65.2% at **25%** false positives. It fails because commodity/currency/bond ETFs aren't equity baskets at all (GLD 0.018, SLV 0.0005, UUP 0.003, TLT 0.12). Counting idiosyncratic 5σ jumps separates better (ETF median 0, stock median 2 — no earnings) but still misclassifies ~25% of stocks. Neither is precise enough to silently drop names.

**Why a list is nevertheless sufficient.** The screen is dollar-volume ranked, so the problem is self-limiting: not "how many ETFs exist" (hundreds) but "how many are liquid enough to hold a top-N slot" (~20 in a top-100). `ETF_TICKERS` (~230 names) spans broad/sector/style/bond/commodity/currency/country/leveraged/inverse/volatility/thematic and takes the measured contamination above to **0%**. Matching is on the bare ticker, so a closed ETF (`TVIX-202007`) is excluded too.

It is curated, not exhaustive — a new or obscure ETF can pass. **`etf_report(universe)`** returns `{etfs, n_etfs, n_total, pct}` so that gap is visible rather than assumed away.

**Tests:** `tests/test_rule_based_universe.py` — 104 tests on a synthetic corpus (no submodule dependency): security identity incl. share-class-vs-delisting (`BRK-A` vs `BRK-199001`), the 1970 trap, mixed tz-aware/naive files, each screen, ticker-reuse resolution, and survivorship present-then-absent.

## `pit:` + parquet resolves to SECURITY IDs (#407)

`pit:` membership is expressed in **bare tickers**. The Norgate parquet corpus keys delisted securities as `TICKER-YYYYMM`, so a bare ticker is **not an identifier there**. Before this fix the membership year was discarded before `services/parquet_service.py::_find_parquet(symbol, parquet_dir)` — which takes no date — was called, with two silent failure modes:

| Mode | Count | What happened |
|---|---|---|
| **Masking** | ~84 names | An exact bare `CB.parquet` wins the resolver's first branch, so the delisted `CB-201601` (Chubb Corp, the actual 2004–2015 member) is never considered and the run gets ACE Ltd's history instead. Verified: 0 of 2,769 identical days, 0.71 return correlation, 2008 −13.0% vs −4.1%. |
| **Collision** | 46 names | No bare file + several dated files → `_find_parquet` returns the `"_multi_"` sentinel → `get_price_data` logs an error and returns `None` → the member is dropped from the run. |

Both drop or swap **dead companies** — precisely what a point-in-time universe exists to include — so a `pit:` + parquet run carried survivorship bias while claiming to be free of it. `rule:` universes were never affected because they already resolve to security IDs before the loader.

**The fix is at the universe layer, not the loader.** `services/parquet_service.py` is correct as it stands (post-#396): it refuses to guess and warns when a live file masks delisted history. This change gives it something unambiguous to resolve. **Do not "fix" the loader.**

- **Only when `config["data_provider"] == "parquet"`.** `CB-201601` is meaningless to Yahoo/Polygon/CSV; every other provider keeps bare tickers, byte-identical to before. (Five of the eight committed `pit:` runs used Yahoo.)
- **Both entry points, same namespace.** `build_membership_schedule()` (the per-bar mask) and `tickers_union_for_period()` (the symbol list that gets fetched) must agree — the union is derived *from* the schedule so they agree by construction. A schedule of security IDs masked against a union of bare tickers would mask everything out on every bar and report zero trades with no error.
- **Resolution order (revised after the #407 review against the real corpus).** Under parquet the schedule keeps the roster's **raw** ticker (only stripped/upper-cased — no alias, no dot→dash), and `resolve_security_id` tries, in order:
  0. **`PIT_PARQUET_SECURITY_OVERRIDES`** — explicit, dated `roster ticker → security ID` windows (bankruptcy suffixes like `SHLD → SHLDQ-202210`, renames like `LB → BBWI`, and rosters that use a *current* ticker for an earlier period). Validated against the span index: an override whose target has no bars near the date **fails**, it never falls through to a guess.
  1. **The raw roster ticker**, its own spelling first, then the other share-class punctuation (`BRK.B` ↔ `BRK-B`; the corpus files are `BRK.B.parquet`). Covering-span rule, then the **ticker-tenure tie-break**: `TICKER-YYYYMM` means "held this ticker until YYYYMM", so among several covering candidates the date's owner is the one with the **earliest tenure end at or after it** (live bare file = open-ended). Needed for CB: live `CB.parquet` carries ACE from 1993 and overlaps `CB-201601` (Chubb) for 23 years.
  2. **`PIT_TICKER_NORMALISATION`'s alias only if (1) failed**, preferring the target's **live bare file** — Norgate back-fills a renamed security's history under today's ticker, so `SYMC` lives in `GEN.parquet`. Aliasing *first* (the original #407 order) sent it through the tenure rule to `GEN-201212`, GenOn — a silent wrong-company swap (7 such names found in review).
  Every lookup also accepts a **single** candidate within `PIT_RESOLUTION_LAG_DAYS` (10) of its bars: index dates lag first/last trades by up to a week (HES, RTN, NBL, AMCR, KHC, CTRX). Overrides get 31 days.
- **Wrong-company swaps don't abort, so they were audited, not assumed away.** On both rosters 2004→2026-09-28: every one of 1,109 resolutions has median dollar volume ≥ $3M/day over its membership (index-member scale), and 0 of 25 tenure tie-breaks pick a security trading < 10% of a covering alternative. The audit found 6 swaps the review had not (`LB`→a $0.4M/day stock instead of L Brands, `ES`→EnergySolutions, `SAF`, `IVGN`, `BBT`, `CECO`) — all now overrides. Re-run that audit after any corpus or roster change.
- **YAML booleans.** Rosters are read with `load_roster_yaml()` (both `point_in_time` and `pit_universe`), never `yaml.safe_load`: an unquoted `- ON` in the NQ100 2023-25 files parsed as `True` → ticker `TRUE`, so ON Semiconductor resolved to TrueCar. This affected **every provider**, not just parquet.
- **Unresolvable members ABORT the run** — `PitResolutionError`, raised **once** with **every** offender across the whole schedule (an operator fixing 46 collisions must not need 46 runs). The message names each bare ticker, its membership date, and the candidate security IDs with their spans, and points at the remedy: request the security ID directly. `main.py` re-raises it rather than `continue`-ing, because skipping the portfolio is "drop the member" wearing a different hat.
- **There is no opt-out flag, by owner decision (2026-09-30).** It would be set once and forgotten, and this failure silently reintroduces survivorship bias. If `pit:` + parquet is unusable until the corpus gaps are closed, that is the honest state and the run should say so. Note this includes roster names absent from the corpus entirely: zero candidates is zero survivors, so the run aborts rather than quietly shrinking the universe.
- **Forced-exit spells come from the resolved schedule under parquet.** `build_membership_schedule` returns a `SecuritySchedule` (a plain list subclass carrying `roster_tickers`), and `main.py` builds spells with `security_intervals(schedule, end)` — same semantics as `pit_enforcement.membership_intervals()`, keyed by **security**. Roster-ticker keys are wrong here: `IR` is Ingersoll-Rand plc (→ `TT`) until 2020 and the new Ingersoll Rand after, so roster-keyed spells would hand one company's membership to another. Other providers keep `membership_intervals()`.
- **What still aborts (owner decision above):** two NQ100 gaps remain — `LMCK` (roster dates 2004-01 → 2014-04, before `LMCK-201604`'s bars start on 2014-07-08) and `DISCK` (2004-01 → 2005-07-05, before the `WBD` override window). `ATGE` (S&P 2009-12) resolves to DeVry's `DV-201705` since #498 (file in the S3 corpus from 2026-11-26). J.C. Penney resolves to the corpus's full-history bankruptcy security, `CPPRQ-202102`. Measured 2026-12-02 for every calendar start date 2004-01-02 → 2026-12-01 (end 2026-12-01): `pit:sp500` resolves for every start except 2017-01-14..16 (`FTI`, the FMC Technologies → TechnipFMC handover over a holiday weekend); `pit:nq100` aborts for starts before **2014-06-28**, and for starts 2016-04-26..2016-06-09 (`LMCA`/`LMCK`) and 2025-07-27 (`ANSS`, a Sunday). Starts within about ten days of the corpus's last bar abort for every member (no bars yet). A run's first snapshot is resolved on its own start date, so a start can abort even when an earlier start over the same dates resolves. `PitResolutionError` names the next index change after the last failure as a `--start` that avoids every member it lists, and says when the window has no such change (a later start may still resolve, since it is resolved on its own date).

**Tests:** `tests/test_pit_407_review.py` — 19 tests pinning each review finding (dot-named share classes from either spelling, raw-before-alias, overrides win but are validated, lag window incl. two-candidate abort, unquoted `ON`, security-keyed spells). `tests/test_pit_security_resolution_158.py` — 35 tests on a synthetic corpus + YAML in `tmp_path`: the CB masking case (fails on `main`, which returns `{"CB"}`), the AGN collision case both sides of the hand-over, abort-naming-every-offender, all four non-parquet providers unchanged, schedule/union namespace agreement, share classes, and live-only tickers. `tests/test_pit_resolution_start_hint.py` — 9 tests on the error's `--start` hint: each message branch (named start, failure on the final snapshot, no schedule, empty failures) and, on a synthetic corpus, that the named start resolves while the day after the last failure still aborts.

## Adding a Strategy (Plugin System)

`strategies.py` no longer exists. All active strategies live in `custom_strategies/`. No core files need editing.

**Private strategies** (never committed here) live in gitignored `custom_strategies/private*/` folders or in folders listed in `STRATEGY_PATHS`, and load automatically: see `docs/external_strategies.md`.

1. Add signal logic to `helpers/indicators.py` (or inline it in the plugin file).
2. Create a `.py` file in `custom_strategies/` and decorate your function:

```python
# custom_strategies/my_strategy.py
from helpers.registry import register_strategy
from helpers.timeframe_utils import get_bars_for_period
from helpers.indicators import my_logic_function
from config import CONFIG

_TF  = CONFIG.get("timeframe", "D")
_MUL = CONFIG.get("timeframe_multiplier", 1)

@register_strategy(
    name="My Strategy Name",
    dependencies=[],          # add "spy" or "vix" if needed
    params={
        "length": get_bars_for_period("20d", _TF, _MUL),
    },
)
def my_strategy(df, **kwargs):
    return my_logic_function(df, length=kwargs["length"])
```

3. Run `python main.py --dry-run` — the strategy appears in `Strategies: N` with no other changes needed.

**If the strategy needs SPY or VIX data:** declare `dependencies=["spy"]` or `dependencies=["vix"]`. The engine injects `spy_df` / `vix_df` into `**kwargs` automatically. No wrapper function needed — the decorated function IS the wrapper. String dependencies resolve only through `comparison_tickers` entries with role `dependency` / `both`.

**If the strategy needs any other symbol (#569):** declare `extra_symbols={"efa": "EFA"}` (or a list, keys derived like dependency keys) on `register_strategy` / `register_rotation` / `register_target_weight`. Never edit `comparison_tickers` or mutate `CONFIG` from a plugin for this. `helpers/extra_symbols.py`: `main.py` collects the extras of the strategies `get_active_strategies()` returns (selected only), fetches each unique symbol once with the comparison-ticker call shape (`fetch_spelling`, `warmup_fetch_start`, reusing an already fetched dependency), passes `{strategy name: {key: symbol}}` + `{symbol: df}` to the workers (`init_worker(..., extra_symbol_map_dict, extra_symbol_dfs_dict)`), and `run_single_simulation` injects `<key>_df` (reindex + ffill) and `<key>_raw_df` (the unfilled download, a new `.copy()` per call so a plugin's write can't reach the worker's shared frame, which is also the dependency frame when reused, #595) for that strategy only, keyed by `base_strategy` so sweep variants get them. Missing data skips the strategy (Signal=0) with a warning; a failed fetch logs `failed_fetch_warning`. Not benchmarks: no B&H, no effect on the data period. `config_snapshot.json` gets `_strategy_extra_symbols` (`requested`, `fetch`, `fetched`, `failed`), written after logging setup and rewritten after the fetch; the key is absent when no selected strategy declares extras. Rotation: `run_rotation_from_config(data, config, fetcher=None)` passes them to the ranking function as `<key>_df` (full frame; gates do not receive them) and returns `None` with a warning if one cannot be fetched. Target-weight: merged into `signal_symbols` (`data[key]`). Tests: `tests/test_strategy_extra_symbols.py`.

**Active strategies public API:** `from helpers.registry import get_active_strategies` — returns `{name: {logic, dependencies, params}}`. This is what `main.py` uses instead of the old `STRATEGIES` dict.

**Strategy selection filter:** `CONFIG["strategies"]` controls which registered plugins are returned by `get_active_strategies()`. Set to `"all"` (default) to run everything, or a list of exact names to run a subset. Any requested name not found in the registry logs a `[WARNING]` and is skipped — a typo will not crash the run. Implemented via lazy `from config import CONFIG` inside `get_active_strategies()` to avoid a circular import.

**Sub-daily strategy guard:** Strategies using `get_bars_for_period("Nmin", ...)` are wrapped in `if _TF == "MIN":` at module level so they are not registered (and do not raise `ValueError`) when `timeframe = "D"`.

**Plugin library:** All legacy `_STATIC_STRATEGIES` entries have been migrated to:

- `custom_strategies/rsi_strategies.py` — RSI Mean Reversion (14/30), (7/20), w/ SMA200 Filter, 1m Extreme Fade
- `custom_strategies/macd_strategies.py` — MACD Crossover, MACD+RSI Confirmation, all EMA Crossover variants (Unfiltered, SPY-only, VIX-only, SPY+VIX), 1m EMA Scalp
- `custom_strategies/mean_reversion.py` — Bollinger Band family, Stochastic, CMF, OBV, MA Bounce, SMA Trend, all MA Confluence variants, Donchian, Keltner, ATR variants, calendar/overnight strategies

**Do Not Touch:** `helpers/indicators.py` strategy logic (all working correctly). The plugin system wraps around it.

## Output Structure (Run-First / Experiment Tracking)

Every backtest produces a single run folder under `output/runs/`:

```text
output/
└── runs/
    └── <run_id>/                     # e.g. 2026-03-02_15-12-32 or myname_2026-03-02_15-12-32
        ├── logs/                     # Execution log: run_<timestamp>.log
        ├── raw_trades/               # Per-portfolio raw trade CSVs (save_individual_trades=True)
        │   └── <Portfolio_Name>/
        ├── analyzer_csvs/            # Renamed + mapped CSVs ready for report.py
        │   └── <Portfolio_Name>/
        ├── detailed_reports/         # PDFs / Markdown generated by report.py
        │   └── <Portfolio_Name>/<Strategy>/  # mirrors analyzer_csvs/ (#479)
        ├── wfa_inputs.json           # WFA split date + actual data window + initial_capital (when wfa_split_ratio set); report.py reuses it
        └── overall_portfolio_summary.csv
```

- `output/` is git-ignored.
- `report.py` auto-detects the run's `detailed_reports/` directory when given a path inside `analyzer_csvs/` (`_run_layout`: the run is the innermost `analyzer_csvs` whose parent holds a run file such as `config_snapshot.json` or `wfa_inputs.json`, else the innermost one. It searches the path as given, which keeps a symlinked or junctioned `analyzer_csvs/`, but only if `os.path.samefile` says it is the file actually read, then the `os.path.realpath`. `analyzer_csvs` matches case-insensitively on Windows only (#481)). Pass `--output-dir` to override in single-file mode; `--all` ignores `--output-dir` and prints a warning.
- Reports mirror `analyzer_csvs/`: a CSV at `analyzer_csvs/<Portfolio>/<Strategy>.csv` is written to `detailed_reports/<Portfolio>/<Strategy>/<Strategy>.pdf` (and `.md`), in both `--all` and single-file mode, so a strategy name shared by two portfolios keeps both reports (#479). A CSV directly under `analyzer_csvs/` still goes to `detailed_reports/<Strategy>/`; in single-file mode an explicit `--output-dir` is used exactly as given (`<output-dir>/<Strategy>/`); `--all` always writes under the run's `detailed_reports/` and warns if `--output-dir` is passed. Run folders written before #479 keep their flat `detailed_reports/<Strategy>/` folders; regenerating writes the new per-portfolio folders alongside and deletes nothing.
- **Initial capital** (every CAGR / return % / drawdown % / turnover / MC figure depends on it) resolves as `--equity` > `config_snapshot.json` `initial_capital` > `wfa_inputs.json` `initial_capital` > the first point of the companion `<stem>_equity.csv` > `trade_analyzer.default_config.INITIAL_EQUITY` ($50,000) with a console `WARNING`. The companion's first point is end-of-first-bar equity, which includes any P&L and costs from that bar. Curve-based inference requires a first point of at least $1,000 and applies both checks for reconciliation with trade `Profit` subject to that floor. Cases such as a non-finite curve or a break-even match warn and fall back. The curve reaches the report's dollar figures only when its first point is within 25% of the resolved capital or it supplied the verified capital. Otherwise the trade log supplies those figures with a warning (#506). WFA validates the companion curve against the run's saved capital independently of the report's `--equity` override (see report parity below).
- S3 uploads (if configured) use the same `<run_id>/` prefix as the key root.

## PDF Tearsheet Layouts (`report.py --layout`)

`report.py` produces one of two PDF layouts, selected with `--layout` (default `v3`):

- **`v3`** (default, new in v1.12.0) — a dense, institutional **2-page** report in the house navy/gold identity (navy title bar + gold rule, bordered gold-accented KPI tiles, navy section headers with gold underlines). Deliberately **not** a clone of any vendor sheet: our own labels/grouping, no imitation "LIVE" pill or copied disclaimer. Page 1: navy title bar (strategy name + "STRATEGY TEARSHEET" eyebrow + version/date) → HEADLINE row of 5 bordered tiles (Net P&L, Return/DD, Sharpe, Max Drawdown, Win Rate) → two-column FULL METRICS (Performance / Periodic Returns | Risk & Shape / Trade Stats). Page 2: TRAILING RETURNS tiles (1M/3M/6M/YTD/1Y/ITD), a trailing-8-month **$ P&L strip** (TOTAL = sum of shown cells), then six small-multiple charts — Equity Curve (Net), Equity In-Sample vs Live (OOS region shaded from `wfa_split_date`), Drawdown ($), Deepest Drawdowns, 6-Month Rolling Sharpe, 6-Month Rolling Volatility. Serenity carries a `*` footnote pointing at its documented proxy definition.
- **`classic`** — the full multi-page (14) deep-dive tearsheet (`trade_analyzer/_pdf_pages.py::generate_tearsheet_pdf`): MAE/MFE, per-symbol, MC fan, WFA split, appendices. Rebranded to the same house identity as v3 — every page carries the navy title bar + gold rule (`_house_navy_bar`), and KPI tiles delegate to v3's `_draw_kpi_tile` so both layouts stay visually identical. The footer stamp is name·date·page only (no top-edge header text). **Bug fix (issue #248):** `build_cover_page`/`build_executive_summary_page`/`_add_page_title` previously called `axis("off")` on their navy strips, which hid the fill on modern matplotlib (white banners + invisible titles) — now they keep the patch visible and suppress ticks/spines manually.

**Files:**
- `trade_analyzer/metrics_v3.py` — pure, stateless institutional metrics computed from the daily equity/return series + trades: Omega, Gain/Pain (Omega = Gain/Pain + 1 at threshold 0), Ulcer Index, % Time in DD, Serenity (documented Ulcer×tail-CVaR-penalized return proxy — reproducible, not vendor-exact), Recovery Factor / Ret-DD (net profit ÷ max DD $), annualized volatility, skewness/excess-kurtosis, payoff ratio, R-expectancy, period returns, monthly $ P&L strip, best/worst day-month-year, positive months/years, and 126-day rolling Sharpe/volatility. Entry point `compute_v3_metrics(...)`.
- `trade_analyzer/_pdf_v3.py` — the 2-page builders (`build_v3_page1`, `build_v3_page2`) + `generate_tearsheet_v3(report_data, output_path)`. Renders in the existing `default_config.THEME` (navy/gold) with matplotlib only — no new dependencies.

**Wiring:** `report.py` passes `LAYOUT` in `config_params`; `analyzer.py::_run_analysis` branches on it (`generate_tearsheet_v3` vs `generate_tearsheet_pdf`) and adds `trading_days` to `report_data`. Transaction fees are best-effort (summed from any recognised fee column, else `$0` since engine `Profit` is already net).

**Headline basis (#519):** with a usable equity curve (`<stem>_equity.csv` -> `PORTFOLIO_TIMELINE`), Net P&L / Total Return / CAGR and everything derived from them (Calmar, after-tax CAGR, Return/DD, Recovery Factor, Serenity, classic cover + executive-summary tiles) come from the curve's last value vs the report's resolved starting capital (`calculations.resolve_headline_pnl`), the same basis as drawdown/Sharpe/charts and the terminal's `pnl_percent`. Any part not in the trade log's `Profit` (cash interest, fees/borrow booked to cash, end-of-run MTM vs the logged exit costs, open-position MTM on an `exclude_open_positions` log) is printed as `Equity Change Not in Trade Log` (text report, v3 Performance block, Net P&L tile subtitle on both layouts) when it is at least $0.50 / 1e-6 of capital. For a realised-only log this means the report shows account equity while the terminal shows realised P&L; the trade-log figure is on the `Net Profit from Trade Log` line. A wrong `--equity` within 25% shows up as a large non-trade line. A curve whose first finite point is more than 25% from the capital (`HEADLINE_CURVE_LEVEL_REL_TOL`, the same tolerance as `report.py`'s `_CURVE_LEVEL_REL_TOL`) is on another scale -- a normalised curve, or a dollar curve from a different capital -- so the headline stays on the trade log, a WARNING names both numbers and the text report says the curve was not used (#520 review; without this a normalised curve read as -100%). Rows dropped in Data Cleaning are still in the curve and appear in the non-trade line. `report.py` reads the `_equity.csv` in date order (a reversed file gives the same headline), and falls back to the trade log with a WARNING when the curve has fewer than two valid points (no ending balance) or its last valid point is before the last trade exit (`_last_exit_date`; trailing blank rows that cut off exits would otherwise put that trading in the non-trade line). Trailing blank rows that still cover every exit are fine. Duplicate dates are not rejected yet (engine-written curves never have them; see the follow-up issue). Without a curve the headline is `initial_equity + sum(Profit)`, unchanged. Trade stats (win rate, PF, expectancy, VaR, monthly-by-entry) stay trade-based. **Tests:** `tests/test_report_equity_curve_return.py`, `tests/test_metrics_v3.py` (hand-computed metric values), `tests/test_pdf_v3.py` (2-page smoke, in-range OOS split, empty-trades guard).

**Benchmark input (#629):** `generate_trade_report(..., config_params)` takes an optional `BENCHMARK_CURVE`: a pandas Series of benchmark prices indexed by date, one close per date (run_rotation's SPY `portfolio_timeline`, for example). When it is given, `analyzer._benchmark_inputs` uses it instead of `data_handler.download_benchmark_data`, so nothing is downloaded (offline runs, or a benchmark from the same engine as the strategy), and callers no longer need to monkeypatch the download. `_supplied_benchmark` reads a tz-aware index at its wall-time dates (the same `tz_localize(None)` as the equity curve), drops the time of day, sorts, and leaves the caller's Series unchanged. The report labels the lines with `BENCHMARK_TICKER` as before, prints the buy-and-hold line as `(period, as supplied)` and adds a note that the benchmark was supplied, in place of the price-basis notes: the curve's price basis is the caller's and is not checked against the run's. A curve that cannot be used (not a Series, no `DatetimeIndex`, no prices, two prices for one date) or that shares fewer than two closes with the equity curve leaves the lines N/A with a `WARNING` that says why; the download is not used as a fallback. Default `None` downloads as before. `report.py` does not set the key. Separately, a benchmark frame with a tz-aware index (a replaced `download_benchmark_data`) is read at its wall-time dates with the same `tz_localize(None)`, on a copy (its times of day are kept), so the summary, the charts and the PDF's `benchmark_df` are tz-naive; before, the report stopped with `Cannot compare tz-naive and tz-aware datetime-like objects` and wrote no PDF. **Tests:** `tests/test_report_benchmark_comparison.py` (the `#629` section).

## Do Not Touch
- `helpers/indicators.py` strategy **logic** (all working correctly) — docstring additions and documentation improvements are permitted provided no signal logic, parameter handling, imports, or formatting is changed
- `helpers/simulations.py` and `helpers/portfolio_simulations.py` simulation engines — **the execution core was deliberately refactored for futures support (issue #229): every cost/sizing/accounting site now routes through the instrument-metadata layer (`helpers/instruments.py`). The equity path is protected byte-for-byte by the golden-master suite (`tests/test_engine_characterization.py`) — any change here MUST keep that suite green.**
- `helpers/monte_carlo.py`
- `tickers_to_scan/` JSON files
- The multiprocessing architecture (`init_worker`, `run_single_simulation`, `Pool`)

> **`helpers/summary.py`** — can be touched; actively maintained. `save_only_filtered_trades` now correctly filters by the display criteria captured in Step 2 of `generate_per_portfolio_summary` (see Known Issues Fixed below).

## Futures Support / Instrument Metadata (issue #229)

The engine is instrument-aware: **`helpers/instruments.py`** resolves a per-symbol `Instrument` (`resolve_instrument(symbol, config)`) carrying `point_value` ($/point), `tick_size`, `margin_mode`, `commission_model`/value, `slippage_model`/value, `integer_units`, `borrow_applies`, `calendar`. **Equities are the default and reproduce the pre-#229 arithmetic byte-for-byte** (point_value=1, `cash_full` margin, per-share commission, %-slippage). Futures opt in via a contract-month ticker (e.g. `ESM6`) or `config["instruments"]["overrides"]`.

- **Cost/accounting helpers** in `instruments.py` (`commission`, `apply_slippage`, `round_units`, `market_value`, `margin_required`, `unrealized_pnl`, `borrow_cost_per_bar`, `stop_level`, `atr_stop_level`, `atr_stop_distance_pct`) replace the formerly hard-coded sites in `portfolio_simulations.py`.
- **Cash-bound equity entries:** after the commission-inclusive cash clamp, fractional long shares are rounded down by representable steps if floating-point recomputation puts cost above free buying power (cash net of short collateral). A fully affordable entry is retained without overdrawing the account. The clamp and step-down price each candidate size with `margin_required()` + `commission()` — the same helpers that set the cost debited on fill — so a per-symbol `commission_value` override cannot make affordability and the charged cost diverge (#496; `tests/test_cash_clip_rounding.py::TestLongClipUsesInstrumentCost`).
- **Futures long heat (#467):** known protective stops use `(entry_fill - stop_level) * point_value * contracts`, resolved by the same initializer that installs the position's stop. The existing pre-clamp gate remains; a final gate after impact/rounding/affordability checks and stores actual filled exposure. Missing or non-protective stops retain the existing proxy. Equity heat policy is unchanged.
- **Futures execution:** margin accounting (entry reserves initial margin, not full notional; equity = cash + unrealized P&L; `reserved_margin` tracks buying power), integer contracts, `$/point` P&L, point-capped stop `{"type":"points","value":N}`, no borrow on futures shorts.
- **Margin-based futures sizing (#238):** for margined instruments (`margin_mode == INITIAL_MARGIN`) contract count derives from `margin_required()`, not target-notional / `point_value` (which increasingly floored to 0 contracts as price appreciated, silently under-sizing/skipping late trades). The gate is `margin_mode`-first (checked before `point_value != 1.0`), so a futures instrument with `point_value == 1.0` still sizes on margin. Equity sizing (`CASH_FULL`) is unchanged. Applies to both long and short entry paths. **Not for risk-budget methods:** `vol_parity` / `risk_parity` return a count sized so one ATR / the stop distance costs `target_risk_per_trade` of equity at point_value 1, so they convert by `point_value` only (`_RISK_BUDGET_SIZING_METHODS`) when `calculate_position_size` reports `sizing_info["risk_budget"]`; routing them through margin multiplied their risk by `1/initial_margin_pct` (10x at the default). Their fixed-allocation fallback (no ATR / no stop) leaves the flag unset and still converts through margin, like `fixed`. Tests: `tests/test_futures_risk_budget_sizing.py`.
- **Stop anchoring (#238):** `percentage`/`points` stop levels anchor to the **raw pre-slippage entry price for margined futures only** — `_stop_anchor = raw_entry_price if inst.margin_mode == INITIAL_MARGIN else entry_price`. Equities (`CASH_FULL`) keep the pre-PR slipped-fill anchor **byte-for-byte** (golden master unchanged). *Caveat:* the `trailing_atr` stop path anchors its initial stop/target/breakeven-floor to `raw_entry_price` **unconditionally** (not yet `margin_mode`-gated) — harmless today (trailing_atr is a futures-only mechanic with no equity consumer and no golden-master coverage), tracked as a follow-up. So "equities restore pre-PR behavior" holds for `percentage`/`points` stops, not `trailing_atr`.
- **Sizing methods (#238):** `config["position_sizing_method"]` selects `fixed` (default) | `kelly` | `vol_parity` | `risk_parity` | `risk_pct_capped` (risk-based sizing with a hard cap) | `fixed_contracts` (a fixed count via `fixed_contracts_per_trade`); wired on both long and short paths. `trading_hours_per_day` (default 6.5) sets the session-hours divisor for annualization of non-RTH / 24h instruments. All three keys are read via `CONFIG.get(...)` with defaults and registered in `config_validator.KNOWN_KEYS`; defaults preserve existing behavior.
- **Scaled exits:** a fractional exit signal `-1 < s < 0` scales OUT `abs(s)` of the position; full exit remains `s <= -1`.
- **Sub-bar resolution (opt-in):** `config["intrabar_resolution"]=True` + `intrabar_data` passed to `run_portfolio_simulation` refines stop fills via `helpers/intrabar.py` (gap-through-stop fills at the sub-bar open). Off by default → unchanged. `main.py::_build_intrabar_data` fetches finer bars per symbol via the data provider; an optional `config["intrabar_parquet_source"]` overrides that with one 1-min OHLC parquet. That path is resolved **portably** — `~`/`$ENV` expansion + relative paths resolved against the project root via `_resolve_intrabar_source` — and if the file is absent the run **warns and falls back to the provider fetch** rather than silently disabling sub-bar resolution (no more contributor-local absolute-path dependency).
- **Data path:** `services/futures_service.py` (Polygon dedicated `/futures/v1/aggs`), plus CSV/Parquet for pre-built continuous series; `services/__init__.py` dispatches futures tickers to the futures endpoint. `helpers/continuous_contract.py` builds back-adjusted continuous series (panama/ratio + volume-roll). `helpers/data_quality.py` missing-bar check is calendar-aware (skipped for `CME_ETH`).
- Polygon futures selects bars by the UTC calendar date of `window_start` (#568). An overnight exchange session can close on a different date. `end_date=None` leaves the end open. Either bound accepts a Unix nanosecond timestamp as an unsigned integer or integer string with at least 18 digits, leading zeros not counted (a microsecond epoch has 16); as an end it is exact and inclusive. Other numeric bounds, including signed values and floats, log an "Invalid futures start date" or "Invalid futures end date" warning and return `None` without a request.
  - A start date is required; `None` is refused the same way. Supply it in the CLI's `YYYY-MM-DD` format (single-digit months and days are accepted) or as a nanosecond timestamp. Direct reader calls also accept spellings such as `12/02/2026` for the end date only.
- **Config:** SECTION 27 `instruments` (asset-class defaults, per-root point-value/tick tables, per-symbol overrides), SECTION 28 `intrabar_resolution`/`intrabar_timeframe`/`intrabar_multiplier`, SECTION 29 `maintenance_margin_pct`.
- **Exit configs (v1.11.0, issue #234):**
  - `{"type":"trailing_atr","stop_mult":..,"trail_mult":..,"t1_mult":..,"point_cap":N,"floor":"breakeven"}` — Sleeve A mechanic: ATR **locked at the breakout bar** (the signal bar — resolved from `signal_date` on the long path and `sig_date` on the short, correct under both `execution_time` modes and in both directions; both previously anchored to the bar before the fill and were wrong under `"close"`); initial stop `entry - min(stop_mult*atr, point_cap)`; arms the trail when price reaches `entry + eff_stop_dist*(t1_mult/stop_mult)` (target is R:R off the *capped* stop); post-arm ratchets `running-max High - trail_mult*atr_locked` (trail leg uncapped), floored at literal entry. **Bidirectional** — `side="long"`/`"short"` mirror in `_update_trailing_atr_stop`; the short entry/cover loops wire the full stop/target/trail + margin-call + real InitialRisk/RMultiple, and open shorts are marked-to-market at end-of-backtest.
    - Known conservative assumptions (issue #234 review): on a bar hitting both init-stop and target, the engine resolves stop-first (pre-arm); maintenance-margin uses entry-price notional (calls marginally early).
  - `{"type":"atr","multiplier":..,"point_cap":N}` — ATR stop distance clipped at `N` points per trade (`instruments.atr_stop_level(point_cap=)`).
  - `maintenance_margin_pct` (SECTION 29): per-bar force-liquidation of a futures position when `margin + unrealized_pnl < notional*pct`, logged `ExitReason "Margin Call"`. `0.0` = disabled.
  - Futures data resolution is dynamic (`services/futures_service._resolution`): `MIN×5→"5min"`, `H×2→"2hour"`, `D→"1session"`.
  - `continuous_contract.rolls_spanned(entry, exit, roll_dates)` flags a held position crossing a roll (long-horizon guard).
- **Regression guard:** `tests/test_engine_characterization.py` (golden master) + `test_instruments.py`, `test_futures_engine.py`, `test_futures_service.py`, `test_continuous_contract.py`, `test_scaled_exits.py`, `test_intrabar.py`, `test_intrabar_wiring.py`, `test_data_quality_calendar.py`, `test_futures_234.py`.

## Structural Stop — `signal_bar` (SECTION 9)

`{"type": "signal_bar", "buffer": 0.005}` places the initial stop at the **signal bar's own
extreme** instead of a distance measured from the entry fill: long stops at `signal_bar.Low *
(1 - buffer)`, short stops at `signal_bar.High * (1 + buffer)`. `buffer` is a fraction
(default `0.0`); it pads the level so noise doesn't graze a stop sitting exactly on the
printed extreme. The level is **static — it does not trail**.

- **Helper**: `helpers/instruments.signal_bar_stop_level(bar_high, bar_low, buffer, side)`.
  Returns `None` for a missing/zero/negative/NaN extreme, which the engine treats as "no stop".
- **`bars_back`** (default `0`) walks the anchor further back through
  `prev_trading_dates` via the module-level `_walk_back()` helper: `1` anchors to the bar
  *before* the trigger. Many setups are specified that way — the trigger bar is the reversal,
  and the level worth defending is the last bar of the move that preceded it. Walking off the
  start of the series yields `NaT` → no stop for that trade.
- **Wiring**: both entry paths in `helpers/portfolio_simulations.py` resolve the signal bar
  from the loop's existing `signal_date` / `sig_date` variable — the bar *before* the fill under
  `execution_time="open"`, the fill bar itself under `"close"`. **Every `atr` /
  `trailing_atr` anchor on BOTH entry paths now does the same** — they previously
  hard-coded the bar before the fill (`prev_trading_dates[entry_exec_date]` on the long
  path, `prev_trading_dates[date]` on the short one), which is the signal bar only under
  `execution_time="open"`; under `"close"` they read one bar too early (a measured 10x
  difference in stop distance on identical inputs). Fixed at **seven** sites — long: the
  `atr` stop level, `atr`/`trailing_atr`/`risk_parity` sizing, the `trailing_atr` locked
  ATR; short: the `atr` stop level and the `trailing_atr` locked ATR. The first fix
  covered only the long five, because the guard that was supposed to prove completeness
  keyed on `entry_exec_date` — a name the short block does not use — and so was blind to
  half the file. Provably a no-op under `"open"`, where the two expressions coincide by
  construction; the golden master is unchanged. No look-ahead either way: the level is
  known at entry.
- **Fill-bar stop check (#426):** under `execution_time="open"` the entry bar's Low (High for
  shorts) is checked against the initial stop by default (`entry_bar_stop_check: True`), so a
  one-session trade is protected during the session it is held. Only the legacy
  `entry_bar_stop_check: False` delays the first stop check to the bar *after* entry, leaving a
  one-session hold unprotected. No effect under `execution_time="close"`.
- **Fill assumption**: a bar that opens through the stop fills at the worse Open by default
  (`stop_gap_fill: "open"`, #425; labelled `Stop Loss (gap, <type>)`); otherwise the trade fills
  at the stop level. `stop_gap_fill: "level"` restores the legacy always-at-level fill, and an
  armed `trailing_atr` trail keeps at-level fills unless `stop_gap_fill_armed_trail: "open"`.
  With `intrabar_resolution` on, the sub-bar fill wins. Daily bars cannot see the intrabar path,
  so a gap-aware cross-check against sub-bar fills is still worth running before trusting a
  `signal_bar` backtest.
- **Protective-side guard**: unlike `percentage`/`atr` (distance-from-entry, always on the
  protective side), a structural level is decoupled from the fill, so under `execution_time="open"`
  a next-open that gaps *through* the extreme leaves the stop on the WRONG side of entry (long: a
  level above the fill; short: below it). Both entry branches therefore only arm the stop when it is
  actually protective (`_lvl < entry_price` long / `_lvl > ep` short). Since #499 the entry is
  normally not taken at all: `gap_below_stop_on_entry` defaults to `"skip"` (or `"exit_at_open"`
  stops out at the same open), and the old enter-with-no-stop behaviour needs `"ignore"`. Without this an inverted stop fires the next bar and fills at the phantom level *in the
  trade's favor* — a spurious profitable "Stop Loss" that flatters P&L/win-rate and poisons
  `InitialRisk`/`RMultiple`. Pairing with `intrabar_resolution` reduces the phantom-fill magnitude
  but does not replace the guard.
- **Tests**: `tests/test_signal_bar_stop.py` — 22 tests: helper arithmetic and guards, long/short
  fire-and-hold cases, buffer widening, `InitialRisk` measured from the signal-bar extreme, a
  no-trail regression, and gap-through-entry cases that assert the protective-side guard.

### Stop exit labels (#499, #511)

- A stop filled at its level logs `ExitReason "Stop Loss (<type>)"`; one filled worse than its
  level (gap-through open, gapped sub-bar, or `gap_below_stop_on_entry: "exit_at_open"`) logs
  `"Stop Loss (gap, <type>)"`. `<type>` is the stop type and is the same in both labels.
- A `signal_bar_low` stop that its ATR trail has moved off the initial level reads
  `signal_bar_low trail` (flag `pos['sbl_trail_raised']`, set in `_sbl_trail_update`).
- Built by `_stop_exit_reason` / `_gap_stop_reason` in `helpers/portfolio_simulations.py`. Count
  gap exits with `is_gap_stop_reason(reason)` (prefix `GAP_STOP_PREFIX = "Stop Loss (gap, "`), never
  by exact string. The pre-#511 label was the bare `"Stop Loss (gap)"`.
- `sizing_diagnostics["sbl_adjusted_fallback"]` counts `signal_bar_low` entries whose level came
  from the adjusted Low (no `raw_low` aux value, no `Low_raw`/`raw_low` column) and took effect:
  under `gap_below_stop_on_entry: "ignore"` an entry whose level was discarded is not counted
  (#513/#514). It shows in the
  "Position sizing: N conditions recorded" report; the once-per-symbol warning stays.
- **Tests**: `tests/test_gap_label_sbl_fallback_511.py`.

## Data Providers

### Yahoo Finance (`data_provider = "yahoo"`)

- **New file**: `services/yahoo_service.py` — uses `yfinance` (lazy import inside `get_price_data` so the library is optional for non-Yahoo users)
- **Dependency**: `yfinance` added to `requirements.txt`
- **Interval building**: `_build_interval(config)` maps `timeframe`/`timeframe_multiplier` → yfinance interval string (`"1d"`, `"1h"`, `"5m"`, `"1wk"`, `"1mo"`). Multiplier >1 on D/W/M falls back to base interval with a warning.
- **Inclusive `end_date` (#441)**: yfinance's `end` is exclusive, so `get_price_data` requests `end_date + 1 day` and then filters the index to `< end_date + 1 day` (daily bar dated `end_date` kept; next-day bars dropped; intraday bars on `end_date` kept). `end_date=None` ("run to today") passes `end=None` and skips the filter.
- **No API key** needed — free data, but quality/availability varies.
- **Mock pattern** in tests: yfinance is imported *inside* `get_price_data()` via `import yfinance as yf`, so patching `sys.modules["yfinance"]` in `patch.dict` intercepts the import on every call without needing to reload the module.

### CSV (`data_provider = "csv"`)

- **New file**: `services/csv_service.py` — reads `{csv_data_dir}/{SYMBOL}.csv` (case-insensitive).
- **Config key**: `csv_data_dir` (default `"csv_data"`, relative to project root). Add to `config.py` when switching providers.
- **Column normalisation**: case-insensitive; `Adj Close` / `Adjusted Close` → `Close`. Duplicate column names after rename (e.g. both `Close` and `Adj Close` present) are deduplicated by keeping the first occurrence: `df.loc[:, ~df.columns.duplicated(keep="first")]`.
- **Date parsing**: `pd.to_datetime()` with no explicit format — handles ISO, US slash format, and datetime strings with time components. Index is always converted to UTC.
- **Row order**: `csv_service` and `parquet_service` sort by date (stable), because the engine reads rows in order and Nasdaq.com exports are newest-first.
- **Date filter**: Includes the start date and every bar on the final UTC date, including daily bars stamped at the session close. With `end_date=None`, the range has no upper bound. The reader returns `None` if the filtered result is empty.
- **Tests**: `tests/test_csv_service.py` — 54 tests, all using `tmp_path` real-file fixtures (no mocking of I/O).

### Parquet: column normalisation

A Parquet file with both `Close` and `Adj Close` loads `Close`; `Adj Close` is used only when it is the only close column. Two spellings of `Close` itself still raise (#371).

### Parquet: index prefixes never load a bare equity (#521)

The Parquet reader includes every bar on the final UTC date, including daily bars stamped at exchange-local midnight. With `end_date=None`, it reads all available bars from the start date.

Under `data_provider = "parquet"`, an index-prefixed request (`I:VIX`, `$I:VIX`, `^VIX`, `^GSPC`) with no file under its literal spelling (`I_VIX.parquet`) tries the Norgate index spelling `$<CANONICAL>` (`$VIX`, `$SPX`). It reads the bare `<CANONICAL>.parquet` as the index **only** with `parquet_bare_index_files: True` (default `False`), the user's statement that the folder stores indices under bare names (the CSV convention). This is never inferred from the folder: a subset of the Norgate corpus has no `$` files either, and its `VIX.parquet` is still the stock. In the Norgate corpus a bare file is another security: `VIX.parquet` is VIX the stock (from 2018, closes ~150), and `TNX.parquet` is an equity too. Before #521 the default `I:VIX` / `I:TNX` dependencies silently loaded those, so VIX-gated parquet runs before this fix read the wrong series. The corpus has no `$TNX`, so `I:TNX` now returns None with a warning rather than an equity: use another provider for TNX-gated strategies, and do not expect any 10-year-yield file in the corpus (Polygon's `I:TNX` starts 2023-02-14, #261). **Results-changing:** VIX-gated parquet backtests from 2018 on, and TNX-gated ones throughout, differ from pre-#521 runs; list this under results-changing in the next HISTORY entry. Bare requests (`VIX`) and literal `$VIX` are unchanged. `main.py` passes comparison/dependency symbols to the parquet reader **unchanged** (`_comparison_fetch_symbol`). Pre-normalising there stripped `I:` and handed the reader a bare `VIX`, which brought the bug back during real runs (PR #522 review). Other providers still get `normalize_ticker`'s spelling. Tests: `tests/test_parquet_service.py::TestIndexPrefixNeverLoadsBareEquity`, and `tests/test_main_parquet_index_deps.py` through `main.main()`.

### Databento (`data_provider = "databento"`, #609)

- **File**: `services/databento_service.py`; `databento` is imported lazily and pinned in `requirements.txt`. `services/services.py` returns it unwrapped (it caches itself).
- **Key**: `DATABENTO_API_KEY` (name via `databento_api_secret_name`). The S1 guard exits 1 without it. The S2 check exits 1 when `price_adjustment != "none"`: bars are as traded.
- **Routing** (`build_request`): equities use `EQUS.SUMMARY` (D/W/M) or `XNAS.ITCH` (H/MIN), override with `databento_dataset`. Futures use `GLBX.MDP3`: `ES.c.0`-style continuous symbols (`helpers/instruments.CONTINUOUS_RE`, case-sensitive, not back-adjusted) or contract months. A futures root missing from `FUTURES_POINT_VALUES`/`FUTURES_TICK_SIZES` raises `DatabentoSymbolError` unless config gives an `asset_class: future` override plus `point_values` and `tick_sizes` entries.
- **Indices** (`I:`, `$`, `^`) return `None` with no network call; `normalize_ticker(..., "databento")` passes symbols through unchanged.
- **Range clamp**: requests are clamped to `get_dataset_range` (free, cached). `EQUS.SUMMARY` starts 2024-07-02, so earlier starts move forward with one warning. Unclamped, Databento 422s.
- **Cost**: every request is priced via `metadata.get_cost` (free). `databento_max_cost_usd` (default 5.0) caps the **run's total** (`_run_spend_usd`; cache hits and failed downloads don't count). `DatabentoRefusal` (cost / adjustment / symbol) makes `main.py` exit 1 on every fetch path (comparison tickers, portfolio, extra symbols — `helpers/extra_symbols` re-raises it — intrabar, target-weight).
- **Cache**: `helpers/caching` under `DATABENTO-{dataset}-{symbol}` / `dbn-{tf}`, so it can't collide with Polygon.
- **Futures daily bars** (`_fold_sunday_bars`): the Sunday-evening Globex bar is merged into Monday's before any D/W/M aggregation. It is dropped when Monday has no bar yet and the request doesn't cover all of Monday, or when Monday is a different `instrument_id` (a roll). With `intrabar_resolution` on daily bars, `main._build_intrabar_data` sets `SUNDAY_AS_MONDAY` so the sub-bars follow the same rule; otherwise Sunday's sub-bars land in Friday's window and a Sunday stop is missed. `intrabar_parquet_source` files are used as supplied, so they need Monday dates themselves.
- **Reused contract codes** (`_refuse_reused_contract`): a futures `raw_symbol` response with more than one `instrument_id` raises `DatabentoSymbolError`. Equities are not checked.
- **One-per-run warnings** (`_warn_once`): as-traded stock prices, and a daily equity dataset other than `EQUS.SUMMARY`. Both are logged before the cache lookup.
- **Resampling**: native bars are trimmed to `end_date` before aggregating. Intraday multiples are labelled by bar start; W/M by their last real bar.
- **New-user path**: the `--init` wizard (writes the key, `price_adjustment: "none"`, `pit_warmup_days: 0`, strips index tickers from `comparison_tickers`; all restored when switching away; works on the tracked `config.py`, which is the path every new user takes), `examples/configs/config_databento.py`, or `--provider databento --set price_adjustment=none`. README has the user-facing section.
- **Tests** (all offline; nothing here may call the paid API): `tests/test_databento_service.py` (real DBN decoder), `tests/test_databento_e2e.py` (full `main.py` runs against `tests/_databento_fake.py`, which serves genuine DBN bytes, models dataset start dates, and must redirect the cache), `tests/test_init_wizard_databento.py`.

### Parquet: the dated-file fallback matches `TICKER-YYYYMM` only

In `services/parquet_service.py`, `_dated_parquet_files(listing, safe)` is the one rule for what counts as a ticker's delisted history: `<TICKER>-` plus exactly six digits plus `.parquet`, any case (the same six-digit suffix `rule_based_universe` and `pit_universe` read). The fallback lookup, the masked-history warning and the `_multi_` ambiguity message all use it. Before, any `<TICKER>-*.parquet` counted, so a request for `ALL` loaded the preferred share `ALL-B` when no `ALL` file existed, and an unrelated `ALTR-B` next to a single `ALTR-201512` turned a loadable security into an "ambiguous" refusal. **Results-changing:** parquet runs that requested such a ticker loaded another security's prices or dropped a valid one (listed in HISTORY). Exact-file precedence, share-class aliases and the refusal to merge several dated securities are unchanged. Tests: `tests/test_parquet_security_identity.py`.

### Wiring

Both providers are wired in `services/__init__.py` (`get_data_service` factory — the one actually used by `main.py`) and `services/services.py` (the caching wrapper, not currently called by main but kept consistent). New `elif provider == "yahoo"` and `elif provider == "csv"` branches import from the new modules via lazy local imports.

### Index Ticker Normalisation (Yahoo only)

Yahoo Finance uses `^` prefix for index symbols (`^VIX`, `^TNX`), while Norgate and Polygon use `I:` (`I:VIX`, `I:TNX`) or `$I:` (`$I:VIX`). `_normalise_symbol(symbol)` in `yahoo_service.py` handles the mapping:

- `I:VIX` / `$I:VIX` → `^VIX`
- `I:TNX` / `$I:TNX` → `^TNX`
- `I:SPX` / `$I:SPX` → `^GSPC`
- Unknown `I:XYZ` → `^XYZ` (fallback)
- Plain tickers (`AAPL`, `SPY`) and `^VIX` pass through unchanged.
- Case-insensitive: `i:vix` → `^VIX`.

Called inside `get_price_data` before constructing `yf.Ticker(yahoo_symbol)`. Tests in `TestNormaliseSymbol` (19 tests) cover all cases.

### Run Summary UI Changes

`main.py` now emits two period-related lines:

1. **`Period Selected`** (in the startup `===` box) — config values `start_date` / `end_date`.
2. **`Actual Data Period`** (logged after SPY is fetched) — `spy_df.index.min()` / `spy_df.index.max()` rounded to date strings.

The `TestU1SummaryContent::test_period_selected_label_is_exact` test enforces that every log line containing "Period" also contains "Selected" (no bare `Period :` label remains).

### Polygon API Plan Limitation & Cache Validation Bug

**Plan history caps**: Polygon limits available history based on plan tier. A starter plan capped at ~2021; a paid plan extends that (confirmed: ~2016 on current plan). The `Actual Data Period` line in the run summary shows the true start Polygon returned — if it lags the configured `start_date`, the plan tier is the constraint. Truncated history is not a pagination problem: `polygon_service.py` requests 50,000 bars per page and follows `next_url` until it is exhausted; an API `ERROR` page marks the fetch incomplete (never cached) and an HTTP error returns `None`.

**Cache request-lag: what it means, and why it is NOT invalidated (issues #123, #315)**: The local Parquet cache keys data by *requested* date range, not actual returned range. If Polygon returns plan-capped data (e.g. 2016–now) for a 2004 request, the cache stores that truncated result under a key named `SPY_2004-01-01_..._day_1.parquet`.

A cached frame that **starts later than the requested start** has two indistinguishable causes, and the cache alone cannot tell them apart:

1. the symbol **listed after** `start_date` — an IPO, where re-fetching returns the identical first bar; or
2. provider **plan-capping**.

The #123 fix invalidated on request-lag (`df.index.min()` lagging the request by >30 days → treat as a miss). That was **removed in #315**, because cause 1 is overwhelmingly the common one: the heuristic mis-fired on *every* late-listed symbol, forcing a full API re-fetch of it on **every run** — the cache never hit for any IPO in the universe.

**Current behaviour** (`helpers/caching.py` read path): request-lag does **not** invalidate. A large lag is logged at `INFO` so plan-capping stays visible without thrashing the cache. A genuine plan upgrade is recovered by the **24h TTL**, or immediately by deleting `data_cache/`.

**The residual**: within 24h of a plan upgrade, capped data is still served, and only an INFO line says so. That is the accepted trade against re-fetching every late-listed symbol on every run. If you have just upgraded a plan and want the new history now, clear the cache directory rather than waiting out the TTL.

A separate integrity guard *does* invalidate: a cache file whose index is not a `DatetimeIndex` is discarded and re-fetched (this was an accident of the pre-#315 try/except; #315 made it explicit).

**Index history cap is separate and tighter than the equities cap (issue #261)**: `I:VIX` and `I:TNX` (the two comparison-ticker dependencies most strategies rely on for regime gates) only return data from **2023-02-14 onward** on the current plan — confirmed for both symbols directly against the API, independent of the equities ~5yr rolling cap described above. Requesting an earlier `start_date` returns an empty result (HTTP 200, zero bars), not an error. Because `spy_df`/`vix_df` are injected as `None` when the fetch fails, and the None-guards added for issue-empty-comparison-tickers make `None` a *silent no-op* rather than a crash, any strategy whose regime/filter logic ANDs on `vix_df` (e.g. `MA Confluence (Full Stack) w/ Regime Filter`) will fail its gate closed for the whole requested window — **zero trades, no error, no warning** prior to this fix. `main.py`'s comparison-ticker fetch loop now logs an explicit warning when a failed fetch backs an active dependency (see the `dep_keys` check next to the `Failed to fetch data for comparison ticker` warning), but the underlying data-availability gap is a Polygon plan-tier limit, not a bug in this codebase — **use `data_provider = "yahoo"` (`^VIX`/`^TNX`, full history) for any backtest whose window starts before 2023-02-14 and depends on VIX/TNX-gated strategies.**

### S1/S2 Test Robustness

`tests/test_startup_validation.py::TestS1ApiKeyCheck` and `tests/test_main_cli.py::TestMissingApiKey` now explicitly force `data_provider = "polygon"` via the config-patch wrapper before testing the `POLYGON_API_KEY` guard. This makes the tests pass regardless of which provider is configured in `config.py`. Pattern: always patch `data_provider` when testing provider-specific guards.

## Strategy Correlation Analysis

- **`helpers/correlation.py`** — pure, stateless module. Public entry point: `run_correlation_analysis(strategy_results, output_path, threshold=0.85)`.
- **Pipeline placement**: called in `main.py` inside the per-portfolio reporting loop, immediately after `generate_per_portfolio_summary`. Runs once per portfolio.
- **Input**: list of simulation result dicts (each with `"Strategy"` and `"trade_log"` keys). Trades are grouped by `ExitDate` and profits summed to build a daily P&L series per strategy.
- **Output CSV path**: `output/runs/<run_id>/<Portfolio_safe_name>_strategy_correlation.csv` (`<Portfolio_safe_name>` = `helpers.summary.safe_path_component(portfolio)`, the same sanitizer the summary CSV paths use, #403) — next to `overall_portfolio_summary.csv`, one file per portfolio.
- **Threshold**: default `0.85` (absolute Pearson). Pairs with `|r| > 0.85` are logged as `[WARNING]` lines via `logger.warning`.
- **Skipped silently** when fewer than 2 strategies have non-empty trade logs (returns empty DataFrame + empty list, no CSV written).
- **Tests**: `tests/test_correlation.py` — covers `_build_daily_pnl_series`, `build_daily_pnl_matrix`, `compute_correlation_matrix`, `find_high_correlation_pairs`, and `run_correlation_analysis` (with `tmp_path` file I/O). No network, no randomness.
- **Known Limitations**: Correlation is measured on **exit-date P&L only**, not daily mark-to-market. Two strategies that hold the same stock simultaneously but exit on different days will appear uncorrelated (or even negatively correlated), so the matrix is a **lower bound on true correlation** — it systematically understates relatedness for overlapping concurrent positions. `run_correlation_analysis` logs a `WARNING` once per call documenting this bias.

## Walk-Forward Analysis (WFA)

- **`helpers/wfa.py`** — pure, stateless module: `get_split_date`, `split_trades`, `evaluate_wfa`.
- **Split date source**: computed from `spy_df` actual start/end dates (not `config.start_date`) in `main.py` after the SPY fetch. Stored as a plain `str` and passed as the last element of each task tuple so Windows spawn workers receive it.
- **Placement in pipeline**: `run_single_simulation` in `main.py` calls `evaluate_wfa` after Monte Carlo, before `return result`. Adds `oos_pnl_pct` and `wfa_verdict` to the result dict.
- **"Likely Overfitted" triggers**: (1) IS P&L > 0 and OOS P&L < 0 (sign flip); (2) OOS annualised return degraded > 75% vs IS annualised return. Both require `_MIN_OOS_TRADES = 5` minimum trades on **both** the OOS and IS side; fewer on either (including an empty IS) → "N/A" (a verdict needs an in-sample history to compare against).
- **Annualised return now uses CAGR formula (compound), not simple division**: `(1 + total_pnl_frac) ** (1/years) - 1`. Guard: if `(1 + total_pnl_frac) <= 0` (bust), returns `None`.
- **Equal-basis measurement (#427)**: `evaluate_wfa(is_trades, oos_trades, initial_capital, equity_curve=None, is_window=None, oos_window=None)`. Each bucket's return is the return on the equity the account held at the window start, not on `initial_capital` (position sizes compound, so dividing both by starting capital inflated OOS). With `equity_curve` (`result['portfolio_timeline']`) + window: `E(end)/E(start) - 1`, boundaries are the closes of the bar before each date (a start before the curve begins uses `initial_capital`). Without a curve (PDF analyzer from CSV): `sum(Profit) / realised equity at window start` (`initial_capital` for IS, `initial_capital + sum(IS Profit)` for OOS). With windows, annualisation uses the window length `(end - start).days / 365.25`; without (legacy 3-arg call) it falls back to the first-to-last ExitDate span. `oos_pnl_pct` is the OOS window equity return. `main.py` passes `(spy_actual_start, wfa_split_date)` / `(wfa_split_date, spy_actual_end + 1 day)` (the extra day includes the final bar's equity; see `run_wfa_windows`).
- **Summary columns**: `OOS P&L (%)` (formatted `{:+.2%}`) and `WFA Verdict` appear in all 4 summary functions in `helpers/summary.py`, placed before `MC Verdict`.
- **Report parity (#477)**: `main.py` calls `evaluate_run_wfa(trade_log, initial_capital, split_date, actual_start, actual_end, equity_curve)` and writes the split date, actual data window and `initial_capital` to `output/runs/<run_id>/wfa_inputs.json` (`save_wfa_inputs` / `load_wfa_inputs`; the loader rejects NaT dates and anything but `start < split <= end`; split == end is a valid intraday bar-count split). `report.py` loads it and passes it to the analyzer as `WFA_INPUTS` (capital falls back to `config_snapshot.json`, never `--equity` or the default). The equity curve is paired by the trades CSV's own stem (`<stem>_equity.csv`, never `--report-name`) and DST-crossing offsets are parsed to wall time. Only when split, window, capital and a usable curve all come from the run does the tearsheet claim parity (`wfa_basis="run"`); it calls the same `evaluate_run_wfa` and matches `main.py` exactly. Otherwise (runs written before #477, a CSV outside a run folder, a missing/unusable curve, a missing capital, an invalid inputs file) the WFA is still computed — never dropped — and labelled a **"closed-trade approximation"** on the PDF (classic WFA page, v3 header), in the text section and in the console. Tests: `tests/test_report_wfa_parity.py`.
- **Tests**: `tests/test_wfa.py` — 52 collected tests, 9 test classes. No I/O, no network. All deterministic.

## R-Multiple, Expectancy, and SQN

### Per-Trade Fields (trade_log)

- **`InitialRisk`** (float, per share): captured in `helpers/portfolio_simulations.py` at trade close.
  - Formula: `entry_price - initial_stop_loss_level`
  - Fallback (no stop, stop is NaN/0, or stop ≥ entry): `entry_price * 0.01` (1% proxy)
  - `initial_stop_loss_level` is stored separately from `stop_loss_level` so trailing-stop updates don't corrupt it.
- **`RMultiple`** (float or None): `net_pnl / (InitialRisk * shares)`. `None` when InitialRisk or shares ≤ 0.
- Both fields appear in all trade_log entries, including mark-to-market closes at end-of-backtest.
- Both fields pass through to analyzer CSVs (not in `COLUMN_MAP`, so kept as-is).

### Per-Strategy Metrics (result dict)

Computed in `run_single_simulation` in `main.py` immediately after WFA:

- **`expectancy`**: `mean(R-Multiples)` — average R gained per trade risked. `None` if < 2 trades have a non-null RMultiple.
- **`sqn`**: `(expectancy / std(R-Multiples, ddof=1)) * sqrt(N)`. `0.0` if std is zero. `None` if < 2 trades.
- Both formatted in all 4 summary functions (`helpers/summary.py`): `expectancy → "{:.3f}"`, `sqn → "{:.2f}"`, column headers `Expectancy (R)` and `SQN`.

### PDF Report

`trade_analyzer/analyzer.py` checks for a `RMultiple` column after the profit distribution plot:

- Purple histogram (30 bins), red dashed breakeven line at 0R, green dashed expectancy line.
- Legend shows `Expectancy: X.XXXr | SQN: X.XX | n=N`.
- Section title: `"Risk Profile — R-Multiple Distribution"`.
- Skipped gracefully if column absent or fewer than 2 values.

### Tests

`tests/test_r_multiple.py` — 22 tests, 4 test classes:

- `TestInitialRisk` — correct risk with stop, 1% proxy for None/NaN/0/above-entry
- `TestRMultiple` — winning/losing/breakeven trades, ZeroDivisionError guards, proxy path
- `TestExpectancyAndSQN` — formula validation, 0/1/2 trade edge cases, std=0 guard, growth with N
- `TestTradeLogHasRMultipleFields` — integration: fields present in live simulation output, percentage stop sets correct InitialRisk

## Annual Turnover & After-Tax CAGR Metrics

Added to the **Overall Performance Metrics** section of the PDF tearsheet (and text output).

### Annual Turnover %

`Annual Turnover % = (Σ(Price × Shares) / initial_equity) / duration_years × 100`

- Requires `Price` (entry price) and `Shares` columns in `trades_df`; shows `N/A` if absent.
- Zero duration or zero initial equity also yields `N/A`.

### Estimated After-Tax CAGR (30% flat tax)

- If `total_profit > 0`: `after_tax_profit = total_profit × 0.70`
- If `total_profit ≤ 0`: `after_tax_profit = total_profit` (losses pass through unchanged)
- `after_tax_equity = initial_equity + after_tax_profit`
- CAGR computed via the standard `calculations.calculate_cagr()` on the after-tax equity.
- Placed immediately below the gross CAGR line.

### Implementation

`trade_analyzer/report_generator.py` — `generate_overall_metrics_summary()`, in the Duration/CAGR block after the `CAGR:` line.

### Tests

`tests/test_new_metrics.py` — 14 tests across two classes:

- `TestAnnualTurnover` — exact value, single trade, duration scaling, 100% rotation, missing-column and zero-duration guards.
- `TestAfterTaxCagr` — positive profit (tax applied), negative profit (no haircut), zero profit, after-tax < gross, 1-year exact, zero duration, explicit 30% arithmetic.

## Underwater Plot (Drawdown Visualisation)

Added to the PDF tearsheet immediately after the combined `Equity Curve and Drawdown` chart.

### What it is

A short, wide banner figure (`figsize=(10, 3), dpi=150`) that shows the full drawdown history as a red-filled area descending below a zero baseline. Depth = how far equity fell from the prior peak. Width = how long the drawdown lasted.

### Implementation

- **`trade_analyzer/plotting.py`** — `plot_underwater(trades_df, equity_dd_percent)`.
  - Receives the same `equity_dd_percent` series (positive, 0–100 scale) that feeds the lower subplot of the existing equity+drawdown chart.
  - Negates the series internally (`underwater = -equity_dd_percent`) so the curve descends below zero.
  - `fill_between(x, underwater, 0, color='red', alpha=0.3)` fills the "underwater" area.
  - Y-axis formatted with `PercentFormatter(xmax=100.0, decimals=1)` → labels like `-10.0%`, `-25.0%`.
  - Black dashed `axhline` at `y=0` as the baseline.
- **`trade_analyzer/analyzer.py`** — called right after `plot_equity_and_drawdown`; result appended to `report_sections` with title `"Underwater Plot (Drawdown & Duration)"`.

### Underwater Plot Tests

`tests/test_underwater_plot.py` — 12 tests across two classes:

- `TestHighWaterMark` — verifies `cummax()` logic (rising, declining, flat, single-element equity curves).
- `TestDrawdownPct` — verifies `(equity - hwm) / hwm` fractional values against hand-computed exact results for `[100, 110, 90, 105, 120]` and edge cases (always-rising, full recovery, trough fraction, single-element).

## Parameter Sensitivity Sweep

- **`helpers/sensitivity.py`** — pure, stateless module. Public entry points: `build_param_grid`, `label_for_params`, `is_sweep_enabled`.
- **Purpose**: detects p-hacking by varying each numeric param in a strategy's `@register_strategy(params={...})` dict by ±pct across ±steps steps and printing a fragility verdict.
- **How it works**: `build_param_grid` takes a base params dict and returns the cartesian product of all per-param value ranges. Only finite `int`/`float` values are varied; strings, bools, `None`, NaN and inf pass through unchanged. Positive `int` values (periods, lookbacks) are floored at `sensitivity_sweep_min_val`. Floats and ints <= 0 (thresholds such as CMF `-0.05`, band widths such as `std_dev` `2.0`, levels such as Williams %R `-80`) are not floored, because a bar-count floor would replace every variant with `min_val`; their variants keep the base's sign, and a base of `0` is not varied. **The Python type decides whether a param is a period**, so write multipliers, band widths and thresholds as floats (`2.0`, not `2`): `std_dev: 2` is swept as `{2, 3}`.
- **Config keys**:

  | Key | Default | Description |
  | --- | --- | --- |
  | `sensitivity_sweep_enabled` | `False` | Opt-in — disabled by default |
  | `sensitivity_sweep_pct` | `0.20` | ±20% per step |
  | `sensitivity_sweep_steps` | `2` | 2 steps each side → 5 values per param |
  | `sensitivity_sweep_min_val` | `2` | Floor for positive-int params; prevents e.g. SMA period = 0 |

- **Strategy naming convention**: when enabled, each variant is named `StrategyName [(base)]` for the base params and `StrategyName [fast=16]` for changed keys. Only changed keys appear in the label.
- **Grouping (#435)**: `generate_sensitivity_report` computes one verdict per `(Portfolio, base_strategy, stop_label)` and prints portfolio and stop label in each group header, so variants are never pooled across portfolios or stop configs. Row labels and the base marker come from the result's structured `param_label` (`"(base)"` or `label_for_params` output), not from parsing `Strategy`; results lacking the `base_strategy`/`param_label` keys fall back to string parsing. Zero-trade/errored stubs stay in the denominator as not profitable.
- **Fragility threshold**: `< 30%` of variants profitable → `*** FRAGILE ***` printed in the sensitivity report. ≥ 30% → `Robust`.
- **Performance note**: 2 params × `steps=2` produces 25 grid points (5² cartesian). Keep disabled for normal runs; enable only for targeted fragility checks.
- **No-regression guarantee**: when `sensitivity_sweep_enabled: False` (default), `param_variants = [base_params]` — identical to pre-sweep behaviour. The existing task-building loop runs exactly as before.
- **Tests**: `tests/test_sensitivity.py` — covers `build_param_grid`, `label_for_params`, the no-regression default path, and report grouping.

## Rolling Sharpe (126-Day)

- **`calculate_rolling_sharpe(portfolio_timeline, window, risk_free_rate)`** in `helpers/simulations.py` — computes a rolling annualised Sharpe using excess returns (daily return minus `rf_daily`).
- **Config key**: `rolling_sharpe_window` (default: `126` trading days ≈ 6 months). Set to `0` or `None` to disable.
- **Three scalar columns** added to all summary tables and the overall portfolio CSV:

  | Column | Key | Meaning |
  | --- | --- | --- |
  | `Roll.Sharpe(avg)` | `rolling_sharpe_mean` | Mean of all valid 126-day Sharpe windows |
  | `Roll.Sharpe(min)` | `rolling_sharpe_min` | Worst 126-day window — regime stress indicator |
  | `Roll.Sharpe(last)` | `rolling_sharpe_final` | Most recent 126-day window — current momentum |

- **Interpretation**: `Roll.Sharpe(min) < -0.5` indicates a prolonged losing streak even if the overall (single-number) Sharpe looks healthy — a red flag for regime dependency.
- **Shows `N/A`** when the equity curve has fewer bars than `rolling_sharpe_window` (insufficient history) or when the window is disabled.
- **NaN mechanics**: `pct_change()` produces NaN at index 0, so the first valid rolling value appears at index `window` (not `window - 1`) of the equity curve.
- **Tests**: `tests/test_rolling_sharpe.py` — 9 tests covering output length, NaN boundary at correct index, uptrend direction, rf-rate effect, and window-size comparison.

## Short Selling & Borrow Cost

**Signal convention** — all existing strategies use 1/0/−1 and are fully unaffected:

| Signal | Meaning |
| --- | --- |
| `1` | Enter long |
| `0` | No change |
| `-1` | Exit long **or** cover short |
| `-2` | Enter short (on a bar already short: hold — `-2` never covers). Also exits a long. `1` does NOT cover a short, so a short→long flip needs a `-1` bar first |

- **Borrow cost**: `htb_rate_annual` (config, default `0.0` = off; e.g. `0.02` for easy-to-borrow) converted to a daily compound rate `(1 + annual)^(1/252) - 1` and debited from cash each day a short is held. Set to `0.0` to disable.
- **Short collateral / buying power (#430)**: each open equity short reserves `notional * short_margin_requirement` (default `0.5`) in `reserved_short_collateral`, stored as `spos['collateral']` and released on every cover path (strategy/stop/PIT cover loop and `_close_short_now`, which covers the intrabar-trailing and fill-bar stop paths). Any new equity entry, long or short, sees only `cash - reserved_short_collateral`; the configured sizing method and `size_mults` choose desired units, then the positive-requirement clamp uses `buying_power / (entry_price * requirement + commission_per_unit)`. At 0.5 the short book is capped near 2x gross. It is a constraint, not a cash debit: `total_equity` stays `cash + MTM`. Futures shorts keep using `reserved_margin`. `0.0` restores the legacy unbounded behaviour. Tests: `tests/test_short_collateral.py`.
- **Short handling in the daily loop:**
  1. **Borrow cost debit**: iterates `short_positions`, subtracts `notional × htb_rate_daily` from cash and accumulates `spos['total_borrow_cost']`.
  2. **Short cover**: on a negative signal other than `-2` for a held short, fills at Open/Close + slippage, deducts commission both sides, nets `total_borrow_cost` out of profit, logs to `trade_log`.
  3. **Short entry**: on signal `== -2`, skips if `symbol in positions or symbol in short_positions`, sizes via `calculate_position_size` with the configured `position_sizing_method` and `size_mults` exactly as the long leg does (#386; subject to cash or margin limits), charges entry commission; short proceeds and the liability offset each other in cash accounting.
- **Short trades in `trade_log`**: `Trade: "Short N"`, `ExitReason: "Short Cover"`. `RMultiple` uses the initial stop risk when available and is `None` otherwise.
- **Equity MTM for shorts**: `current_market_value += (shares × entry_price) − (shares × current_close)` — profit when price falls.
- **Backward compatibility**: all existing 1/0/−1 strategies skip all three new blocks entirely (`short_positions` is always empty for them).
- **Tests**: `tests/test_short_selling.py` — 7 tests covering config defaults, daily-rate arithmetic, 30-day cost estimate, and no-regression empty-shorts loop.

## Regime Heatmap

`helpers/regime.py` — pure reporting layer; no engine changes, no strategy signals modified.

**VIX buckets**:

| Bucket | Condition | Constant |
| --- | --- | --- |
| Low | VIX < 15 | `REGIME_LOW` |
| Mid | 15 ≤ VIX ≤ 25 | `REGIME_MID` |
| High | VIX > 25 | `REGIME_HIGH` |
| Unknown | No prior data | `REGIME_UNK` |

- **Classification date**: each trade's `EntryDate` is used for regime lookup (not an average over the hold period).
- **Forward-fill**: weekends and holidays inherit the most recent prior VIX close. The lookup date is unioned into the series as NaN then `ffill()` is applied, so no date is ever artificially inserted into real data.
- **`build_regime_heatmap(trade_log, vix_df, initial_capital)`**: returns a `year × regime` DataFrame where each cell is `sum(Profit) / initial_capital`. Returns `None` if `trade_log` is empty, `vix_df` is None/empty, or `initial_capital ≤ 0`. All three regime columns are always present even when no trades fall in a bucket.
- **`print_regime_heatmap(heatmap, strategy_name)`**: prints a formatted year × bucket table to stdout. Silent when `heatmap` is None.
- **`main.py` integration**: `result["regime_heatmap"]` set in `run_single_simulation`; printed per-strategy in the `main()` loop after `generate_per_portfolio_summary`.
- **VIX timezone handling**: Yahoo Finance returns tz-aware UTC timestamps. `classify_vix_regime()` strips timezone info from both the series index and the lookup date before comparison to ensure correct alignment regardless of data provider. Without this, `pd.concat` raises `TypeError` (caught silently), every trade returns `REGIME_UNK`, and all heatmap cells show 0.0%.
- **Tests**: `tests/test_regime_heatmap.py` — 18 tests covering boundary VIX values, forward-fill, None guards, DataFrame shape, fractional P&L values, multi-year rows, stdout content, and tz-aware index handling.

## Init Wizard (--init)

```bash
python main.py --init
```

Interactive four-step wizard for first-time setup. Writes `config.py` in the project root (after confirmation).

**Four steps:**
1. **Data provider** — choose `yahoo` / `csv` / `parquet` / `polygon` / `norgate` / `databento`. If Polygon or Databento is selected, optionally enter the API key (appended to `.env`).
2. **Capital & dates** — `initial_capital` (default 100 000), `start_date` (default 2010-01-01). End date is always a dynamic `datetime.now()` expression, in a new file and in a patched one.
3. **What to test** — `single` (comma-separated tickers → written as `"My Symbols": [...]` in `portfolios`) or `portfolio` (nasdaq100 JSON or custom named list → `portfolios`).
4. **Confirm & write** — shows a file list, asks for explicit `y/n` confirmation before writing anything.

**Design constraints:**
- Stdlib only (`sys`, `os`, `pathlib`, `textwrap`, `datetime`, `argparse`) — zero new dependencies.
- No network calls.
- Nothing written without explicit user confirmation at Step 4.
- If `config.py` already exists it is patched in place (`_patch_existing_config`): only `data_provider`, `initial_capital`, `start_date`, `end_date` and `portfolios` are rewritten (plus the Databento settings when switching to or from it), and keys it cannot match are skipped. A fresh `config.py` is built by `_build_config` with a dynamic `datetime.now()` end date.
- Polygon API key appended to `.env` only if `POLYGON_API_KEY=` is not already present.

**Interactive prompt functions** (`_ask`, `_confirm`) require a TTY and are not unit-tested. `_build_config` and colour helpers are fully unit-tested.

**Tests:** `tests/test_init_wizard.py` — 13 tests covering `_build_config` for all four providers, required keys, mode branching, and colour helper behaviour with/without TTY.

## MC Block-Bootstrap

Controlled by config keys in SECTION 18:

| Key | Default | Description |
| --- | --- | --- |
| `random_seed` | `None` | `None` = unseeded (legacy). An int makes MC scores, the `mc_edge_pvalue` bootstrap and noise injection reproducible (see "Reproducible randomness" below) |
| `mc_sampling` | `"iid"` | `"iid"` = independent resampling (original behaviour); `"block"` = block-bootstrap; `"auto"` = block for a `concentrated_futures` smoothness profile, else iid |
| `mc_block_size` | `None` | Trades per block. `None` = auto: `floor(sqrt(N))` (Politis-Romano rule of thumb) |

- **`"iid"` (default)**: trades are resampled independently, each with equal probability. Fast and statistically clean for strategies with no autocorrelation.
- **`"block"`**: consecutive blocks of `block_size` trades are sampled as a unit, preserving win/loss streaks and regime clustering. Use when the strategy shows known regime dependency (e.g., consistently loses only during bear markets / high-VIX periods identified by the Regime Heatmap).
- **`"auto"` (issue #243)**: resolved per strategy in `main.py::run_single_simulation` via `helpers.smoothness_profiles.resolve_mc_sampling` — a `concentrated_futures` profile (single-instrument regime-dependent strategy, e.g. Sleeve A) gets `"block"`, everything else `"iid"`. This calibrates the MC **"DD-Understated"** verdict, which i.i.d. resampling structurally trips for that strategy class. Applied via a **scoped `CONFIG["mc_sampling"]` override** (restored in a `finally`) around the MC call — `helpers/monte_carlo.py` is Do-Not-Touch, so the effective method is chosen at the caller. The effective value is stored on the result as `mc_sampling_effective` and feeds `mc_sampling_caveat` (so the "consider block" note stays silent once block is actually used). Default stays `"iid"` → opt-in, no change to existing runs.
- **Reproducible randomness (#439)**: with `random_seed` set, `run_single_simulation` seeds the process-global `np.random` right before `run_monte_carlo_simulation` (Do-Not-Touch module) with `helpers.rng.derive_seed(seed, portfolio, strat_name, "mc")` (crc32 over JSON-encoded label components, so embedded separators cannot merge components) and restores the prior global state afterwards; the `analyze_mc_results_v2` bootstrap gets `np.random.default_rng(derive_seed(seed, portfolio, strat_name, "boot"))`; `inject_price_noise(df, pct, rng=)` gets `default_rng(derive_seed(seed, "noise", symbol))`. Seeds depend only on labels, never on worker/fork state, so results are identical across runs and `max_workers`. `None` = legacy unseeded behaviour (forked workers may share RNG state). Recommended for reproducible runs: `42` / `--seed 42`.
- **Auto block size**: `max(1, int(N ** 0.5))`. For 100 trades → blocks of 10; for 400 trades → blocks of 20.
- **Circular wrap**: blocks that extend past the end of the trade list wrap around — no trades are omitted and edge blocks are not under-represented.
- **No caller changes**: `run_monte_carlo_simulation` signature is unchanged. The refactor extracted a `_equity_and_drawdown` helper used by both branches.
- **Tests**: `tests/test_mc_block_bootstrap.py` — 9 tests: config defaults, output shapes, auto block size resolution, streak divergence (>1% std difference), small trade guard, i.i.d. seed match, and no-key default.

## Smoothness Verdict Profiles (asset-class-aware)

The curve-smoothness verdict (`compute_smoothness` in `helpers/llm_verdict.py`) grades an equity curve **SMOOTH / ACCEPTABLE / ROUGH** by counting how many of five failure conditions trip. Those five thresholds were originally hard-coded constants chosen for a steadily-compounding, many-name **equity** book. A concentrated, event-driven strategy (e.g. a single-instrument futures breakout sleeve — one instrument, long dead stretches between edges, risk-based sizing producing occasional big months) structurally trips `plateau >= 12` and `upthrust > 2` **when working exactly as intended** — that is what its curve looks like, not instability. Judging it against equity-book thresholds mislabels correct behaviour as ROUGH.

**`helpers/smoothness_profiles.py`** — pure, stateless module making the thresholds a named **profile**:

- `SMOOTHNESS_PROFILES` — `"equity"` (default; the legacy constants **byte-for-byte**) and `"concentrated_futures"` (looser: `r2_min` 0.70, `positive_months_min` 45, `longest_flat_max` 24, `upthrust_max` 6, `worst_month_min` -20).
- `get_thresholds(profile)` — `None` → equity defaults (no-regression); a name → that profile (unknown → equity + `[WARNING]`); a `dict` → partial/full override merged over equity defaults.
- `resolve_profile_name(symbols, config)` — precedence: (1) explicit `config["smoothness_profile"]` if not `"auto"`; (2) `"auto"` → derive from the portfolio's instrument **asset class** via `resolve_instrument` (all symbols futures → `concentrated_futures`, else `equity`); (3) `equity` fallback.
- `mc_sampling_caveat(mc_verdict, profile, mc_sampling)` — reporting-layer note folding in the MC **"DD Understated"** flag: fires only for a non-equity profile with a "DD Understated" verdict under `mc_sampling="iid"`, recommending `mc_sampling="block"` (block-bootstrap preserves the streak clustering these strategies live on). **Never touches `helpers/monte_carlo.py` or the MC score.**

**Config**: `smoothness_profile` (SECTION 18b, default `"auto"`) — `"auto"` | `"equity"` | `"concentrated_futures"`.

**Wiring**: `compute_smoothness(timeline, profile=None)` gains an optional profile (None = byte-identical equity default) and echoes the applied profile back in the `"profile"` result key. The worker (`main.py::run_single_simulation`) resolves the profile from `portfolio_data` symbols + `CONFIG`, stores `result["smoothness_profile"]` and (when applicable) `result["mc_sampling_note"]`, and passes the profile to `compute_smoothness`. The verdict is surfaced with its profile tag in **all** existing surfaces: `llm_verdict.json` (`smoothness_profile` + `curve_smoothness.profile` + `mc_sampling_note`), the terminal STRATEGY VERDICTS block (`helpers/verdict_format.py`), the PDF tearsheet (`trade_analyzer/report_generator.py`), and the verbose summary tables (`helpers/summary.py` — new `Smooth Prof.` column, short name `Prof`).

**No-regression guarantee**: default runs (`smoothness_profile="auto"` with equity portfolios, or `profile=None`) produce the exact legacy grades — `smooth_verdict` stays the raw `SMOOTH/ACCEPTABLE/ROUGH` string.

**Tests**: `tests/test_smoothness_profiles.py` — profile thresholds, dict-override merge, `resolve_profile_name` (explicit/auto/mixed/empty), byte-identical equity default, looser-profile-never-adds-failures invariant, and the MC caveat gating.

## Risk Metrics Baseline (#612)

- `calculate_advanced_metrics(..., initial_capital=None)` in `helpers/simulations.py`: when `initial_capital` is given, the first bar's return is `timeline[0] / initial_capital - 1`, the running peak is floored at `initial_capital`, and Calmar's annual return is `timeline[-1] / initial_capital` over the unchanged `(index[-1] - index[0]).days / 365.25` span. The baseline is never added to the curve, so bar counts and the exported curve are unchanged. `None` keeps the curve-only behaviour.
- **Who passes it**: the signal engine (`run_portfolio_simulation`) does, because its curve is end-of-bar equity from the first in-window bar. Rotation does not: its curve is seeded with the starting cash and fills happen at the next Open, so point 0 is already `initial_capital` (pinned in `tests/test_rotation_idle_cash.py::TestFirstPointIsStartingBalance612`).
- **Unchanged end-of-bar consumers**: rolling Sharpe, smoothness, WFA (already uses `initial_capital` for a window that starts before the curve), `<stem>_equity.csv` and the PDF/text tearsheet. The tearsheet computes its own drawdown and Sharpe from the curve, so it can differ from the terminal by the first bar.
- **Tests**: `tests/test_first_bar_risk_metrics.py` (first bar loses, is flat, gains; recovery seeded at `initial_capital`; `None` parity).

## Recovery Time

`max_recovery_days` and `avg_recovery_days` are computed inside `calculate_advanced_metrics` in `helpers/simulations.py` and surface in all four summary functions.

- **`max_recovery_days`**: longest calendar-day gap from any drawdown trough back to the prior equity peak.
- **`avg_recovery_days`**: mean calendar days across all completed recoveries (rounded to 1 decimal).
- Both are `None` when the equity curve ends in an open drawdown (never fully recovered to its prior peak). `fillna('N/A')` in the summary display pipeline shows them as `N/A` in that case.
- **Algorithm**: linear scan with two pointers — outer loop finds the start of each drawdown period; inner loop scans forward to the first bar that reaches or exceeds the peak value at drawdown start. Only completed recoveries (where `j < n`) contribute to the list. A recovery of 0 calendar days (same-bar artefact) is excluded. When `initial_capital` is passed (#612), the peak is floored at it, so a drawdown can start on the first bar.
- **No config keys**: always computed when the equity curve has ≥ 2 bars.
- **Tests**: `tests/test_recovery_time.py` — 6 tests: flat/uptrend → None, single dip-and-recover, open drawdown at end → None, max ≥ avg, known calendar-day value, and summary column presence.

## Volume-Based Market Impact Slippage

Controlled by `volume_impact_coeff` in config (SECTION 19). Default `0.0` = disabled.

**Formula**: `impact_additional = volume_impact_coeff × sqrt(shares / adv_20)`

Applied on top of the flat `slippage_pct`:

- **Entry**: `entry_price = raw_entry_price × (1 + slippage_pct) × (1 + impact_additional)`
- **Exit**: `exit_price = raw_exit_price × (1 - slippage_pct) × (1 - impact_additional)`

**Three independent slippage controls:**

| Config key | What it models |
| --- | --- |
| `slippage_pct` | Flat bid/ask spread cost on every trade (default 0.05%) |
| `max_pct_adv` | Position size cap — no order may exceed X% of ADV (default 5%) |
| `volume_impact_coeff` | Square-root market impact — larger orders relative to ADV cost more (default 0.0 = off) |

**Typical values**: `0.1` = mild (institutional estimate); `0.5` = aggressive (small-cap / illiquid).

**Example** (coeff=0.1, order consumes 1% of ADV): additional slippage = 0.1 × √0.01 = **1 bp**. At 5% of ADV: **~2.2 bp**.

**`VolumeImpact_bps` field** in trade log: entry impact bps + exit impact bps, rounded to 1 decimal place. Zero when `volume_impact_coeff=0.0`. A partial scale-out pays impact on the shares it sells and logs the same round-trip sum. Useful for identifying which trades were most penalised by market impact. `InitialRisk` is measured from the impacted fill on every leg.

**Guard**: only fires when `Volume` column is present in the symbol's DataFrame and `adv_20 > 0`. Silent no-op otherwise.

**Tests**: `tests/test_volume_impact.py` — 7 tests: config defaults, sqrt formula at 1%/5% ADV, zero coeff produces zero, monotonicity, and no-regression entry price unchanged at coeff=0.

## WFA Rolling Folds

Controlled by two config keys in SECTION 11 (opt-in — keep disabled for normal runs):

| Key | Default | Description |
| --- | --- | --- |
| `wfa_folds` | `None` | `None` or `0` = rolling WFA disabled; `int >= 2` = number of equal-width OOS folds |
| `wfa_min_fold_trades` | `5` | Minimum IS **and** OOS trades required to score a fold |

- **Single-split WFA is unchanged**: `wfa_split_ratio` and the `oos_pnl_pct` / `wfa_verdict` result keys continue to work exactly as before. Rolling folds is purely additive.
- **How it works**: the full period is divided into *k* equal-width OOS windows. For fold *i*, IS = all trades with `ExitDate < oos_start`. A fold is *scorable* when **both** its IS and OOS trade counts are ≥ `wfa_min_fold_trades`. Other folds are skipped — in particular fold 0 (IS = trades before `actual_start`, always empty) is never scored, and `evaluate_wfa` itself returns "N/A" for an empty/too-small IS rather than auto-passing.
- **Verdict logic**: "Pass" when ≥ 60% of scorable folds pass `evaluate_wfa()` individually. "Fail" otherwise. "N/A" when fewer than 2 folds are scorable. A fold returning "N/A" is excluded even when `wfa_min_fold_trades` is below the evaluator's five-trade minimum. Internal fold ends are exclusive; the final fold includes all exits and equity changes on `actual_end`, including intraday bars. Anchored folds infer the IS start from the equity curve or earliest trade when `actual_start` is omitted.
- **`helpers/wfa_rolling.py`** — `get_fold_dates(actual_start, actual_end, k, anchored=False)` (default tiles the whole period; opt-in `anchored=True` reserves the first `1/(k+1)` as initial IS so all *k* folds have IS history — not wired to a config key) and `evaluate_rolling_wfa(trade_log, fold_dates, initial_capital, min_fold_trades=5)`.
- **`main.py` task tuple**: `spy_actual_start` and `spy_actual_end` are the last two elements of every task tuple (appended after `wfa_split_date`). They are passed at task-creation time from the `_spy_actual_start` / `_spy_actual_end` variables computed after the SPY fetch.
- **Strategy naming and the task tuple (#434)**: the result `Strategy` is `<name> <stop suffix>` from `main._build_strat_name`/`_stop_label`: `none` -> bare name; `percentage` -> `w/ 5% SL`; `atr` -> `w/ 3.0x ATR(14) SL`; `points` -> `w/ 10pt SL`; `signal_bar` -> `w/ SigBar(b0,buf0.0) SL`; `trailing_atr` -> `w/ TrailATR(1.0x,T0.0,tr1.0) SL` (engine defaults for absent keys; never raises). At task-creation time `_assign_unique_names` guarantees `(portfolio, name)` uniqueness by appending ` #2`, ` #3` to repeats. The final name is computed in the parent and carried as an **optional 10th tuple element**, a small dict `{strat_name, base_strategy, param_label, stop_label}` (strings only, no DataFrames); `run_single_simulation` unpacks `args[:9]` and reads `args[9]` if present, else derives the same fields (legacy 9-element tuples still work). Every result, real or stub, carries `base_strategy`, `param_label` (`(base)` unless a sensitivity-sweep variant) and `stop_label` (`""` for none) for the sensitivity report grouping.
- **Measurement (#427)**: each fold calls `evaluate_wfa` with `equity_curve=portfolio_timeline`, IS window `(actual_start, oos_start)` and OOS window `(oos_start, oos_end)` (`evaluate_rolling_wfa(..., equity_curve=None, actual_start=None)`); without a curve it uses the realised-equity base described under Walk-Forward Analysis.
- **Result key**: `wfa_rolling_verdict` → summary column `Rolling WFA`, placed after `WFA Verdict` in all four summary functions.
- **Tests**: `tests/test_wfa_rolling.py` — 22 collected tests across 6 classes, including `TestConfigDefaults`, `TestGetFoldDates`, `TestEvaluateRollingWfa`, `TestFoldZeroNotScored` and `TestAnchoredFoldDates`.

## ML Trade Feature Export

Controlled by `export_ml_features` in config (SECTION 20). Default `False` = disabled.

**Output**: `output/runs/<run_id>/ml_features.parquet` — one row per trade, all strategies and portfolios consolidated.

**ML target column**: `is_win` (int8, 1 = profitable trade, 0 = loss).

**Column schema** (canonical order): `Strategy`, `Portfolio`, `Symbol`, `EntryDate` (Timestamp), `ExitDate` (Timestamp), `HoldDuration`, `EntryPrice`, `ExitPrice`, `Profit`, `ProfitPct`, `Shares`, `is_win` (int8), `RMultiple`, `MAE_pct`, `MFE_pct`, `ExitReason`, `InitialRisk`, then all `entry_*` feature columns (`entry_RSI_14`, `entry_ATR_14_pct`, `entry_SMA200_dist_pct`, `entry_Volume_Spike`, `entry_SPY_RSI_14`, `entry_SPY_SMA200_dist_pct`, `entry_VIX_Close`, `entry_TNX_Close`), then any remaining columns.

The internal `Trade` counter column is always dropped.

**Dependency**: `pyarrow` or `fastparquet` required for Parquet output. If neither is installed, logs a warning and writes a CSV fallback to the same path with a `.csv` extension.

**`helpers/ml_export.py`** — `export_trade_features(all_results, output_path) -> int`. Returns the number of rows written (0 if no trades found).

**Tests**: `tests/test_ml_export.py` — 8 tests: empty results (returns 0), row count, `is_win` presence, Strategy/Portfolio injection, readable Parquet, `Trade` column dropped, CSV fallback on ImportError, config default False.

## Delisting Liquidation (include_delisted)

With `include_delisted: True`, `run_portfolio_simulation` liquidates a held long **or short** in a delisted symbol **inside the daily loop** (`_liquidate_delisted` -> `_close_delisted`). On the first loop date on/after delisting, an already available price is settled before entries. Under open execution, a price taken from that same bar's Close is settled after open entries and before the end-of-bar equity snapshot; it cannot fund an earlier open. Exit price: `delisting_price_assumption` `"zero"` -> 0.0, `"last_close"` -> last non-NaN Close on/before the delisting date. Cash is credited (futures: P&L realised, margin released; shorts: covered at the assumption price, `reserved_short_collateral` released), so later sizing uses real equity and the slot/cash is redeployable (#431, subsumes #149). Trades log `ExitReason: "Delisting"`, `ExitDate` = the delisting date, and the actual `PosSizeMult`. The old post-loop equity-curve patch (`_delisting_corrections`) is gone; a post-loop safety net remains only for a position whose delisting date falls after the last loop date. A short in a delisted symbol under `"zero"` books the full short gain. `survivorship_stats` keys/semantics are unchanged. Tests: `tests/test_survivorship.py::TestDelistingInLoop431`.

## Results Accounting (Zero-Trade and Errored Runs)

Every strategy x stop x portfolio task yields a result; none silently vanish (#432).

- `run_portfolio_simulation` still returns `None` for zero trades; `main.py::run_single_simulation` converts that into a **stub** via `helpers/result_status.make_stub_result`. A worker exception also returns a stub (`status: "error"`, `error: "<ExceptionType>: <message>"`) after the traceback is printed. The `Pool` / `init_worker` / task-tuple shape is unchanged.
- Stubs carry the keys real results carry (`Strategy`, `Portfolio`, `Trades: 0`, `pnl_percent: 0.0`, empty `trade_log` / `trade_pnl_list`, neutral metrics, `mc_verdict` "N/A (no trades)" / "N/A (error)", `mc_score: -999`, `wfa_*: "N/A"`, `vs_<bench>_benchmark`) plus `status` = `"no_trades"` or `"error"`. Use `is_stub` / `split_results` to tell them apart.
- Stubs are never ranked, never written to `overall_portfolio_summary.csv`, analyzer CSVs or trade CSVs, and are excluded from correlation, regime heatmaps, verdict blocks, `llm_verdict.json` and ML export.
- `generate_per_portfolio_summary` ends with `Not shown: N with 0 trades, M errored`, listing the strategy names (errors with their message).
- `generate_sensitivity_report` receives stubs and counts them as **not profitable**, so "profitable in X% of variants" includes zero-trade and crashed variants (labelled `[0 trades]` / `[ERROR]`).
- Tests: `tests/test_main_results_accounting.py`.

## Cross-Sectional Rotation (SECTION 30, #294)

- **`helpers/rotation.py`**: `run_rotation(data, rank_fn, config, *, regime_gate=None, params=None, entry_gate=None)` and `run_rotation_from_config(data, config)` (honours `rotation.enabled` / `rotation.rank_strategy`). Plugins register with `@register_rotation(name, dependencies, params, regime_gate, entry_gate)`; the plugin supplies only the ranking. Not called from `main.py`'s Pool.
- **`regime_gate(data, rebalance_date) -> bool`**: `False` liquidates the book to cash for that rebalance.
- **`entry_gate(data, rebalance_date) -> bool` (#515/#517)**: same contract, called with the signal date. `False` = sells run as normal, held names keep the target weights they would have had un-gated (withheld slots stay in cash, not re-spread), no new names are bought, drift top-ups are blocked, over-weight trims still run. `regime_gate=False` takes precedence. Only a real bool (`bool` / `numpy.bool_`) is a verdict: anything else, or an exception, logs a warning, fails open and is counted in `entry_gate_errors`. Only with a gate supplied does the result carry `entry_gate_closed_rebalances`, `entry_gate_blocked_entries` and `entry_gate_errors`; `entry_gate=None` is byte-for-byte unchanged, result keys included.
- Missing quotes: a `pd.NA` / `None` Open or Close behaves like a float NaN (#532).
- Full contract: the `run_rotation` docstring. Tests: `tests/test_rotation*.py`.

## Target-Weight Portfolio Strategies (#487)

A separate, explicit path for fully funded **multi-asset baskets** (several products held at once + an idle-cash sleeve), which the per-symbol engine cannot express. Full reference: `docs/TARGET_WEIGHT_PORTFOLIOS.md`.

- **Opt-in only.** `CONFIG["portfolio_strategy"]` (default `None`) / `--portfolio-strategy`. `main.py` returns from that branch before the single-asset pipeline; `get_active_strategies()` returns signal-kind plugins only, so `kind="target_weight"` plugins never reach the Pool. `report.py` uses the portfolio tearsheet only when `analyzer_csvs/<P>/<Strategy>.portfolio.json` exists. `helpers/portfolio_simulations.py` is untouched.
- **Plugin:** `@register_target_weight(name, symbols, cash_symbol, signal_symbols, exposure, cost_bps, band, params, ...)`; `fn(data, **params) -> DataFrame` of per-close risk weights (>= 0, sum <= 1); extra columns are diagnostics. Plugin: `custom_strategies/vix_evrp_sgov.py`.
- **Engine invariants** (`simulate_target_weights`): prior-close target → next-open execution, session 0 all cash sleeve; rebalance on first session / product exit / exposure sign change / `|drift| > band`; sale proceeds are receivables until settled (T+2, T+1 from 2024-05-28; data sessions minus US federal holidays); only settled cash buys; all settled cash parked in the cash sleeve each open; costs in bps of traded notional; no borrowing/negative cash/negative shares (`FundingViolation`), self-financing asserted every open.
- **Settlement modes (PR #489 review):** every run simulates `settled_only` (stricter than Reg T; parity path), `gfv_aware` (Reg T: risk buys may spend unsettled proceeds, but those shares are locked until the proceeds settle; per-lot log `result.restrictions` / `gfv_restricted_lots.csv`) and `immediate` (upper bound, can commit good-faith violations); `portfolio_settlement` picks the headline. `comparison_ledger.csv` keeps its meaning (immediate, or settled_only for an immediate run) because `scripts/vix_evrp_parity.py` reads it; each other mode also gets `comparison_ledger_<mode>.csv`.
- **Price basis (PR #489 review):** `price_basis(config)` → `total_return` (norgate, yahoo), `price_only` (polygon: `adjusted=true` is split-only; or any `price_adjustment != "total_return"`), `as_supplied` (parquet/csv). `price_only` raises `PortfolioConfigError` unless `portfolio_allow_price_only=True`; `validation.distribution_treatment` is derived from it, never hardcoded. Plugins may declare `valid_from=(date, reason)` (the VIX eVRP plugin uses 2018-02-28, SVXY's -1x → -0.5x change). `portfolio_symbol_map` remaps to a different instrument are recorded in `summary["substitutions"]` and flagged on page 1. The rf Sharpe uses `risk_free_rate` (`sharpe_rf`); `sharpe_rf2` stays for study parity.
- **Full exits zero shares exactly (PR #489 review #1):** a zero target sets `q = 0`, and residue at or below the dust threshold is cleared. Before this, `q - sale/price` could leave ~1e-17 shares, `product_exit` then fired every session, and the band was disabled.
- **Review round 3 (PR #489, F1–F4):** products, the benchmark and signal roles share one data key space, so `_requests()` is the single `{key: ticker}` map used by `fetch_inputs` and `substitutions()` (a signal role named like a product is reported as that product's substitution). A benchmark whose data comes from another ticker raises `PortfolioConfigError` unless `portfolio_allow_benchmark_substitution=True`. The ledger's `product_unfilled_at_open` flags a rebalance session where any product misses its own target weight by more than the band (`unfilled_product_days`); `target_unfilled_at_open` keeps its aggregate meaning because the PR #179 parity checks it. gfv restricted lots are logged only above the dust threshold, like BUY fills.
- **Review round 4 (PR #489, F5–F8):** `_same_instrument()` replaces the prefix-stripping `_bare()`: tickers are the same series only on an exact case-insensitive match, or when both carry an index prefix (`I:`, `$I:`, `^`, `$`) naming the same index, so `SPY` vs `$SPY` (separate corpus files) is a benchmark substitution and is refused. `llm_verdict.json` keys and words a substituted benchmark or cash sleeve by the instrument used (`BEATS QQQ (substituted for SPY)`, `beats_qqq`, `substituted_for`, `benchmark_substitution`). `fills_gfv_aware.csv` is written next to `gfv_restricted_lots.csv` so every lot has its BUY. `product_unfilled_at_open` includes the cash sleeve.
- **Validation (PR #489 QA):** `portfolio_cost_bps` keys must be the strategy's product tickers (case-sensitive; an unknown key is refused, never ignored) and every cost finite, `>= 0`, `< 10000` bps; band finite `>= 0`. Bad `portfolio_*` values raise `PortfolioConfigError`; `main.py` prints `[ERROR]` and exits 1 for that and for `PortfolioDataError`. `--set` JSON-decodes `portfolio_cost_bps`, `portfolio_symbol_map` and `portfolio_settlement_rules`. Dust purchases (`<= 1e-14 x capital`) are not logged as fills; `activity.rebalance_sessions` = rule fired, `rebalance_sessions_traded` = executed a rebalance fill.
- **Artifacts:** `analyzer_csvs/<P>/<Strategy>.csv` (fills, not round trips), `_equity.csv` (NAV), `.portfolio.json` (marker), `portfolio_runs/<P>/<Strategy>/{ledger,comparison_ledger,fills,signals,daily_returns,annual_returns,settlement_calendar}.csv + metrics.json`, `overall_portfolio_summary.csv`, `llm_verdict.json` (vs SPY and the cash sleeve). The trade analyzer / MC / WFA are not used for these runs.
- **PR #179 parity:** `scripts/vix_evrp_stage_frozen_inputs.py` (frozen, licensed inputs → git-ignored `output/frozen_inputs/`; the two indices are staged as `$VIX.parquet` / `$VIX3M.parquet`, the Norgate spelling the parquet reader resolves `I:VIX` / `I:VIX3M` to, never bare `VIX.parquet` (#521); pinned by `TestReviewNits::test_staged_indices_resolve_for_the_plugins_default_symbols`), then the CLI run, then `scripts/vix_evrp_parity.py` against `sgov_study.py --output <scratch>`: 211/211 baseline and 173/173 stress checks pass (ledger rtol 1e-10 vs the reference's `%.12g` CSV, metrics atol 1e-9).
- **Phase 0A options (Phase 0A), library-only, all default off:** `simulate_target_weights(rebalance_signal_dates=[decision closes], eligible=<bool frame>, pit_exit_policy="hold_through"|"force_exit", allow_missing_prices=True, terminal_events={sym: TerminalEvent(...)})` plus `active_plus_sleeve_weights()` for netted active + benchmark-sleeve targets. Explicit calendar = full reset of every position at the next open, no band; membership gates buys/top-ups only; missing-price bars must be paired (Open and Close both given or both NaN); ended data without a terminal event raises `MissingTerminalEvent`; terminal events run in dependency order, carry gfv restricted lots to successors and reject cycles; the post-cost solve runs on the executable basket (each name `clip(w N, gfv-restricted floor, cap)`, purchases limited to the settlement mode's funding and scaled by one common factor on a shortfall, cash-sleeve trade derived from those trades, bisection with a checked residual, `SolverConvergenceError` otherwise); NAV 0 = exhausted account (no trading, return 0, no NaN). Defaults are byte-identical: `tests/test_target_weight_default_parity_0a.py` runs 240 seeded runs against a frozen copy of the pre-0A engine (`tests/fixtures/target_weight_portfolio_main_0b8f5927.py`), `check_exact=True`. Doc: `docs/TARGET_WEIGHT_PORTFOLIOS.md` § Calendar-rebalanced universes; tests: `tests/test_screener_engine_0a.py`, `tests/test_screener_engine_0a_audit.py`, `tests/test_identity_safe_and_delisting_0a.py`.
- **Tests:** `tests/test_target_weight_portfolio.py` (funding/settlement/costs/band/causality/scale, signal states and causality, registry isolation, runner refusals, report dispatch; a `slow` end-to-end `main.py` → `report.py` test). Other test modules clear `_REGISTRY`, so those tests reload the plugin module when needed.

## Common Pitfalls
- `get_bars_for_period('14d', TIMEFRAME, MULTIPLIER)` — always use this for indicator periods, not raw integers, so strategies work across timeframes
- Stop-loss config is a dict `{"type": "none"}` or `{"type": "percentage", "value": 0.05}` — not a float
- `apply_stop_loss(df, stop_config)` takes the dict, not a percentage float
- Norgate portfolios use `"norgate:WatchlistName"` string prefix; JSON files use `"filename.json"`; inline lists use a Python list
- `execution_time: "open"` means signals are generated on day N and filled at day N+1 open — the simulator handles the 1-day lag via `prev_trading_dates`

## Known Issues Fixed

### ADV Window Was 20 *Bars*, Not 20 Trading Days (issues #264, #268 — fixed 2026-08-05)

Both ADV-based mechanics — the `max_pct_adv` liquidity cap (on by default at `0.05`) and the `volume_impact_coeff` market-impact model — computed "20-day average daily volume" as `rolling(window=20).mean()` over raw bars. Correct on daily data (20 bars == 20 trading days); wrong by orders of magnitude on intraday data, where 20 bars is ~100 minutes of 5-minute volume. This was the root cause of intraday backtests diverging from daily runs of the same strategy and of returns shifting non-proportionally with `initial_capital` (bigger capital → bigger share counts → hit the mis-scaled cap sooner).

Fixed in two parts:

1. **#264/#265 — window horizon + per-bar-vs-per-day rescale.** All four ADV call sites in `helpers/portfolio_simulations.py` (entry cap, entry impact, normal exit impact, intrabar same-bar close) now route through a single `_daily_adv()` closure, so they cannot drift independently again. The window spans 20 real sessions and the per-bar mean is rescaled into a daily figure. The correctness identity is `mean(20*bpd bars) * bpd == sum(window)/20`.
2. **#268 — exact, not truncated, bars-per-day.** That identity only holds while the window genuinely spans 20 days, so the rescale must use `get_bars_per_day_exact()` (float) rather than the truncated bar count. `get_bars_per_day()` truncates `6.5 / multiplier`, which cost 1H/2H/MIN60 7.7% and 4H 38.5% of their true ADV — leaving #264 closed only for `D`/`W`/`M` and `MIN` 5/15/30.

**Which helper to use:** `get_bars_per_day_exact(config) -> float` for any *scaling factor*; `get_bars_per_day(config) -> int` (which now delegates to it) only where a genuine bar *count* is needed. Both honour `timeframe_multiplier`, unlike `get_bars_for_period()` — whose H-timeframe multiplier bug is separate and tracked in #267.

**Direction of the old error:** understated ADV made the cap bind *earlier* and impact charge *more*, so affected runs looked worse than reality, never better.

**ADV timing (#436):** under `execution_time="open"` `_daily_adv` returns the ADV as of the PRIOR bar (the fill bar's full-session volume is not known at the open); under `"close"` it is same-bar. A symbol's first bar (no prior bar) falls back to the same-bar value so the cap is never silently skipped.

`trading_hours_per_day <= 0` now raises on intraday timeframes instead of silently producing a zero ADV that rejected every trade.

D/W/M resolve to exactly `1.0`, so the window stays 20 and the rescale is `×1.0` — byte-for-byte no-op, golden master unaffected.

### Per-Symbol Session Length (issue #270)

`trading_hours_per_day` is one process-wide number, but instruments already resolve per symbol. A book mixing equities (6.5h RTH) with 24h futures therefore gets the wrong bars-per-day for one side of it whatever the global says — feeding the 20-day ADV window above.

`helpers/instruments.py::resolve_session_hours(symbol, config)` resolves it per symbol, in this precedence:

1. `instruments.overrides[SYMBOL]["session_hours"]` — explicit, always wins. **An override dict is authoritative for asset class**, so a futures symbol must spell out `{"asset_class": "future", "session_hours": 23}` — the contract-month auto-detection that recognises `ESM6` as a future is only consulted when the symbol has *no* override, and omitting `asset_class` silently resolves it as a cash equity (point_value 1.0, `cash_full` margin, fractional units, borrow charged, NYSE calendar). Pre-existing `resolve_instrument` precedence from #229; pinned by `TestOverrideKeepsFuturesClassification`.
2. `instruments.session_hours_from_calendar: True` — opt-in; derives from the instrument's calendar via `CALENDAR_SESSION_HOURS` (NYSE 6.5, CME_ETH **23.0** — CME electronic trading is Sun 17:00 → Fri 16:00 CT with a 60-minute daily maintenance break, so a session is 23h, not 24)
3. `trading_hours_per_day` — the existing global
4. `6.5`

Steps 3–4 are exactly the pre-#270 behaviour, so **a run that sets neither an override nor the opt-in flag is unaffected**. `get_bars_per_day_exact(config, session_hours=...)` takes the resolved value; `run_portfolio_simulation` computes `(window_bars, bars_per_day)` per symbol and caches them alongside the ADV memo.

**Scope decision — annualization stays global.** `get_bars_per_year()` shares the same session assumption but was deliberately left process-wide. Moving it per-symbol changes reported Sharpe/CAGR on existing futures runs, which is a reporting-comparability decision rather than a correctness fix; the ADV path has a concrete correctness impact and #265 had already isolated its call sites. Tracked as an open question on #270.

**Tests**: `tests/test_per_symbol_session_hours.py` — precedence ladder, opt-in defaults off, engine-level mixed-book cap divergence, and the no-regression default path.

### ADV Fix Tests

**Tests**: `tests/test_adv_liquidity_intraday.py` (window/cap/impact end-to-end on 5-min bars), `tests/test_bars_per_day_exact.py` (exact bars-per-day, delegation, 20-day-span invariant, plus `test_engine_end_to_end_uses_exact_bars_per_day` — a 4H simulation that is what actually pins the engine to the exact helper; the span-invariant tests reimplement the window formula and so cannot detect engine drift on their own).

### ATR Column Name Mismatch (fixed 2026-03-13)

`main.py` writes the 14-period ATR column as `ATR_14`, but `helpers/portfolio_simulations.py` had two `.get('ATR')` calls that silently returned `NaN`:

1. **Entry path** (initial stop calculation): `day_before_data.get('ATR')` — stop was never set, making all ATR stop configs behave identically to `{"type": "none"}`.
2. **Daily trailing loop**: `portfolio_data[symbol].loc[date].get('ATR')` — even if the initial stop had been set by some other means, the trailing update would never fire.

**Fix**: both calls changed to `.get('ATR_14')` to match the column written by `main.py`.

**Regression test**: `tests/test_atr_logic.py::TestSimulationAtrColumnName::test_atr_stop_triggered_on_crash` — builds a portfolio_data dict with `ATR_14` populated (no `ATR` column), runs a simulation with `stop_config={"type": "atr", ...}`, and asserts the trade exits with `"Stop Loss"` when price crashes below the ATR stop. This test failed before the fix and passes after.

### `save_only_filtered_trades` saved all trades, not filtered ones (fixed 2026-03-13)

In `helpers/summary.py::generate_per_portfolio_summary()`, Step 4b's `save_only_filtered_trades` branch rebuilt `display_df` from the raw `portfolio_results` list (overwriting the already-filtered Step 2 `display_df`), so all strategies were saved regardless of whether they passed the display filters (max drawdown, min P&L, min MC score, etc.).

**Fix**: after Step 2 produces the filtered `display_df`, capture `passed_display_filter = set(display_df['Strategy'].tolist())`. Step 4b now filters via `[r for r in portfolio_results if r['Strategy'] in passed_display_filter]` — no DataFrame rebuild needed.

**Regression tests**: `tests/test_save_filtered_trades.py::TestSaveOnlyFilteredTrades` — three tests confirm `save_trades_to_csv` is called exactly once (the passing strategy) when `save_only_filtered_trades=True` and one result fails `min_pandl_to_show_in_summary`, and called twice when the flag is `False`.

## MC Scoring v2 (#429)

`helpers/mc_scoring.py::analyze_mc_results_v2` produces `mc_score` / `mc_verdict` (range -4..5, "Robust" = no flags). The legacy `analyze_mc_results` (helpers/monte_carlo.py, unchanged) still runs and is kept in `mc_score_legacy` / `mc_verdict_legacy` for one release.

| Test | Pass | Fail | Flag |
| --- | --- | --- | --- |
| Edge: one-sided bootstrap p-value of mean trade P&L (resampling demeaned P&L) | p < 0.05: +2 | -1 | `No Significant Edge` |
| DD realism: closed-trade historical DD >= MC median DD (both closed-trade, chronological ExitDate order) | +1 | -1 | `DD Understated` |
| Tail risk (unchanged): MC 95th pct DD | <50%: +2 | <80%: -1; else -2 | `Moderate/High Tail Risk` |

- The legacy "historical >= 5th percentile" test was near-tautological (passed ~100% of zero-edge strategies); the legacy DD test compared daily-MTM drawdown to a closed-trade distribution.
- `main.py` sorts trades by `ExitDate` before MC and scoring (end-of-backtest/delisting closes are appended after the loop). Extra result keys: `mc_edge_pvalue`, `mc_closed_trade_dd`.
- Functions accept an optional numpy `rng` (Generator) for deterministic seeding.
- The edge bootstrap receives the effective MC sampling method and `mc_block_size`; block mode resamples circular blocks for the edge test too. IID sampling of serially dependent trades can otherwise report a false significant edge even when the risk simulation uses blocks. Block sums use bounded-memory prefix sums.
- Tests: `tests/test_mc_scoring.py`.

## Short-Lived Names & Warm-Up (#433)

- **Warm-up**: portfolio symbols and strategy dependency tickers are fetched from `start_date - pit_warmup_days` (default 400, `0` disables) for **every** portfolio type. Features (`RSI_14`, `SMA200_dist_pct`, ...) and strategy signals are computed on the full frame. `run_portfolio_simulation(..., start_date=...)` limits execution and the equity timeline to `>= start_date`, while retaining earlier bars for the first open's signal, structural stop anchors, and prior-bar ADV. Dependency indicators such as SPY SMA200 also receive pre-start history. Benchmarks, `Actual Data Period` and WFA dates use comparison frames restricted to the selected window. The data cache is keyed by requested start, so warm-up fetches use a different cache key than pre-#433 entries.
- **Bar filter**: `min_bars_required` counts bars inside the window only. Plain list/JSON/Norgate universes drop short symbols as before. `pit:`/`rule:` universes and `include_delisted=True` **keep** them (indicator-less bars yield no signals) and log an INFO count.
- **`output/runs/<run_id>/skipped_symbols.csv`**: columns `portfolio, symbol, bars, reason, action`; `reason` is `ended_before_end_date` (likely delisted), `started_after_start_date` (late listing), both joined by `;`, or `fewer_than_min_bars`; `action` is `skipped` or `kept`.
- Tests: `tests/test_short_lived_names.py`.

### RC audit follow-ups (#460)

- Delisting dates are aligned to each provider's index timezone. Both entry paths reject symbols on/after delisting. Delistings after the requested `end_date` do not affect historical results, and the post-loop safety net includes exit commission in its final equity correction.
- Fill-bar stops use intraday refinement when available, including gaps between sub-bars. Short collateral sizing budgets entry commission alongside collateral.
- Percentage stop labels retain fractional precision; ATR/trailing labels include point caps and trailing floors so sensitivity groups distinguish those configurations.
- Cross-feature regressions: `tests/test_audit_460.py`.
- `init_worker` accepts an optional runtime-config snapshot after intrabar data. The parent sends `dict(CONFIG)` once per worker; the initializer updates the shared dict in place so spawned workers and helper modules honor CLI overrides (including `--seed`, MC thresholds, execution settings and dates). Legacy calls without the snapshot still work; task tuples and the pool/global-DataFrame architecture are unchanged.

### Kelly execution timing (#466)

Opening Kelly entries use a completed-trade prefix captured before the fill bar's delistings, exits, and fill-bar stops. Same-open exits are conservatively excluded. Closing entries retain all outcomes already booked in the bar. Applies to equity/futures and both directions. Tests: `tests/test_kelly_execution_timing.py`.

### Futures short liquidity (#468)

Futures short entries apply the same contract ADV cap and prior-bar volume timing as futures longs. Market impact lowers the short-sale fill, contributes to round-trip `VolumeImpact_bps`, and increases risk to a raw-price-anchored stop. A final heat check precedes margin/cash mutation, and subsequent entries see the impacted stop exposure. Tests: `tests/test_futures_short_liquidity.py`.

### Position sizing diagnostics (#387/#394)

Each simulation accumulates actual sizing conditions and logs one report; successful results also include `sizing_diagnostics`. Counts describe conditions, so one entry attempt may contribute multiple reasons. Risk methods record their own missing-stop, ATR-proxy and cap outcomes. All entry legs record cash/margin, ADV and heat outcomes, including final-fill heat checks. Zero-trade runs log before returning `None`. Tests: `tests/test_sizing_diagnostics.py` and `tests/test_sizing_diagnostics_all_paths.py`.
