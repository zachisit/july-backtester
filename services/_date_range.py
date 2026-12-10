from datetime import date, timedelta

import numpy as np
import pandas as pd


def exclusive_utc_end(end_date: str | date | None) -> pd.Timestamp | None:
    """Return midnight after the supplied UTC calendar date, or an open end."""
    if end_date is None:
        return None
    end = pd.Timestamp(end_date)
    end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    # A day boundary needs only seconds, including dates beyond the nanosecond range.
    return end.as_unit("s").normalize() + timedelta(days=1)


def on_or_before_end(index: pd.DatetimeIndex, end_date: str | date | None) -> np.ndarray:
    """Select every bar through the end date, including its last fractional second."""
    cutoff = exclusive_utc_end(end_date)
    if cutoff is None:
        return np.ones(len(index), dtype=bool)
    return index < cutoff
