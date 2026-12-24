"""End-to-end: a full ``main.py`` backtest on data_provider="databento" (#609).

Runs the real entry point in a subprocess, exactly as a user would, with only
the Databento HTTP client replaced by ``tests/_databento_fake.py``. That fake
returns genuine DBN bytes decoded by the real ``DBNStore``. No network, no cost.

Checks that the provider works in the repo, not just in isolation: the run
completes, strategies trade on Databento bars, benchmarks are computed,
VIX/TNX are declined without a request, every download is cost-checked first,
and nothing leaks into the real data_cache/.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import uuid

import pandas as pd
import pytest

pytest.importorskip("databento")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TIMEOUT = 240


def _run(tmp_path, patches: dict, *, replace_config: bool = False, cost: float | None = None):
    name = f"dbn-e2e-{uuid.uuid4().hex[:8]}"
    log = tmp_path / "calls.jsonl"
    cache = tmp_path / "cache"
    lines = [
        "import sys",
        f"sys.path.insert(0, {PROJECT_ROOT!r})",
        f"sys.path.insert(0, {os.path.join(PROJECT_ROOT, 'tests')!r})",
        "import config",
        *(["config.CONFIG.clear()"] if replace_config else []),
        *[f"config.CONFIG[{k!r}] = {v!r}" for k, v in patches.items()],
        "import _databento_fake",
        f"_databento_fake.install(cache_dir={str(cache)!r})",
        "import main",
        'if __name__ == "__main__":',
        f"    sys.argv = ['main.py', '--name', {name!r}]",
        "    main.main()",
    ]
    wrapper = tmp_path / "run_databento.py"
    wrapper.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {**os.environ, "DATABENTO_API_KEY": "db-fake-offline-key",
           "DATABENTO_FAKE_LOG": str(log), "POLYGON_API_KEY": ""}
    if cost is not None:
        env["DATABENTO_FAKE_COST"] = str(cost)
    proc = subprocess.run([sys.executable, str(wrapper)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, cwd=PROJECT_ROOT,
                          timeout=TIMEOUT)
    runs = glob.glob(os.path.join(PROJECT_ROOT, "output", "runs", f"{name}_*"))
    calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return proc, runs, calls, cache


@pytest.fixture(scope="module")
def equity_run(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("databento_e2e")
    before = set(os.listdir(os.path.join(PROJECT_ROOT, "data_cache"))) \
        if os.path.isdir(os.path.join(PROJECT_ROOT, "data_cache")) else set()
    proc, runs, calls, cache = _run(tmp_path, {
        "data_provider": "databento",
        "price_adjustment": "none",
        # Before EQUS.SUMMARY's 2024-07-02 start, with the default 400-day
        # warm-up: the run must clamp forward rather than 422 into empty data.
        # Through TODAY, like a normal run: the request must be capped at the
        # last published bar, or the fake (like the API) rejects it.
        "start_date": "2024-01-02",
        "end_date": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d"),
        "portfolios": {"Databento E2E": ["AAPL", "MSFT", "NVDA"]},
        "strategies": ["SMA Crossover (20d/50d)", "EMA Crossover w/ VIX-Only Filter"],
        "comparison_tickers": [
            {"symbol": "SPY", "role": "both"},
            {"symbol": "QQQ", "role": "benchmark"},
            {"symbol": "I:VIX", "role": "dependency"},
            {"symbol": "I:TNX", "role": "dependency"},
        ],
        "upload_to_s3": False,
        "save_individual_trades": True,
    })
    after = set(os.listdir(os.path.join(PROJECT_ROOT, "data_cache"))) \
        if os.path.isdir(os.path.join(PROJECT_ROOT, "data_cache")) else set()
    yield proc, runs, calls, cache, after - before
    if os.environ.get("DATABENTO_E2E_KEEP") != "1":
        for r in runs:
            shutil.rmtree(r, ignore_errors=True)


def test_run_completes_and_trades_on_databento_bars(equity_run):
    proc, runs, *_ = equity_run
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-3000:]
    assert "Using Databento data service" in out
    assert "All portfolio simulations complete" in out
    assert len(runs) == 1, runs

    summary = pd.read_csv(os.path.join(runs[0], "overall_portfolio_summary.csv"))
    row = summary[summary["Strategy"] == "SMA Crossover (20d/50d)"]
    assert len(row) == 1, summary["Strategy"].tolist()
    trades_col = next(c for c in summary.columns if c.lower() in ("trades", "total trades", "# trades", "num trades"))
    assert int(row[trades_col].iloc[0]) > 0


def test_trade_log_uses_databento_prices(equity_run):
    proc, runs, *_ = equity_run
    csvs = glob.glob(os.path.join(runs[0], "raw_trades", "**", "*.csv"), recursive=True)
    assert csvs, "no raw trade CSVs written"
    trades = pd.concat([pd.read_csv(f) for f in csvs])
    assert set(trades["Symbol"]) <= {"AAPL", "MSFT", "NVDA"}
    assert len(trades) > 0


def test_every_download_was_cost_checked_with_identical_arguments(equity_run):
    _, _, calls, *_ = equity_run
    ranges = [c for c in calls if c["call"] == "get_range"]
    costs = [c for c in calls if c["call"] == "get_cost"]
    assert ranges, "engine never requested Databento data"
    strip = lambda c: {k: v for k, v in c.items() if k != "call"}  # noqa: E731
    cost_args = [strip(c) for c in costs]
    for r in ranges:
        assert strip(r) in cost_args, f"download without an identical cost check: {r}"


def test_requests_cover_portfolio_and_benchmarks_but_no_indices(equity_run):
    _, _, calls, *_ = equity_run
    requested = {c["symbols"][0] for c in calls if c["call"] == "get_range"}
    assert {"AAPL", "MSFT", "NVDA", "SPY", "QQQ"} <= requested
    assert not any(s.startswith(("I:", "$", "^")) for s in requested), requested
    for c in calls:
        if c["call"] == "get_range":
            assert c["dataset"] == "EQUS.SUMMARY" and c["schema"] == "ohlcv-1d"
            assert c["stype_in"] == "raw_symbol"


def test_no_request_reaches_past_today(equity_run):
    _, _, calls, *_ = equity_run
    today = pd.Timestamp.now(tz="UTC").normalize()
    for c in calls:
        if c["call"] == "get_range":
            assert pd.Timestamp(c["end"]) <= today, c


def test_early_start_is_clamped_to_dataset_start(equity_run):
    proc, _, calls, *_ = equity_run
    assert "starts 2024-07-02; requests before that are clamped" in proc.stdout + proc.stderr
    starts = {c["start"][:10] for c in calls if c["call"] == "get_range"}
    assert starts == {"2024-07-02"}


def test_vix_dependent_strategy_is_skipped_not_crashed(equity_run):
    proc, *_ = equity_run
    out = proc.stdout + proc.stderr
    assert "does not serve index 'I:VIX'" in out
    assert proc.returncode == 0


def test_benchmark_columns_present(equity_run):
    _, runs, *_ = equity_run
    summary = pd.read_csv(os.path.join(runs[0], "overall_portfolio_summary.csv"))
    assert any("SPY" in c for c in summary.columns), list(summary.columns)


def test_cache_isolated_from_real_data_cache(equity_run):
    _, _, _, cache, leaked = equity_run
    assert not [f for f in leaked if f.startswith("DATABENTO-")], leaked
    written = os.listdir(cache)
    assert any(f.startswith("DATABENTO-EQUS.SUMMARY-AAPL_") for f in written), written


# ---------------------------------------------------------------------------
# The shipped example config must run as-is for a new user (README points here)
# ---------------------------------------------------------------------------

def _example_config() -> dict:
    import importlib.util
    path = os.path.join(PROJECT_ROOT, "examples", "configs", "config_databento.py")
    spec = importlib.util.spec_from_file_location("config_databento_example", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.CONFIG


def test_example_config_has_no_unknown_keys():
    from helpers.config_validator import validate_config
    assert validate_config(_example_config()) == []


def test_example_config_runs_end_to_end(tmp_path):
    cfg = _example_config()
    cfg["end_date"] = "2026-11-30"   # deterministic; the file uses today's date
    proc, runs, calls, _ = _run(tmp_path, cfg, replace_config=True)   # example ALONE, as after `cp`
    try:
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out[-3000:]
        assert "All portfolio simulations complete" in out
        assert "does not serve index" not in out   # example avoids index tickers
        summary = pd.read_csv(os.path.join(runs[0], "overall_portfolio_summary.csv"))
        assert set(summary["Strategy"]) == {"SMA Crossover (20d/50d)", "MACD Crossover (12/26/9)"}
        starts = {c["start"][:10] for c in calls if c["call"] == "get_range"}
        assert starts == {"2024-07-02"}             # no warm-up request before the dataset
    finally:
        for r in runs:
            shutil.rmtree(r, ignore_errors=True)


# ---------------------------------------------------------------------------
# A refusal the user must fix is a FAILED run (review #1: it exited 0)
# ---------------------------------------------------------------------------

def _small_run(tmp_path, **kw):
    cfg = _example_config()
    cfg["end_date"] = "2026-11-30"
    proc, runs, calls, _ = _run(tmp_path, cfg, replace_config=True, **kw)
    for r in runs:
        shutil.rmtree(r, ignore_errors=True)
    return proc, calls


def test_cost_refusal_exits_nonzero(tmp_path):
    proc, calls = _small_run(tmp_path, cost=99.0)
    assert proc.returncode == 1, (proc.stdout + proc.stderr)[-2000:]
    assert "databento_max_cost_usd" in proc.stdout + proc.stderr
    assert not [c for c in calls if c["call"] == "get_range"]   # nothing downloaded


def test_run_budget_stops_the_run_partway(tmp_path):
    # $2 a request under the example's $5 cap: two downloads, then exit 1.
    proc, calls = _small_run(tmp_path, cost=2.0)
    assert proc.returncode == 1
    assert "already spent" in proc.stdout + proc.stderr
    assert len([c for c in calls if c["call"] == "get_range"]) == 2


def test_wizard_generated_config_runs_end_to_end(tmp_path):
    # The --init route: the exact config the wizard writes, run on its own.
    from helpers.init_wizard import _build_config
    text = _build_config("databento", 100000.0, "2024-07-02", '"2026-11-30"', "single",
                         ["AAPL", "MSFT", "NVDA"])
    namespace: dict = {}
    exec(compile(text, "config.py", "exec"), namespace)  # noqa: S102
    cfg = dict(namespace["CONFIG"], strategies=["SMA Crossover (20d/50d)"], min_bars_required=100)
    proc, runs, calls, _ = _run(tmp_path, cfg, replace_config=True)
    try:
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out[-3000:]
        assert "All portfolio simulations complete" in out
        assert "does not serve index" not in out and "are clamped" not in out
    finally:
        for r in runs:
            shutil.rmtree(r, ignore_errors=True)


def test_futures_run_has_no_weekend_trades_or_bars(tmp_path):
    # PR #610 review 1: the Sunday Globex bar produced entries and exits dated Sunday.
    cfg = _example_config()
    cfg.update(end_date="2026-11-30", portfolios={"Futures": ["ES.c.0"]},
               strategies=["SMA Crossover (20d/50d)"], initial_capital=5_000_000.0,
               allocation_per_trade=0.5)
    proc, runs, calls, cache = _run(tmp_path, cfg, replace_config=True)
    try:
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out[-3000:]
        (bars_file,) = cache.glob("DATABENTO-GLBX.MDP3-ES.c.0_*")
        bars = pd.read_parquet(bars_file)
        assert len(bars) > 500 and bars.index.dayofweek.max() == 4
        csvs = glob.glob(os.path.join(runs[0], "raw_trades", "**", "*.csv"), recursive=True)
        trades = pd.concat([pd.read_csv(f) for f in csvs])
        assert len(trades) > 0
        dates = pd.concat([pd.to_datetime(trades[c], utc=True) for c in ("EntryDate", "ExitDate")])
        assert dates.dt.dayofweek.max() <= 4
        assert "NOT applied" in out   # the stock benchmarks are as traded
    finally:
        for r in runs:
            shutil.rmtree(r, ignore_errors=True)
