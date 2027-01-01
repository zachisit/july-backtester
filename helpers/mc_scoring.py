# helpers/mc_scoring.py
"""Monte Carlo scoring v2 (issue #429).

Replaces the scoring in ``helpers/monte_carlo.py::analyze_mc_results`` (kept
unchanged for comparison; its output is stored as ``mc_score_legacy``).

Why v2: the legacy performance test ("historical P&L >= 5th percentile of the
bootstrap") passes ~95% of the time for ANY strategy, because the bootstrap is
centred on the historical sum. And the legacy drawdown test compared the
daily mark-to-market drawdown against a closed-trade drawdown distribution.

The score runs from -3 to +4; "Robust" means no flags. "DD Understated" is no
longer scored (#768): the historical drawdown is below the simulated median
about half the time with nothing wrong. ``mc_dd_rank`` reports where it ranks.
"""
import numpy as np

from helpers.monte_carlo import _equity_and_drawdown

EDGE_P_THRESHOLD = 0.05
MODERATE_TAIL_DD = 0.50
HIGH_TAIL_DD = 0.80
TAIL_BLOCK_DAYS = 21  # one trading month
_MIN_BOOT = 1000


def bootstrap_mean_pvalue(trade_pnl_list, n_boot=_MIN_BOOT, rng=None,
                          sampling="iid", block_size=None):
    """One-sided bootstrap p-value for H0: mean trade P&L <= 0.

    Resamples the DEMEANED trade P&L (null distribution with mean 0) and
    returns P(resampled mean >= observed mean), with +1 smoothing so p > 0.
    Chosen over "share of paths below initial capital" because it is a proper
    significance test with a fixed, interpretable threshold (p < 0.05).
    ``sampling="block"`` uses circular blocks, matching the MC resampler and
    preserving serial dependence in the edge test as well as the risk tests.
    """
    pnl = np.asarray(trade_pnl_list, dtype=float)
    n = len(pnl)
    if n < 2:
        return 1.0
    gen = rng if rng is not None else np.random
    centered = pnl - pnl.mean()
    draw = gen.integers if hasattr(gen, "integers") else gen.randint
    # Chunked so the index matrix stays ~<=2M entries per draw: an intraday run
    # with 50k trades would otherwise allocate n_boot x n ints (~400MB) per worker.
    chunk = max(1, min(n_boot, 2_000_000 // n))
    hits, done = 0, 0
    if sampling == "block":
        size = max(1, min(n, int(block_size or max(1, int(n ** 0.5)))))
        n_blocks = int(np.ceil(n / size))
        # Prefix sums let each sampled block contribute its sum without
        # allocating a bootstrap x trades matrix of expanded block indices.
        prefix = np.concatenate(([0.0], np.cumsum(np.tile(centered, 2))))
        starts = np.arange(n)
        block_sums = prefix[starts + size] - prefix[starts]
        remainder = n - (n_blocks - 1) * size
        last_sums = prefix[starts + remainder] - prefix[starts]
    while done < n_boot:
        k = min(chunk, n_boot - done)
        if sampling == "block":
            indices = draw(0, n, size=(k, n_blocks))
            totals = block_sums[indices[:, :-1]].sum(axis=1) + last_sums[indices[:, -1]]
            boot_means = totals / n
        else:
            boot_means = centered[draw(0, n, size=(k, n))].mean(axis=1)
        hits += int(np.sum(boot_means >= pnl.mean()))
        done += k
    return float((hits + 1) / (n_boot + 1))


def closed_trade_drawdown(trade_pnl_list, initial_capital):
    """Max drawdown of the closed-trade equity path (same measure as the MC).

    ``trade_pnl_list`` must be in chronological ExitDate order.
    """
    _, dd = _equity_and_drawdown(np.asarray(trade_pnl_list, dtype=float), initial_capital)
    return float(dd)


def _max_drawdowns(growth):
    """Max drawdown of each compounded path; ``growth`` (1 + return) has one path per row.

    Follows each path as a share of its running peak, which can't overflow. A
    path that reaches zero stays there, so losses above 100% keep their size.
    """
    level = lowest = np.ones(len(growth))
    for day in growth.T:
        level = np.where(level > 0, np.minimum(level * day, 1.0), level)
        lowest = np.minimum(lowest, level)
    return 1 - lowest


def simulate_daily_drawdowns(timeline, initial_capital, num_simulations=1000,
                             rng=None, block_days=TAIL_BLOCK_DAYS):
    """Resample the account's daily returns into max drawdowns.

    Shuffling trade P&L in dollars puts late, large trades on the small starting
    balance (drawdown too high) and treats positions held together as separate
    (too low). Daily account returns have neither problem.
    ``block_days`` is the length in trading days of the circular blocks drawn,
    converted to the curve's own spacing (21 days = 4 weekly returns). 1 = single
    returns, which understates the risk when losses cluster.

    Returns ``(historical max drawdown, simulated max drawdowns, returns per
    block)``, all ``None`` when the curve can't be resampled: a single day,
    infinite equity or no starting capital.
    """
    unavailable = (None, None, None)
    if timeline is None or initial_capital <= 0:
        return unavailable
    equity = timeline.dropna()
    equity = equity.groupby(equity.index.normalize()).last()
    # Returns are undefined after a wiped-out account: end on that day.
    wiped = np.flatnonzero(equity <= 0)
    if len(wiped):
        equity = equity.iloc[:wiped[0] + 1]
    n = len(equity)
    if not np.isfinite(equity).all() or (n < 2 and not len(wiped)):
        return unavailable
    growth = equity.to_numpy(dtype=float) / np.append(float(initial_capital), equity[:-1])

    days = equity.index.tz_localize(None).to_numpy().astype("datetime64[D]")
    spacing = np.median(np.busday_count(days[:-1], days[1:])) if n > 1 else 1
    size = min(n, max(1, round(block_days / max(1, spacing))))
    n_blocks = int(np.ceil(n / size))
    gen = rng if rng is not None else np.random.default_rng()
    simulated = []
    chunk = max(1, 2_000_000 // n)  # bounds the paths held in memory at once
    for done in range(0, num_simulations, chunk):
        k = min(chunk, num_simulations - done)
        starts = gen.integers(0, n, size=(k, n_blocks))
        picks = ((starts[:, :, None] + np.arange(size)) % n).reshape(k, -1)[:, :n]
        simulated.append(_max_drawdowns(growth[picks]))
    return float(_max_drawdowns(growth[None, :])[0]), np.concatenate(simulated), size


def analyze_mc_results_v2(result, mc_results, trade_pnl_list, rng=None, n_boot=None,
                          sampling="iid", block_size=None, daily_drawdowns=None):
    """Score a strategy against its Monte Carlo results.

    Points (-3..+4):
      1. Edge test: bootstrap p-value of mean P&L < 0.05 -> +2, else -1
         ("No Significant Edge").
      2. Tail risk: MC 95th pct DD < 50% -> +2; < 80% -> -1
         ("Moderate Tail Risk"); else -2 ("High Tail Risk").

    ``daily_drawdowns`` is the result of ``simulate_daily_drawdowns``; without
    simulated drawdowns in it the tail test adds no points ("Tail Risk N/A").
    ``None`` uses the closed-trade drawdowns in ``mc_results``, for profits that
    don't scale with the account. ``mc_dd_rank`` is the share of simulated
    drawdowns no deeper than the historical one, for information only.
    ``rng`` is an optional numpy Generator for reproducibility.
    """
    if mc_results is None:
        return {"mc_verdict": "N/A (Low Trades)", "mc_score": 0}

    closed_dd = closed_trade_drawdown(trade_pnl_list, result['initial_capital'])
    if daily_drawdowns is None:
        method, hist_dd, tail_dds = "closed trades", closed_dd, mc_results['max_drawdowns']
        block = 1
        if sampling == "block":
            block = int(block_size or max(1, int(len(trade_pnl_list) ** 0.5)))
    else:
        method = "daily returns"
        hist_dd, tail_dds, block = daily_drawdowns

    p_val = bootstrap_mean_pvalue(trade_pnl_list, n_boot or _MIN_BOOT, rng,
                                  sampling=sampling, block_size=block_size)

    score = 0
    verdicts = []

    if p_val < EDGE_P_THRESHOLD:
        score += 2
    else:
        score -= 1
        verdicts.append("No Significant Edge")

    tail_dd = dd_rank = None
    if tail_dds is None:
        verdicts.append("Tail Risk N/A")
    else:
        tail_dd = float(np.percentile(tail_dds, 95))
        dd_rank = float(np.mean(tail_dds <= hist_dd))
        if tail_dd < MODERATE_TAIL_DD:
            score += 2
        elif tail_dd < HIGH_TAIL_DD:
            score -= 1
            verdicts.append("Moderate Tail Risk")
        else:
            score -= 2
            verdicts.append("High Tail Risk")

    return {
        "mc_verdict": ", ".join(verdicts) if verdicts else "Robust",
        "mc_score": score,
        "mc_edge_pvalue": round(p_val, 4),
        "mc_closed_trade_dd": round(closed_dd, 4),
        "mc_tail_dd": None if tail_dd is None else round(tail_dd, 4),
        "mc_tail_method": method,
        "mc_tail_block": block,
        "mc_dd_rank": None if dd_rank is None else round(dd_rank, 4),
    }
