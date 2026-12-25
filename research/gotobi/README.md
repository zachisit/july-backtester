# USD/JPY Gotobi around the Tokyo fix

The short trade worked in the 2016–2026 historical replay. The annual selection improved Sharpe and reduced drawdown while earning a lower compounded return. The early years lost money. No live execution or production integration is included.

The economic motivation comes from Ito and Yamada (2017), [Puzzles in the Tokyo fixing in the forex market: Order imbalances and Bank pricing](https://doi.org/10.1016/j.jinteco.2017.09.005). Credit for the particular calendar, entry, exit and stop goes to the community member who shared the rule. The parameter search is our own.

## What to trade in the simulation

Use the 5th, 10th, 15th, 20th, 25th and 30th of each month, replacing February 30 with February month-end. Move weekends and [Japanese national holidays](https://www8.cao.go.jp/chosei/shukujitsu/gaiyou.html) back to the preceding business day. The included dates are extracted from the [Cabinet Office CSV](https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv), restricted to 2010–2026. Deduplicate adjusted dates. No extra bank closures are assumed.

Sell USD/JPY at the first valid bid at or after 09:55 JST (00:55 UTC). The original covers at 10:30 JST or the first ask 12 pips above entry. One pip is 0.01 yen. The tick engine retains provider order for ties, discards crossed or nonpositive quotes, allows adverse stop overshoot and caps favorable target fills. Deduct 0.2 pip slippage and 0.7 pip commission per round trip in addition to the observed spread. Each return is net pips times 0.005 divided by stop pips. A gap can lose more than 0.5%. No interest, taxes, margin constraints, liquidity guarantees or broker-specific fills are modeled.

## Results on 765 common dates in 2016–2026

| Rule | Tokyo exit | Stop / target in pips | Net pips/trade | Sharpe | CAGR | Max closed DD |
|---|---|---|---:|---:|---:|---:|
| Original | 10:30 | 12 / none | 1.33 | 0.88 | 3.84% | −6.97% |
| Frozen after 2015 | 10:45 | 16 / 24 | 1.75 | 1.10 | 3.81% | −4.64% |
| Annual walk-forward | varies | varies | 1.97 | 1.28 | 2.95% | −3.85% |
| Full-history winner | 10:20 | 24 / 24 | 2.24 | 1.71 | 3.28% | −1.47% |

![Walk-forward comparison](reference/walk.png)

The [protocol](protocol.md) defines the 400 combinations. Annual selection uses prior years only and averages Sharpe over immediate grid neighbors including the rule itself. It always selects a rule even when every training score is negative. See [yearly choices](reference/walk.csv). The walk-forward Sharpe fell to 0.95 with another half pip of cost and 1.12 with one second of delay. Three-month block resampling of realized returns gave a 95% interval of 0.69–1.90. This history was already explored. The 1.5 objective failed validation.

Through December 24, 2026, 1,190 of 1,219 scheduled dates had quotes in every required entry and exit minute. Applying this common coverage filter uses future data availability and can introduce selection bias. The December stub counts as one month. Sharpe uses compounded calendar months, sample standard deviation and zero cash yield. The best 2010–2026 Sharpe was 0.75, with a centered joint bootstrap p-value of 0.059 for the maximum across the grid. Median entry spread was 2.2 pips in 2010–15 and 0.5 later. Feed composition may have changed.

## Reproduce

From this directory use a fresh Python 3.12 environment. The offline check only needs pandas. It recomputes Sharpe and drawdown from the supplied derived ledger.

```sh
rtk proxy python -m pip install -r requirements.txt
rtk proxy python verify_results.py
```

For raw replay set POLYGON_API_KEY in the environment or this directory's ignored .env. Use a [Massive forex quotes](https://massive.com/docs/rest/forex/quotes/quotes) subscription covering the dates. Check plan limits before running. The collector requests roughly 1,219 windows with 12 workers. Reruns reuse local files. Use a fresh checkout to refresh. Raw prices and credentials stay local. All vendor reads go through the standalone data_gate.py here.

```sh
rtk proxy python gotobi_collect.py
rtk proxy python gotobi_walk.py
rtk proxy python gotobi_audit.py
rtk proxy python verify_results.py --compare
```

Optional original study with weekday controls, 10,000 random calendars, holiday cross-check and separate minute and quote replays through October 2026. Fetch requests about 778 additional quote windows and 202 monthly bar windows. Run before the walk script to also compare overlapping trades. Its coverage differs because the trading window is shorter. Its monthly Sharpe uses summed monthly pips.

```sh
rtk proxy python gotobi_fx.py fetch
rtk proxy python gotobi_fx.py quotes
rtk proxy python verify_results.py --compare --baseline
```

Generated files go under output. Compare against [reference](reference) for the coverage, returns, grid (tp=0 means unlimited), annual folds, stress tests and baseline. Vendor revisions may cause differences. The offline check verifies accounting only. A new download independently checks the source replay.
