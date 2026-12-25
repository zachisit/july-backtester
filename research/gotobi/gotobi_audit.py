from pathlib import Path
import sys, pandas as pd, numpy as np

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
import data_gate as g

g.verify()
folder = root / "output/gotobi_v2"
x = pd.read_csv(folder / "pips_and_returns.csv", index_col=0, parse_dates=True)
checks = []
for day in x.index:
    raw = g.gotobi_window(day)
    q = raw[(raw[:, 1] > 0) & (raw[:, 2] >= raw[:, 1])]
    t, b, a = q.T
    i = t.searchsorted(3300e9)
    j = t.searchsorted(4800e9)
    checks.append(
        [
            (a[i] - b[i]) * 100,
            np.median(a - b) * 100,
            (b[i] - a[j]) * 100,
            (b[i] + a[i] - a[j] - b[j]) * 50,
        ]
    )
x[["spread", "typical", "timed", "mid"]] = checks
if (root / "output/gotobi/quote_trades.csv").exists():
    old = pd.read_csv(
        root / "output/gotobi/quote_trades.csv", index_col=0, parse_dates=True
    )
    diff = (x.original - old.commission).dropna().abs()
    print(len(diff), sum(diff > 1e-5), diff.max())
for a, b in [(2010, 2015), (2016, 2026)]:
    y = x.loc[str(a) : str(b)]
    print(
        a,
        len(y),
        y[["spread", "typical", "timed", "mid", "original", "hindsight"]].mean(),
        y.spread.median(),
    )
x.to_csv(folder / "spread_audit.csv")
print(x.groupby(x.index.year)[["spread", "typical", "timed", "mid"]].median().round(2))
