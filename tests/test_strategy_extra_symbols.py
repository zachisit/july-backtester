"""
tests/test_strategy_extra_symbols.py

#569: a strategy declares the extra symbols it needs with
``extra_symbols={"efa": "EFA"}`` (or a list) on any registration decorator.
The engine fetches them only for the strategies selected for the run, with the
same provider / price adjustment / dates as ``comparison_tickers``, injects
them as ``<key>_df`` into that strategy only, records them in
``config_snapshot.json``, warns on a failed fetch, and never touches
``CONFIG["comparison_tickers"]``. String ``dependencies`` are unchanged.

Synthetic data and mocked fetchers only. No network.
"""
import copy
import json
import logging
import os
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import main as main_mod  # noqa: E402
from config import CONFIG  # noqa: E402
from helpers import extra_symbols as xs  # noqa: E402
from helpers.registry import (  # noqa: E402
    _REGISTRY,
    register_rotation,
    register_strategy,
    register_target_weight,
)

START, END = "2021-01-01", "2021-06-30"


@pytest.fixture(autouse=True)
def _isolated_registry():
    saved = dict(_REGISTRY)
    try:
        yield
    finally:
        _REGISTRY.clear()
        _REGISTRY.update(saved)


def _frame(first, last, base=100.0, tz="UTC"):
    idx = pd.bdate_range(first, last, tz=tz)
    close = pd.Series(np.linspace(base, base * 1.2, len(idx)), index=idx)
    return pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                         "Close": close, "Volume": 1_000_000.0}, index=idx)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
class TestRegistration:
    def test_dict_form_is_stored(self):
        @register_strategy(name="X569 dict", extra_symbols={"efa": "EFA", "gld": "GLD"})
        def _f(df, **kw):
            return df
        assert _REGISTRY["X569 dict"]["extra_symbols"] == {"efa": "EFA", "gld": "GLD"}

    def test_list_form_derives_comparison_style_keys(self):
        @register_strategy(name="X569 list", extra_symbols=["EFA", "I:VIX3M", "^GSPC"])
        def _f(df, **kw):
            return df
        assert _REGISTRY["X569 list"]["extra_symbols"] == {
            "efa": "EFA", "vix3m": "I:VIX3M", "gspc": "^GSPC"}

    def test_default_is_empty_and_dependencies_unchanged(self):
        @register_strategy(name="X569 plain", dependencies=["spy", "vix"])
        def _f(df, **kw):
            return df
        e = _REGISTRY["X569 plain"]
        assert e["extra_symbols"] == {}
        assert e["dependencies"] == ["spy", "vix"]

    @pytest.mark.parametrize("bad", [
        {"not-an-identifier": "EFA"},
        {"efa": ""},
        {"efa": None},
        ["EFA", "efa"],          # duplicate derived key
        "EFA",                   # bare string, not a collection
        42,
    ])
    def test_bad_declarations_fail_at_registration(self, bad):
        with pytest.raises((ValueError, TypeError)):
            register_strategy(name="X569 bad", extra_symbols=bad)

    def test_key_clashing_with_a_string_dependency_is_refused(self):
        with pytest.raises(ValueError, match="also listed in dependencies"):
            register_strategy(name="X569 clash", dependencies=["spy"],
                              extra_symbols={"spy": "SPY"})

    def test_rotation_decorator_stores_extras(self):
        @register_rotation(name="X569 rot", extra_symbols={"gld": "GLD"})
        def _r(data, d, **kw):
            return []
        assert _REGISTRY["X569 rot"]["extra_symbols"] == {"gld": "GLD"}
        assert _REGISTRY["X569 rot"]["kind"] == "rotation"

    def test_target_weight_merges_into_signal_symbols(self):
        @register_target_weight(name="X569 tw", symbols=["AAA"], cash_symbol="CASH",
                                signal_symbols={"spy": "SPY"}, extra_symbols={"efa": "EFA"})
        def _w(data, **kw):
            return None
        e = _REGISTRY["X569 tw"]
        assert e["signal_symbols"] == {"spy": "SPY", "efa": "EFA"}
        assert e["extra_symbols"] == {"efa": "EFA"}

    def test_target_weight_conflicting_role_is_refused(self):
        with pytest.raises(ValueError, match="conflicts with signal_symbols"):
            register_target_weight(name="X569 tw bad", symbols=["AAA"], cash_symbol="CASH",
                                   signal_symbols={"efa": "EFA"}, extra_symbols={"efa": "VEA"})


