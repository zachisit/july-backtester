# Target-weight portfolio strategies (issue #487)

A **target-weight** strategy holds a fully funded *basket*: several products at
once plus an idle-cash sleeve, rebalanced toward portfolio weights its signal
chooses. The classic engine cannot express that: it simulates one independent
position per symbol and reports closed round trips. This is a separate,
explicit path. The single-asset path is unchanged: `main.py` only enters it
when `portfolio_strategy` is set, the registry never hands these plugins to the
per-symbol pipeline, and `report.py` only switches to the portfolio tearsheet
when a run wrote the portfolio marker file.

| Piece | File |
|---|---|
| Engine (NAV ledger, settlement, costs, invariants) | `helpers/target_weight_portfolio.py` |
| Plugin interface | `helpers/registry.py` → `register_target_weight`, `get_target_weight_strategies` |
| Run orchestration and artifacts | `helpers/target_weight_runner.py` |
| Portfolio tearsheet (PDF + Markdown) | `trade_analyzer/portfolio_report.py`, dispatched by `report.py` |
| VIX eVRP / VIX3M plugin | `custom_strategies/vix_evrp_sgov.py` |
| Frozen-input staging and parity check for PR #179 | `scripts/vix_evrp_stage_frozen_inputs.py`, `scripts/vix_evrp_parity.py` |
| Tests | `tests/test_target_weight_portfolio.py` |

## Writing a strategy

```python
from helpers.registry import register_target_weight

@register_target_weight(
    name="My Basket",
    symbols=["VIXY", "SVXY"],          # risk products, purchase-priority order
    cash_symbol="SGOV",                # gets every dollar of settled idle cash
    signal_symbols={"spy": "SPY"},     # inputs that are not traded, keyed by role
                                   # (extra_symbols={...} is accepted too and merged here, #569)
    exposure={"VIXY": 1.0, "SVXY": -0.5},  # signed exposure per unit value (for the band)
    cost_bps={"VIXY": 5, "SVXY": 5, "SGOV": 1},
    band=0.02,
    params={"window": 10},
)
def my_basket(data, window=10, **kwargs):
    # data["spy"], data["VIXY"], ... : full history incl. warm-up, OHLCV
    # return: one row per session close, one column per risk symbol (>= 0, sum <= 1)
    ...
```

Row `t` of the returned frame is decided at the close of session `t` and
executed at the **open of `t+1`**. The cash sleeve takes `1 - sum(weights)`.
Extra columns (signal inputs, a `state` label) are kept as diagnostics and
plotted in the report. Without `exposure`, the band applies to the largest
risk-weight drift instead of signed exposure.

## Accounting contract

* **Fully funded cash account.** No borrowing, negative cash, negative shares
  or short-sale proceeds. Inverse exposure comes from *holding* an inverse
  product. Violations raise `FundingViolation`, and every open is checked as
  self-financing (`value after = value before - costs`).
* **Timing.** Prior-close target, next-open execution. Session 0 starts 100%
  in the cash sleeve.
* **Rebalance rule.** Trade on the first session, when a held risk product's
  target is zero, when a targeted risk product is not held, when the sign of
  signed exposure changes, or when `|target - current| > band`.
