"""Validate the included ledger offline, or compare a fresh replay to the reference."""

from pathlib import Path
import sys
import pandas as pd

root = Path(__file__).resolve().parent
ref = root / "reference"
ledger = pd.read_csv(ref / "pips_and_returns.csv", index_col=0, parse_dates=True)
stats = pd.read_csv(ref / "stats.csv")
for row in stats[stats.case == "base"].itertuples():
    start, end = row.period.split("-")
    daily = ledger.loc[start:end, row.rule + "_ret"].dropna()
    monthly = (1 + daily).resample("ME").prod() - 1
    equity = (1 + daily).cumprod()
    dd = (equity / equity.cummax().clip(lower=1) - 1).min()
    sr = 12**0.5 * monthly.mean() / monthly.std()
    if len(daily) != row.n or abs(dd - row.dd) > 1e-9 or abs(sr - row.sharpe) > 1e-9:
        raise ValueError((row.rule, row.period))
    if row.period == "2016-2026":
        print(row.rule, len(daily), round(sr, 3), f"{dd:.2%}")
if "--compare" in sys.argv:
    for f in ref.glob("*.csv"):
        result = root / "output/gotobi_v2" / f.name
        if f.name == "baseline.csv":
            if "--baseline" not in sys.argv:
                continue
            result = root / "output/gotobi/summary.csv"
        pd.testing.assert_frame_equal(
            pd.read_csv(f), pd.read_csv(result), atol=1e-9, rtol=1e-9
        )
        print("matched", f.name)