# ---------------------------------------------------------------------------
# Collection + fetch helpers
# ---------------------------------------------------------------------------
class TestHelpers:
    def test_collect_only_strategies_passed_in(self):
        strategies = {
            "A": {"extra_symbols": {"efa": "EFA"}},
            "B": {"extra_symbols": {}},
            "C": {},  # an entry built before #569 (no key)
        }
        assert xs.collect_extra_symbol_requests(strategies) == {"A": {"efa": "EFA"}}
        assert xs.collect_extra_symbol_requests({}) == {}

    def test_fetch_each_symbol_once_with_comparison_call_shape(self):
        calls = []

        def fetcher(sym, start, end, cfg):
            calls.append((sym, start, end, cfg))
            return _frame("2020-01-01", END)

        cfg = {"data_provider": "yahoo", "start_date": START, "end_date": END,
               "pit_warmup_days": 31, "price_adjustment": "total_return"}
        req = {"A": {"efa": "EFA", "vix": "I:VIX"}, "B": {"other": "EFA"}}
        dfs, failed = xs.fetch_extra_symbols(req, cfg, fetcher)
        assert failed == []
        assert set(dfs) == {"EFA", "I:VIX"}
        # One call per unique symbol, provider spelling, warm-up start, same config object.
        assert sorted(c[0] for c in calls) == ["EFA", "^VIX"]
        assert all(c[1] == "2020-12-01" and c[2] == END and c[3] is cfg for c in calls)
        # Same spelling as the comparison-ticker loop.
        assert xs.fetch_spelling("I:VIX", "yahoo") == main_mod._comparison_fetch_symbol("I:VIX", "yahoo")

    def test_parquet_spelling_is_unchanged(self):
        seen = []
        cfg = {"data_provider": "parquet", "start_date": START, "end_date": END}
        xs.fetch_extra_symbols({"A": {"vix": "I:VIX"}}, cfg,
                               lambda s, *a: seen.append(s) or _frame(START, END))
        assert seen == ["I:VIX"]

    def test_already_fetched_dependency_is_reused(self):
        dep = _frame(START, END)
        cfg = {"data_provider": "yahoo", "start_date": START, "end_date": END}

        def fetcher(*a):
            raise AssertionError("must not refetch an already-fetched dependency")
        dfs, failed = xs.fetch_extra_symbols({"A": {"spyx": "SPY"}}, cfg, fetcher,
                                             already_fetched={"SPY": dep})
        assert dfs["SPY"] is dep and failed == []

    @pytest.mark.parametrize("result", [None, pd.DataFrame(), RuntimeError("boom")])
    def test_failed_fetch_is_reported_not_raised(self, result):
        def fetcher(*a):
            if isinstance(result, Exception):
                raise result
            return result
        cfg = {"data_provider": "yahoo", "start_date": START, "end_date": END}
        dfs, failed = xs.fetch_extra_symbols({"A": {"efa": "EFA"}}, cfg, fetcher)
        assert dfs == {} and failed == ["EFA"]

    @pytest.mark.parametrize("reused", [False, True])
    def test_symbol_with_no_bar_in_the_window_is_failed(self, reused):
        stale = _frame("2020-01-01", "2020-12-31")  # warm-up bars only
        cfg = {"data_provider": "yahoo", "start_date": START, "end_date": END}
        dfs, failed = xs.fetch_extra_symbols(
            {"A": {"efa": "EFA"}}, cfg, lambda *a: stale,
            already_fetched={"EFA": stale} if reused else None)
        assert dfs == {} and failed == ["EFA"]

    def test_failed_fetch_warning_names_strategy_key_and_consequence(self):
        msg = xs.failed_fetch_warning("EFA", {"Toy": {"efa": "EFA"}, "Other": {"gld": "GLD"}})
        assert "'EFA'" in msg and "'Toy' (efa_df)" in msg
        assert "Other" not in msg
        assert "SKIPPED" in msg and "zero trades" in msg

    def test_build_config_snapshot_unchanged_without_extras(self):
        base = main_mod.build_config_snapshot({"a": 1})
        assert xs.SNAPSHOT_KEY not in base
        assert main_mod.build_config_snapshot({"a": 1}, extra_symbols=None) == base
        rec = xs.snapshot_record({"A": {"efa": "EFA"}})
        assert main_mod.build_config_snapshot({"a": 1}, extra_symbols=rec)[xs.SNAPSHOT_KEY] == rec


