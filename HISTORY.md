# Release History

Dates are GitHub release dates; v1.6.1 and v1.7.0, which have tags but no GitHub release, use their tag dates. A few releases were published a day after tagging.

## [Unreleased]

### Features

- **Databento data provider** (`data_provider: "databento"`, #609). Covers US equities (`EQUS.SUMMARY` daily, `XNAS.ITCH` intraday) and CME futures (`GLBX.MDP3`, continuous `ES.c.0` or contract months). Bars are **unadjusted**, so a run with the default `price_adjustment: "total_return"` stops at startup until you set `"none"`. Official daily stock bars start **2024-07-02**; earlier start dates are moved forward with a warning. Index tickers (VIX, TNX) aren't available and return no data. Every request is priced first, and `databento_max_cost_usd` (default $5) caps the run's total spend; a run that would exceed it stops with exit code 1. Futures roots the engine has no contract spec (point value and tick size) for stop the run with instructions instead of being sized and filled wrongly. Daily futures bars merge the short Sunday-evening session into Monday, and a contract code that covers two contracts ten years apart stops the run. Results are cached for 24h. Needs `DATABENTO_API_KEY` and `pip install databento`. Set it up with `python main.py --init` (now offers Databento), `examples/configs/config_databento.py`, or `--provider databento --set price_adjustment=none`; see the README's Databento section. No existing provider's behaviour changes.

### Fixes

- **Sharpe, max drawdown and Calmar now count the first simulated bar** (#612). **Results-changing** for every signal-strategy run. The first bar's return is now measured against `initial_capital`, the running peak starts at `initial_capital`, and Calmar's annual return is final equity / `initial_capital` over the unchanged elapsed-day span. Before, all three used the end-of-bar equity curve only, which starts after the first bar, while `pnl_percent` counted it.
  - **Example:** a warm-up signal buys 1,000 shares at the first in-window open, $100, under the default `execution_time="open"`. The bar closes at $80 and nothing else happens over three bars. `pnl_percent` is -20% before and after. Max drawdown goes from 0.0 to 0.20, Sharpe (risk-free rate 0) from 0 to -9.165 (bar returns -0.2, 0, 0) and Calmar from inf to -5.0.
  - **Every run's Sharpe moves slightly**, because it gains the first bar's return (0 when nothing was held). Drawdown, Calmar and recovery days change only when first-bar equity differs from `initial_capital`, which can also move `mc_score_legacy` and the `--max-dd` summary filter.
  - **Not changed:** `portfolio_timeline` and `<stem>_equity.csv`, rolling Sharpe, smoothness, WFA, the default MC score, and rotation runs (whose curve already starts at the starting balance). The PDF and text tearsheet still compute drawdown and Sharpe from the curve alone, so they can differ from the terminal by the first bar. Follow-up: #694.
- **Short borrow cost is charged only on the shorted symbol's own bars.** It was debited on every date in the portfolio's union calendar, so a symbol with extra dates (Sunday or weekend bars) raised the borrow paid on unrelated shorts. **Results change** for runs with `htb_rate_annual > 0` and mixed or gappy calendars.
- **Partial scale-outs now pay volume market impact.** **Results-changing** for runs with `volume_impact_coeff > 0` whose strategy scales out (exit signals between −1 and 0), equities and futures. A partial sale filled at the slippage-only price and logged `VolumeImpact_bps` 0.0, while a full exit of the same size paid the impact. It now pays the same square-root impact on the shares sold, and `VolumeImpact_bps` is the round trip (entry + exit), as on full exits. The default `volume_impact_coeff` is 0.0, so default runs are unchanged.
  - **Size:** 50 shares of a $100 stock with an ADV of 10,000 at `volume_impact_coeff` 0.1: the scale-out filled at $99.95 and now fills at $99.24, the same as the full exit of the other 50 shares.
  - Tests: `tests/test_scaled_exits.py::TestPartialMarketImpact`.
- **A strategy name in `CONFIG["strategies"]` that matches no plugin, or a `strategies` value that isn't a list, is warned about once** (#607), not on every load (two in a dry run, plus one per portfolio in a full run), and without the doubled `[WARNING]`.
- **An equity short's `InitialRisk` includes the entry's market impact.** **Results-changing** for equity shorts with a stop when `volume_impact_coeff > 0`: their `InitialRisk` and `RMultiple`, and the expectancy and SQN built from them. The impact lowers the short's fill, which puts it further from the stop, but the risk was still measured from the fill before impact, so R-multiples came out too large in both directions. It is now `stop − recorded fill`, as on longs and futures shorts. Fills, sizes and P&L are unchanged, and so are default runs (`volume_impact_coeff` 0.0).
  - **Size:** a $100 short with a 5% stop, an order of 1% of ADV and `volume_impact_coeff` 0.1: `InitialRisk` 5.05 → 6.05, and a stop-out logs −1.18R instead of −1.42R.
  - Tests: `tests/test_volume_impact.py::TestShortInitialRiskAfterImpact`.
- **Adjusted and unadjusted Polygon runs no longer share cached bars** (#558). The cache file name now ends in `_tr` or `_raw`, so existing Polygon caches are fetched once more.
- **The simulation's entry loops skip bars that have no entry signal** (#650). They looked up the signal for every symbol on every bar, and most of those bars have none. Results don't change for runs that finish. A duplicated date in a symbol with no signals no longer stops a run under `execution_time = "open"`; that symbol can't trade. 100 symbols over about 10 years of daily bars with few signals: from 5.2s down to 1.1s. Strategies that signal on every bar gain less.
  - **Tests:** `tests/test_entry_trigger.py`.
- **A Parquet file with both `Close` and `Adj Close` loads instead of stopping the run.** Both columns were renamed to `Close`, and the numeric conversion failed with "arg must be a list, tuple, 1-d array, or Series". `Close` is used, because it's on the same price basis as `Open`, `High` and `Low`. A file with only `Adj Close` loads as before, and two spellings of `Close` itself are still refused (#371). **Results-changing** for a strategy whose `extra_symbols` (#569) names such a file: it was skipped with zero trades, and a rotation with one didn't run. Both now run. Shipped strategies declare no `extra_symbols`.
  - **Tests:** `tests/test_parquet_service.py`.
- **Newest-first CSV and Parquet files are no longer backtested backwards.** **Results-changing for `data_provider = "csv"` or `"parquet"`** with files that aren't in date order, which includes Nasdaq.com exports. The loaders kept the file's row order and the engine reads rows in that order, so signals and P&L were computed on reversed prices. Both loaders now sort by date; files already in date order load the same as before.
  - **Size:** the same synthetic AAPL prices, SMA Crossover (20d/50d), 2015 to 2024: +8.05% oldest-first and -0.59% newest-first before, +8.05% for both now.
  - **Tests:** `tests/test_csv_service.py`, `tests/test_parquet_service.py`.
- **Polygon futures refuses start and end dates it can't use** (#589, #590). A direct reader call with a negative or microsecond end returned no bars with no warning, and `start_date=None` was sent to Polygon as the text `None`. A missing or unreadable start, and any numeric date that isn't an unsigned integer of at least 18 digits, now logs a warning and returns `None` with no request sent. `main.py` runs are unchanged.
- **Building the membership masks for `pit:` and `rule:` portfolios no longer walks the whole schedule for every symbol and bar** (#651). `pit_members_on` rebuilt the list of change dates on each call. The masks are the same. With 783 change dates and 5,478 bars, a symbol's lookups go from about 50 ms to 1 ms.
  - **Tests:** `tests/test_point_in_time.py`.
- **A one-strategy run no longer logs a correlation file it didn't write** (#608). With fewer than two strategies that have trades it now logs `Correlation matrix skipped`.
- **`end_date` follows today's date instead of stopping at 2026-12-31** (#822). `config.py` shipped a fixed end date, so from January 2027 an unedited copy would have ended every run there. `python main.py --init` said the end date was today but left the fixed date in place when it edited an existing `config.py`. Both now use today. For a repeatable run, set a fixed date or pass `--end`.
  - **The wizard also** keeps the portfolio name's capitals and offers Parquet.
  - **Tests:** `tests/test_init_wizard.py`, `tests/test_init_wizard_branches.py`.
- **`rule:` universes reuse the span index between runs** (#546). With `universe_span_cache` unset, every run re-read the footer of every corpus file. It now caches next to the corpus and rebuilds when the corpus changes; `False` turns it off. Renaming a corpus file (`BBB` to `BBB-200812`) now rebuilds the index too; `pit:` runs, which already cached, could keep the old name.
- **A rotation holding that can't be sold when the `regime_gate` turns risk-off stays in the equity curve.** **Results-changing** for rotation runs with a `regime_gate` where a held name has no usable Open and no usable Close on the risk-off fill bar (a blank, halted or zero-price bar). The sale is skipped and the position stays held, but the risk-off snapshot recorded an empty book, so the curve left out that holding's value until the next rebalance, or until the end of the run if no later signal sold it. The trade log still closed it at End of Backtest, so `pnl_percent` disagreed with the trades, and Sharpe, drawdown and Calmar used the short curve. Runs where every risk-off sale fills are unchanged. On the blank bar itself the holding still adds 0, as before.
  - **Size:** 5 names at equal weight, one of them blank on the last risk-off fill bar: `pnl_percent` -30.33% before and -10.54% after (the trade log sums to -10.55%), Sharpe -1.599 → -0.252.
  - **Tests:** `tests/test_rotation.py::TestRiskOffSkippedSellStaysOnBook`.

### Internal

- **The name guard also catches short cross-repo references** (#598), such as a repository name followed by `#` and a number.
- **AI tools are told to report the bugs, gaps and wrong docs they run into** (#789). `AGENTS.md` holds the rule and `CLAUDE.md` loads it. They draft an issue and ask the user before posting. Adds bug and feature request forms, and a question in the PR template.
- **AI tools and contributors are no longer told to use `rtk`** (#820). It's a maintainer's own tool that new users don't have, so an AI tool that followed `CLAUDE.md` failed on its first command.

## [1.19.0] — 2026-12-21

Full release notes: [v1.19.0](docs/releases/v1.19.0.md). Covers everything merged since [v1.18.0](docs/releases/v1.18.0.md).

**Results change.** Re-run affected backtests before comparing with older results.

### New (opt-in; existing configs unchanged)

- **Strategies can declare the extra symbols they need** (#570, #569). `register_strategy`, `register_rotation` and `register_target_weight` take an `extra_symbols` keyword, either `{key: symbol}` or a list of symbols. The engine fetches those symbols only for the strategies selected for the run, passes them only to the strategy that declared them, and records them in `config_snapshot.json`. A plugin no longer has to edit `config.py` or change `CONFIG["comparison_tickers"]` at import time. `dependencies` is unchanged.
- **Scheduled point-in-time screener portfolios on the target-weight engine** (#574). Explicit rebalance calendars, sleeve netting, point-in-time membership gating with hold-through or forced exit, and terminal events, all behind keyword arguments that default off. Three config keys default off: `identity_safe_loading` (exact-file loading for parquet, merged and point-in-time resolution), `parquet_delisting_dates` and `parquet_terminal_dates`. With the defaults, results are unchanged; `tests/test_target_weight_default_parity_0a.py` compares 240 seeded runs against the previous engine exactly. Guide: [docs/TARGET_WEIGHT_PORTFOLIOS.md](docs/TARGET_WEIGHT_PORTFOLIOS.md).

### Changes

- **Strategies kept outside this repo load from `custom_strategies/private*` folders and `STRATEGY_PATHS`, not a submodule** (#585, #588; supersedes #586). The repo now has no `.gitmodules`, so `git clone --recurse-submodules` works for everyone, and no tracked file names a private repository.
  - **Folders:** every folder under `custom_strategies/` whose name starts with `private` is gitignored and loaded, and `STRATEGY_PATHS` (environment or `.env`, separated by `os.pathsep`) adds others.
  - **Skipped with a warning:** a file in one of these folders that fails to import, and a folder whose name is not an identifier, is a duplicate, is already an importable package, or is a symlink to one already loaded.
  - **`scripts/private_repos.py`** clones or pulls the repositories listed in a gitignored `private_repos.local`.
  - **`entry_trigger_delta.py --hide-private`** now treats every non-bundled strategy as private.
  - **Docs:** guide in [docs/external_strategies.md](docs/external_strategies.md). `PRIVATE_STRATEGIES.md` and `INTERN_MINING_GUIDE.md`, which documented a private team workflow, are removed.
  - **Migration:** an existing checkout in `custom_strategies/private/` keeps working after you pull. Git's `unable to rmdir` warning is expected; leave the folder in place.

### Fixes

- **CSV and Parquet include the whole end date, for daily and intraday bars** (#562, #565). **Results-changing** for CSV and Parquet runs whose bars on the end date are stamped after midnight UTC. Both readers cut the range at midnight at the start of `end_date`, so intraday runs lost the final day and daily files stamped at 21:00 UTC or New York midnight lost their last bar. A supplied end date now covers its whole UTC calendar date, for padded (`2026-12-02`) and unpadded (`2026-12-2`) spellings, and `end_date: None` leaves the range open (Parquet used to report no data). Yahoo's request uses the same UTC boundary.
  - **Size:** on a four-bar fixture ending 2026-12-02, buy-and-hold went from 0.00% (last bar Dec 1) to 5.00% (last bar Dec 2).
- **Each strategy call gets its own copy of `<key>_raw_df`** (#614, #595). The worker's shared extra-symbol frame was passed to every call, so a plugin that changed it in place changed what later calls received, including the matching `comparison_tickers` dependency frame. Not results-changing for shipped strategies, since none declares `extra_symbols`. `<key>_raw_df` is now documented.
- **The sensitivity sweep no longer replaces thresholds, band widths and negative levels with `sensitivity_sweep_min_val`** (#580). **Results-changing with `sensitivity_sweep_enabled: True`**: the strategies below get different variants, so their trade counts and FRAGILE / Robust verdicts change. Re-run any earlier sweep verdict for them. Runs with the sweep off are unchanged.
  - **Cause:** the floor (default 2) keeps a period off 0, but it was applied to every numeric param, so CMF's `-0.05` became `2.0` in every variant. Only positive ints are floored now.
  - **Every non-base variant took no trades:** Chaikin Money Flow (10d) and (20d/0.05/0.05), Williams %R Oversold Bounce (14d/-80/-50). Only the base variant could be profitable (1 of 6 on daily, hourly and minute bars), so on those bars they always read FRAGILE.
  - **Low side cut off at 2.0:** Bollinger Band Fade (20d/2.0), (20d/2.5) and w/ SPY Trend Filter (20d/2.0), Bollinger Band Squeeze (20d/40d), Bollinger Mean Reversion w/ ATR Stop (20d/2.0/2xATR), Keltner Channel Breakout (20d), ATR Trailing Stop (14/3) and w/ Trend Filter and, on minute bars, 1m BB Squeeze (10/2.0) / 20-period squeeze and 1m BB Squeeze (20/2.0) / 50-period squeeze.
  - **Bollinger Band Breakout (20d)** registered `std_dev` as the int `2`, so it was swept as a period (`2`, `3`). It is now `2.0`, the same strategy with 25 variants instead of 10 (10 instead of 3 on monthly bars).
  - **Periods below the floor:** a positive int base below `sensitivity_sweep_min_val` now keeps its value and is combined with the other params. Before, its variants were raised to the floor and the base came back only as one extra row. Weekly and monthly bars, and longer minute bars, turn short periods into 1 bar, so this also changes RSI Mean Reversion (7/20) on weekly bars, 1m EMA Scalp (5/15/50) on 3-minute and longer bars, 1m RSI Extreme Fade (14/20/80) on 8-minute and longer bars and, on monthly bars, every other shipped signal strategy except Hold The Week (Tue-Fri), Weekend Hold (Fri-Mon), Daily Overnight Hold (weekdays) w/ VIX Filter, OBV Trend (20d MA), SMA 200 Trend Filter (200d) and SMA Crossover (50d/200d).
  - **Strategies outside this repo:** write multipliers and thresholds as floats (`2.0`, not `2`). A positive int is swept as a period.
  - **Run time:** a full sweep of the 38 shipped signal strategies goes from 4,176 to 4,973 variants per portfolio and stop config on daily and hourly bars, from 2,087 to 2,688 on weekly bars and from 417 to 1,070 on monthly bars. On minute bars, with 42 strategies, it goes from 4,576 to 5,473 on 1-minute bars and from 4,347 to 5,228 on 5-minute bars.
- **The parquet dated-file lookup matches only `TICKER-YYYYMM.parquet`** (#581). **Results-changing for `data_provider = "parquet"`** runs that request a bare ticker with no live file next to hyphenated files. The fallback treated every `TICKER-*.parquet` as that ticker's delisted history.
  - **Loaded another security:** `ALL` with only `ALL-B.parquet` (a preferred share) loaded it. The symbol is now skipped as having no file, with the usual "Parquet file not found" warning.
  - **Refused, now loads:** `ALTR-201512.parquet` next to `ALTR-B.parquet` was refused as ambiguous, so `ALTR` dropped out. It now loads `ALTR-201512`.
  - **Warnings:** the "masked delisted history" warning and the ambiguity message no longer list unrelated files.
  - **Unchanged:** an exact file still wins, `BRK-B` still finds `BRK.B`, and several genuine dated securities under one ticker are still refused.
  - **Tests:** `tests/test_parquet_security_identity.py`.
- **Sortino ratio calculation corrected** (#573). `calculate_sortino_ratio` averaged the squared shortfalls over only the bars below the minimum acceptable return, instead of over all bars (bars at or above it count as 0, per Sortino & Price). The downside deviation was too large by sqrt(N / N_below), so Sortino was too low by the same factor. **Results change (PDF tearsheet and text report only):** the Sortino on the PDF KPI tile and in the text report. `main.py`'s terminal output and `overall_portfolio_summary.csv` are unchanged.
  - **Size:** returns +2%, +2%, +2%, −2% at a 0% target: 7.94 → 15.87 (×2.0). With about half the bars below target the old value was about 29% too low (new/old ≈ 1.41).
  - Tests: `tests/test_sortino_downside_deviation.py`.
- **Polygon futures includes the full final UTC date in intraday backtests** (#568). Hourly and minute runs now receive the bars after midnight on the end date, which can change backtest results, including intrabar stop fills. Daily runs using Polygon's midnight-stamped session bars produce the same results. Runs with an unpadded end date (`2026-12-2`) or `end_date: None` got HTTP 400 and no futures data; they now fetch.
- **Futures `vol_parity` / `risk_parity` no longer size at `1 / initial_margin_pct` times their risk budget** (#576). **Results-changing** for margined futures (`margin_mode == INITIAL_MARGIN`) sized with either method, long and short. Both methods return a count sized so one ATR (vol_parity) or the method's stop distance (risk_parity) costs `target_risk_per_trade` of equity at point_value 1. The engine converted that count to contracts the way #238 converts `fixed`'s dollar allocation, `shares * price / margin_required(1)`, which multiplied it by `1 / initial_margin_pct` (10x at the default). They now convert by `point_value`, as the cash-settled `point_value != 1` branch already did. This removes the erroneous multiplier only.
  - **Size:** MES (point value $5, 10% margin), $1M equity, price 5000, ATR 50, 2% target: risk_parity with a 5% stop sized **160** contracts and now sizes **16**; vol_parity sized 400 (800 before the margin clamp) and now sizes 80. Equities, and `fixed`, `kelly`, `risk_pct_capped`, `fixed_contracts`, `fixed_risk` on futures, are unchanged.
  - **What you will see on shipped settings:** those "before" counts are with the heat cap off (`max_portfolio_heat` 1.0, as in the tests). config.py ships 0.10, and at 10x a 2% budget put 20% of equity at the stop, so the heat gate rejected these entries outright: the same example took **no trade** before and takes 16 / 80 contracts now. On default settings the fix mostly shows up as futures trades that now happen, not as smaller ones. Small accounts can now size to **zero** when one contract's risk is over the budget. With no stop (the 3x ATR proxy), $50k, MES at 4000, ATR 80 and 1-tick slippage, one contract risks $1,200 against a $1,000 budget, so it takes no trade, where it took 8 before at either heat setting. The same account with a 5% stop went from 9 to none only with the heat cap off; on shipped settings the heat gate already rejected it.
  - **Limitation, not changed here:** risk_parity sizes from the distance the engine hands it, not the actual fill-to-stop distance. On the long leg that is a signal-bar distance, so a gapped entry or a structural stop can still put more than `target_risk_per_trade` at risk (MES, $1M, 2% target, signal close 5000, 3x ATR stop, next-open fill at 5500: 24 contracts, 650 points of initial risk, $78,000 = 7.8%). Unifying it with the real stop distance is tracked in #577.
  - **Fallback:** when either method cannot size (no usable ATR, or no stop and no ATR) and falls back to fixed allocation, the change preserves the existing fixed-allocation fallback conversion (through margin). `calculate_position_size(..., sizing_info={})` reports whether the risk budget was used. That fallback reads `allocation_per_trade` from CONFIG, so it can still differ from an explicit `fixed` call with another `allocation_pct` (pre-existing).
  - **Tests:** `tests/test_futures_risk_budget_sizing.py` (both legs: percentage, ATR, points and 3xATR-proxy stops; costs; a binding free-margin clamp; a margined future with point_value 1; the fallback). Golden master: `futures_short_non_fixed_method` re-frozen (20 contracts, was 199), new `futures_long_risk_parity` long-leg scenario, and `futures_margin_bound_commission` retuned (`target_risk_per_trade` 0.02) to its same frozen counts. In `test_signal_bar_stop.py` three futures cases were retuned to reach the same branches with the same counts, and `test_both_legs_agree_on_share_count[risk_parity-futures]` now pins long 15 / short 16 exactly: a one-contract split from the sizing distance (the long sizes off the slipped fill, the futures short off the raw open; tracked in #577), which the old 10x counts hid inside a 1% tolerance.
- **The tearsheet's SPY comparison is computed again, over the run's period, on the run's price basis** (#564). "SPY Buy & Hold Return", "Beta vs SPY" and "Alpha vs SPY" in `report.py`'s text report and PDF metrics. **Report-only:** `main.py`'s terminal output, `overall_portfolio_summary.csv` and `llm_verdict.json` are unchanged.
  - **N/A on every engine run since 2026-04-27 (`9c2ea8f`).** The report measures the strategy on the run's `_equity.csv`, which every provider but Norgate stamps in UTC, while the yfinance benchmark is tz-naive. The two indexes shared no dates, so all three lines printed `N/A` with no warning. The SPY chart overlays strip the timezone themselves and were unaffected. The curve is now read on wall-time dates, like the trades and `metrics_v3`.
  - **Same period as the strategy.** The benchmark was downloaded from the first trade's entry, not the curve's first bar (the run's start), so the buy-and-hold window could be months shorter than the strategy's. It now spans the curve, or the trade span when there is no curve.
  - **Each point is priced at the end of its bar**, looked up on SPY's own dates, so each benchmark return spans the same interval as the strategy return it is paired with. A daily bar takes SPY's close on its date; a weekend or holiday date takes the last close before it. A longer bar is priced at the close the engine marks the curve at, the end of its period, which depends on how its stamp is dated:
    - yfinance and Polygon stamp a weekly, monthly or several-day bar at the start of its period (yfinance: Monday or the 1st; Polygon: Sunday, the 1st, an aggregate's first day), so such a bar takes SPY's last close of its week or month, or of its last session.
    - For any other provider (CSV, parquet, merged, Norgate, or no snapshot) the stamps decide. At least 80% of the stamps must agree. Weekly stamps on Mondays and monthly stamps on the 1st to the 7th are read as the period's start. Weekly stamps on Thursdays to Saturdays (pandas `resample("W-FRI")`) and monthly stamps on the 25th or later (`resample("ME")`) are read as its end, and priced at the stamp. Anything else is priced at the stamp with a WARNING, such as a Sunday (Polygon's week start, but the week end of pandas' default `resample("W")`) or a Tuesday (a week's first trading day after a Monday holiday, but the week end of `resample("W-TUE")`).
    - Bars of several periods are counted. The median number of SPY sessions between stamps tells daily bars (1), bars of 2 to 4 sessions (Polygon's `timeframe_multiplier` on `"D"`) and weekly bars (about 5 a week) apart, and gives the number of weeks. Bars 20 days or more apart are weekly when at least 80% of the gaps are whole weeks (Polygon's 3- and 4-week aggregates), since 4 weeks and a month both span about 20 sessions; otherwise they are monthly, counted by their calendar spacing.
    - The last bar is capped at the earlier of the run's `end_date` and the day the run was made, read from its folder's timestamp. config.py ships a future `end_date`, and a weekly or monthly run's last bar is marked where its data stops. The cap never moves a daily bar, or a bar stamped at its period's start, before its own stamp, so a daily report doesn't depend on the time zone it is made in. A weekly or monthly bar priced at its stamp can be moved before it: pandas labels a week whose data stops on Wednesday with the coming Friday.
    - A bar is left out when SPY's data stops before it. A bar stamped at its period's start needs a SPY close on or after its stamp. Any other bar needs every NYSE session up to the day its data reached (its stamp, or the capped day), so a bar dated on a weekend or holiday just after SPY's last close is kept, at that close. When the curve's last bar is left out, a WARNING says where the SPY figures stop.
  - **On the run's price basis.** `download_benchmark_data` requested `auto_adjust=False, back_adjust=True`, which with yfinance 0.2.65 returns the price-only close (no dividends) and no `Adj Close`, for every run. `report.py` now reads `data_provider` and `price_adjustment` from the run's `config_snapshot.json` and classifies them with `helpers.target_weight_runner.price_basis`: a total-return run (Norgate, Yahoo) is compared with SPY's total return (`auto_adjust=True`); a price-only run (Polygon, whose `adjusted=true` bars are split-only, or a `price_adjustment` other than `"total_return"` on a provider that reads it) with SPY's split-adjusted price without dividends (`auto_adjust=False`, `Close`). A CSV, parquet or merged run is as supplied whatever `price_adjustment` says, since those providers never read it, and is compared on total return. A Yahoo intraday run (H/MIN) is price-only: Yahoo sends no adjusted close for intraday bars, so yfinance's `auto_adjust=True` leaves their dividends out (SPY 2025-06-02: last hourly close 592.62, raw daily close 592.71, adjusted 583.04). The line names the basis (`SPY Buy & Hold Return (period, total return)` / `(period, price only, no dividends)`). A price-only run, an as-supplied run and a report with no readable snapshot (basis unknown, total return) each print a WARNING, in the console and under the block. A tz-aware download is normalised to tz-naive dates.
  - **Intraday curves** (H/MIN runs, told apart by their bar spacing; these lines were `N/A`) are compared at each session's New York close: 16:00, or 13:00 on an NYSE early-close day (from `exchange_calendars`' XNYS schedule). UTC stamps are read in New York time and the curve is taken at its last bar that opens before the close, since bars are stamped at their open and the engine marks them at their close: the 15:00 bar for hourly bars, Yahoo's 15:30 half-hour bar, the 15:55 bar for 5-minute bars. Extended-hours bars and the evening bars of a 23-hour futures session, which share the UTC day, are never taken as its close. Only sessions SPY traded are used: a futures curve that also closes on an exchange holiday has its return across it paired with SPY's. Beta and alpha are annualised on 252 sessions a year, not on the run's bars per year. Other metrics are unchanged.
  - **Missing benchmark data is reported.** When SPY's data starts or ends more than 3 sessions inside the curve, a WARNING names the window it actually covers, and the figures cover the overlap. When there is no SPY data, or fewer than two of its closes line up with the curve, a WARNING says so instead of a bare `N/A`.
  - **Size:** AAPL/MSFT/NVDA, Yahoo (total return), 2015–2024, SMA Crossover (20d/50d): `N/A` / `N/A` / `N/A` → SPY **+239.57%** (the same as the terminal's `vs. SPY` of −115.06 pp on a +124.51% strategy, since both are total return on a Yahoo run), beta 0.26, alpha **+1.36%**/yr. Fixing only the timezone would have shown +185.29% and +1.88%/yr (dividends dropped). On SMA Crossover (50d/200d) the alpha is 10.57%/yr, not 11.62%. The same names on weekly bars: SPY **+241.54%**, equal to the terminal's `SPY B&H`, beta 0.23. The same Yahoo prices as Friday-stamped weekly CSVs (pandas `resample("W-FRI")`) on the CSV provider: SPY **+244.75%**, again equal to the terminal's, beta 0.23. The terminal's `vs. SPY` is computed from SPY fetched through the run's own provider, so on a Polygon run it is price-only too, and the report now compares on that basis as well.
  - Tests: `tests/test_report_benchmark_comparison.py`.
- **Polygon errors no longer write the API key to the logs** (#578). `requests` and `urllib3` put the request URL, `apiKey=...` included, in their error text. One helper, `redact_api_key` in `helpers/redaction.py`, now replaces the key's value with `***` and keeps the host, path, status and other parameters. Only log text changes. Fetched data and results are the same.
  - **Lines that printed the key:** the futures reader's `Polygon futures HTTP error for ...` (the 429 in the #575 reproduction); urllib3's `Retrying (...) after connection broken by ...` and `Failed to parse headers (url=...)` warnings, which `main.py` writes to the run log; the `index ... failed` warnings of `scripts/build_merged_dataset.py`; and, with DEBUG logging on, urllib3's request and retry lines and the Polygon delisting-date lookup's error line. A logging filter masks urllib3's lines. `services/polygon_service.py` installs it on import, and so do `helpers/survivorship.py` and `scripts/fetch_fx_minute.py`, which call Polygon without `services`.
  - The equity reader's three HTTP-error lines and the split-history warning already masked the key (#437, #556). They now use the same helper.
  - A key that appears in a log you have shared should be treated as exposed and rotated.
  - Tests: `tests/test_api_key_redaction_578.py`.

### Internal

- Discord alerts for pull request and issue activity (#571), triggered on `pull_request` rather than `pull_request_target` (#593).

### Verification

- **Full suite, local** (macOS, Python 3.12, CI's test command) on the release branch: **5,555 passed, 9 skipped, 16 deselected, 11 expected failures**, 0 failed.
- `python main.py --version` prints `july-backtester 1.19.0`.

## [1.18.0] — 2026-12-06

Full release notes: [v1.18.0](docs/releases/v1.18.0.md). Covers everything merged since [v1.17.0](docs/releases/v1.17.0.md).

**Results change.** Re-run affected backtests before comparing with older results.

### Results-changing

- **Risk-based sizing no longer puts more than the budget at risk when entries slip** (#550/#551). `fixed_risk` and `risk_pct_capped` size so that a stop-out loses `risk_per_trade` / `risk_pct_per_trade` of equity, but the stop distance they sized against was measured from the raw bar price while the trade filled at the slippage-adjusted price. Every short (futures and equities, both methods) and long `risk_pct_capped` with `percentage`, `atr` or `signal_bar` stops (and, on futures, `points` and `trailing_atr`) therefore risked more than configured: +5% on a 1-tick future, +20% on a 1%-slippage equity short. The distance is now measured from the slipped fill the trade records, on both sides, through the same stop resolver that sets the position's stop. **Stop levels do not move.** Runs with slippage > 0 (the futures default is one tick) using these methods mostly size **smaller**, but sizes **can change in either direction**: a long `risk_pct_capped` entry with an `atr` stop sizes **larger** when the next open is closer to the stop than the bare ATR multiple (signal close $100, ATR stop $94, open $98, 0.5% slippage: 166.67 → 222.72 shares, $748 → $1,000 at risk, the configured budget). `fixed_risk` longs and zero-slippage runs are unchanged, except for the `atr` case below. Sizing is from the slipped fill to the resolved stop, before volume market impact (see below).
  - **Long `risk_pct_capped` with an `atr` stop also changes at zero slippage** under `execution_time="open"`. It sized against the bare ATR multiple, but the level hangs off the signal-bar close, so whenever the next open gapped away from that close the real distance was different: a 2-point gap up put $1,333 at risk against a $1,000 budget (+33%). It now uses the same resolver as `fixed_risk`. Under `execution_time="close"` the signal close is the fill price, so nothing changes there. One more consequence: under `gap_below_stop_on_entry: "ignore"` or `"exit_at_open"`, a long `risk_pct_capped` entry whose fill is already through its `atr` stop now takes no trade, as `fixed_risk` always has. It used to be sized off the bare ATR multiple. Which entries are taken is otherwise unchanged: on the short side a stop at or below the raw open still gives no distance, even when the slipped fill is below it.
  - **Short `InitialRisk` / `RMultiple`** are on the same fill basis: a short's initial risk is now `stop − fill`, not `stop − raw open`, for every sizing method. Long trades were already on this basis.
  - **`risk_parity` sizing is unchanged** on both legs, so its long and short legs still match (unifying its distance basis is #381-D). Only its short `InitialRisk` moves, as above.
  - **The portfolio-heat check** sees the risk the position is sized to: `risk_pct_capped` (both legs) now divides its stop fraction by the fill rather than the raw price (futures shorts and longs already used the fill). `max_portfolio_heat == risk_pct_per_trade` is no longer a systematic zero-trade cliff, but it still leaves no headroom: float rounding decides admission, and the validator still warns.
  - **Volume market impact is not budgeted.** The size is decided before `volume_impact_coeff` moves the fill, so with impact enabled the realised risk can exceed the budget by the impact amount. This is documented in `config.py`.
  - Golden master: three scenarios re-blessed after review: `risk_pct_capped_equity_uncapped` (Shares 19.80198 → 19.792084), `equity_short_non_fixed_method` and `futures_short_non_fixed_method` (`InitialRisk` / `RMultiple` only). The other 23 of the 26 scenarios are unchanged.
- **Exits later in the bar no longer fund that bar's opening entries** (`execution_time="open"`, #495/#553). Every entry fills at the bar's Open, but the exit loop runs first, and its stop-loss, margin-call and close-priced exits credited their proceeds to cash before the entries were sized. An opening order could therefore spend money that only arrived later in the bar: a fully invested book stopped out intrabar still bought 1,900 shares at that bar's open with $0 of cash. Now the entry clamps (equity cash, equity-short collateral, futures free margin) see the lower of the post-exit and the at-open buying power. A gain from a later-in-bar exit is withheld until the next bar; a later-in-bar loss still binds. The same applies to a position opened at this open and stopped on its own fill bar. A position closed later in the bar was still held at the open, so it now keeps counting toward `max_portfolio_heat` for that bar's entries. Exits whose order was known before the open and that fill at it (strategy exit or cover, at-open PIT exit, `next_open` time stop) fund same-bar entries as before. That includes a strategy exit or cover signalled on the prior bar that the engine logs as a stop because the same bar also traded through the stop: its market-on-open order was already in. Only what that order would have paid at the Open, after its slippage and market impact, is released; any better fill the engine books (a `level` gap fill, an armed trail, a short margin call at the Close) is withheld. A pending partial scale-out (−1 < signal < 0) is not treated that way, and the fill ordering for both cases is #554. A stop that gaps and fills at the open, with no strategy exit pending, does not fund same-bar entries, because whether it fills is unknown when the opening orders go in. `execution_time="close"` runs are unchanged. **Results change** for `"open"` runs whose stops, margin calls or close-priced exits share a bar with new entries. The effect is path-dependent: on five synthetic 20-symbol books (5% stop, 10–20% allocation), CAGR moved by −3.7 to +2.9 pp/yr. Golden master unchanged: none of its 26 scenarios sizes an entry on a bar with a later-in-bar exit.
- **Cash-clamped entries are rounded to whole units** (#507/#536). The equity long cash clamp (the pre-clamp and the `cash_full` re-clamp) and the equity-short clamp sized to `cash / price` with no rounding, so `fixed_risk`, which floors to whole shares in the sizer, got fractional shares on clamped entries and drained cash to exactly 0, refusing every later candidate on that bar. The clamp now floors to whole units when the instrument is `integer_units` or the method is `fixed_risk`, then steps down one unit until the cost fits; a clamp that floors to 0 is refused as `cash`. When cash has clamped a whole-unit entry and `max_pct_adv` then cuts it further, the ADV-capped size is floored as well, and 0 units is refused as `adv`. **Results change** for cash-clamped `fixed_risk` and `integer_units` entries (long and equity short): sizes become whole, and leftover cash can fund a cheaper later candidate on the same bar, so trade counts can rise. Other sizing methods and the futures paths are unchanged. Golden master unchanged.
- **`fixed_risk` rounds down to whole as-traded shares, not whole split-adjusted ones** (#509/#556). **Results change** for `fixed_risk` runs (both legs), and for equities with an `integer_units` override under any method, that hold names with splits after the trade date.
  - **The bug:** the engine prices every bar on the split-adjusted series, so a name that later reverse-splits 900:1 (1:10, 1:10, 1:9) shows a $27,000 bar on a day it traded at $30. A 5% cap of $100,000 gave `floor(5,000 / 27,000) = 0` and the entry was refused, though it would have bought 166 shares. Whether a trade happened therefore depended on corporate actions after the trade date. That's look-ahead in trade selection, and it fell mostly on names that later lost value.
  - **The fix:** with the symbol's split history, the floor and the whole-unit cash clamp and step-down (#507/#536) round to whole as-traded shares, using the split factor as of the **fill** bar, so a split between the signal and the fill is handled. The integer-unit floor (#530) for equities does the same, as do an integer-unit partial scale-out (rounded on the as-traded scale on its own fill day: the entry's, carried across any split during the hold) and the 0.001-share minimum. Futures are unchanged. In the example, the entry fills 166 as-traded shares (0.1844 adjusted).
  - **Where the split history comes from:**
    - **Parquet runs:** the corpus `_splits.json`. A security in `known` is used for every fill; one in `known_since_coverage` only for fills on or after `coverage_start`. Either is used only from its `verified_from` day when the file gives one, because the writer's check starts there. A security's events are used only when its parquet's **split stamp** matches its whole event list: the latest ex-date and ratio, the number of events, the product of all ratios, and a signature of every (ex-date, ratio). The stamp describes the splits the file's bars are adjusted for, and the data repo writes it into the file's metadata (`july.split_basis`). An earlier split listed, revised or moved after the bars were stamped also falls back. If the file and the parquets come from different builds (a partial sync, a weekend build and the next morning's), a security that split in between would be off by the full split ratio. The stamp travels with the bars, so it shows exactly which files disagree. Each of those falls back with a warning to the adjusted floor (unless a `raw_low` / `Low_raw` print gives its scale), and its refusals are counted as `zero_size_adjusted_scale`; the rest are used. A security verified never to have split carries an explicit "no split" stamp. A file with no stamp has an unknown basis and falls back too, so a corpus that hasn't been stamped yet gets no split history at all.
    - **Polygon runs** (`price_adjustment: "total_return"`): Polygon's split reference per symbol, cached with the price cache's 24h TTL, for fills from 2003-09-10. The list stops at the day the symbol's adjusted prices were fetched, which for a cache hit is when the cache was written. A price cache written before a split executed isn't re-based for it, so that split is left out too. A split list cached on an earlier day than the prices is fetched again. A split Polygon repeats counts once. Two different ratios on one executed day make that symbol's history unknown, and it keeps the adjusted floor; a conflict on a split not yet in the prices doesn't count.
    - It's fetched only when a whole-unit rule applies: `fixed_risk` runs (every symbol), or an `integer_units` override on an equity (only the overridden symbols). Never when a bar spans several sessions (weekly, monthly, daily with a `timeframe_multiplier` above 1, or intraday bars longer than 8 hours).
  - **A strategy's `raw_low` / `Low_raw`** is the exact as-traded ratio, dividends included, so it's used when present. A price frame's `Low_raw` column is read at the fill bar when that bar has one, so a split on the fill day is included even without a history. Otherwise the signal bar's print is used: the strategy's `raw_low`, which is a signal-bar value, or the column. A disagreement with the split history that no dividend factor explains is counted as `split_factor_conflict`.
  - **Without a split history** the adjusted floor is unchanged. A refusal it causes is now counted as `zero_size_adjusted_scale` in the run's sizing diagnostics.
  - **What doesn't change:** futures, and equities overridden onto `initial_margin` (they size through the margin branch); weekly, monthly, multi-day (`timeframe_multiplier` above 1 on daily bars) and long intraday (over 8 hours) runs: a bar spans several sessions, so a split inside it has no single as-of-fill factor; names with no later splits (unless the strategy supplies `raw_low` / `Low_raw`, whose exact print also carries the dividend adjustment, so a long-held dividend payer can size a share or so differently), and every other run (non-`fixed_risk`, with no equity `integer_units` override). Split days are exchange (New York) dates: an intraday fill is compared in New York time. Golden master unchanged.
  - Polygon's split reference also lists announced splits; those not executed by the exchange date (New York) are dropped on every read. `zero_size_adjusted_scale` (for the sizer's floor, the cash clamp's and the integer-unit floor's) is counted only where a split source was consulted for an equity, not for futures or already-as-traded data.
- **PIT corpus renames honour the old ticker's tenure** (#523/#524). `_renames.json` was read as an undated `{old: new}` map, and a bare-ticker file was trusted for any date, so a recycled ticker swapped in the wrong company: Bed Bath & Beyond's BBBY spells traded NXH (Beyond Inc.), NQ100's 2013–2015 VIP (VimpelCom) traded Greenidge, and the S&P's 2022–2025 PARA (Paramount Global) traded the company that renamed BNZI to PARA in 2026. A rename now applies only from its `old_since` date, a chain follows a later hop only for the same holder, and a bare file that a dated rename created is not used more than the resolution lag before that rename. A malformed `old_since` is refused rather than treated as unbounded. Two overrides: BBBY 2004-01-01..2023-09-29 → `BBBYQ-202309`, and PARA 2022-02-16..2025-08-08 → `PSKY` (followed to `SKYD`). Entries with no `old_since` (a `_renames.json` from before data-repo#60) resolve as before, with one warning per load. **Results change** for PIT rosters holding BBBY or PARA in those spells (the overrides), and VIP in 2013–2015 (now VEON) once the corpus's `_renames.json` carries `old_since` dates (data-repo#61/#62).
- **`I:VIX` on the parquet provider loads the CBOE index, not VIX the stock** (#521/#522). An `I:` / `$I:` / `^` request with no file under its literal spelling fell back to the bare file, and in the Norgate corpus `VIX.parquet` is VIX the stock (from 2018, closes around 150), not the index (`$VIX.parquet`). `config.py`'s default `I:VIX` dependency hit this on every parquet run, with no warning, and `I:TNX` likewise loaded an unrelated equity. `main.py` also stripped the `I:` prefix before the parquet reader saw it; parquet dependency symbols are now passed unchanged. Such a request now tries `$<CANONICAL>` (`^GSPC` → `$SPX`) after its literal spelling. The bare file is used only with the new `parquet_bare_index_files: True` (default `False`), for a folder that stores indices under bare names; otherwise the symbol gets no data and a warning naming the spellings tried. **Results change** for VIX-dependent parquet runs: before 2018 the dependency was empty, so gates failed closed, and from 2018 on, levels around 150 tripped any "VIX > 25" rule. `I:TNX` now gets no data on the Norgate corpus, which has no `$TNX`. Bare (`VIX`) and literal `$VIX` requests, a literal `I_VIX.parquet` file, and other providers are unchanged.
- **Delisting exits record MAE and MFE** (#560, an outside contribution). With `include_delisted: True`, `_close_delisted` logged `MAE_pct` and `MFE_pct` as 0.0. Both are now computed over the held bars plus the exit fill, as on the other exits, for longs and shorts; under `delisting_price_assumption: "zero"` a long's MAE is −100%. **Results change** for the MAE/MFE fields of delisting trades only: the trade log and analyzer CSVs, `ml_features.parquet`, and the classic PDF's MAE/MFE scatter and its "Average MAE for Losses" / "Average MFE for Wins" lines. P&L, equity and sizing are unchanged.

### New (opt-in; existing configs unchanged)

- **`signal_column` stop: a strategy-supplied stop level** (#548/#549). `{"type": "signal_column", "column": "StopPrice"}` reads the level from a column the strategy returns next to `Signal` (through `signal_aux`; a price-frame column of that name is the fallback), on the entry signal bar only, so the stop does not move. It goes through the same resolver that sets the position's stop, so `fixed_risk` and `risk_pct_capped` size from it as they do for `signal_bar_low`. The level must be finite, positive and on the protective side of the signal bar's Close (below for a long, above for a short). Otherwise the entry takes no trade under every sizing method, is counted as `no_signal_column_stop` in the sizing diagnostics, and logs a one-time warning per symbol. It is a structural stop, so `gap_below_stop_on_entry` decides when the next open gaps through it. Exit reasons are `Stop Loss (signal_column)` and `Stop Loss (gap, signal_column)`. No price-scale adjustment is applied: a level computed from the frame the strategy receives is on the engine's scale, and a level built from raw prices must be converted by the strategy. A missing or blank `column` is a startup error, and `validate_config` now warns on an unknown stop type. Existing stop types are unchanged.
- **Rotation idle cash earns a return** (#516/#518). Two mutually exclusive `rotation` keys: `cash_rate_annual`, a fixed annual rate compounded per trading day as `(1 + annual) ** (1/252) - 1` and credited once per session; and `cash_sweep_symbol`, under which idle cash follows the close-to-close return of an instrument supplied in `data` (it is removed from the tradeable universe and the calendar). Interest accrues into cash before each execution day's fills and shows in the daily equity curve. It is not trade `Profit`; the total is reported as `cash_interest_total`, with `cash_yield_mode`. With either key on, a run that never trades returns its cash-only result instead of `None`. A sweep loss on cash spent inside a price gap can leave cash negative; it is kept, and reported as `cash_shortfall_max` / `cash_shortfall_first_date`. Setting both keys, a non-numeric or ≤ −1 rate, or a sweep symbol absent from `data` raises `ValueError`. Defaults are byte-for-byte unchanged.
- **Rotation rebalance schedules** (`rotation.rebalance_schedule`, #491). `None` (default) keeps the every-`rebalance_days` stride, unchanged. `"month_end"` and `"quarter_end"` use the last trading day of each month or quarter; a list of dates is snapped to the last trading day on or before each. Fills still land on the next bar's Open. A malformed schedule raises `ValueError`, and a schedule with no executable signal warns and returns `None`. Also new, `rotation.gate_cadence`: `None` (default, the gate runs on signal dates only) or `"daily"` (the gate runs every bar and acts on a state change: off liquidates at the next Open, back on ranks that bar and re-forms at the next Open). Under `"daily"`, a raising gate logs one warning per run and is counted in `gate_exception_count`.
- **As-of split-unadjusted basis for `universe_min_price`** (`universe_price_basis`, #508/#538). `"adjusted"` (default) is unchanged and still logs the #474 look-ahead warning with a positive threshold. `"split_unadjusted"` screens the adjusted close of the last bar on or before the date, multiplied by the ratios of splits executed after that bar, read from the corpus's `_splits.json` (keyed by security ID). It reverses splits only; dividend adjustment stays in the price. With a positive threshold, a missing `_splits.json` raises `FileNotFoundError` and a malformed one raises `ValueError` (split dates must be strict `YYYY-MM-DD`). A security outside a present `known` list falls back to its adjusted close, with a warning. Dollar volume and `universe_top_n` ranking are unchanged. The resolved basis is recorded in `config_snapshot.json` under `_resolved_defaults`.

### Fixes

- **`cash_full` instruments with a `point_value` other than 1 are supported** (#525, #528/#530). 1.17.0 refused them with `ValueError` (#510). Long exits now credit `market_value()` and book P&L × `point_value` on every exit path, and the long cash pre-clamp divides buying power by `margin_required` for one unit rather than by the raw quote. Shorts budget and reserve collateral, store the notional that drives borrow cost and `ProfitPct`, and measure per-bar risk with the multiplier. `point_value == 1` is byte-identical (golden master unchanged). `resolve_instrument` now raises `ValueError` for a `point_value` that is not a finite number above 0 (negative, zero, NaN, ±inf, a bool or a string). A `cash_full` short on an `integer_units` instrument is now floored to whole units after the cash clamp and ADV cap, as the long leg is. **Results change** only for those `integer_units` shorts, which came out fractional.
- **Tearsheet headline Net P&L and CAGR come from the equity curve** (#519/#520). The headline (Net P&L, Total Return, CAGR and what derives from them: Calmar, after-tax CAGR, Return/DD, Recovery Factor, Serenity, and the classic cover and executive-summary tiles) was `initial_equity + sum(Profit)`, while drawdown, Sharpe and the charts used the run's equity curve. Equity changes outside the trade log (rotation cash interest from #518, fees or borrow booked to cash, end-of-run marking, open MTM on a realised-only log) made the two disagree. With a usable curve the headline is now the curve's last value minus the resolved starting capital, and the part not in the trade log is shown: `Equity Change Not in Trade Log` in the text report, `from Trades` / `Not in Trade Log` rows in the v3 Performance block, and a subtitle on the Net P&L tile. The cover and v3 header period follow the curve's dates. Gross P&L, win rate, profit factor, expectancy and Monte Carlo stay trade-based. The headline falls back to the trade log, with a warning, when the curve's first point is more than 25% from the report's capital, when it has fewer than two valid points, or when it ends before the last exit. Without a curve nothing changes. Report only: engine results are unchanged.
- **A broken rotation `regime_gate` is visible in the result** (#533/#537). With a `regime_gate` supplied, the result carries `regime_gate_errors`: gate evaluations on which the gate raised or returned a missing scalar (NaN, `pd.NA`, `None`, `NaT`) or a non-scalar (a Series, an array, a list). Each logs one warning. Under `rotation.gate_cadence="daily"` (#491) every evaluated bar is counted, and only the first unusable return and the first exception are logged. Verdicts are unchanged: the gate still decides by `bool()` and fails open on an exception, and ints and other scalars are verdicts, not errors (`0` still closes). Trades and equity curves are byte-identical to before. A gated run with no trades still returns `None`, but now logs its gate counters (`regime_gate_errors` and/or the `entry_gate_*` keys) once at WARNING, attached to the record as `rotation_gate_counters`. With idle cash earning a return (`rotation.cash_rate_annual` / `cash_sweep_symbol`, #516) a no-trade run returns its cash-only result instead, and the counters are in that result.
- **The PIT resolution error suggests a start date** (#476). `PitResolutionError` names the last failing date in the run's window and the next index change after it, and points to `CLAUDE.md`'s list of known gaps. Resolution is unchanged: the run still aborts. README and `CLAUDE.md` record the measured ranges: `pit:sp500` resolves from the default 2004-01-01 start, and `pit:nq100` aborts for starts before 2014-06-28 (LMCK, DISCK) and for starts 2016-04-26..2016-06-09 (LMCA/LMCK).

### Known open issues (deferred to v1.19.0)

- #554: a pending strategy exit at the open is booked as a same-bar stop (pre-existing).
- #555: equity buying power ignores cash posted as futures margin in mixed books (pre-existing).
- #557: per-share commission is charged on adjusted shares.
- #558: the price cache key ignores `price_adjustment`.
- #561: tighten the delisting MAE/MFE tests (follow-ups from the #560 review).

### Internal

- The #494 infinite-Open test fixtures are built as float, so they run on pandas 3 (#527/#529). This fixes the 2 local failures noted in the 1.17.0 verification.
- Discord release notice (#543/#544): Markdown tables in the release body are posted as bullets, since Discord embeds don't render tables; `workflow_dispatch` takes an optional `tag` to re-post a published release; and the Discord message id is written to the job summary. The docs guard for documented `scripts/` paths now matches nested paths such as `.github/scripts/`.

### Verification

Release branch `release/v1.18.0`, based on `main` at `12c8fb21`:

- **Full suite, local** (macOS, Python 3.12, pandas 2.2.3, serial): **5,096 passed, 9 skipped, 9 deselected, 11 expected failures**, 0 failed. The two pandas-3 fixture failures noted for 1.17.0 are fixed (#529).
- `python main.py --version` prints `july-backtester 1.18.0`.

## [1.17.0] — 2026-11-30

Full release notes: [v1.17.0](docs/releases/v1.17.0.md). Covers everything merged since [v1.16.0](docs/releases/v1.16.0.md).

**Results change.** Re-run affected backtests before comparing with older results.

### Results-changing defaults

- **`rule:` universes no longer apply a $5 price screen by default** (`universe_min_price` 5.0 → 0.0, #474/#475). The screen ran on retrospectively adjusted closes, which is look-ahead: it dropped names that later split and kept names that later reverse-split. A positive threshold still works and logs a look-ahead warning once per threshold; an invalid threshold (negative, NaN/inf, bool, non-numeric) now raises up front, and numpy numbers are accepted. A `rule:` run made before 1.17.0 with the key unset used $5. Set `universe_min_price: 5.0` to reproduce it. `config_snapshot.json` now records the rule-universe defaults a run resolved to under `_resolved_defaults`, so a later default change stays traceable. An as-of price screen is #508.
- **Opening entries are sized from open-marked equity** (`execution_time="open"`, #490/#494). Entries that fill at a bar's Open are now sized, and heat-checked, from equity marked at that bar's Open. Held positions use the bar's Open, or the prior Close when the bar or its Open is missing (for equities, a zero or negative Open counts as missing). Previously the held book was marked at the same bar's Close, which is not known when an opening order is placed. Share counts change only for entries made while other positions are held. Entries from an all-cash book, and `execution_time="close"` runs, are unchanged. On 10 large-cap US equities, daily 2010–2026, `"close"` runs were byte-identical. `"open"` runs moved CAGR by −0.0003 to −0.17 pp/yr and MaxDD by −0.12 to +0.46 pp. The recorded equity curve was already post-trade and close-marked (#438); it moves only through the changed share counts.
- **Same-bar re-entry at the open after an intrabar exit is refused** under `execution_time="open"` (#483, #401 follow-up).
- **An entry whose fill is already through its structural stop (`atr`, `signal_bar`) is skipped** by default (`gap_below_stop_on_entry: "skip"`, #499/#502). Previously a `signal_bar` entry was taken with no stop and an `atr` entry stopped out on the fill bar. Set `"ignore"` to reproduce older runs.

### Label changes (fills, P&L and trade counts unchanged)

- **Gap-through stop fills are labelled with their stop type** (#499/#502, #511/#512). A stop that fills worse than its level reads `Stop Loss (gap, <type>)`, e.g. `Stop Loss (gap, atr)`. A `signal_bar_low` stop raised by its ATR trail reads `Stop Loss (signal_bar_low trail)` at the level and `Stop Loss (gap, signal_bar_low trail)` gapped. In 1.16.0 a gapped fill carried the same `ExitReason` as a fill at the level, so code that groups or filters by exact reason strings needs updating: match the prefix `Stop Loss (gap, ` or use `is_gap_stop_reason`.

### New (opt-in; existing configs unchanged)

- **Target-weight multi-asset portfolio mode** (`portfolio_strategy`, #487/#489). A separate engine for fully funded multi-asset baskets, run through the normal `main.py` / `report.py` flow. Prior-close target weights execute at the next open with a signed-exposure band, a cash sleeve, per-symbol bps costs and no borrowing or shorting. Settlement is modelled (`settled_only`, `gfv_aware` for the Reg T cash-account rule, and `immediate`), and every run reports all three. Strategies register with `register_target_weight`; `report.py` renders a NAV-based tearsheet. Ships the `vix_evrp_sgov` plugin. Per-symbol strategies never reach this path, and their behaviour is unchanged.
- **Rotation `entry_gate`** (#515/#517). `run_rotation(..., entry_gate=...)`, or `register_rotation(entry_gate=...)`, takes a callable with the `regime_gate` contract. When it returns `False` on a rebalance, sells run as normal and held names keep the target weights they would have had un-gated, so withheld slots stay in cash rather than being re-spread. No new names are bought and drift top-ups are blocked; over-weight trims still run. `regime_gate=False` still liquidates and takes precedence. Only a real bool is a verdict: a non-bool or raising gate logs a warning, fails open and is counted in `entry_gate_errors`. With a gate supplied the result also carries `entry_gate_closed_rebalances` and `entry_gate_blocked_entries`. `entry_gate=None` is byte-for-byte unchanged, result keys included.
- **`fixed_risk` sizing, a `signal_bar_low` stop and a session-count `time_stop`** (#501/#503). `signal_bar_low` is the raw low minus an offset, rounded to cents, with an optional ATR trail. A cash-clamped `fixed_risk` entry can still come out fractional until #507 is fixed.
- **`entry_priority: "score"` and per-bar entry limits** (`max_new_positions_per_bar`, `max_new_risk_per_bar`), plus an optional entry-candidate log and shadow returns for skipped candidates (#500/#504). The default ordering is unchanged. Once cash or the caps bind, the score decides which trades are taken, not just their order.
- **New sizing condition `sbl_adjusted_fallback`** (#511/#512). Each `signal_bar_low` entry whose stop came from the adjusted Low (no `raw_low` in `signal_aux` and no `Low_raw` / `raw_low` column) is counted in `sizing_diagnostics` and in the run's "Position sizing" report. The once-per-symbol warning stays, and stop levels are unchanged. Only entries whose level took effect are counted: under `gap_below_stop_on_entry: "ignore"`, an entry whose level was discarded is not counted (#513/#514).

### Fixes

- **A cash-clamped long entry is priced with the instrument's own costs** (#496/#510). The clamp and its #488 step-down used `shares * price + shares * commission_per_share`, while the fill debits `margin_required()` + `commission()`. A per-symbol `commission_value` override therefore sized the clamp off the global commission and debited a different cost from the commission the trade log booked. Every candidate size is now priced through the same helpers. Default equities are bit-identical (golden master unchanged). **Results change** only for cash-clamped entries on symbols with a commission override. An `integer_units` instrument stays whole after the clamp and steps down one unit at a time.
- **A `cash_full` instrument with `point_value` other than 1 now raises `ValueError`** (#510). The entry debited `notional × point_value` but every `cash_full` long exit credited `shares × price`, so each round trip leaked cash. Equities (1.0) and futures (`initial_margin`) are unaffected. A config that set a multiplier on a cash-funded instrument now stops at startup; use `point_value: 1.0`, or an `initial_margin` (futures) instrument for a multiplier.
- **`report.py` no longer silently assumes $50,000 of capital** for a trades CSV with no `config_snapshot.json` (#505/#506). A trade log from a $1M backtest used to report roughly double its true CAGR, with no warning. Capital now resolves as `--equity` > `config_snapshot.json` > `wfa_inputs.json` > the companion `<stem>_equity.csv` (only when its change reconciles with the trades' total Profit and its first point is at least $1,000) > the default, the last with a WARNING. The walk-forward checks the curve against the run's own saved capital, independently of `--equity`. Runs with a snapshot or `--equity` are unchanged.
- **Rotation handles nullable missing quotes** (#532, merged with #517). A `pd.NA` or `None` Open or Close (nullable `Float64` / `object` columns) behaves exactly like a float NaN instead of raising `TypeError`.
- PIT rosters: dashed share-class spellings (`BRK-B`) resolve to the corpus's dotted files (#485/#486); ATGE's 2009–2012 S&P tenure resolves to DeVry (`DV-201705`, #498).
- The tearsheet's walk-forward reuses `main.py`'s inputs, so it matches the terminal verdict (#477/#478).
- `report.py` writes tearsheets to `detailed_reports/<Portfolio>/<Strategy>/`, mirroring `analyzer_csvs/<Portfolio>/`, in both `--all` and single-file mode. A strategy name shared by two portfolios of one run no longer overwrites the first portfolio's PDF/Markdown (#479/#480). Explicit `--output-dir` (single-file mode only; `--all` now warns that it ignores it) and CSVs outside `analyzer_csvs/<Portfolio>/` are unchanged. Existing run folders are not migrated: their old flat `detailed_reports/<Strategy>/` folders stay in place, and regenerating writes the per-portfolio folders alongside them without deleting anything.
- `report.py` single-file mode recognises a run's `analyzer_csvs/` folder case-insensitively on Windows (e.g. `Analyzer_CSVs`); POSIX stays case-sensitive. Run-folder detection is simplified to one search over the path as given and its `realpath`, and Windows junctions are covered by tests and a Windows CI job (#481/#482).

### Known open issues

- #507: a cash-clamped long entry is not rounded to whole units (fractional shares under `fixed_risk`).
- #508: no as-of-date price screen for `rule:` universes yet.
- #533: a broken `regime_gate` (NaN or non-bool return) is not yet visible in the rotation result.

### Internal

- Cash-clip rounding fills are pinned for all-in, short and switch entries (#488/#493, tests only).
- The optional private strategies submodule pin was bumped (#473).

### Documentation

- `HISTORY.md` backfilled with v1.4.0–v1.15.0, which had been missing (#534/#535).
- Pre-release docs audit of README, `CLAUDE.md`, `docs/`, the `config.py` comments and `--help-config` against the code (#539/#540): 24 stale, shifted or missing items fixed. Among them: `report.py`'s capital default, the stop-check and gap-fill guidance, the WFA OOS definitions, the `htb_rate_annual` and `end_date` defaults, and new docs for the rotation `entry_gate` and the 1.17.0 sizing and stop keys.

### Verification

Release commit `59ce8111` on `main`:

- **CI** (`Tests`, pinned `requirements.txt`, pandas 2.2.3): passed.
- **Full suite, local** (macOS, Python 3.12): **4,210 passed, 9 skipped, 11 expected failures, 2 failed**. The 2 failures are `tests/test_open_sizing_equity.py::test_open_entry_treats_infinite_open_as_missing` and `::test_futures_keep_finite_zero_and_negative_opens_but_not_inf`. They occur only under pandas 3 (the local environment has 3.0.3) and are test-fixture issues, not engine behaviour; #529 fixes them. Under the pinned pandas 2.2.3 they pass, as CI shows.
- **Slow tests** (`-m slow`): **9 passed**.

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

## [1.15.0] — 2026-08-30

Engine correctness: the 12-bug audit, ATR signal-bar anchors and data-quality checks. Release notes: [v1.15.0](https://github.com/zachisit/july-backtester/releases/tag/v1.15.0).

**Results change** for runs using `execution_time="close"` with any ATR-family stop, `vol_parity` or `risk_pct_capped` sizing, short selling with costs, or the merged data provider.

- **12 verified engine bugs fixed** (epic #308, #324): the documented ATR stop config crashed every worker (#309); `entry_*` ML features leaked the fill bar's close (#310); `rsi_scalping_logic` turned short-state exits into long entries (#311); equity shorts skipped slippage, the ADV cap, market impact and the heat check (#312); a symbol could be long and short at once (#313); `weekday_overnight_logic` inverted its docs (#314); cache validation defeated caching for symbols listed after `start_date` (#315); plus #316–#320.
- **ATR stop levels and every risk-sizing branch anchor to the signal bar**, not the bar before the fill (one bar early under `"close"`). `vol_parity` no longer has same-bar look-ahead, and sizing honours `point_cap`.
- **The heat gate sees the whole book** across all three entry paths, longs and shorts together (#344).
- **Data quality:** tick-floor, density and history-gap checks (#357); price-jump magnitude escalates by decade above 1,000% (#368); newest-first frames and lowercase columns no longer score clean by mistake.
- **Point-in-time liquidity screens** read the bars before the anchor date, not the end of the file, which had dropped names that later delisted (#365). The merged-corpus reader resolves sanitized filenames (#356).
- **The slow test suite runs** (#363): it had been deadlocking and reporting as skipped.

## [1.14.0] — 2026-08-29

Survivorship-free data and cross-sectional rotation. Release notes: [v1.14.0](https://github.com/zachisit/july-backtester/releases/tag/v1.14.0).

**Results change** for survivorship universes that include `CON`, `PRN` or `NUL`: pre-guard files for those delisted names were read as missing (#345/#351).

- **Cross-sectional rotation** as a strategy kind: `register_rotation`, a rotation-aware engine path and `custom_strategies/momentum_rotation_example.py` (#296).
- **Rule-based point-in-time universes** built from liquidity, price and listing status (#292); PIT aliases (#297).
- **`data_provider: "merged"`**, a unified Norgate + Polygon provider (#199). Its backing corpus has known `1e-06` sentinel bars (#350); treat merged-provider output as unvalidated until that is resolved.
- **Windows reserved-name filenames** (`CON` → `_CON.parquet`) and the silent-drop fix: `helpers/filename_utils.resolve_existing()` is the single read path, so pre-guard files still resolve (#193, #345, #351).
- **Analysis guards:** `helpers/rolling.trailing_mean` for exclusive-baseline windows and a split-adjustment-basis validator (#302).
- Research index (#283) and `scripts/gh_post.py`, a comment poster that reads its comment back and diffs it (#305).

## [1.13.0] — 2026-08-19

Release notes: [v1.13.0](https://github.com/zachisit/july-backtester/releases/tag/v1.13.0).

- **`signal_bar` structural stop** (#277): `{"type": "signal_bar", "buffer": 0.0, "bars_back": 0}` stops at the signal bar's Low (long) or High (short), static, with a protective-side guard for fills that gap through the level.
- **Strategies receive `kwargs["symbol"]`** (#279/#280), so per-symbol or event-driven rules can identify the ticker. Existing strategies ignore it.
- **Cross-run research index**: `scripts/build_research_index.py` writes `output/research_index.csv`, one row per strategy per portfolio per run (#276).

## [1.12.0] — 2026-08-04

v3 PDF tearsheet. Release notes: [v1.12.0](https://github.com/zachisit/july-backtester/releases/tag/v1.12.0).

**Results change** (engine) for survivorship-free runs: forced-exit enforcement was corrected (#217). PDF Sharpe/Sortino also change (#250, below).

- **`report.py` defaults to a dense 2-page tearsheet** (#248/#249): KPI tiles, full metrics, trailing returns, a monthly P&L strip and six small-multiple charts. The 14-page layout remains as `--layout classic`. New `trade_analyzer/metrics_v3.py` (Omega, Gain/Pain, Ulcer, Serenity, Recovery Factor and more).
- **Results change (PDF Sharpe/Sortino):** the daily equity series is built on business days, fixing a 365-vs-252 annualization mismatch that roughly halved reported Sharpe (#250).
- Loud warning when a `I:VIX` / `I:TNX` dependency fails to fetch (#262); asset-class smoothness verdict profiles (#237); `mc_sampling="auto"` (#243).
- Futures: margin-based sizing, raw-entry-price stop anchoring, `trailing_atr` margin-mode gating and sub-day `HoldDuration` (#238, #240, #241). PIT forced-exit fix (#217). Cached 1-minute Polygon FX bars (#254).

## [1.11.0] — 2026-07-26

Futures exit and execution (#234). Release notes: [v1.11.0](https://github.com/zachisit/july-backtester/releases/tag/v1.11.0). The equity path is unchanged (golden master); every new behaviour defaults off.

- **`trailing_atr` stop type**: ATR locked at the signal bar, a capped initial stop, an arm target and a running-peak trail floored at entry; long and short.
- **ATR stop `point_cap`**, **maintenance margin / margin calls** (`maintenance_margin_pct`, `ExitReason "Margin Call"`) and dynamic Polygon futures resolution.
- **Bidirectional short risk**: shorts get a capped stop, arm target, trail, margin call and real `InitialRisk` / `RMultiple`, and are marked to market at the end of the backtest.
- `continuous_contract.rolls_spanned` flags positions held across a roll. Opt-in intrabar parity with 1-minute data.

## [1.10.0] — 2026-07-25

Futures support. Release notes: [v1.10.0](https://github.com/zachisit/july-backtester/releases/tag/v1.10.0). The default equity path is byte-for-byte unchanged, enforced by a golden-master suite.

**Results change** for `include_delisted=True` runs: survivorship force-close had been silently disabled (#231/#232, under Fixes below).

- **Instrument-metadata layer** (`helpers/instruments.py`, #229/#230): per-symbol point value, tick size, margin mode, cost model, integer units, borrow and calendar.
- **Futures execution**: initial-margin accounting, whole contracts, `$/point` P&L, `{"type": "points"}` stops, per-contract commission, tick slippage, no borrow on shorts.
- **Futures data** on Polygon (`/futures/v1/aggs`), CSV and Parquet, plus a back-adjusted continuous-contract builder (`helpers/continuous_contract.py`).
- **Scaled exits**: a signal `-1 < s < 0` scales out `abs(s)` of the position. **Opt-in sub-bar resolution** of stop fills (`intrabar_resolution`, #232).
- **Fixes:** `delisting_dates` was passed into the `size_mults` slot, silently disabling survivorship force-close (#231/#232); `M2KZ6` contract parsing fell back to `point_value=1.0`.

## [1.9.0] — 2026-07-15

Release notes: [v1.9.0](https://github.com/zachisit/july-backtester/releases/tag/v1.9.0).

**Results change** for survivorship / delisted runs (actual last close, recomputed equity curve; #147, #149, #154) and on days when signals compete for cash (deterministic same-day entry order, #160).

- **Point-in-time universes**: `pit:nq100` / `pit:sp500` with per-date membership gating and delisted-ticker handling (#166, #187, #198).
- **Position-sizing framework**: Kelly and risk-based sizing (#66, #78). **OHLCV quality-score gate** (#77). **Deterministic same-day entry order** (#160).
- Polygon → Parquet daily updater and weekly IPO scan (#191, #192); momentum rotation moved behind a thin public runner (#188).
- Fixes: survivorship uses the actual last close and recomputes the equity curve (#147, #149, #154); log Y-axis when equity spans more than 10× (#201/#202).

## [1.8.2] — 2026-06-05

Release notes: [v1.8.2](https://github.com/zachisit/july-backtester/releases/tag/v1.8.2).

- A private strategy module that fails to import logs a warning and is skipped instead of crashing the engine; public strategy import errors stay fatal (#168).
- CSV service: `$`-prefixed prices no longer become all-NaN under pandas 3 (#170).

## [1.8.1] — 2026-05-23

Release notes: [v1.8.1](https://github.com/zachisit/july-backtester/releases/tag/v1.8.1).

**Results change** versus 1.8.0 for VIX-dependent strategies on the parquet provider.

- **Fix:** 1.8.0's parquet ticker alias also turned `$VIX` into `VIX`, so `dependencies=["vix"]` silently loaded an unrelated stock series. Only the Polygon `I:` prefix is stripped now; `$VIX` and `^VIX` are preserved.

## [1.8.0] — 2026-05-23

LLM-verdict surfacing (#158/#159). Release notes: [v1.8.0](https://github.com/zachisit/july-backtester/releases/tag/v1.8.0).

- A **strategy verdict block** prints after the summary tables (benchmark beat, MC, WFA, rolling WFA, smoothness); a **Smooth Verdict** column joins the verbose Robustness table; the PDF gains a **Strategy Verdict** page.
- `helpers/verdict_format.py`; `llm_verdict.compute_smoothness` is public (the underscore alias remains).
- Parquet tickers: `I:VIX` resolves to the bare file name (see 1.8.1 for the follow-up fix).

## [1.7.1] — 2026-05-02

Release notes: [v1.7.1](https://github.com/zachisit/july-backtester/releases/tag/v1.7.1).

- **Results change (PDF only):** PDF Sharpe and Sortino used a 0% risk-free rate while the terminal used `risk_free_rate`. `report.py` now reads it from `config_snapshot.json`, and the default is 5% (#155).

## [1.7.0] — 2026-04-30

Tagged without a GitHub release; from the tag message.

- **`llm_verdict.json`** is written for every run (#153): per-strategy benchmark comparison, Sharpe, Calmar, drawdown, win rate, MC and WFA verdicts, a monthly base-100 equity curve beside each benchmark, year-by-year returns and a 0–100 curve-smoothness score.

## [1.6.2] — 2026-04-27

Release notes: [v1.6.2](https://github.com/zachisit/july-backtester/releases/tag/v1.6.2).

- **Results change (PDF only):** CAGR, Sharpe, Sortino and Calmar in the PDF now use the same daily equity series and span as the terminal. CAGR had excluded the warm-up period, inflating it.

## [1.6.1] — 2026-04-27

Tagged without a GitHub release; from the tag message.

- **Results change:** Sharpe annualization is timeframe-aware in the terminal and the PDF (`get_bars_per_year`); weekly runs had been inflated ~2.2× and monthly ~4.6× (#134).
- The PDF drawdown charts no longer crash on a length mismatch between trade-exit dates and the daily series (#135).

## [1.6.0] — 2026-04-27

Release notes: [v1.6.0](https://github.com/zachisit/july-backtester/releases/tag/v1.6.0).

- **`exclude_open_positions`** (default `False`, #130/#131): drop positions still open on the last bar from the trade log, so headline P&L is realized-only. The equity curve and risk metrics are unchanged.

## [1.5.1] — 2026-04-23

Release notes: [v1.5.1](https://github.com/zachisit/july-backtester/releases/tag/v1.5.1).

- **Results change (PDF only):** PDF max drawdown and Calmar now use the daily mark-to-market equity curve, written as `<strategy>_equity.csv` beside each analyzer CSV, so they match the terminal (#128).

## [1.5.0] — 2026-04-22

Release notes: [v1.5.0](https://github.com/zachisit/july-backtester/releases/tag/v1.5.0).

- **`--version`**; `version.py` is the single source of truth (#120).
- **Cache fix:** a cached file whose first bar lags the requested start by more than 30 days is treated as a miss, so a plan upgrade is picked up (#123/#125). Runs that had been served a truncated cache get the full history, so their results can change.
- README strategy-authoring guide (#126/#127).

## [1.4.0] — 2026-04-10

Release notes: [v1.4.0](https://github.com/zachisit/july-backtester/releases/tag/v1.4.0).

- **CLI config overrides** (#117/#118): 35 named flags, a `--set KEY=VALUE` escape hatch and `--help-config [category]`.
- **PDF tearsheet redesign** (#115/#116): themed 14-page layout with KPI tiles, a year × month heatmap and a Monte Carlo fan chart. The Markdown report is unchanged.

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
- **`parquet_data/` git submodule** — mounts a private data repo (Git LFS) at `parquet_data/`. Interns clone the full 2.6 GB dataset with `git clone --recurse-submodules`. Follows the same pattern as the existing `custom_strategies/private` submodule.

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
