"""Parquet security identity regressions using synthetic on-disk OHLCV data."""

import pandas as pd
import pytest

from services.parquet_service import _dated_parquet_files, get_price_data


def _write_bars(directory, stem, closes=(25.0, 30.0)):
    """Write two synthetic daily bars under the requested security's filename."""
    index = pd.date_range("2015-01-02", periods=2, freq="B", tz="UTC", name="Datetime")
    frame = pd.DataFrame(
        {name: closes for name in ("Open", "High", "Low", "Close")},
        index=index,
    )
    frame["Volume"] = 1000
    frame.to_parquet(directory / f"{stem}.parquet")
    return frame


def _load(directory, symbol):
    """Exercise the public provider with an inclusive range around our bars."""
    return get_price_data(
        symbol, "2015-01-01", "2015-01-31", {"parquet_data_dir": str(directory)}
    )


@pytest.mark.parametrize("other_security", ["ALL-B", "ALL-B-201512"])
def test_missing_common_stock_does_not_load_preferred_share(tmp_path, other_security):
    _write_bars(tmp_path, other_security)

    result = _load(tmp_path, "ALL")

    assert result is None


def test_preferred_share_does_not_make_dated_stock_ambiguous(tmp_path):
    expected = _write_bars(tmp_path, "ALTR-201512", (100.0, 105.0))
    _write_bars(tmp_path, "ALTR-B", (25.0, 30.0))

    result = _load(tmp_path, "ALTR")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_explicit_preferred_share_still_loads(tmp_path):
    expected = _write_bars(tmp_path, "ALL-B")

    result = _load(tmp_path, "ALL-B")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_multiple_true_dated_securities_are_still_rejected(tmp_path):
    _write_bars(tmp_path, "CB-201601")
    _write_bars(tmp_path, "CB-199901")

    result = _load(tmp_path, "CB")

    assert result is None


def test_exact_common_file_does_not_report_preferred_as_delisted(tmp_path, caplog):
    expected = _write_bars(tmp_path, "ALL", (100.0, 105.0))
    _write_bars(tmp_path, "ALL-B", (25.0, 30.0))

    with caplog.at_level("WARNING", logger="services.parquet_service"):
        result = _load(tmp_path, "ALL")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)
    assert "delisted" not in caplog.text


def test_single_true_dated_security_still_loads(tmp_path):
    expected = _write_bars(tmp_path, "ALTR-201512")

    result = _load(tmp_path, "ALTR")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_unrelated_hyphenated_file_does_not_override_dotted_share_class(tmp_path):
    expected = _write_bars(tmp_path, "BRK.B", (100.0, 105.0))
    _write_bars(tmp_path, "BRK-B-WI", (25.0, 30.0))

    result = _load(tmp_path, "BRK-B")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_ambiguity_diagnostics_exclude_unrelated_securities(tmp_path, caplog):
    _write_bars(tmp_path, "CB-201601")
    _write_bars(tmp_path, "CB-199901")
    _write_bars(tmp_path, "CB-B")

    with caplog.at_level("ERROR", logger="services.parquet_service"):
        result = _load(tmp_path, "CB")

    assert result is None
    assert "2 distinct delisted" in caplog.text
    assert "CB-201601" in caplog.text
    assert "CB-199901" in caplog.text
    assert "CB-B" not in caplog.text


def test_guarded_dated_security_still_loads(tmp_path):
    expected = _write_bars(tmp_path, "_CON-199804", (100.0, 105.0))

    result = _load(tmp_path, "CON")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_guarded_dated_security_takes_precedence(tmp_path):
    expected = _write_bars(tmp_path, "_CON-199804", (100.0, 105.0))
    _write_bars(tmp_path, "CON-199804", (25.0, 30.0))

    result = _load(tmp_path, "CON")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_legacy_dated_security_still_loads(tmp_path):
    expected = _write_bars(tmp_path, "CON-199804")

    result = _load(tmp_path, "CON")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_mixed_case_dated_file_still_loads(tmp_path):
    expected = _write_bars(tmp_path, "altr-201512", (100.0, 105.0))

    result = _load(tmp_path, "ALTR")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


def test_dotted_share_class_with_dated_file_loads_from_dashed_request(tmp_path):
    expected = _write_bars(tmp_path, "BRK.B-201512", (100.0, 105.0))
    _write_bars(tmp_path, "BRK-B-WI", (25.0, 30.0))

    result = _load(tmp_path, "BRK-B")

    assert result is not None
    pd.testing.assert_frame_equal(result, expected, check_freq=False)


@pytest.mark.parametrize("stem", ["ABC-20151", "ABC-2015121"])
def test_suffix_that_is_not_six_digits_is_not_dated_history(tmp_path, stem):
    _write_bars(tmp_path, stem)

    result = _load(tmp_path, "ABC")

    assert result is None


@pytest.mark.parametrize(
    "listing, safe, expected",
    [
        (["ALL-B.parquet", "ALL-B-201512.parquet", "ALL-201512.parquet"], "ALL", ["ALL-201512.parquet"]),
        (["altr-201512.PARQUET", "ALTR-201601.parquet"], "ALTR", ["ALTR-201601.parquet", "altr-201512.PARQUET"]),
        (["BRK.B-201512.parquet", "BRKXB-201512.parquet"], "BRK.B", ["BRK.B-201512.parquet"]),
        (["ABC-20151.parquet", "ABC-2015121.parquet", "ABC-201512.csv", "ABC-.parquet"], "ABC", []),
        (["ALL.parquet", "ALLY-201512.parquet"], "ALL", []),
    ],
)
def test_dated_parquet_files_matches_only_the_ticker_and_a_six_digit_suffix(listing, safe, expected):
    assert _dated_parquet_files(listing, safe) == expected
