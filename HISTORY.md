# Release History

## [Unreleased]

**Results change.** Re-run affected backtests before comparing with older results.

- **Gap-through stop fills are labelled `Stop Loss (gap)`** when a stop fills worse than its level (#499/#502; #511 below changes this to `Stop Loss (gap, <type>)`). Numbers are unchanged; only `ExitReason` differs.
- **Label change: gap labels now keep the stop type** (#511). A gapped stop reads `Stop Loss (gap, <type>)`, e.g. `Stop Loss (gap, atr)`, instead of `Stop Loss (gap)`. A `signal_bar_low` stop raised by its ATR trail reads `Stop Loss (signal_bar_low trail)` at the level and `Stop Loss (gap, signal_bar_low trail)` gapped. Anything that matches the exact string `Stop Loss (gap)` needs updating: match the prefix `Stop Loss (gap, ` or use `is_gap_stop_reason`. No fill, P&L or trade count changes.
- **New sizing condition `sbl_adjusted_fallback`** (#511): each `signal_bar_low` entry whose stop came from the adjusted Low (no `raw_low` in `signal_aux` and no `Low_raw` / `raw_low` column) is counted in `sizing_diagnostics` and in the run's "Position sizing" report. The once-per-symbol warning stays. Stop levels are unchanged. Only entries whose level took effect are counted: under `gap_below_stop_on_entry: "ignore"`, an entry whose level was discarded (at or above the fill, so no stop) is not counted (#513).
- **An entry whose fill is already through its structural stop (`atr`, `signal_bar`) is skipped** by default (`gap_below_stop_on_entry: "skip"`, #499/#502). Previously a `signal_bar` entry was taken with no stop and an `atr` entry stopped out on the fill bar. Set `"ignore"` to reproduce older runs.
- **New: `fixed_risk` sizing, a `signal_bar_low` stop (raw low minus an offset, rounded to cents, with an optional ATR trail) and a session-count `time_stop`** (#501/#503). All opt-in; existing configs are unchanged. A cash-clamped `fixed_risk` entry can still come out fractional until #507 is fixed.
- **New: `entry_priority: "score"` and per-bar entry limits** (`max_new_positions_per_bar`, `max_new_risk_per_bar`), plus an optional entry-candidate log and shadow returns for skipped candidates (#500/#504). The default ordering is unchanged. Once cash or the caps bind, the score decides which trades are taken, not just their order.

## [1.17.0] — 2026-11-27

**Results change.** Re-run affected backtests before comparing with older results.

- **`rule:` universes no longer apply a $5 price screen by default** (`universe_min_price` 5.0 → 0.0, #474/#475). The screen ran on retrospectively adjusted closes, which is look-ahead: it dropped names that later split and kept names that later reverse-split. A positive threshold still works and logs a look-ahead warning once per threshold; an invalid threshold (negative, NaN/inf, bool, non-numeric) now raises up front, and numpy numbers are accepted. A `rule:` run made before 1.17.0 with the key unset used $5. Set `universe_min_price: 5.0` to reproduce it. `config_snapshot.json` now records the rule-universe defaults a run resolved to under `_resolved_defaults`, so a later default change stays traceable. An as-of price screen is #508.
- **Same-bar re-entry at the open after an intrabar exit is refused** under `execution_time="open"` (#483, #401 follow-up).

### Fixes

- **Results change (`execution_time="open"`).** Entries that fill at a bar's Open are now sized, and heat-checked, from equity marked at that bar's Open. Held positions use the bar's Open, or the prior Close when the bar or its Open is missing (for equities, a zero or negative Open counts as missing). Previously the held book was marked at the same bar's Close, which is not known when an opening order is placed (#490). Share counts change only for entries made while other positions are held. Entries from an all-cash book, and `execution_time="close"` runs, are unchanged. On 10 large-cap US equities, daily 2010–2026, `"close"` runs were byte-identical. `"open"` runs moved CAGR by −0.0003 to −0.17 pp/yr and MaxDD by −0.12 to +0.46 pp. The recorded equity curve was already post-trade and close-marked (#438); it moves only through the changed share counts.
- PIT rosters: dashed share-class spellings (`BRK-B`) resolve to the corpus's dotted files (#485/#486); ATGE's 2009–2012 S&P tenure resolves to DeVry (`DV-201705`, #498).
- The tearsheet's walk-forward reuses `main.py`'s inputs, so it matches the terminal verdict (#477/#478).
- `report.py` writes tearsheets to `detailed_reports/<Portfolio>/<Strategy>/`, mirroring `analyzer_csvs/<Portfolio>/`, in both `--all` and single-file mode. A strategy name shared by two portfolios of one run no longer overwrites the first portfolio's PDF/Markdown (#479). Explicit `--output-dir` (single-file mode only; `--all` now warns that it ignores it) and CSVs outside `analyzer_csvs/<Portfolio>/` are unchanged; old run folders are not moved. Existing run folders are not migrated: their old flat `detailed_reports/<Strategy>/` folders stay in place, and regenerating writes the per-portfolio folders alongside them without deleting anything.
- `report.py` single-file mode recognises a run's `analyzer_csvs/` folder case-insensitively on Windows (e.g. `Analyzer_CSVs`); POSIX stays case-sensitive. Run-folder detection is simplified to one search over the path as given and its `realpath`, finding the same run as before in every tested case, and Windows junctions are covered by tests and a Windows CI job (#481).

## [1.16.0] — 2026-10-24

Full release notes and merged change list: [v1.16.0](docs/releases/v1.16.0.md).

**Results change.** Re-run affected backtests before comparing with older results: entry triggering, fills, stop risk, costs, short buying power, equity timing, WFA and Monte Carlo verdicts have changed. Compatibility settings are documented in the release notes where available.

### Execution and sizing

- Make `entry_trigger="edge"` the default; retain `"level"` as the former entry policy. Held short states wait for an actual cover signal.
- Fill gap-through stops at the adverse open; check initial stops on the fill bar and use intraday refinement when available.
- Record equity after bar fills/exits; use prior-bar ADV for opening orders and reserve equity-short collateral.
- Consolidate sizing across all three entry paths, complete stop inputs, honor short sizing methods/multipliers, and distinguish fractional-share notional ceilings from futures contract caps.
- Freeze opening Kelly history before the fill bar, measure futures heat from known stops, and recheck/register final fill risk. Futures shorts apply ADV caps, entry impact and actual-fill margin budgets.
- Liquidate delisted positions inside the loop with time-zone, timing, fee and metadata corrections; block post-delisting entry.
- Report actual stop/proxy/cap/cash/ADV/heat sizing conditions once per run, including zero trades. Decline tiny equity shorts consistently.

### Validation and reproducibility

- Correct window-equity WFA returns/annualization, final-day boundaries, rolling/anchored fold handling and N/A scoring.
- Introduce MC Score v2: bootstrap edge significance and closed-trade drawdown realism, honoring block sampling. Retain legacy score/verdict fields for comparison.
- Add `random_seed` / `--seed`, reproducible per-bar entry shuffling, and consistent runtime settings in spawned workers.

### Universes and data

- Resolve PIT members to dated Parquet security IDs; preserve ticker strings such as `ON`; fail unresolved/ambiguous mappings.
- Honor corpus renames and retired overrides, rebuild changed span caches, reject distinct-security ticker collisions, and share the Parquet path default.
- Discover sibling PIT roster mirrors; select one completeness/content-checked source for membership, fetched universe and forced exits. Carry prior membership into an unpublished year; normalize canonical change dates.
- Wire 400-day pre-start warm-up for symbols/dependencies and preserve short-lived names in survivorship-aware universes, with symbol diagnostics.
- Detect non-positive prices once per affected bar and raise the missing-bars demerit cap to 30; keep integer casts unchanged.
- Retry Polygon transient failures without caching partial pages; include Yahoo's end-date bar.

### CLI, reporting and tools

- Add worker limits, honor verbose config/flags, account for zero/errored runs, distinguish all strategy/stop variants and sensitivity verdicts, and sanitize output filenames.
- Pin the installable `ft-pandas-ta` fork, SciPy and Seaborn.
- Add the pattern scanner, replay/coverage/provenance artifacts, dated universe generator and Pine companion; freeze portable scanner regressions. Convention work remains under #383.
- Add gap/dead-money/annual/leverage/volatility diagnostics and the data-quality cast census, plus source-restoring mutation audits and a shared subprocess harness.
- Remove the private Parquet submodule and dataset-maintenance/export tooling; retain the data-source-agnostic provider and optional private strategies.

### Verification

- Full suite including slow tests: **3,555 passed, 6 skipped, 11 expected failures**.
- Fresh adversarial reviews, regression/mutation checks and required CI checks passed for the reviewed merge queue. Pine received source review without compilation.

## [1.3.0] — 2026-04-07

**Norgate → Parquet pipeline + private data submodule**

> **Superseded.** Everything in this release's "Added" section was removed from this
> repository in 2026-09: the Norgate export scripts, the export guide, and the
> `parquet_data/` submodule. The export tooling existed to maintain a specific
> private dataset rather than to serve this project, and the submodule made that
> dataset a hard dependency of a public repo.
>
> Note this does NOT apply to `custom_strategies/private`, which is deliberately
> retained even though it is also a private submodule: nothing here clones with
> `--recurse-submodules` unprompted (the README gates it behind "for interns with
> private strategies" and no workflow checks out submodules), and it holds
> strategies this project actually runs rather than tooling for maintaining a
> dataset.
> The Parquet data provider remains and is source-agnostic — supply your own
> directory of `{SYMBOL}.parquet` files via `parquet_data_dir` / `--parquet-dir`.
> This entry is left intact as a record of what shipped, not as instructions.

### Added
- **`--database` flag** in `norgate_to_parquet.py` — export every symbol in an entire Norgate database (`US Equities`, `US Equities Delisted`, `US Indices`) without needing a watchlist. Enables a complete 1:1 local dump of all 36,418 Norgate symbols in three commands.
- **`validate_norgate_export.py`** — cross-checks all three Norgate databases against local `parquet_data/` and reports missing symbols per-database. Run after export to confirm `STATUS: ALL PRESENT`.
- **`scripts/NORGATE_EXPORT.md`** — step-by-step guide for the full 3-step Norgate dump, data refresh workflow, validation, and targeted re-exports.
- **`parquet_data/` git submodule** — mounts `zachisit/july-backtester-norgate-data` (private, Git LFS) at `parquet_data/`. Interns clone the full 2.6 GB dataset with `git clone --recurse-submodules`. Follows the same pattern as the existing `custom_strategies/private` submodule.

### Fixed
- **Index symbol export failures** — `CANONICAL_INDEX_MAP` in `ticker_normalizer.py` had all Norgate entries set to Polygon's `I:` prefix instead of Norgate's native `$` prefix (`$VIX`, `$SPX`, `$DJI`, etc.). This caused 7 index symbols to fail during `US Indices` database export. All 1,615 indices now export cleanly.
- **`$VIX` filename preservation** — `_sanitize_filename()` correctly preserves the `$` prefix (not a Windows-illegal character), so Norgate index files land as `$VIX.parquet` rather than `I_VIX.parquet`.

### Notes
- `CON.parquet` and `PRN.parquet` excluded from the data submodule — Windows reserved device names cannot be tracked by git. Fix tracked in issue #108.
- Git LFS required to clone the data submodule (`git lfs install` before first clone).

---

## [1.2.0] — 2026-04-06

**Parquet data provider + config simplification**

### Added
- **Parquet data provider** — set `"data_provider": "parquet"` and point `"parquet_data_dir"` at a folder of per-symbol `.parquet` files. Recommended path for running against Norgate-exported data. No API key required.

### Changed
- **`symbols_to_test` removed** — all symbol lists now go through `portfolios`. Replace any `symbols_to_test: ["AAPL"]` in your config with `"portfolios": {"My Symbols": ["AAPL"]}`. The setup wizard (`python main.py --init`) already writes the new format.
- `comparison_tickers: []` is now valid — pure parquet runs with no SPY/VIX files no longer require a workaround.

### Fixed
- `ValueError: The truth value of a DataFrame is ambiguous` — FATAL crash at startup when SPY was a comparison ticker.
- `NameError: name 'spy_df' is not defined` — crash when `comparison_tickers: []` and WFA was enabled.
- `AttributeError` in simulation workers when `spy_df` or `vix_df` was `None` (empty comparison_tickers path).
- `NameError: name 'vix_df_global' is not defined` — leftover variable from old architecture.
- PDF report equity vs benchmark chart now correctly aligns dates when running with parquet data (timezone mismatch fixed).

---

## [1.1.0] — 2026-03-30

**Complete intraday support + new strategies**

### Added
- **Intraday backtesting** — hourly (`H`) and minute (`MIN`) timeframes with automatic metrics annualization (Sharpe, Sortino, HTB fees adjust based on bars-per-year).
- **WFA bar-count splitting** — Walk-Forward Analysis splits by trading bars for intraday, giving accurate 80/20 IS/OOS partitioning at any timeframe.
- **Datetime index normalization** — daily data normalized to midnight UTC; intraday preserves hour/minute precision; ISO 8601 trade log format.
- **3 new strategies** — Bollinger Band Mean Reversion w/ ATR stop, Williams %R Oversold Bounce, Volume-Weighted RSI.

### Fixed
- Default `data_provider` set to `"yahoo"` (free, no API key required out of the box).
- Init wizard now writes directly to `config.py`.

---

## [1.0.11] — 2026-03-24

**Tiered summary tables, Mermaid diagrams, config validation**

### Added
- Tiered terminal output — compact 7-column default view; `--verbose` flag unlocks all 23 columns (Extended Metrics + Robustness tables).
- Config key validation with "did you mean?" suggestions for typos.
- Mermaid flowcharts in README for quickstart and lifecycle diagrams.

---

## [1.0.10] — 2026-03-19

**Infrastructure**

### Added
- GitHub PR template with bonus work policy.

---

## [1.0.9] — 2026-03-17

**Tier 2 enhancements: Recovery Time, MC Block-Bootstrap, Volume Impact, Rolling WFA, ML Export**

### Added
- **Recovery time metrics** — `max_recovery_days` and `avg_recovery_days` in all summary tables.
- **MC block-bootstrap** — `mc_sampling: "block"` preserves win/loss streaks and regime clustering in Monte Carlo simulations.
- **Volume-based market impact slippage** — `volume_impact_coeff` applies square-root market impact on top of flat slippage.
- **Rolling multi-fold WFA** — `wfa_folds` splits the full period into k equal-width OOS windows for more robust walk-forward validation.
- **ML trade feature export** — `export_ml_features: true` writes a consolidated Parquet file of all trades with entry features for downstream ML work.

---

## [1.0.8] — 2026-03-17

**Tier 1 enhancements: Sensitivity Sweep, Rolling Sharpe, Short Selling, Regime Heatmap, Init Wizard**

### Added
- **Parameter sensitivity sweep** — `sensitivity_sweep_enabled: true` varies each strategy param by ±N% to detect p-hacking / fragile optimizations.
- **Rolling Sharpe (126-day)** — `Roll.Sharpe(avg/min/last)` columns in all summary tables.
- **Short selling** — signal `-2` enters a short; `htb_rate_annual` debits hard-to-borrow fees daily.
- **VIX regime heatmap** — per-strategy year × regime P&L table printed after each simulation.
- **Setup wizard** — `python main.py --init` interactive first-time config builder.

---

## [1.0.7] — 2026-03-13

**Pre-open-source bug fix pass**

### Fixed
- ATR column name mismatch (`ATR` → `ATR_14`) — ATR stop configs now trigger correctly.
- `save_only_filtered_trades` was saving all trades regardless of display filters — now correctly saves only strategies that passed the summary filters.

---

## [1.0.6] — 2026-03-13

**Advanced risk analytics, plugin library migration, liquidity filtering**

### Added
- R-Multiple, Expectancy, and SQN metrics in summary tables and PDF tearsheet.
- Underwater plot (drawdown duration banner) in PDF tearsheet.
- Volume-based liquidity filter (`max_pct_adv`) — caps position size as a fraction of 20-day ADV.
- Annual Turnover % and Estimated After-Tax CAGR in PDF overall metrics section.
- All legacy strategies migrated to plugin files in `custom_strategies/`.

---

## [1.0.5] — 2026-03-12

**Monte Carlo noise injection & robustness reporting**

### Added
- `noise_injection_pct` — injects random ±N% OHLC noise before running strategies for stress testing.
- MC block-bootstrap foundation and sampling infrastructure.
- `mc_score_min_to_show_in_summary` filter.

---

## [1.0.4] — 2026-03-11

**Data providers, correlation matrix, plugin architecture**

### Added
- **Yahoo Finance** data provider (`data_provider: "yahoo"`) — free, no API key.
- **CSV** data provider (`data_provider: "csv"`) — local per-symbol CSV files.
- Strategy correlation matrix — written to `<portfolio>_strategy_correlation.csv` per run.
- Plugin architecture — strategies live in `custom_strategies/`; no core files need editing to add a strategy.
- `comparison_tickers` config — flexible benchmark/dependency ticker configuration.

---

## [1.0.3] — 2026-03-05

**Test suite backfill and simulation progress visibility**

### Added
- Comprehensive test suite backfill across core modules.
- Progress logging during simulation runs.

---

## [1.0.2] — 2026-03-05

**S2 development cycle**

### Added
- S2 startup validation — catches bad config before fetching any data.
- `--dry-run` flag — validates config and prints run summary without fetching data.

---

## [1.0.1] — 2026-03-04

**Unified output architecture and trade analyzer integration**

### Added
- Run-first output structure: `output/runs/<run_id>/` with `logs/`, `raw_trades/`, `analyzer_csvs/`, `detailed_reports/`.
- `report.py` auto-detects run directory from any path inside `analyzer_csvs/`.

---

## [1.0.0] — 2026-03-04

**Initial release**

- Monte Carlo simulation (1,000-path, IID resampling).
- Walk-Forward Analysis (IS/OOS split by `wfa_split_ratio`).
- Polygon.io and Norgate data providers.
- Portfolio mode — test strategies across multi-symbol baskets (Nasdaq 100, S&P 500, custom JSON lists).
- PDF tearsheet generation via `report.py` — equity curve, drawdown, R-Multiple histogram, VIX regime heatmap.
- Summary table with Sharpe, Calmar, Win Rate, MC Score, WFA Verdict, SPY/QQQ outperformance.
