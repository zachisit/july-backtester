"""Run after gotobi_collect.py. Fixed grid and training policy in protocol.md."""

import sys, itertools
from pathlib import Path
import numpy as np, pandas as pd

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
import data_gate as g

g.verify()
out = root / "output/gotobi_v2"
axes = [[50, 53, 55, 57, 60], [65, 70, 80, 90, 105], [8, 12, 16, 24], [8, 16, 24, 0]]
grid = np.array(list(itertools.product(*axes)))
labels = pd.DataFrame(grid, columns=["entry", "exit", "stop", "tp"])
for col in ["entry", "exit"]:
    labels[col] = labels[col].map(lambda x: f"{9 + x // 60:02}:{x % 60:02}")
ix = np.array(list(itertools.product(*[range(len(a)) for a in axes])))
adj = (np.abs(ix[:, None] - ix).sum(2) <= 1).astype(float)
adj /= adj.sum(1, keepdims=True)
base = np.where((grid == [55, 90, 12, 0]).all(1))[0][0]
h = pd.to_datetime(pd.read_csv(root / "holidays.csv").iloc[:, 0])
days = pd.date_range("2010-01-01", "2026-12-24")
nom = days[(days.day % 5 == 0) | ((days.month == 2) & days.is_month_end)]
biz = days[(days.day_of_week < 5) & ~days.isin(h)]
dates = biz[biz.searchsorted(nom, side="right") - 1].unique()


def play(t, b, a, delay):
    ans = np.empty((5, 5, 4, 4))
    ends = t.searchsorted(np.array(axes[1]) * 60 + delay)
    for i, start in enumerate(axes[0]):
        k = t.searchsorted(start * 60 + delay)
        move = np.round((b[k] - a[k:]) * 100, 6)
        down = np.maximum.accumulate(-move)
        up = np.maximum.accumulate(move)
        stop = down.searchsorted(axes[2])
        tp = up.searchsorted([8, 16, 24, np.inf])
        hit = np.minimum(
            np.minimum(stop[None, :, None], tp[None, None, :]),
            (ends - k)[:, None, None],
        )
        ans[i] = np.minimum(move[hit], np.array([8, 16, 24, np.inf]))
    return ans.ravel()


rows = []
late = []
audit = []
valid = []
for day in dates:
    raw = g.gotobi_window(day)
    good = raw[(raw[:, 1] > 0) & (raw[:, 2] >= raw[:, 1])]
    t, b, a = good.T
    t = t / 1e9
    times = np.array(axes[0] + axes[1]) * 60
    ok = all(t.searchsorted(s) < t.searchsorted(s + 60) for s in times)
    gap = np.diff(t).max() if len(t) > 1 else np.nan
    audit.append([day, len(raw), len(good), ok, gap])
    if not ok:
        continue
    valid.append(day)
    rows.append(play(t, b, a, 0))
    if len(rows) % 40 == 1:
        for j in [0, 137, 201, base, 399]:
            start, end, stop, target = grid[j]
            k = t.searchsorted(start * 60)
            for ts, ask in zip(t[k:], a[k:]):
                pnl = round((b[k] - ask) * 100, 6)
                if target and pnl >= target:
                    pnl = target
                    break
                if pnl <= -stop or ts >= end * 60:
                    break
            assert rows[-1][j] == pnl
    late.append(play(t, b, a, 1) if t[-1] >= 6301 else np.full(400, np.nan))
audit = pd.DataFrame(
    audit, columns=["date", "raw", "valid", "included", "gap"]
).set_index("date")
audit.to_csv(out / "coverage.csv")
print("coverage", len(audit), len(rows), audit.raw.sum(), audit.valid.sum(), flush=True)
idx = pd.DatetimeIndex(valid)
months = pd.period_range("2010-01", "2026-12", freq="M")


def monthly(ret):
    return (
        pd.DataFrame(1 + ret, index=idx)
        .groupby(idx.to_period("M"))
        .prod()
        .reindex(months, fill_value=1)
        - 1
    ).values


def sr(m):
    return np.sqrt(12) * m.mean(0) / m.std(0, ddof=1)


pip = np.array(rows) - 0.9
risk = 0.005 / grid[:, 2]
M = monthly(pip * risk)
scores = sr(M)
train = sr(M[:72])
frozen = (adj @ train).argmax()
winner = scores.argmax()
walk = np.zeros(len(idx), int)
choices = []
for year in range(2016, 2027):
    s = sr(M[months.year < year])
    pick = (adj @ s).argmax()
    walk[idx.year == year] = pick
    choices.append(
        [year, pick, s[pick], (adj @ s)[pick], sr(M[months.year == year])[pick]]
    )
folds = pd.DataFrame(choices, columns=["year", "id", "train", "local", "test"]).join(
    labels, on="id"
)
folds.to_csv(out / "walk.csv", index=False)
table = labels.assign(
    full=scores,
    training=train,
    post=sr(M[72:]),
    nearby=adj @ scores,
    extra=sr(monthly((pip - 0.5) * risk)),
    mean=pip.mean(0),
    win=(pip > 0).mean(0),
)
table.to_csv(out / "grid.csv")
print("base frozen peak", base, frozen, winner, "above", sum(scores > 1.5))
print(table.loc[[base, frozen, winner]].round(3).to_string())
print(folds.round(2).to_string())
print("peak neighborhood", scores[adj[winner] > 0])