# ---------------------------------------------------------------------------
# Worker injection (real run_single_simulation)
# ---------------------------------------------------------------------------
def _run_task(portfolio_data, name, logic, dependencies=(), comparison=None, dep_map=None,
              extra_map=None, extra_dfs=None):
    main_mod.init_worker(
        comparison_dfs_dict=comparison or {}, benchmark_returns_dict={},
        dependency_map_dict=dep_map or {}, portfolio_data_for_worker=portfolio_data,
        extra_symbol_map_dict=extra_map, extra_symbol_dfs_dict=extra_dfs,
    )
    args = ("P", name, logic, list(dependencies), {"type": "none"}, {}, None, None, None)
    try:
        return main_mod.run_single_simulation(args)
    finally:
        main_mod.init_worker({}, {}, {}, None)


def _probe(seen):
    def logic(df, **kw):
        seen.append(kw)
        return df.assign(Signal=0)
    return logic


class TestWorkerInjection:
    def test_injected_as_key_df_aligned_to_symbol_index(self):
        data = {"AAA": _frame(START, END)}
        efa = _frame("2020-06-01", END, base=50.0).iloc[::2]  # sparser index -> ffill
        seen = []
        _run_task(data, "Toy", _probe(seen), extra_map={"Toy": {"efa": "EFA"}},
                  extra_dfs={"EFA": efa})
        assert len(seen) == 1
        got = seen[0]["efa_df"]
        assert got.index.equals(data["AAA"].index)
        assert got["Close"].notna().all()
        pd.testing.assert_frame_equal(got, efa.reindex(data["AAA"].index, method="ffill"))

    def test_raw_df_is_the_unfilled_download(self):
        data = {"AAA": _frame(START, END)}
        efa = _frame("2020-06-01", END, base=50.0).iloc[::2]  # sparser -> filled copy repeats closes
        seen = []
        _run_task(data, "Toy", _probe(seen), extra_map={"Toy": {"efa": "EFA"}},
                  extra_dfs={"EFA": efa})
        raw = seen[0]["efa_raw_df"]
        pd.testing.assert_frame_equal(raw, efa)          # only real bars, no ffill
        assert not raw.index.equals(seen[0]["efa_df"].index)  # filled copy sits on the symbol's days

    def test_raw_df_not_leaked_to_another_strategy(self):
        data = {"AAA": _frame(START, END)}
        seen = []
        _run_task(data, "Other", _probe(seen), extra_map={"Toy": {"efa": "EFA"}},
                  extra_dfs={"EFA": _frame(START, END)})
        assert "efa_raw_df" not in seen[0]

    def test_raw_df_written_by_one_strategy_does_not_reach_the_next(self):
        # #595: one worker runs Writer's task, then Reader's. Writer changes its
        # efa_raw_df in place on each symbol. Every call must still get the
        # download as fetched, and the worker's own frame must not change.
        data = {"AAA": _frame(START, END), "BBB": _frame(START, END, base=20.0)}
        efa = _frame("2020-06-01", END, base=50.0).iloc[::2]
        original = efa.copy()
        seen = []

        def writer(df, **kw):
            raw = kw["efa_raw_df"]
            seen.append(("Writer", kw["symbol"], raw.copy()))
            raw["ret"] = raw["Close"].pct_change()   # adds a column
            raw["Close"] *= 2                         # changes prices in place
            return df.assign(Signal=0)

        def reader(df, **kw):
            seen.append(("Reader", kw["symbol"], kw["efa_raw_df"].copy()))
            return df.assign(Signal=0)

        main_mod.init_worker({}, {}, {}, data,
                             extra_symbol_map_dict={"Writer": {"efa": "EFA"},
                                                    "Reader": {"efa": "EFA"}},
                             extra_symbol_dfs_dict={"EFA": efa})
        try:
            for strategy, logic in (("Writer", writer), ("Reader", reader)):
                main_mod.run_single_simulation(("P", strategy, logic, [], {"type": "none"},
                                                {}, None, None, None))
        finally:
            main_mod.init_worker({}, {}, {}, None)
        assert [(n, s) for n, s, _ in seen] == [
            ("Writer", "AAA"), ("Writer", "BBB"), ("Reader", "AAA"), ("Reader", "BBB")]
        for name, symbol, raw in seen:
            pd.testing.assert_frame_equal(raw, original, obj=f"{name}'s efa_raw_df on {symbol}")
        pd.testing.assert_frame_equal(efa, original, obj="the worker's EFA frame")

    def test_sweep_variant_gets_its_base_strategys_symbols(self):
        seen = []
        data = {"AAA": _frame(START, END)}
        naming = {"strat_name": "Toy [x=2]", "base_strategy": "Toy",
                  "param_label": "x=2", "stop_label": ""}
        main_mod.init_worker({}, {}, {}, data, extra_symbol_map_dict={"Toy": {"efa": "EFA"}},
                             extra_symbol_dfs_dict={"EFA": _frame(START, END)})
        try:
            main_mod.run_single_simulation(("P", "Toy [x=2]", _probe(seen), [], {"type": "none"},
                                            {}, None, None, None, naming))
        finally:
            main_mod.init_worker({}, {}, {}, None)
        assert "efa_df" in seen[0]

    def test_not_leaked_to_another_strategy(self):
        data = {"AAA": _frame(START, END)}
        seen = []
        _run_task(data, "Other", _probe(seen), extra_map={"Toy": {"efa": "EFA"}},
                  extra_dfs={"EFA": _frame(START, END)})
        assert len(seen) == 1 and "efa_df" not in seen[0]

    def test_missing_extra_data_skips_the_strategy(self, capsys):
        data = {"AAA": _frame(START, END)}
        seen = []
        _run_task(data, "Toy", _probe(seen), extra_map={"Toy": {"efa": "EFA"}}, extra_dfs={})
        assert seen == []  # logic never called without its input
        assert "missing extra symbol data (efa_df)" in capsys.readouterr().out

    def test_string_dependencies_still_injected_alongside(self):
        data = {"AAA": _frame(START, END)}
        spy = _frame(START, END, base=300.0)
        seen = []
        _run_task(data, "Toy", _probe(seen), dependencies=["spy"],
                  comparison={"SPY": spy}, dep_map={"spy": "SPY"},
                  extra_map={"Toy": {"efa": "EFA"}}, extra_dfs={"EFA": _frame(START, END)})
        assert {"spy_df", "efa_df"} <= set(seen[0])

    def test_legacy_init_worker_without_extras_is_unchanged(self):
        data = {"AAA": _frame(START, END)}
        seen = []
        main_mod.init_worker({}, {}, {}, data)
        try:
            main_mod.run_single_simulation(("P", "Toy", _probe(seen), [], {"type": "none"},
                                            {}, None, None, None))
        finally:
            main_mod.init_worker({}, {}, {}, None)
        assert len(seen) == 1 and not any(k.endswith("_df") for k in seen[0])


