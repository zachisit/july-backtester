from datetime import timedelta

import pandas as pd


def on_or_before_end(index: pd.DatetimeIndex, end_date: str):
    """Include a whole UTC calendar date or stop at an explicitly supplied time."""
    end = pd.Timestamp(end_date, tz="UTC")
    if str(end_date) == end.date().isoformat():
        return index < end + timedelta(days=1)
    return index <= end
