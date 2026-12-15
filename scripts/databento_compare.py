"""Cross-check Databento daily bars against Polygon (#609).

Both sides are fetched UNADJUSTED (price_adjustment="none") so the comparison
is like-for-like: Databento has no adjusted series.

    python scripts/databento_compare.py --allow-spend --symbols SPY AAPL MSFT --start 2024-07-02 --end 2024-12-31

THIS SPENDS MONEY: Databento bills per byte (or draws down account credit).
It refuses to run without --allow-spend. Needs DATABENTO_API_KEY and
POLYGON_API_KEY. Each Databento request is cost-checked and capped by
--max-cost (default $0.50).
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd  # noqa: E402

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def compare(symbol: str, start: str, end: str, max_cost: float) -> dict:
    from services import databento_service, polygon_service

    cfg = {"timeframe": "D", "timeframe_multiplier": 1, "price_adjustment": "none",
           "databento_max_cost_usd": max_cost, "polygon_api_secret_name": "POLYGON_API_KEY"}
    dbn = databento_service.get_price_data(symbol, start, end, cfg)
    poly = polygon_service.get_price_data(symbol, start, end, cfg)
    row = {"symbol": symbol,
           "db_bars": 0 if dbn is None else len(dbn),
           "poly_bars": 0 if poly is None else len(poly)}
    if dbn is None or poly is None:
        return row
    dbn.index = dbn.index.normalize()
    poly.index = pd.DatetimeIndex(poly.index).tz_convert("UTC").normalize() \
        if pd.DatetimeIndex(poly.index).tz is not None \
        else pd.DatetimeIndex(poly.index).tz_localize("UTC").normalize()
    both = dbn.join(poly, how="inner", lsuffix="_db", rsuffix="_poly")
    close_diff = (both["Close_db"] / both["Close_poly"] - 1).abs()
    vol_ratio = both["Volume_db"] / both["Volume_poly"]
    row.update({
        "common": len(both),
        "only_db": len(dbn.index.difference(poly.index)),
        "only_poly": len(poly.index.difference(dbn.index)),
        "close_max_bp": round(close_diff.max() * 1e4, 2),
        "close_med_bp": round(close_diff.median() * 1e4, 2),
        "days_over_5bp": int((close_diff > 5e-4).sum()),
        "vol_ratio_med": round(vol_ratio.median(), 3),
        "worst_day": str(close_diff.idxmax().date()) if len(both) else None,
    })
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--symbols", nargs="+", default=["SPY", "AAPL", "MSFT", "NVDA", "QQQ"])
    ap.add_argument("--start", default="2024-07-02")  # EQUS.SUMMARY begins 2024-07-02
    ap.add_argument("--end", default="2024-12-31")
    ap.add_argument("--max-cost", type=float, default=0.50)
    ap.add_argument("--allow-spend", action="store_true",
                    help="required: acknowledges this makes billable Databento requests")
    args = ap.parse_args()
    if not args.allow_spend:
        ap.error("this makes billable Databento requests; re-run with --allow-spend to proceed")
    rows = [compare(s, args.start, args.end, args.max_cost) for s in args.symbols]
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