# ---------------------------------------------------------------------------
# main() end to end (in process, fake fetcher, fake Pool)
# ---------------------------------------------------------------------------
class _FakePool:
    captured = {}

    def __init__(self, processes=None, initializer=None, initargs=()):
        _FakePool.captured = {"initargs": initargs, "tasks": None}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def imap(self, fn, tasks):
        _FakePool.captured["tasks"] = list(tasks)
        return iter(())


_LONG_DAYS = {}


def _toy_with_extra(df, **kw):
    efa = kw["efa_df"]
    _LONG_DAYS.setdefault("seen", []).append(kw["symbol"])
    out = df.copy()
    # Long 10 bars, flat 10 bars, only where the injected input has data.
    phase = (np.arange(len(out)) % 20) < 10
    out["Signal"] = np.where(efa["Close"].notna().to_numpy() & phase, 1, -1)
    return out


def _plain(df, **kw):
    out = df.copy()
    out["Signal"] = 0
    return out


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    def _run(selected, fail=(), comparison=None, args=(), extra=None):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["main.py", *args])
        calls = []

        def fetcher(symbol, start, end, config):
            calls.append((symbol, start, end))
            if symbol in fail:
                return None
            return _frame("2020-01-01", END)

        register_strategy(name="Toy Extra 569", extra_symbols={"efa": "EFA"})(_toy_with_extra)
        register_strategy(name="Toy Other Extra 569", extra_symbols={"gld": "GLD"})(_plain)
        register_strategy(name="Toy Plain 569")(_plain)
        register_strategy(name="Toy Spy Extra 605", extra_symbols={"spyx": "SPY"})(_plain)

        cmp = comparison if comparison is not None else [{"symbol": "SPY", "role": "both"}]
        patched = copy.deepcopy(CONFIG)
        patched.update({
            "data_provider": "yahoo", "start_date": START, "end_date": END,
            "comparison_tickers": copy.deepcopy(cmp), "portfolios": {"P": ["AAA"]},
            "min_bars_required": 50, "wfa_split_ratio": None, "wfa_folds": None,
            "data_quality_checks": False, "execution_time": "close",
            "stop_loss_configs": [{"type": "none"}], "pit_warmup_days": 31,
            "include_delisted": False, "save_individual_trades": False,
            "strategies": list(selected),
            **(extra or {}),
        })
        monkeypatch.setattr(main_mod, "CONFIG", patched)
        # get_active_strategies() reads the selection from config.CONFIG.
        monkeypatch.setitem(CONFIG, "strategies", list(selected))
        import helpers.cli_config as cc
        monkeypatch.setattr(cc, "apply_overrides", lambda c, a: c)
        monkeypatch.setattr(main_mod, "get_data_service", lambda: fetcher)
        monkeypatch.setattr(main_mod, "Pool", _FakePool)
        try:
            main_mod.main()
        except SystemExit as exit_:  # --dry-run
            assert exit_.code == 0
        runs = os.path.join(tmp_path, "output", "runs")
        run_dir = os.path.join(runs, os.listdir(runs)[0])
        with open(os.path.join(run_dir, "config_snapshot.json"), encoding="utf-8") as f:
            snap = json.load(f)
        return calls, snap, patched, cmp
    return _run


