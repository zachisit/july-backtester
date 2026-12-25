from pathlib import Path
import sys, concurrent.futures as cf
import numpy as np, pandas as pd

root = Path(__file__).resolve().parent
out = root / "output"
sys.path[:0] = [str(root), str(out / "gotobi_lib")]
import data_gate as g, jpholiday

g.verify()
dest = out / "gotobi"
dest.mkdir(exist_ok=True)
h = pd.to_datetime(pd.read_csv(root / "holidays.csv").iloc[:, 0])
days = pd.date_range("2010-01-01", "2026-10-31")
nom = days[(days.day % 5 == 0) | ((days.month == 2) & days.is_month_end)]
biz = days[(days.day_of_week < 5) & ~days.isin(h)]
dates = biz[biz.searchsorted(nom, side="right") - 1]
target = dates[dates.year >= 2016].unique()


def fetch(d):
    path = out / f"gt{d.date()}.csv.gz"
    if path.exists():
        return
    a = d.tz_localize("UTC") + pd.Timedelta(minutes=55)
    q = g.get_massive_usdjpy_window(a, a + pd.Timedelta(minutes=36), True)
    if q:
        pd.DataFrame(q).to_csv(path, index=False)


if "fetch" in sys.argv:
    with cf.ThreadPoolExecutor(8) as pool:
        for i in pool.map(fetch, target):
            pass
    g.collect_minutes()
    sys.exit()
x = g.get_gotobi_sample()
print(x.shape, len(target))
from scipy.stats import ttest_1samp, ttest_ind


def save(z, name):
    z.to_csv(dest / (name + ".csv"), float_format="%.7f")


def stats(s):
    n = len(s)
    w = s[s > 0]
    l = s[s < 0]
    t = ttest_1samp(s, 0)
    eq = (1 + s * 0.005 / 12).cumprod()
    dd = eq / eq.cummax().clip(lower=1) - 1
    return dict(
        n=n,
        total=s.sum(),
        mean=s.mean(),
        median=s.median(),
        sd=s.std(),
        win=len(w) / n,
        avg_win=w.mean(),
        avg_loss=l.mean(),
        pf=-w.sum() / l.sum(),
        best=s.max(),
        worst=s.min(),
        t=t.statistic,
        p=t.pvalue,
        ret=eq.iloc[-1] - 1,
        dd=dd.min(),
        dd_pips=(s.cumsum() - s.cumsum().cummax().clip(lower=0)).min(),
        streak=(s < 0).groupby((s >= 0).cumsum()).sum().max(),
    )


def year(s):
    return pd.DataFrame({k: stats(a) for k, a in s.groupby(s.index.year)}).T


def overview(s):
    m = (
        s.groupby(s.index.to_period("M"))
        .sum()
        .reindex(pd.period_range("2016-01", "2026-10", freq="M"), fill_value=0)
    )
    a = stats(s)
    a.update(
        cagr=(1 + a["ret"]) ** (12 / 130) - 1,
        monthly_sharpe=m.mean() / m.std() * 12**0.5,
        positive_months=(m > 0).sum(),
        best_month=m.max(),
        worst_month=m.min(),
    )
    return a


x["date"] = x.index.normalize()
z = x.groupby("date")
d = pd.DataFrame(
    dict(
        count=z.size(),
        entry=z.o.first(),
        exit=z.o.last(),
        high=x[x.index.minute != 30].groupby("date").h.max(),
    )
)
d = d[(d["count"] == 36) & (d.index.day_of_week < 5)].copy()
d["stop"] = d.high >= d.entry + 0.12 - 1e-9
d["gross"] = np.where(d.stop, -12, (d.entry - d.exit) * 100).round(6)
d["net"] = d.gross - 0.7
d["commission"] = d.net - 0.7
d["event"] = d.index.isin(dates)
save(d, "daily")
a = d.loc["2016":]
e = a[a.event].copy()
c = a[~a.event].net
print("omitted", target.difference(e.index), "control", len(c), "stops", e.stop.sum())
# Independent holiday roll and sequential simulator
import datetime as dt, calendar

other = set()
for y in range(2016, 2027):
    for m in range(1, 13 if y < 2026 else 11):
        for i in (5, 10, 15, 20, 25, min(30, calendar.monthrange(y, m)[1])):
            day = dt.date(y, m, i)
            while day.weekday() > 4 or jpholiday.is_holiday(day):
                day -= dt.timedelta(days=1)
            other.add(pd.Timestamp(day))
print("calendar differences", other.symmetric_difference(set(target)))
replay = {}
for day in sorted(other):
    bars = x.loc[str(day.date())]
    if len(bars) != 36:
        continue
    sell = bars.o.iloc[0]
    for high in bars.h.iloc[:-1]:
        if round(high - sell, 7) >= 0.12:
            replay[day] = -12.7
            break
    else:
        replay[day] = 100 * (sell - bars.o.iloc[-1]) - 0.7