* **Settlement.** Sales create receivables that settle on the `lag`-th
  eligible session after the trade (T+2, then T+1 from 2024-05-28).
  Receivables count in NAV. Eligible sessions are XNYS trading sessions minus
  US federal (bank) holidays. Days when the exchange is open but banks are
  closed (Columbus Day, Veterans Day) therefore do not settle, and
  `USFederalHolidayCalendar` also moves Saturday holidays to the Friday
  (2021-06-18, 2021-12-31, 2023-11-10), which the Fed does not observe. This
  is a conservative assumption, not a certified broker clearing calendar.
  Every run simulates three settlement modes and reports all of them;
  `portfolio_settlement` picks the headline:

  | Mode | Rule | Use |
  |---|---|---|
  | `settled_only` (default) | only settled cash buys | stricter than Regulation T; the PR #179 parity path |
  | `gfv_aware` | risk purchases may spend unsettled proceeds, but those shares are never sold before the proceeds settle; the cash sleeve buys with settled cash only | the Reg T cash-account rule (no good-faith violations) |
  | `immediate` | proceeds reused at the same open, unrestricted | upper bound; can commit good-faith violations, not executable |

  On the frozen PR #179 window the gap between `settled_only` (6.43% CAGR)
  and `gfv_aware` (8.84%) is mostly model conservatism. It is **not** a cost
  a real cash account pays. `immediate` gives 8.63%. The gfv_aware
  restrictions are written per lot to `gfv_restricted_lots.csv`, and each
  BUY fill records `UnsettledFunding` / `RestrictedUntil`. The lots come from
  the `gfv_aware` simulation whatever the headline mode, so their BUY fills
  are in `fills_gfv_aware.csv`; `fills.csv` holds the headline mode's fills.

  Only the receivable-funded part of a fill is restricted. There is one lot
  per receivable, freed on that receivable's settlement date; the part paid
  with settled cash is free at once. A whole-fill lock, where the entire fill
  stays locked until the latest receivable it used settles, is the stricter
  reading of the broker rule. It costs about 0.23 pp/yr on the frozen window
  (8.61% vs 8.84% CAGR, independently reproduced in the PR #489 review).
* **Missed targets are flagged two ways.** `target_unfilled_at_open` compares
  the aggregate (total risk weight, or signed exposure) with its target by
  more than the band; it is the flag the PR #179 parity checks.
  `product_unfilled_at_open` flags a rebalance session on which any single
  product, including the cash sleeve, misses its own target weight by more
  than the band. It catches a blocked switch, e.g. 100% A to 100% B under
  `gfv_aware`, that still holds 100% A and so reads as filled in aggregate.
  It also catches an exit to cash whose sale proceeds are still unsettled:
  the money waits as a receivable, not in the cash sleeve, so the sleeve
  opens below its target. The counts are
  `unfilled_target_days` and `unfilled_product_days`.
* **Stale intentions never execute.** Each open re-reads the latest prior-close target.
* **Costs** are in bps of traded notional on every sale and purchase,
  including the initial cash-sleeve buy. Units are fractional, there are no
  minimum commissions, and positions are not liquidated at the end.
* **Distributions** reach NAV only through total-return adjusted prices
  (reinvested in the unit price). The engine adds no cash flows and no cash
  interest beyond the cash-sleeve product's own return. The runner
  classifies the provider's prices (`validation.price_basis`) and derives the
  report's distribution text from it:

  | Provider (`price_adjustment="total_return"`) | `price_basis` |
  |---|---|
  | `norgate` | `total_return` |
  | `yahoo` (`auto_adjust=True`) | `total_return` |
  | `polygon` | `price_only`: `adjusted=true` is **split-only**, so dividends are lost (for SGOV, the whole T-bill yield) |
  | `parquet`, `csv` | `as_supplied`: the engine cannot verify your files |
  | any provider with `price_adjustment` other than `"total_return"` | `price_only` |

  A `price_only` run is refused unless `portfolio_allow_price_only=True`. In
  that case page 1 of the report carries a PRICE-ONLY flag.

## Signed target weights (long/short, opt-in)

By default the engine is a long-only cash account and refuses negative
weights. `portfolio_allow_short=True` (engine: `simulate_target_weights(...,
allow_short=True)`) lets a plugin return **signed** weights, e.g. `-0.6` for a
short worth 60% of NAV in IEF. The run then models a **margin account**:

- **Netted book.** One signed share count per symbol, so a symbol is never
  long and short at once. A long-to-short flip at one open is logged as two
  fills, `SELL` (the whole long) then `SHORT` (the new size); short-to-long is
  `COVER` then `BUY`. Each leg pays the symbol's `cost_bps` on its own notional.
- **Funding.** Long weights must still sum to `<= 1` (no margin loan); the cash
  sleeve's target is `1 - sum(long weights)`. Short-sale proceeds are credited
  to cash and held there as collateral, not parked in the sleeve. No
  settlement lag: every `portfolio_settlement` mode would give the same
  result, so the runner simulates once and reports one strategy series (no
  comparison ledgers or gfv files). Between rebalances idle cash is not swept
  into the sleeve.
- **Financing.** Every close, on short notional (`|shares| x close`): borrow
  fee debited at `portfolio_short_borrow_fee`, rebate credited at
  `portfolio_short_rebate_rate`, both annual and converted as
  `(1 + annual)^(1/252) - 1` (the `htb_rate_annual` convention). The engine
  has no explicit cash rate (interest comes from holding the sleeve), so the
  rebate defaults to 0. `"cash_sleeve"` pays instead the sleeve's own
  close-to-close return minus `portfolio_short_rebate_spread`. Accrual is one
  day per **session** (1/252 of a year), on the short held at that close;
  weekends and holidays are not accrued separately. A short opened at an open
  pays (and earns) a full session on its entry day; one covered at an open
  pays nothing that day.
- **Gross cap.** `portfolio_max_gross_leverage` caps the **target** gross
  `sum(|w|)`: a target row above it is scaled down proportionally and logged
  as a `gross_capped` event (written to `events.csv`; counted in
  `validation.gross_capped_sessions`). Realised gross between rebalances can
  drift above the cap: the band is per product, so by up to about
  `n_risk x band` before a rebalance fires.
- **Rebalance rule.** As the weight band (first session, product entry/exit,
  `max |drift| > band`), plus a sign flip; `rebalance_signal_dates` works too.
- **Ledger.** Adds `long_value`, `short_value` (negative), `gross_exposure`,
  `net_exposure`, `borrow_fee`, `short_rebate` and `financing` (borrow minus
  rebate). `cost` stays trading cost only. `metrics.json` gains a `short`
  block; `validation` reports `share_shorting`, `borrowing` (peak short
  book), `cash_interest_added` (true when a rebate was paid),
  `max_gross_exposure`, the net-exposure range, `borrow_fee_total`,
  `short_rebate_total`, `financing_total` and `gross_capped_sessions`.
- **Report.** The tearsheet shows signed holdings (shorts below zero, short
  proceeds labelled as cash collateral), net and gross exposure, borrow fee /
  rebate / net financing in the cost table, and the short configuration in
  the notes. Reports of runs without the flag are unchanged.
- **Price-only data.** Shorts owe no dividends on price-only inputs, which
  overstates short P&L; the run logs a warning and page 1 flags it.
- **Not modelled:** margin calls and maintenance requirements (equity `<= 0`
  at any open or close raises `FundingViolation`), borrow recalls,
  margin-loan interest. Supported
  with `exposure=None` only; the Phase 0A `eligible` / `allow_missing_prices`
  / `terminal_events` options are refused.

| Key | Default | Meaning |
|---|---|---|
| `portfolio_allow_short` | `False` | opt in; `False` = the long-only engine, byte-identical |
| `portfolio_short_borrow_fee` | `0.0025` | annual borrow fee on short notional (GC-level, liquid ETFs) |
| `portfolio_short_rebate_rate` | `0.0` | annual rebate on short notional, or `"cash_sleeve"` |
| `portfolio_short_rebate_spread` | `0.0` | annual; subtracted only in `"cash_sleeve"` mode |
| `portfolio_max_gross_leverage` | `None` | cap on target `sum(|w|)`; `None` = no cap |

Tests: `tests/test_target_weight_signed.py`.

## Calendar-rebalanced universes (Phase 0A)

Engine-level options of `simulate_target_weights` for a scheduled
cross-sectional portfolio over a large, changing universe (e.g. 10 active names
at 10% plus an equal-weight benchmark sleeve over the PIT S&P 500). They are
**library arguments only**: the `--portfolio-strategy` runner and the plugin
registry do not pass them yet. Every option defaults off, and with all of them
off the engine is byte-for-byte the band engine above.

| Argument | Effect |
|---|---|
| `rebalance_signal_dates=[...]` | Explicit calendar of **decision closes** (non-sessions snap to the prior session). The book is re-formed at the next open, and only then; band and product entry/exit triggers are off. Every position, retained ones included, is reset to its target. |
| `eligible=<bool DataFrame>` + `pit_exit_policy` | PIT membership at each close. A non-member cannot be bought or topped up at the next open (capped at the holding; the freed weight stays in the cash sleeve). `"hold_through"`: a held name that leaves is kept until a rebalance, where the strategy's target applies (it can be kept or cut, never increased). `"force_exit"`: it is sold in full at the next open, on or off schedule (`Reason="pit_forced_exit"`). Needs `rebalance_signal_dates`. |
| `allow_missing_prices=True` | Risk symbols may have NaN prices (not yet listed, ended, gaps). A bar is all or nothing: Open and Close must both be given or both be NaN, and an unpaired bar raises `ValueError`, so a holding is never marked at zero. No bar = no trade that session (held: marked at last close; unheld: weight stays in the cash sleeve). A held symbol whose data has **ended** must be settled by a terminal event, else `MissingTerminalEvent`. Needs `rebalance_signal_dates`. |
| `terminal_events={sym: TerminalEvent(date, cash_per_share, successor, ratio)}` | At the first session on/after `date`, held shares become cash and/or successor shares, at no trading cost. Covers cash deals, stock deals, mixed deals and zero-recovery bankruptcies. The security can never be bought again. Events run in dependency order (predecessors first, never dict order); shares converted into an already-settled successor take that successor's own terms; successor cycles raise. |

Supporting pieces:

- `active_plus_sleeve_weights(selected, sleeve, slot_weight=0.10, n_slots=10)`
  nets the active slots and the sleeve into one weight per symbol, so the
  engine trades only the net change.
- Costs for this use are plain notional: `cost_bps={s: 15 for s in symbols}`
  (15 bp per side on every buy and sell, resizes and sleeve trades included;
  no per-share commission). Use a constant-price `CASH` column (price 1.0,
  cost 0) as the cash sleeve, and `settlement="immediate"` unless the study
  models a cash account.
- `result.events` logs terminal settlements (and pass-throughs of a chain),
  forced exits (`pit_forced_exit`, also a fill with that `Reason`), deferred
  forced exits (no Open, or gfv-restricted shares), blocked buys and
  `account_exhausted`.
- **Restricted lots through terminal events** (`settlement="gfv_aware"`): a
  lot bought with unsettled proceeds becomes a successor lot of
  `shares x ratio` with the same free date (kept alongside the successor's own
  lots, and listed in `result.restrictions`); the cash paid for restricted
  shares is a receivable due on that free date; cash for unrestricted shares
  settles at once. `settled_only` / `immediate` hold no restricted lots.
- **Cost solve under constraints:** with any of these options, a rebalance's
  post-cost NAV `N` is solved on the basket that will actually trade. Each
  risk name's value after the open is `clip(w x N, floor, cap)`: the floor is
  its gfv-restricted shares (they cannot be sold before their free date), the
  cap is its holding when it is ineligible or terminated, a forced exit goes
  to its floor, and a name with no Open stays where it is. Purchases are
  limited to what the settlement mode can fund at that open (`immediate`:
  settled cash + sale proceeds + selling the cash sleeve; `gfv_aware`: also
  receivables, with the shares restricted; `settled_only`: settled cash only).
  A shortfall scales every purchase by the same factor (no first-come
  priority). The cash-sleeve trade is derived from those executable trades:
  under `immediate` / `gfv_aware` the sleeve is sold only to fund purchases;
  under `settled_only` it is sold down to its residual target, so the cash
  settles for a later open. **Caveat:** scheduled orders are not retried when that
  cash settles. If the settlement date is not itself a scheduled open, the
  proceeds are parked back in the cash sleeve. A sparse `settled_only` schedule
  can therefore stay uninvested indefinitely (regression
  `TestRound3FollowUps::test_settled_only_sparse_schedule_never_invests`). Use
  `immediate` (or `gfv_aware`) with an explicit calendar. Every trade, the sleeve's included, pays its own
  rate. `N = before - cost(N)` is solved by bisection on `[0, before]`; the
  residual must be within `1e-9 x before`, otherwise `SolverConvergenceError`
  is raised (no unconverged allocation is ever traded). Examples (flat
  prices, free cash sleeve):
  - $1,000, A = B = 50%, B ineligible, 15 bp on A:
    `A = 0.5 x (1000 - 0.0015 A) = $499.625281`.
  - `gfv_aware`, T+3: A = 50% bought 01-09 (restricted to 01-12); 01-10
    target A = 0%, B = 25%. A stays $500, B is bought for $250 by selling
    $250 of the cash sleeve (B restricted to that sale's settlement), cash
    sleeve $250.
  - 9,900 bps on A and B, targets 90% / 10%: `N = 1000 / 1.99 = $502.512563`
    with weights exactly 90% / 10%.
- **Exhausted account:** NAV 0 at an open (e.g. a zero-recovery event on the
  whole book) stops all trading for the rest of the run. `return` is -1 on the
  session NAV reaches 0 and 0 afterwards; exposure, weights, turnover, cost and
  `unsettled_weight` are 0; no NaN/inf; one `account_exhausted` event.
- The ledger's `turnover` is two-way (buys + sells) / NAV, cash-sleeve trades
  included; one-way turnover is computed from `fills`.

Fixtures with hand-computed expectations: `tests/test_screener_engine_0a.py`
and `tests/test_screener_engine_0a_audit.py` (the PR #574 audit and round-2
regressions). The scale test runs 300 symbols x 260 sessions in the default
suite (`immediate` at 15 bp under both PIT policies, `gfv_aware` with a
70-session lag so restrictions span every rebalance, and 9,000 bps); a `slow`
variant runs 500 x 2,750. It rebuilds cash + receivables each session from
the fills and each terminal event's cash consideration, checks every forced
sale against its own symbol's membership, and checks each scheduled open's
allocation (exact sales to the bounded goal, one funding factor for
purchases, no idle funding when it is below 1). Default-path parity with the pre-0A engine is
`tests/test_target_weight_default_parity_0a.py` (240 seeded runs against a
frozen copy of `origin/main`'s engine, `check_exact=True`).

### Delisting dates from the parquet corpus

`config["parquet_delisting_dates"] = True` makes
`get_delisting_dates(..., "parquet")` audit the requested security keys
(`helpers/survivorship.py`, `parquet_delisting_report()` for the structured
form). Semantics (PR #574 round-2):

- A dated `TICKER-YYYYMM` file means the security **terminated**; it does not
  say **when**. A file truncated inside its stamp month (`BSC-200805` ending
  2008-05-01) looks exactly like a complete one, so the last bar is never used
  as the date and no other date (month end, etc.) is inferred. Such a file is
  `terminal_date_unverified`: `is_terminal=True`, `terminal_date=None`,
  `last_bar` informational, listed in the report's `"unverified"`.
- A date is returned only when **authoritative metadata** confirms it:
  `config["parquet_terminal_dates"]` (or the `terminal_dates=` argument), a
  `{security_key: date}` mapping or a `.json` / `.csv` file
  (`security_key`, `terminal_date`), read by `load_terminal_dates()`. This is
  the hook for the Phase 0B terminal-event ledger. The file must agree: last
  bar on or before the date, at most `stale_after_sessions` (5) XNYS sessions
  before it, and (dated files) in the stamp month. Otherwise the record is
  `terminal_date_conflict` (in `"inconsistent"`) and gets no date.
- A bare file that stops early is `data_ended` (stale or missing bars), never
  a delisting. An impossible stamp is `invalid_stamp`; a dated file whose last
  bar is outside its stamp month is `stamp_inconsistent`.
- Until the ledger exists, `get_delisting_dates(..., "parquet")` therefore
  returns `{}` for dated files and logs the unverified ones. With the flag off
  (the default) parquet runs are unchanged.

## Config / CLI

| Key | Default | Meaning |
|---|---|---|
| `portfolio_strategy` | `None` | Name of a `@register_target_weight` plugin; `None` = normal run. CLI `--portfolio-strategy` |
| `portfolio_settlement` | `"settled_only"` | headline series: `"settled_only"`, `"gfv_aware"` or `"immediate"`; all three are always reported |
| `portfolio_settlement_rules` | `[["1900-01-01", 2], ["2024-05-28", 1]]` | `[effective_date, lag]` |
| `portfolio_rebalance_band` | `None` | override the plugin's band |
| `portfolio_cost_bps` | `None` | per-symbol override, e.g. stress `{"VIXY": 20, "SVXY": 20, "SGOV": 5}` |
| `portfolio_symbol_map` | `{}` | provider ticker remap, e.g. `{"vix": "$VIX", "vix3m": "$VIX3M"}` for a Norgate-named corpus. A remap to a *different* instrument (e.g. `{"SGOV": "BIL"}`) runs, but is recorded in `metrics.json["substitutions"]` and flagged on page 1, because the inception and coverage checks then apply to the substitute |
| `portfolio_benchmark_ticker` | `"SPY"` | buy-and-hold comparison (`None`/`""` disables); the cash sleeve is always shown too |
| `portfolio_benchmark_cost_bps` | `5.0` | one-time benchmark entry cost |
| `portfolio_allow_price_only` | `False` | run on `price_only` inputs anyway (see Distributions) |
| `portfolio_allow_benchmark_substitution` | `False` | A benchmark whose data would come from another ticker is refused by default. That happens through `portfolio_symbol_map`, or through a signal role with the benchmark's name, since roles, products and the benchmark share one data key space. `True` runs it anyway, with a warning and a page-1 flag |
| `risk_free_rate` | `0.05` | the repo-wide key; used for the tearsheet's rf Sharpe (`sharpe_rf`). `metrics.json` also keeps `sharpe_rf2` at a fixed 2% for parity with the study |

Invalid `portfolio_*` values refuse the run (`PortfolioConfigError`) before
any data is fetched:

- `portfolio_cost_bps` keys must be the strategy's own product tickers,
  case-sensitive. An unknown key (`"vixy"`) is an error, not an ignored
  entry, so a mistyped stress run cannot complete at the registered cost.
  Every cost must be finite, `>= 0` and `< 10000` bps; the engine enforces
  the same rule on its `cost_bps` argument.
- `portfolio_rebalance_band` must be finite and `>= 0`;
  `portfolio_settlement_rules` must be `[effective_date, lag >= 1]` pairs;
  `portfolio_symbol_map` must map strings to non-empty strings.

From the CLI, the three structured keys take JSON through `--set`:
`portfolio_cost_bps` and `portfolio_symbol_map` a JSON object,
`portfolio_settlement_rules` a JSON array, e.g.
`--set 'portfolio_symbol_map={"vix": "$VIX", "vix3m": "$VIX3M"}'`. Malformed
JSON, an invalid `portfolio_*` value and a data refusal all print one
`[ERROR]` line and exit with status 1. Engine invariant failures
(`FundingViolation`) still raise.

Evaluation sessions are every bar of any product or the benchmark in
`[start_date, end_date]`. The run is refused, with the offending dates listed,
when any of these holds:

- a product, the cash sleeve or the benchmark starts after the first session,
  ends before the last one, or misses a session in between. Pre-inception
  history is never synthesised and the window is never silently shortened;
- a signal input misses a session, or has no history before the first
  session (e.g. a provider history cap such as Polygon's `I:VIX` from
  2023-02-14);
- the timeframe is anything other than daily (`timeframe="D"`, multiplier 1);
- `start_date` is before the plugin's `valid_from` date. The VIX eVRP plugin
  declares `2018-02-28`, because SVXY was a -1x product before then and its
  `-0.5` exposure coefficient would be wrong.

All inputs are fetched `max(pit_warmup_days, 60)` calendar days before
`start_date` so that signals are warm.

With `exposure` set, every risk symbol needs a non-zero coefficient, and each
session may target at most one risk product. Otherwise signed exposure does
not identify the basket; use `exposure=None` (per-product weight band)
instead. A risk product with a positive target that is not held always
triggers a rebalance.

## Run artifacts

```
output/runs/<run_id>/
  config_snapshot.json, overall_portfolio_summary.csv, llm_verdict.json
  analyzer_csvs/<Portfolio>/<Strategy>.csv              executed fills (not round-trip trades)
  analyzer_csvs/<Portfolio>/<Strategy>_equity.csv       daily portfolio NAV
  analyzer_csvs/<Portfolio>/<Strategy>.portfolio.json   marker -> report.py portfolio tearsheet
  portfolio_runs/<Portfolio>/<Strategy>/
     ledger.csv  comparison_ledger.csv  comparison_ledger_<mode>.csv  gfv_restricted_lots.csv
     fills_gfv_aware.csv (the gfv_aware run's fills, paired with gfv_restricted_lots.csv)
     fills.csv  signals.csv  daily_returns.csv  annual_returns.csv  settlement_calendar.csv  metrics.json
```

`python report.py --all output/runs/<run_id>` (or single-file mode on the
fills CSV) writes `detailed_reports/<Portfolio>/<Strategy>/<Strategy>.pdf`
and `.md`. Every figure is built from the **portfolio NAV ledger**:

1. KPIs, NAV vs SPY / cash sleeve / the other two settlement series, and
   drawdown. PRICE-ONLY and SUBSTITUTED INPUT flags sit under the title.
2. Holdings (products, cash sleeve, unsettled receivables), target vs executed
   signed exposure (with sessions where the target was not reached at the
   open), and signal inputs/state.
3. Metrics per period (full period plus the plugin's `report_periods`),
   calendar-year returns, and costs by symbol.
4. Rebalance activity, recent fills, validation results and assumptions.

Reporting conventions worth knowing when reading the tearsheet:

- Activity separates sessions where the rebalance rule *fired*
  (`activity.rebalance_sessions`) from sessions that *executed* a rebalance
  fill (`activity.rebalance_sessions_traded`). While sale proceeds are
  unsettled the rule fires with nothing to trade. Purchases below the dust
  threshold (`1e-14 x capital`) are not written to the fills ledger, as for
  sales and cash parking; the NAV arithmetic is unchanged.
- The band is printed in percentage points (`2 pp`, `2.5 pp`).
- The cash sleeve's own "Sharpe vs cash sleeve" is shown as `—`: against
  itself it differs only by its entry fee. `metrics.json` keeps the raw value.
- With `portfolio_settlement: "immediate"` as the primary run, page 1, the
  Markdown header and the notes mark the result as a non-deployable
  benchmark, and the notes describe same-open reuse instead of settled cash.
- With the benchmark disabled, tiles and notes omit it.

The trade analyzer, Monte Carlo and WFA are not used for these runs. Basket
rebalance fills have no meaningful per-trade P&L, so the report says these
analyses were not run instead of showing numbers.

Metric conventions follow the PR #179 study: CAGR annualises by
`sessions / 252`; drawdown is measured from `max(initial capital, running
peak)`; "Sharpe vs cash sleeve" is annualised mean excess return over the
cash-sleeve product divided by excess volatility. The single-asset
tearsheet's calendar-day CAGR is not used here.

## Reproducing the private VIX eVRP study

The frozen inputs are licensed and private. Stage them into the git-ignored
`output/` tree and never commit them.

```sh
STUDY=<private strategies checkout>/research/vix_evrp_dual_signal

# 1. Stage the frozen CSV panels as per-symbol parquet (verifies SHA256SUMS first).
#    The indices are written as $VIX.parquet / $VIX3M.parquet, which is where the
#    parquet reader looks for I:VIX / I:VIX3M (#521).
python scripts/vix_evrp_stage_frozen_inputs.py --study-dir "$STUDY"

# 2. Engine run through the normal CLI
python main.py --provider parquet --parquet-dir output/frozen_inputs/vix_evrp_pr179 \
  --start 2020-05-28 --end 2026-04-22 --capital 100000 \
  --portfolio-strategy "VIX eVRP Dual (SGOV funded)" --name vix-evrp-pr179

# 3. Native report
python report.py --all output/runs/vix-evrp-pr179_<timestamp>

# 4. Reference ledger from the study's own simulator, written to scratch
python "$STUDY/sgov_study.py" --output /tmp/vix_evrp_reference

# 5. Parity
python scripts/vix_evrp_parity.py --run-dir output/runs/vix-evrp-pr179_<timestamp> \
  --reference-dir /tmp/vix_evrp_reference
```

The parity script checks session dates, the settlement calendar, the daily
ledger (NAV, return, cash, receivables, shares and weights per product,
signed target, close exposure, cost, turnover, unfilled-target flag), the
immediate-settlement, SGOV and SPY return paths, and every period metric in
the study's `metrics.csv`. The reference ledgers are written with 12
significant digits, so ledger values are compared at `rtol = 1e-10`. Metrics
are recomputed at full precision and compared at `atol = 1e-9`. Booleans and
counts must match exactly.

Repeat the engine command with a different run name and
`--set 'portfolio_cost_bps={"VIXY":20,"SVXY":20,"SGOV":5}'` to produce the
stress run. Run the same report and parity commands on that directory. Each
run writes the primary ledger and the alternate settlement ledger
(`comparison_ledger.csv`). Same-open proceeds reuse is a non-deployable
benchmark for this cash account. At baseline, parity compares to
`dual_combined_settled_only_vol5_sgov1.csv` and
`dual_combined_immediate_benchmark_vol5_sgov1.csv`. At stress it selects
their `vol20_sgov5` twins. Both normalized NAV and daily returns use
`abs(error) <= 1e-10 + 1e-10 * abs(reference)`. The reference SGOV
buy-and-hold path includes only the baseline fee, so the parity checker
compares that benchmark only at baseline.

The frozen replay passes 211 checks at baseline and 173 under stress,
including the full daily ledger for both settlement modes at both fee levels.

### Differences and limitations

* **Settlement calendar.** XNYS sessions from `exchange-calendars` 4.10.1
  intersect US federal bank days, including beyond the end of the price
  history. The runner rejects missing market sessions, invalid signal targets,
  and duplicate dates. SPY warmup prices use consecutive XNYS sessions.
* **Staged OHLCV.** The frozen panel carries only Open/Close. The staging
  script sets High/Low to max/min(Open, Close) and Volume to 0 to fit the
  provider schema. The engine reads only Open and Close.
* **Evidence limits, unchanged from the study.** Adjusted-price
  distribution treatment, a conservative rather than broker-certified
  settlement calendar, fractional units, no independent holdout, no
  walk-forward or Monte Carlo validation. This is research only: no paper
  or live activation.
