import sys, concurrent.futures as cf
from pathlib import Path
import pandas as pd

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
import data_gate as g

g.verify()
h = pd.to_datetime(pd.read_csv(root / "holidays.csv").iloc[:, 0])
days = pd.date_range("2010-01-01", "2026-12-24")
nom = days[(days.day % 5 == 0) | ((days.month == 2) & days.is_month_end)]
biz = days[(days.day_of_week < 5) & ~days.isin(h)]
dates = biz[biz.searchsorted(nom, side="right") - 1].unique()


def job(day):
    return len(g.gotobi_window(day, True))


with cf.ThreadPoolExecutor(12) as pool:
    counts = list(pool.map(job, dates))
print(len(counts), sum(counts))