def metrics(p, r):
    m = (1 + r).groupby(r.index.to_period("M")).prod() - 1
    m = m.reindex(
        pd.period_range(
            str(r.index.year.min()) + "-01", str(r.index.year.max()) + "-12", freq="M"
        ),
        fill_value=0,
    )
    e = (1 + r).cumprod()
    return dict(
        n=len(p),
        mean=p.mean(),
        total=p.sum(),
        win=(p > 1e-7).mean(),
        pf=-p[p > 0].sum() / p[p < 0].sum(),
        sharpe=sr(m.values),
        cagr=e.iloc[-1] ** (12 / len(m)) - 1,
        ret=e.iloc[-1] - 1,
        dd=(e / e.cummax().clip(lower=1) - 1).min(),
        worst=p.min(),
        best=p.max(),
        positive=(m > 0).sum(),
    )


stats = []
annual = {}
trades = pd.DataFrame(index=idx)
for name, j in [
    ("original", base),
    ("frozen", frozen),
    ("adaptive", walk),
    ("hindsight", winner),
]:
    sl = (np.arange(len(idx)), j)
    p = pd.Series(pip[sl], idx)
    trades[name] = p
    trades[name + "_ret"] = p * risk[j]
    for case, v in [
        ("base", p),
        ("extra", p - 0.5),
        ("delay", pd.Series(np.array(late)[sl] - 0.9, idx)),
        ("clean", p.where(audit.gap.reindex(idx) <= 60)),
    ]:
        r = v * risk[j]
        for lo, hi in [
            (2010, 2026),
            (2016, 2026),
            (2016, 2020),
            (2021, 2026),
            (2023, 2026),
        ]:
            if name == "adaptive" and lo < 2016:
                continue
            mask = (idx.year >= lo) & (idx.year <= hi) & v.notna()
            stats.append(
                dict(
                    rule=name,
                    case=case,
                    period=f"{lo}-{hi}",
                    **metrics(v[mask], r[mask]),
                )
            )
        if case == "base":
            annual[name] = (1 + r).groupby(idx.year).prod() - 1
trades.loc[:"2015", ["adaptive", "adaptive_ret"]] = np.nan
trades.to_csv(out / "pips_and_returns.csv")
if (root / "output/gotobi/quote_trades.csv").exists():
    old = pd.read_csv(
        root / "output/gotobi/quote_trades.csv", index_col=0, parse_dates=True
    )
    matched = trades.index.intersection(old.index)
    diff = (trades.original.loc[matched] - old.commission.loc[matched]).abs()
    print(
        "prior overlap",
        len(matched),
        "different",
        sum(diff > 0.0001),
        "max",
        diff.max(),
    )
years = pd.DataFrame(annual)
years.loc[:2015, "adaptive"] = np.nan
years.to_csv(out / "annual.csv")
print((years * 100).round(2).to_string())
results = pd.DataFrame(stats)
results.to_csv(out / "stats.csv", index=False)
print(
    results.query("period=='2016-2026' or (case=='base' and period=='2010-2026')")
    .round(4)
    .to_string(index=False)
)
A = monthly(trades[["original_ret", "frozen_ret", "adaptive_ret"]].values)[72:]
rng = np.random.default_rng(955)
blocks = (rng.integers(132, size=(10000, 44, 1)) + np.arange(3)) % 132
bs = sr(A[blocks.reshape(10000, -1)].transpose(1, 0, 2))
print(
    "CI",
    np.percentile(bs, [2.5, 97.5], axis=0),
    "delta",
    np.percentile(bs[:, 2] - bs[:, 0], [2.5, 97.5]),
)
np.savetxt(out / "bootstrap.csv", bs, delimiter=",", header="original,frozen,adaptive")
# Joint null bootstrap keeps dependencies between all 400 settings.
centered = M - M.mean(0)
maxima = []
for batch in range(100):
    ids = (rng.integers(len(M), size=(50, len(M) // 3, 1)) + np.arange(3)) % len(M)
    maxima.extend(sr(centered[ids.reshape(50, -1)].transpose(1, 0, 2)).max(1))
print("joint null p for any positive edge", (1 + sum(maxima >= scores.max())) / 5001)
np.savetxt(out / "null_max.csv", maxima)
import matplotlib.pyplot as plt

fig, (a, b) = plt.subplots(
    2, 1, figsize=(10, 6), layout="constrained", height_ratios=[2, 1], sharex=True
)
for key, label, col in [
    ("original", "Original", "#697481"),
    ("frozen", "Frozen after 2015", "#007875"),
    ("adaptive", "Annual selection", "#ba4b18"),
]:
    e = (1 + trades.loc["2016":, key + "_ret"]).cumprod()
    a.plot(e * 100 - 100, label=label, color=col)
    b.plot((e / e.cummax().clip(lower=1) - 1) * 100, color=col)
a.legend(frameon=False)
a.set_title("USD/JPY Gotobi   |   2016–2026 tick replay after costs", loc="left")
a.set_ylabel("Cumulative return (%)")
b.set_ylabel("Drawdown (%)")
for ax in (a, b):
    ax.grid(axis="y", alpha=0.2)
    ax.spines[["top", "right"]].set_visible(False)
fig.savefig(out / "walk.png", dpi=145)