r = pd.Series(replay)
assert np.allclose(
    r.loc[r.index.intersection(e.index)], e.net.reindex(r.index.intersection(e.index))
)
print("rebuild", len(r), r.mean(), ttest_ind(e.net, c, equal_var=False))
summary = {
    k: overview(s)
    for k, s in [
        ("gross", e.gross),
        ("fixed", e.net),
        ("commission", e.commission),
        ("control", c),
    ]
}
for k, s in [
    ("pre2016", d.loc[:"2015"].query("event").net),
    ("early", e.net.loc[:"2020-04"]),
    ("since2018", e.net.loc["2018":]),
    ("moved", e.net[~e.index.isin(nom)]),
    ("unmoved", e.net[e.index.isin(nom)]),
    ("rebuild", r),
]:
    summary[k] = stats(s)
for k in [-2, -1, 1, 2]:
    pos = biz.get_indexer(target) + k
    idx = biz[(pos[pos < len(biz)])]
    summary["shift" + str(k)] = stats(a.net.reindex(idx).dropna())
rng = np.random.default_rng(955)
v = a.net.to_numpy()
sim = np.array([rng.choice(v, len(e), replace=False).mean() for _ in range(10000)])
print("random", sim.max(), np.percentile(sim, 99), sum(sim >= e.net.mean()))
save(pd.Series(sim), "placebo")
save(pd.DataFrame(summary).T, "summary")
save(
    pd.DataFrame(
        {"original": nom, "date": dates, "minutes": z.size().reindex(dates).to_numpy()}
    ),
    "calendar",
)
save(e[["net", "commission"]].resample("ME").sum(), "monthly")
save(year(e.net), "annual")
save(year(e.commission), "annual_commission")
save(e, "trades")
print(pd.DataFrame(summary).T.round(4).to_string())
print(year(e.net).round(3).to_string())
if "quotes" in sys.argv:
    rows = {}
    for day in target:
        if not (out / f"gt{day.date()}.csv.gz").exists():
            continue
        q = g.get_gotobi_sample(day)
        t = day + pd.Timedelta(minutes=55)
        end = t + pd.Timedelta(minutes=35)
        valid = (q.bid_price > 0) & (q.ask_price >= q.bid_price)
        b = q.loc[valid]
        if b.empty or b.index[0] >= t + pd.Timedelta(minutes=1) or b.index[-1] < end:
            continue
        sell = b.bid_price.iloc[0]
        j = b[(b.ask_price >= sell + 0.12 - 1e-9) | (b.index >= end)]
        buy = j.ask_price.iloc[0]
        rows[day] = dict(
            sell=sell,
            buy=buy,
            stop=j.index[0] < end,
            time=j.index[0],
            quotes=len(q),
            invalid=(~valid).sum(),
            spread=100 * (b.ask_price.iloc[0] - sell),
            delay=(b.index[0] - t).total_seconds(),
            gap=b.index.to_series().diff().max().total_seconds(),
            net=round((sell - buy) * 100, 6) - 0.2,
        )
    u = pd.DataFrame.from_dict(rows, orient="index")
    u["commission"] = u.net - 0.7
    save(u, "quote_trades")
    print(u.describe().to_string(), u.stop.sum(), target.difference(u.index))
    for k in ("net", "commission"):
        summary["quotes_" + k] = overview(u[k])
        save(year(u[k]), "quotes_year_" + k)
    save(pd.DataFrame(summary).T, "summary")
    print(pd.DataFrame(summary).T.tail(2).to_string())
    print(year(u.net).round(3).to_string())
    both = e.join(u, lsuffix="_bar", rsuffix="_tick", how="inner")
    save(both, "matched")
    for label, tab in [("quotes", u), ("bars", e)]:
        s = tab.commission
        month = s.resample("ME").agg(["sum", "count"])
        blocks = np.random.default_rng(955).integers(
            len(month), size=(10000, len(month))
        )
        boot = month["sum"].to_numpy()[blocks].sum(1) / month["count"].to_numpy()[
            blocks
        ].sum(1)
        print(label, "CI", np.percentile(boot, [2.5, 97.5]))
        save(tab[["net", "commission"]].resample("ME").sum(), label + "_monthly")
    import matplotlib.pyplot as plt

    fig, (ax, bx) = plt.subplots(
        2, 1, figsize=(11, 6), sharex=True, height_ratios=[2, 1], layout="constrained"
    )
    for label, tab, col in [
        ("Fixed spread", e, "#235aaa"),
        ("Bid/ask replay", u, "#b34816"),
    ]:
        wealth = (1 + tab.commission * 0.005 / 12).cumprod()
        ax.plot(100 * (wealth - 1), label=label, color=col)
        bx.plot(100 * (wealth / wealth.cummax().clip(lower=1) - 1), color=col)
    ax.legend(frameon=False)
    ax.set_title(
        "USD/JPY Gotobi     |     0.5% risk per 12 pips, after commission", loc="left"
    )
    ax.set_ylabel("Cumulative return (%)")
    bx.set_ylabel("Drawdown (%)")
    for axis in (ax, bx):
        axis.grid(axis="y", alpha=0.2)
        axis.spines[["top", "right"]].set_visible(False)
    fig.savefig(dest / "performance.png", dpi=155)
