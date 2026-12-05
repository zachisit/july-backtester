"""Date boundaries on actual CSV and Parquet bars, through the provider factory."""

import pandas as pd
import pytest

from config import CONFIG
from services import get_data_service


@pytest.mark.parametrize("provider", ["csv", "parquet"])
@pytest.mark.parametrize(
    ("timeframe", "start", "end", "expected_rows"),
    [
        pytest.param("MIN", "2026-12-01", "2026-12-02", [0, 1, 2], id="final-session"),
        pytest.param("MIN", "2026-12-02", "2026-12-02", [1, 2], id="single-session"),
        pytest.param("MIN", "2026-12-01", "2026-12-02T14:30:00", [0, 1], id="exact-time"),
        pytest.param("MIN", "2026-12-01", "2026-12-02T00:00:00", [0], id="exact-midnight"),
        pytest.param("MIN", "2026-12-01", "9999-12-31", [0, 1, 2, 3], id="distant-end"),
        pytest.param("D", "2026-12-03", "2026-12-03", [3], id="daily-midnight"),
    ],
)
def test_local_provider_end_date(tmp_path, monkeypatch, provider, timeframe, start, end, expected_rows):
    index = pd.DatetimeIndex(
        ["2026-12-01 20:55", "2026-12-02 14:30", "2026-12-02 20:55", "2026-12-03 00:00"],
        tz="UTC", name="Datetime",
    )
    closes = [100, 102, 105, 110]
    bars = pd.DataFrame({name: closes for name in ("Open", "High", "Low", "Close")}, index=index)
    bars["Volume"] = 1000
    if provider == "csv":
        bars.to_csv(tmp_path / "TEST.csv")
    else:
        bars.to_parquet(tmp_path / "TEST.parquet")

    monkeypatch.setitem(CONFIG, "data_provider", provider)
    config = {"timeframe": timeframe, f"{provider}_data_dir": str(tmp_path)}
    result = get_data_service()("TEST", start, end, config)

    assert result is not None
    expected = bars.iloc[expected_rows]
    assert result["Close"].tolist() == expected["Close"].tolist()
    assert result.index.tolist() == expected.index.tolist()
