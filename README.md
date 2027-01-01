# July Backtester

> A professional-grade Python engine for stress-testing US equity strategies with Monte Carlo simulation and Walk-Forward Analysis.

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green)
[![Tests](https://github.com/zachisit/july-backtester/actions/workflows/tests.yml/badge.svg)](https://github.com/zachisit/july-backtester/actions/workflows/tests.yml)

---

Tests trading strategies against full historical US equity data, runs 1,000-path Monte Carlo simulation and Walk-Forward Analysis to separate genuine edges from curve-fitting, and produces a summary table with Sharpe, Calmar, Win Rate, MC Score, WFA Verdict, and SPY/QQQ outperformance. Detailed PDF tearsheets include equity curves, drawdown plots, R-Multiple histograms, and VIX regime heatmaps.

**Intraday support**: Backtest on hourly (1H, 4H), 5-minute, 15-minute, or 30-minute bars with automatic metrics annualization (Sharpe, Sortino, HTB fees).

Supports Polygon, Norgate, Yahoo Finance, Databento, local CSV, and local Parquet. Free to run against Yahoo Finance with no API key.

Full reference: [docs/README_full.md](docs/README_full.md)

---

## Installation

```bash
git clone https://github.com/zachisit/july-backtester.git
cd july-backtester
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate.bat
pip install -r requirements.txt
```

For Polygon or Databento data, add your API key to `.env` (copy `.env.example` to get started):

```env
POLYGON_API_KEY=your_key_here
DATABENTO_API_KEY=your_key_here   # only if you use data_provider = "databento" (see Databento below)
```

### Keeping your own strategies out of this repo

Strategies you don't want in this public repo load from two places, and you can use both. Full guide: [docs/external_strategies.md](docs/external_strategies.md).

- **`custom_strategies/private*/`:** every folder directly under `custom_strategies/` whose name starts with lowercase `private` (`private`, `private2`, `private_bonds`, ...) is gitignored and loaded. Name the folder yourself when you clone, because git's default name is often hyphenated: `git clone <url> custom_strategies/private`.
- **`STRATEGY_PATHS`:** folders anywhere else, set in `.env` or in the environment. Separate folders with `:` on macOS/Linux and `;` on Windows. Relative paths resolve against the repo root. A value in the environment overrides `.env`.

**Folder names** may use only letters, digits and `_`, because each folder is imported as a Python package. Folders like these are skipped with a warning: `Private_x` (capital P) and `private-x` under `custom_strategies/`, and `my-repo` or `helpers` (already a package) in `STRATEGY_PATHS`. The guide lists every case. Any other folder under `custom_strategies/`, such as `my_repo`, is ignored without a warning.

**Setup script:** list your repos in `private_repos.local` at the repo root (gitignored), one `folder url [branch]` per line. Then run `python scripts/private_repos.py` to clone the missing ones and pull the rest, or `python scripts/private_repos.py --list` to see which are cloned. The script won't pull a clone that is on a different branch from the one listed, or whose HEAD is detached. If any folder can't be cloned or pulled, the script's last line names the failed folders and it exits with code 1.

**Checking what loaded:** `python main.py --dry-run` prints the number of strategies, not their names.

**Tests:** a bare `pytest` collects only `tests/` (`testpaths` in `pytest.ini`), so a clone's own test files are not run with this repo's.

**Moving from the old submodule:** `custom_strategies/private` used to be a git submodule. The first pull that removes it prints `unable to rmdir 'custom_strategies/private': Directory not empty`. That's expected: leave the folder in place, and don't run `git submodule deinit`. Your clone there keeps working. In a fresh clone of this repo, clone your strategies repo into the folder as above, instead of running `git submodule update`.

---

## Quick Start

```mermaid
%%{init: {'theme': 'neutral'}}%%
graph TD
    A[Clone Repository] --> B[Create & Activate Virtual Environment]
    B --> C[pip install -r requirements.txt]
    C --> D{Choose Data Provider}
    D -->|Polygon.io| E[Add POLYGON_API_KEY to .env file]
    D -->|Databento| E2[Add DATABENTO_API_KEY to .env file]
    E2 --> G
    D -->|Yahoo / Norgate / CSV / Parquet| F[No API Key Needed]
    E --> G[Run Setup Wizard: python main.py --init]
    F --> G
    G --> H[config.py written - Ready to Backtest]
```

**First time?** Run the setup wizard:

```bash
python main.py --init
```

```mermaid
graph TD
    A[Run Setup Wizard: python main.py --init] --> B{Select Data Provider}
    B -->|Polygon.io / Databento| C[Enter API Key]
    B -->|Yahoo / Norgate / CSV / Parquet| D[No API Key Needed]
    C --> E[Set Capital & Start Date]
    D --> E
    E --> F[Choose What to Test]
    F -->|Single symbols, Nasdaq 100, or your own list| G[Wizard Writes config.py]
    G --> I[Setup Complete - Ready to Run]
```

**Or manually** — set these lines in `config.py` and run:

```python
"data_provider": "yahoo",
"portfolios": {"My Symbols": ["SPY"]},
"start_date": "2010-01-01",
"initial_capital": 100000.0,
```

```bash
python main.py
```

The engine runs every strategy in `custom_strategies/` against SPY, prints a results table, and writes output to `output/runs/<timestamp>/`.

**Portfolio run** — test all strategies against the Nasdaq 100:

```python
"data_provider": "polygon",
"portfolios": {
    "Nasdaq 100": "nasdaq_100.json",
},
```

**Point-in-time index universe** — survivorship-bias-free S&P 500 / Nasdaq 100 backtests. Resolves the full historical ticker union between `start_date` and `end_date` (including delisted/removed constituents), then gates entry/exit signals per-date on actual index membership:

```python
"portfolios": {
    "Nasdaq 100 PIT": "pit:nq100",
    "S&P 500 PIT": "pit:sp500",
},
```

> **Start date with the Parquet corpus:** `pit:sp500` resolves with the default
> `start_date` of `2004-01-01`. `pit:nq100` stops with `PitResolutionError` for
> starts before **2014-06-28**, because the corpus has no price history for
> `LMCK` (NQ100 2004-14) or `DISCK` (2004-05) on those dates. It also stops for
> starts between 2016-04-26 and 2016-06-09 (`LMCA`/`LMCK`). Run with
> `--start 2015-01-02`, for example. When the run's window has a later index
> change, the error message names it as a `--start` that avoids every member it
> lists. The abort is deliberate: dropping the members would reintroduce
> survivorship bias.

The standard S3 data sync installs the ticker-history YAML beside the Parquet
corpus and the backtester discovers it automatically:

```bash
parquet_data/scripts/sync_data.sh
```

This reads the independently refreshed private mirrors published under
`s3://july-backtester-market-data/pit/{sp500,nq100}/`.

The read-only AWS key used by the sync must include `s3:GetObject` and
`s3:ListBucket` access for the `pit/` prefix as well as `parquet/`.

The membership schedule, the fetched universe and daily forced-exit enforcement
all read **one** roster, chosen by the same completeness rule: every yearly YAML
from 2004 through the backtest's end year (the current year's file is optional,
since it may not be published yet). A run starting in an unpublished year
carries forward the latest available roster and its changes. An auto-discovered roster with a missing
year or an empty/malformed annual file is skipped with a warning. If no valid,
complete roster is left,
the run **aborts** (`PitRosterError`) instead of replaying a timeline whose
missing years never apply their removals. An explicitly configured
`SP500_DATA_ROOT` / `NQ100_DATA_ROOT` / `*_pit_path` is used even if incomplete,
with a warning, because you chose it. Malformed files in an explicit roster
abort the run rather than replaying corrupt history.

You can alternatively use the public source repos directly:

- Nasdaq 100 — https://github.com/shardul0701/NQ100-Survivorship-bias-data-2004-2026
- S&P 500 — https://github.com/shardul0701/SP500-Survivorship-bias-data-2004-2026

For a separate clone, point this project at it via **one** of:

1. Env vars: `NQ100_DATA_ROOT` / `SP500_DATA_ROOT`, each pointing at the repo root (not the `src/` subfolder — the loader appends that path itself).
2. Config keys in `config.py`: `nq100_pit_path` / `sp500_pit_path`.
3. Drop the YAML files directly under `tickers_to_scan/point_in_time/nq100/` or `tickers_to_scan/point_in_time/sp500/`.

Validate before a long run: `python main.py --dry-run`

See [examples/](examples/) for ready-to-use config files and annotated strategy examples.

---

## Writing Strategies

Drop a `.py` file in `custom_strategies/` and decorate your function with `@register_strategy`. The engine discovers and runs it automatically — no other files need editing.

### Signal convention

Your function must populate `df['Signal']` before returning. The engine interprets the values as:

| Signal | Meaning |
|---|---|
| `1` | Enter long / hold long |
| `0` | No change — hold whatever position is currently open |
| `-1` | Exit long **or** cover short (go flat) |
| `-2` | Enter short |

A common pattern is to use `1` and `-1` on every bar (always in a position), or `1`/`-1`/`0` where `0` means "stay out until the next signal." Use `-2` only when your strategy has explicit short logic; all existing built-in strategies are long-only and never emit `-2`.

### Minimal example

```python
from helpers.registry import register_strategy

@register_strategy(name="My Strategy", dependencies=[], params={})
def my_strategy(df, **kwargs):
    df["Signal"] = 0
    df.loc[df["Close"] > df["Close"].rolling(20).mean(), "Signal"] = 1   # above 20MA → long
    df.loc[df["Close"] <= df["Close"].rolling(20).mean(), "Signal"] = -1  # below 20MA → flat
    return df
```

### Dependencies (SPY, VIX)

Declare `dependencies=["spy"]` or `dependencies=["vix"]` to have the engine inject `spy_df` / `vix_df` into `**kwargs` automatically. These keys resolve through `comparison_tickers` entries with role `"dependency"` or `"both"`. See [`examples/strategies/`](examples/strategies/) for annotated examples including dependency usage, parameter definitions, and the forward-fill pattern for discrete entry/exit signals.

### Extra symbols a strategy needs

A strategy that needs other symbols as inputs (for example a couple of ETFs for a regime filter) declares them itself, without editing `comparison_tickers`:

```python
@register_strategy(
    name="My Regime Strategy",
    extra_symbols={"efa": "EFA", "gld": "GLD"},   # key -> symbol; or a list: ["EFA", "GLD"]
)
def my_regime_strategy(df, **kwargs):
    efa = kwargs["efa_df"]   # aligned to df.index, like spy_df
    gld = kwargs["gld_df"]
    ...
```

- Fetched only when the strategy is selected for the run (`strategies` / `--strategies`), with the same provider, price adjustment and date range (warm-up included) as `comparison_tickers`.
- Injected as `<key>_df` into that strategy only. Not benchmarks: no B&H column, no effect on the data period or on other strategies. `CONFIG` is never changed.
- Also injected as `<key>_raw_df` (e.g. `efa_raw_df`): the bars as downloaded, not aligned or forward-filled, so only the days the symbol traded. Use it to tell a stale (forward-filled) price from a live one. Each call gets its own copy.
- Recorded in the run's `config_snapshot.json` under `_strategy_extra_symbols` (requested per strategy, fetched rows / dates, failures).
- A symbol that cannot be fetched logs a warning naming the strategy, and that strategy is skipped (zero trades) rather than run without its input.
- A list derives keys like a dependency (`"I:VIX3M"` -> `vix3m_df`). Keys must be valid identifiers and may not also appear in `dependencies`.
- `@register_rotation(extra_symbols=...)`: passed to the ranking function as `<key>_df` (full frame, not aligned) by `run_rotation_from_config`. `@register_target_weight(extra_symbols=...)`: merged into `signal_symbols`, read as `data[key]`.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the full plugin reference including parameters, timeframe utilities, and the PR checklist.

---

### Multi-asset target-weight portfolios

Fully funded baskets, such as a volatility ETF sleeve with idle cash in SGOV,
run through a separate engine path with a settled-cash NAV ledger and their
own tearsheet:

```sh
python main.py --provider yahoo --portfolio-strategy "VIX eVRP Dual (SGOV funded)" --start 2020-06-01 --end 2026-04-22
python report.py --all output/runs/<run_id>
```

Funded baskets need total-return prices, because the cash sleeve's yield
arrives as distributions. Use `yahoo`, `norgate`, or parquet/CSV files you have
adjusted yourself. The default `polygon` provider is refused for these runs:
its `adjusted=true` prices are split-only. Polygon's `I:VIX` history also
starts in 2023.

See [docs/TARGET_WEIGHT_PORTFOLIOS.md](docs/TARGET_WEIGHT_PORTFOLIOS.md).

## Databento

[Databento](https://databento.com) is a pay-per-use market data API. The
`databento` provider fetches US equities and CME futures bars from its
historical API.

### Hooking it up

1. **Create a Databento account** and copy an API key from the portal's
   *API keys* page. Keys start with `db-`. New accounts come with free credit.
2. **Install the client.** It's pinned in `requirements.txt`:

   ```bash
   pip install -r requirements.txt     # or: pip install databento==0.93.0
   ```

3. **Add the key to `.env`** in the project root (never commit it):

   ```env
   DATABENTO_API_KEY=db-xxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```

4. **Point the backtester at Databento.** Any one of these works:

   - **Setup wizard:** `python main.py --init`, then choose `databento`. It
     writes the key to `.env`, sets `price_adjustment: "none"`, turns off the
     indicator warm-up, removes the index tickers Databento doesn't serve, and
     defaults the start date to 2024-07-02. Re-running it with another provider
     puts those settings back.
   - **Example config:** `cp examples/configs/config_databento.py config.py`
     gives a ready-to-run 5-stock basket.
   - **Edit `config.py`:**

     ```python
     "data_provider": "databento",
     "price_adjustment": "none",          # required, see below
     "start_date": "2024-07-02",
     ```

   - **Command line only**, with no config edits:

     ```bash
     python main.py --provider databento --set price_adjustment=none --start 2024-07-02
     ```

   With the last two routes, the default `config.py` still lists the `I:VIX` /
   `I:TNX` index tickers and a 400-day indicator warm-up. Databento skips the
   index tickers with a warning (strategies that need VIX are skipped) and moves
   the warm-up start forward. Both are harmless; remove the `I:` entries from
   `comparison_tickers` and set `pit_warmup_days: 0` to silence them. The wizard
   and the example config already do this.

5. **Check the setup without fetching anything**, then run:

   ```bash
   python main.py --dry-run
   python main.py
   ```

### Configuration

| Key | Default | What it does |
|---|---|---|
| `data_provider` | — | `"databento"` |
| `price_adjustment` | `"total_return"` | **Must be `"none"`.** Databento bars are as traded; the run stops at startup otherwise |
| `databento_max_cost_usd` | `5.0` | Cap on the run's **total** Databento spend. Each request is priced first (a free call), and the run stops before any download that would exceed it |
| `databento_api_secret_name` | `"DATABENTO_API_KEY"` | Name of the `.env` / environment variable holding the key |
| `databento_dataset` | `None` | Equity dataset override. `None` = `EQUS.SUMMARY` for daily/weekly/monthly, `XNAS.ITCH` for hourly/minute. **Leave it unset for daily, weekly or monthly runs:** single-venue feeds such as `XNAS.ITCH` gave us closes up to ~7% off, 4 to 36% of the real volume, and Saturday bars. Setting it there logs a warning |
| `databento_futures_dataset` | `"GLBX.MDP3"` | Futures dataset (CME Globex) |

### Symbols

| Kind | Example | Notes |
|---|---|---|
| US stocks / ETFs | `AAPL`, `SPY` | Plain tickers |
| Continuous futures | `ES.c.0`, `NQ.v.0`, `CL.n.1` | Databento continuous symbology (calendar / volume / open-interest roll). Case-sensitive. Sized with the root's point value (ES = $50/pt). **Not back-adjusted:** rolls show as price gaps |
| Futures contract months | `ESH7`, `MNQZ6` | A single contract. Codes repeat every ten years (`ESH6` is March 2016 and March 2026); if your dates cover both, the run stops and asks you to narrow them |
| Index tickers | `I:VIX`, `I:TNX`, `$SPX` | **Not available.** Return no data with a warning; strategies that depend on them are skipped. Leave them out of `comparison_tickers` |

### Limits to know before you rely on it

- **Unadjusted prices.** Splits and dividends aren't applied, so a split shows
  up as a one-day price jump that strategies may trade on, and the data quality
  check doesn't catch it. Stock runs log a warning. Use Polygon, Norgate or Yahoo
  when you need adjusted history.
- **Daily stock history starts 2024-07-02**, when Databento's official
  consolidated daily bars begin. Earlier start dates are moved forward with a
  warning. A window that ends before that date has no data, and the run says so.
- **Intraday stock bars** (`timeframe: "H"` / `"MIN"`) come from Nasdaq's own
  feed: they include extended hours, and the volume is Nasdaq-only.
- **Futures**: ES, NQ, CL, GC and the other roots the engine knows work as-is.
  Any other root needs its contract spec in `config.py` (dollars per point and
  the minimum price increment), or the run stops and tells you what to add:

  ```python
  "instruments": {"overrides": {"NG.c.0": {"asset_class": "future"}},
                  "point_values": {"NG": 10000},
                  "tick_sizes": {"NG": 0.001}},
  ```

  Futures daily bars follow the UTC day rather than the CME session. The short
  Sunday-evening reopen is merged into Monday's bar, so a week has five bars. It
  is left out when a continuous contract rolls that weekend, or when Monday isn't
  finished yet.
  Evening reopens after a midweek holiday still appear as a short bar on the
  holiday's date.
- **No delisting data**, so survivorship-bias handling is off (as with Yahoo/CSV).

### Cost

Databento bills by data volume, and daily bars cost very little. Before
downloading anything, the backtester prices each request with a free call.
`databento_max_cost_usd` caps the **total** for the run: if the next request
would push the run over it, the run stops with an error and nothing more is
downloaded. Results are cached in `data_cache/` for 24 hours, and a cached run
makes no paid calls.

## Norgate Data

If you have a Norgate license you can query Norgate live on every run, or point the
Parquet provider at a directory you exported yourself.

| Setting | What it does | Requires |
|---|---|---|
| `data_provider: "norgate"` | Calls the Norgate API live on every run | Norgate license + NDU running |
| `data_provider: "parquet"` | Reads local `{SYMBOL}.parquet` files from a directory you supply | Nothing — no license, no API key |

### Parquet provider

The Parquet provider is source-agnostic: it reads one file per symbol, named
`{SYMBOL}.parquet`, with columns `Open, High, Low, Close, Volume` and a
`DatetimeIndex`. It does not care how those files were produced — a Norgate export,
a Polygon pull, or anything else that writes that shape.

```bash
python main.py --provider parquet --parquet-dir /path/to/your/parquet/files
```

Or set it in `config.py`:

```python
"data_provider": "parquet",
"parquet_data_dir": "/path/to/your/parquet/files",
```

> **This repository ships no market data and depends on no external dataset.**
> Bring your own directory. Symbols with no matching file are simply skipped.

### The Backtesting Lifecycle

```mermaid
%%{init: {'theme': 'neutral'}}%%
graph TD
    A[Edit config.py] -->|Set portfolios, dates, capital| B[Run: python main.py]
    B --> C{Execution Engine}
    C -->|Fetches/Loads Data| D[(Local Data Cache)]
    C -->|Calculates Edge| E[Monte Carlo & Walk-Forward Analysis]
    E --> F[Output Folder created: output/runs/RUN_ID/]
    F -->|Terminal Output| G[Summary Table & Correlation Matrix]
    F -->|Raw Trade Data| H[analyzer_csvs/ Portfolio / Strategy.csv]
    F -->|LLM-readable JSON| K[llm_verdict.json]
    H --> I[Run: python report.py --all output/runs/RUN_ID]
    I --> J[PDF & Markdown Reports generated in detailed_reports/]
```

**PDF tearsheet layout** — `report.py` renders one of two layouts, selected with `--layout`:

- **`v3`** (default) — dense 2-page institutional tearsheet (headline KPIs, full metrics, trailing returns, and six small-multiple charts).
- **`classic`** — the full 14-page deep-dive (MAE/MFE, per-symbol breakdown, Monte Carlo fan, WFA split, appendices).

`python report.py <csv>` produces the v3 layout; add `--layout classic` for the deep-dive. See [`docs/tearsheet_samples/`](docs/tearsheet_samples/) for side-by-side samples of both.

---

## LLM Verdict

Every run writes `output/runs/<run_id>/llm_verdict.json` — a machine-readable file designed to let an LLM, script, or downstream tool evaluate strategy results without parsing terminal output.

### What it contains

Each strategy entry includes:

| Field | Description |
|---|---|
| `beats_spy` | `true` / `false` boolean |
| `verdict` | Plain-English string — e.g. `"BEATS SPY by +81684.50pp"` or `"LAGS SPY by -788.75pp"` |
| `strategy_return_pct` | Total return as a float |
| `benchmarks` | Per-benchmark breakdown: `bh_return_pct`, `beats`, `outperformance_pp` |
| `sharpe_ratio`, `calmar_ratio`, `max_drawdown_pct`, `win_rate_pct` | Key risk metrics |
| `mc_verdict`, `wfa_verdict` | Monte Carlo and Walk-Forward verdicts |
| `equity_curve` | Monthly normalized equity curve (strategy + all benchmarks), starting at 100 |
| `annual_returns` | Year-by-year strategy vs benchmark returns |
| `curve_smoothness` | Equity curve quality analysis (see below) |

### Curve smoothness

The `curve_smoothness` block scores the equity curve on five criteria:

| Criterion | Threshold |
|---|---|
| R² of log-equity vs linear trend | ≥ 0.90 |
| Positive months | ≥ 60% |
| Longest plateau (months without new high) | < 12 months |
| Upthrust months (monthly return > mean + 3σ) | ≤ 2 |
| Worst single-month drawdown | > −10% |

**Verdict:** `SMOOTH` (0 failures) · `ACCEPTABLE` (1 failure) · `ROUGH` (2+ failures)

The `smooth_notes` array explains every failure in plain English.

### Terminal output

The terminal prints a single summary line per run:
```
LLM verdict written to 'output/runs/2026-04-30_10-00-40/llm_verdict.json' (1/3 beat SPY)
```

The full structured data is in the JSON file — it is not printed to the terminal.

---

## Comparing Runs — Research Index

Each run writes its own folder under `output/runs/`. That is fine for one backtest, but tuning a
strategy produces a run per parameter change, and by the twentieth one the question *"which
settings actually gave the best Calmar, and did that one pass walk-forward?"* means opening twenty
folders by hand.

`scripts/build_research_index.py` collapses that into a single sortable CSV:

```bash
python scripts/build_research_index.py
```

It walks every `output/runs/*/overall_portfolio_summary.csv`, joins each row to the matching
strategy entry in that run's `llm_verdict.json`, attaches the source file and parameter count for
the strategy, and writes **`output/research_index.csv`** — one row per strategy per portfolio per
run.

```
Building strategy lookup... 38 strategies found.
Loading LLM verdicts... 214 verdict keys loaded.
Collecting CSV rows... 96 rows from 12 CSVs.

Wrote 96 rows → output/research_index.csv
  WFA Pass rows:       54 / 96
  Rows with LLM data:  96
```

### What you get per row

Everything from the run summary — `P&L (%)`, `vs. SPY (B&H)`, `Max DD`, `Calmar`, `Sharpe`,
`Profit Factor`, `Win Rate`, `Trades`, `Expectancy (R)`, `SQN`, `OOS P&L (%)`, `WFA Verdict`,
`Rolling WFA`, `MC Verdict`, `MC Score` — plus the run's own context (`run_id`, `data_provider`,
`start_date`, `end_date`, `timeframe`) and four columns joined in from elsewhere:

| Column | Source |
|---|---|
| `llm_beats_spy`, `llm_smooth_verdict`, `llm_longest_flat_months`, `llm_smoothness_r2` | that run's `llm_verdict.json` |
| `code_file`, `param_count` | parsed from the `@register_strategy` block that defines the strategy |

`code_file` and `param_count` are what make the index answer *"is my best result also my simplest
one?"* — a strategy that only wins with eight tuned parameters is a different proposition from one
that wins with two.

### Narrowing the scan

```bash
python scripts/build_research_index.py --runs-only myrun other-run
```

Only run IDs starting with one of the given prefixes are scanned. Useful when `output/runs/` has
grown large and you only care about one experiment.

### Notes

- Read-only. It never modifies a run folder, and writes only to the git-ignored `output/`.
- Strategies whose source file cannot be found simply leave `code_file` and `param_count` blank —
  the rest of the row is still written.
- Sorting the CSV by `Calmar` or `vs. SPY (B&H)` in any spreadsheet is usually the fastest way to
  see which experiment actually worked.

---

## CLI Flags

Every setting in `config.py` can be overridden at runtime — no file editing required.

### Built-in flags

| Flag | Description |
| --- | --- |
| *(none)* | Full backtest run |
| `--init` | Launch the first-time setup wizard |
| `--dry-run` | Validate config and print run summary without fetching data |
| `--name <label>` | Prefix the output folder with a custom label |
| `--verbose` | Print Extended Metrics and Robustness tables |
| `--help-config [category]` | Print a guided tour of all config options with live defaults |

### Config override flags

Pass any of these to override `config.py` for a single run:

**Data**
```
--provider <str>          norgate | yahoo | polygon | csv | parquet
--csv-dir <path>          CSV folder (--provider csv only)
--parquet-dir <path>      Parquet folder (--provider parquet only)
```

**Period & Capital**
```
--start <YYYY-MM-DD>      Backtest start date
--end   <YYYY-MM-DD>      Backtest end date
--capital <float>         Starting equity in USD
```

**Portfolio & Symbols** *(mutually exclusive)*
```
--symbols AAPL MSFT …     Inline ticker list → runs as 'CLI' portfolio
--portfolio nasdaq_100.json   JSON file or norgate:WatchlistName
--min-bars <int>          Skip symbols with fewer bars
```

**Strategies**
```
--strategies "Name 1" "Name 2"   Exact strategy names to run
--strategies all                 Run every registered strategy
```

**Execution & Costs**
```
--allocation <float>      Fraction of equity per position (e.g. 0.05)
--execution open|close    Fill time
--slippage <float>        Bid/ask slippage fraction
--commission <float>      Commission per share in USD
--risk-free-rate <float>  Annual risk-free rate for Sharpe
--htb-rate <float>        Annual hard-to-borrow rate for shorts
--max-pct-adv <float>     Max fraction of 20d ADV per order
--volume-impact <float>   Sqrt market-impact coefficient (0 = off)
```

**Stop Loss** *(repeatable)*
```
--stop none               No stop
--stop pct:0.05           5% percentage stop
--stop atr:14:3.0         ATR stop (period=14, multiplier=3.0)
--stop pct:0.05 atr:14:3.0   Run both variants in one pass
```

**Filtering**
```
--min-pandl <float>       Min P&L % to show (-9999 = show all)
--max-dd <float>          Max drawdown to show (1.0 = show all)
--min-mc-score <float>    Min MC score to show (-9999 = show all)
--min-vs-spy <float>      Min outperformance vs the first benchmark (-9999 = show all)
```

The value `-9999` disables that minimum even when a strategy trails a benchmark
by more than 9,999 percentage points. Other values are inclusive thresholds.
The `min_performance_vs_spy` and `min_performance_vs_qqq` settings apply to
the first and second benchmarks in order. Later benchmarks are for display only.
If no strategies pass, the summary lists the checks each strategy failed.

**Monte Carlo**
```
--mc-sims <int>           Number of MC simulations
--min-trades-mc <int>     Min trades required to run MC
--mc-sampling iid|block   Resampling method
```

**Walk-Forward Analysis**
```
--wfa-split <float>       In-sample fraction (0 = disable WFA)
--wfa-folds <int>         Rolling WFA folds (0 = disable)
```

**Output & Misc**
```
--save-trades / --no-save-trades
--save-filtered-only / --no-save-filtered-only
--noise <float>           OHLC noise injection fraction (0 = off)
--rolling-sharpe <int>    Rolling Sharpe window in bars (0 = off)
--export-ml / --no-export-ml
--upload-s3 / --no-upload-s3
--workers <int>           Cap the simulation pool (each worker copies the price data; 1 = serial)
```

**Escape hatch — any config key not covered above**
```
--set KEY=VALUE           Auto-cast to int/float/bool/str. Repeatable.
  e.g.  --set rolling_sharpe_window=252 --set htb_rate_annual=0.15
```

### Guided help

```bash
python main.py --help-config              # full reference with live defaults
python main.py --help-config data         # DATA section only
python main.py --help-config wfa          # WFA section only
# categories: data, period, portfolio, strategies, costs, stop,
#             filtering, mc, wfa, output
```

### Example commands

```bash
# Quick single-ticker run on Yahoo Finance
python main.py --provider yahoo --symbols AAPL --start 2020-01-01 --capital 25000

# Scan Nasdaq 100, only show strategies that beat SPY
python main.py --portfolio nasdaq_100.json --min-vs-spy 0.0

# Test three stop-loss variants in one pass
python main.py --stop none pct:0.05 atr:14:3.0

# Stress test with noise + block-bootstrap MC
python main.py --noise 0.01 --mc-sampling block --mc-sims 2000

# Override keys not covered by a named flag
python main.py --set rolling_sharpe_window=252 --set htb_rate_annual=0.15

# Databento (needs DATABENTO_API_KEY in .env; bars are unadjusted)
python main.py --provider databento --set price_adjustment=none --start 2024-07-02 --symbols AAPL MSFT
```

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, how to add a strategy plugin, and the PR checklist.

Found a bug, or something the backtester can't do? [Open an issue](https://github.com/zachisit/july-backtester/issues/new/choose). If you use an AI tool, [AGENTS.md](AGENTS.md) tells it to look for these while it works and to ask you before posting.

---

## License

[MIT License](LICENSE)
