"""PitResolutionError says which --start avoids the unresolvable members (#190).

The hint must name a start that actually works. The last failing date is not
enough: a member that fails on its last membership snapshot is carried into
any start snapshot before the next index change, so a start one day later
still aborts. That is the real NQ100 LMCK case (fails 2014-04-03; the next
change is 2014-12-22; its parquet bars only begin 2014-07-08, so starts up to
2014-06-27 abort). The hint also cannot promise "or later": a run's first
snapshot is resolved on its own start date (NQ100 starts 2016-04-26..06-09
abort although a 2015 start resolves).
"""
from pathlib import Path

import pandas as pd
import pytest

from helpers.point_in_time import PitResolutionError, build_membership_schedule

_FAILURES = [("ATGE", "2009-06-09", []), ("ATGE", "2012-09-05", []),
             ("XYZ", "2010-01-04", ["XYZ-201001"])]


# --- message unit cases ------------------------------------------------------

def test_clean_start_is_named_as_the_safe_start():
    msg = str(PitResolutionError(_FAILURES, clean_start="2012-12-24", schedule_checked=True))
    assert "falls on or before 2012-09-05" in msg
    assert "--start 2012-12-24 avoids them" in msg
    assert "A start before 2012-12-24 can still abort" in msg
    assert "or later" not in msg  # a later start is resolved on its own date
    assert "'What still aborts'" in msg
    assert "ATGE @ 2009-06-09" in msg  # existing per-ticker listing is unchanged


def test_failure_on_final_snapshot_says_no_later_start_helps():
    msg = str(PitResolutionError([("XYZ", "2010-01-04", [])], schedule_checked=True))
    assert "2010-01-04, is this run's final membership snapshot" in msg
    assert "no later index change to name as a --start" in msg
    assert "avoids them" not in msg


def test_without_schedule_only_the_last_date_is_stated():
    msg = str(PitResolutionError(_FAILURES))
    assert "The last unresolvable membership date in this run is 2012-09-05." in msg
    assert "--start" not in msg.split("The last unresolvable")[1].split("'What still aborts'")[0]


def test_empty_failures_do_not_crash():
    err = PitResolutionError([])
    assert "0 point-in-time member(s)" in str(err)
    assert "What still aborts" not in str(err)


def test_explicit_message_is_kept():
    assert str(PitResolutionError(_FAILURES, "custom")) == "custom"


# --- end to end on a synthetic corpus ---------------------------------------

def _write_parquet(corpus: Path, name: str, start: str, end: str):
    corpus.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range(start, end, freq="B")
    df = pd.DataFrame({"Open": 50.0, "High": 50.5, "Low": 49.5, "Close": 50.0,
                       "Volume": 1_000_000.0}, index=idx)
    df.index.name = "Datetime"
    df.to_parquet(corpus / f"{name}.parquet")


def _write_nq_yaml(repo: Path, year: int, members, changes: str):
    path = repo / "src" / "nasdaq_100_ticker_history" / f"n100-ticker-changes-{year}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    listed = "\n".join(f"  - {m}" for m in members)
    path.write_text(f"year: {year}\ntickers_on_Jan_1:\n{listed}\nchanges:{changes}\n",
                    encoding="utf-8")


@pytest.fixture
def late_listing(tmp_path):
    """LATE is a member all year but its bars only start 2010-07-01 (like LMCK).

    Index changes on 2010-03-01 and 2010-09-01, so snapshots are 01-04 (fail),
    03-01 (fail) and 09-01 (resolves).
    """
    corpus = tmp_path / "corpus"
    _write_parquet(corpus, "GOOD", "2009-01-02", "2012-12-31")
    _write_parquet(corpus, "ADD1", "2009-01-02", "2012-12-31")
    _write_parquet(corpus, "ADD2", "2009-01-02", "2012-12-31")
    _write_parquet(corpus, "LATE", "2010-07-01", "2012-12-31")
    _write_nq_yaml(tmp_path / "nq_repo", 2010, ["GOOD", "LATE"],
                   "\n  '2010-03-01':\n    difference: []\n    union:\n      - ADD1"
                   "\n  '2010-09-01':\n    difference: []\n    union:\n      - ADD2")

    def cfg(start, end="2010-12-31"):
        return {"data_provider": "parquet", "parquet_data_dir": str(corpus),
                "nq100_pit_path": str(tmp_path / "nq_repo"),
                "universe_span_cache": str(tmp_path / "span.parquet"),
                "start_date": start, "end_date": end}
    return cfg


def test_hint_names_the_next_change_not_the_day_after(late_listing):
    with pytest.raises(PitResolutionError) as exc:
        build_membership_schedule("nq100", "2010-01-04", "2010-12-31", late_listing("2010-01-04"))
    assert exc.value.clean_start == "2010-09-01"
    assert "falls on or before 2010-03-01" in str(exc.value)
    assert "--start 2010-09-01 avoids them" in str(exc.value)


def test_the_day_after_the_last_failure_still_aborts(late_listing):
    # Why the hint cannot be "any start after the last failing date".
    with pytest.raises(PitResolutionError):
        build_membership_schedule("nq100", "2010-03-02", "2010-12-31", late_listing("2010-03-02"))


def test_the_named_start_resolves(late_listing):
    sched = build_membership_schedule("nq100", "2010-09-01", "2010-12-31", late_listing("2010-09-01"))
    assert "LATE" in sched[0][1]


def test_failure_on_the_last_snapshot_offers_no_start(late_listing):
    # Window ends before the 2010-09-01 change: LATE fails on every snapshot.
    with pytest.raises(PitResolutionError) as exc:
        build_membership_schedule("nq100", "2010-01-04", "2010-06-01", late_listing("2010-01-04", "2010-06-01"))
    assert exc.value.clean_start is None
    assert "no later index change to name as a --start" in str(exc.value)