def _replay(patched):
    cap = _FakePool.captured
    old = main_mod.CONFIG
    main_mod.CONFIG = patched
    try:
        with patch.dict("config.CONFIG", patched, clear=True):
            main_mod.init_worker(*cap["initargs"])
            return [main_mod.run_single_simulation(t) for t in cap["tasks"]]
    finally:
        main_mod.CONFIG = old
        main_mod.init_worker({}, {}, {}, None)


class TestMainEndToEnd:
    def test_unselected_strategies_symbols_are_never_fetched(self, run_main):
        calls, snap, patched, cmp = run_main(["Toy Plain 569"])
        fetched = {c[0] for c in calls}
        assert "EFA" not in fetched and "GLD" not in fetched
        assert xs.SNAPSHOT_KEY not in snap
        assert patched["comparison_tickers"] == cmp

    def test_selected_strategy_symbols_fetched_injected_and_recorded(self, run_main):
        _LONG_DAYS.clear()
        calls, snap, patched, cmp = run_main(["Toy Extra 569", "Toy Plain 569"])
        efa_calls = [c for c in calls if c[0] == "EFA"]
        assert len(efa_calls) == 1
        assert efa_calls[0][1:] == ("2020-12-01", END)          # warm-up start, like dependencies
        assert not any(c[0] == "GLD" for c in calls)           # other strategy not selected
        # Shared config is not mutated; EFA is not a benchmark.
        assert patched["comparison_tickers"] == cmp
        assert snap["comparison_tickers"] == cmp
        # Snapshot records what was requested and fetched, for which strategy.
        rec = snap[xs.SNAPSHOT_KEY]
        assert rec["requested"] == {"Toy Extra 569": {"efa": "EFA"}}
        assert set(rec["fetched"]) == {"EFA"} and rec["failed"] == []
        assert rec["fetch"]["provider"] == "yahoo"
        assert rec["fetch"]["start"] == "2020-12-01"
        # Worker side: only the declaring strategy receives efa_df, and it trades.
        results = _replay(patched)
        assert _LONG_DAYS.get("seen") == ["AAA"]
        by_name = {r["Strategy"]: r for r in results if r}
        toy = next(v for k, v in by_name.items() if k.startswith("Toy Extra 569"))
        assert toy["Trades"] >= 1

    def test_dependency_is_not_downloaded_again_as_an_extra(self, run_main):
        calls, _, _, _ = run_main(["Toy Spy Extra 605"])
        assert [c[0] for c in calls].count("SPY") == 1

    def test_dry_run_snapshot_records_the_request(self, run_main):
        calls, snap, _, _ = run_main(["Toy Extra 569"], args=["--dry-run"])
        assert calls == []
        assert snap[xs.SNAPSHOT_KEY]["requested"] == {"Toy Extra 569": {"efa": "EFA"}}
        assert snap[xs.SNAPSHOT_KEY]["fetch"]["start"] == "2020-12-01"

    def test_target_weight_snapshot_names_no_fetch_start(self, run_main):
        register_target_weight(name="X605 tw", symbols=["AAA"], cash_symbol="CASH",
                               extra_symbols={"efa": "EFA"})(_plain)
        _, snap, _, _ = run_main(["Toy Plain 569"], args=["--dry-run"],
                                 extra={"portfolio_strategy": "X605 tw"})
        assert snap[xs.SNAPSHOT_KEY] == {"requested": {"X605 tw": {"efa": "EFA"}}}

    def test_failed_fetch_warns_and_records(self, run_main, caplog):
        caplog.set_level(logging.WARNING)
        calls, snap, patched, _ = run_main(["Toy Extra 569"], fail=("EFA",))
        text = caplog.text
        assert "Failed to fetch data for extra symbol 'EFA'" in text
        assert "'Toy Extra 569' (efa_df)" in text
        assert snap[xs.SNAPSHOT_KEY]["failed"] == ["EFA"]
        assert snap[xs.SNAPSHOT_KEY]["fetched"] == {}

    def test_benchmark_set_and_data_period_unaffected(self, run_main, caplog):
        caplog.set_level(logging.INFO)
        run_main(["Toy Extra 569"], comparison=[])
        assert "no comparison tickers" in caplog.text
        assert "EFA B&H" not in caplog.text


# ---------------------------------------------------------------------------
# Rotation
# ---------------------------------------------------------------------------
class TestRotation:
    def test_run_rotation_from_config_passes_key_df(self, monkeypatch):
        import helpers.rotation as rot
        seen = {}

        @register_rotation(name="X569 rot run", extra_symbols={"gld": "GLD"})
        def _rank(data, d, **kw):
            seen.update(kw)
            return []

        captured = {}
        monkeypatch.setattr(rot, "run_rotation",
                            lambda data, fn, cfg, **k: captured.update(k) or {"ok": True})
        cfg = {"rotation": {"enabled": True, "rank_strategy": "X569 rot run"},
               "data_provider": "yahoo", "start_date": START, "end_date": END}
        gld = _frame(START, END)
        out = rot.run_rotation_from_config({"AAA": _frame(START, END)}, cfg,
                                           fetcher=lambda *a: gld)
        assert out == {"ok": True}
        assert captured["params"]["gld_df"] is gld

    def test_rotation_failed_extra_fetch_returns_none(self, caplog):
        import helpers.rotation as rot

        @register_rotation(name="X569 rot fail", extra_symbols={"gld": "GLD"})
        def _rank(data, d, **kw):
            raise AssertionError("must not run without its input")

        cfg = {"rotation": {"enabled": True, "rank_strategy": "X569 rot fail"},
               "data_provider": "yahoo", "start_date": START, "end_date": END}
        caplog.set_level(logging.WARNING)
        assert rot.run_rotation_from_config({}, cfg, fetcher=lambda *a: None) is None
        assert "GLD" in caplog.text
