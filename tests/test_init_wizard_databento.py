"""`python main.py --init` with the Databento provider (#609)."""

from __future__ import annotations

import pytest

import ast
from pathlib import Path
from unittest.mock import patch

from helpers.init_wizard import (
    DATABENTO_DAILY_START,
    _append_env_key,
    _build_config,
    _patch_existing_config,
    run_init_wizard,
)

END = 'datetime.now().strftime("%Y-%m-%d")'


def _config_dict(text: str) -> dict:
    """Execute the generated config.py (our own output) and return its CONFIG."""
    ast.parse(text)  # must be valid Python
    namespace: dict = {}
    exec(compile(text, "config.py", "exec"), namespace)  # noqa: S102
    return namespace["CONFIG"]


class TestBuildConfig:
    def test_databento_config_is_runnable(self):
        cfg = _config_dict(_build_config("databento", 100000.0, "2024-07-02", END, "single", ["SPY"]))
        assert cfg["data_provider"] == "databento"
        assert cfg["price_adjustment"] == "none"          # main.py refuses anything else
        assert cfg["databento_max_cost_usd"] == 5.0

    def test_databento_config_explains_key_and_limits(self):
        text = _build_config("databento", 100000.0, "2024-07-02", END, "single", ["SPY"])
        assert "DATABENTO_API_KEY" in text
        assert DATABENTO_DAILY_START in text
        assert "POLYGON_API_KEY" not in text

    def test_every_provider_config_has_parseable_comparison_tickers(self):
        # A from-scratch --init config used to omit the key, and main.py raises without it.
        from helpers.comparison_tickers import parse_comparison_tickers
        for provider in ("yahoo", "polygon", "csv", "norgate", "databento"):
            cfg = _config_dict(_build_config(provider, 1.0, "2024-07-02", END, "single", ["SPY"]))
            parsed = parse_comparison_tickers(cfg)
            assert "SPY" in parsed["all_symbols"]

    def test_databento_config_has_no_index_tickers_and_no_warmup(self):
        cfg = _config_dict(_build_config("databento", 1.0, "2024-07-02", END, "single", ["SPY"]))
        assert not any(t["symbol"].startswith("I:") for t in cfg["comparison_tickers"])
        assert cfg["pit_warmup_days"] == 0

    def test_other_providers_keep_index_tickers(self):
        cfg = _config_dict(_build_config("yahoo", 1.0, "2010-01-01", END, "single", ["SPY"]))
        assert {"I:VIX", "I:TNX"} <= {t["symbol"] for t in cfg["comparison_tickers"]}
        assert "pit_warmup_days" not in cfg

    def test_other_providers_unchanged(self):
        for provider in ("yahoo", "polygon", "csv", "norgate"):
            cfg = _config_dict(_build_config(provider, 1.0, "2010-01-01", END, "single", ["SPY"]))
            assert cfg["price_adjustment"] == "total_return"
            assert "databento_max_cost_usd" not in cfg


class TestPatchExistingConfig:
    def test_switching_to_databento_sets_price_adjustment_none(self, tmp_path):
        path = tmp_path / "config.py"
        path.write_text('CONFIG = {\n    "data_provider": "polygon",\n'
                        '    "price_adjustment": "total_return",\n}\n', encoding="utf-8")
        text, changes = _patch_existing_config(path, "databento", 1.0, "2024-07-02", "single", ["SPY"])
        assert '"data_provider": "databento"' in text
        assert '"price_adjustment": "none"' in text
        assert any("price_adjustment" in c for c in changes)

    def test_switching_to_databento_disables_warmup(self, tmp_path):
        path = tmp_path / "config.py"
        path.write_text('CONFIG = {\n    "data_provider": "polygon",\n    "price_adjustment": "total_return",\n'
                        '    "pit_warmup_days": 400,\n}\n', encoding="utf-8")
        text, _ = _patch_existing_config(path, "databento", 1.0, "2024-07-02", "single", ["SPY"])
        assert '"pit_warmup_days": 0' in text

    def test_switching_away_from_databento_restores_adjusted_prices(self, tmp_path):
        # Review #3: leaving "none" behind silently fed unadjusted bars to Yahoo/Polygon.
        path = tmp_path / "config.py"
        path.write_text('CONFIG = {\n    "data_provider": "databento",\n    "price_adjustment": "none",\n'
                        '    "pit_warmup_days": 0,\n}\n', encoding="utf-8")
        text, changes = _patch_existing_config(path, "yahoo", 1.0, "2010-01-01", "single", ["SPY"])
        assert '"data_provider": "yahoo"' in text
        assert '"price_adjustment": "total_return"' in text
        assert '"pit_warmup_days": 400' in text
        assert any("restored" in c for c in changes)

    def test_shipped_config_round_trip_index_tickers(self, tmp_path):
        # Review #3: new users always have the tracked config.py, so the wizard PATCHES it.
        import shutil
        path = tmp_path / "config.py"
        shutil.copy(Path(__file__).resolve().parent.parent / "config.py", path)
        text, changes = _patch_existing_config(path, "databento", 1.0, "2024-07-02", "single", ["SPY"])
        cfg = _config_dict(text)
        assert [t["symbol"] for t in cfg["comparison_tickers"]] == ["SPY", "QQQ"]
        assert (cfg["price_adjustment"], cfg["pit_warmup_days"]) == ("none", 0)
        path.write_text(text, encoding="utf-8")
        back, _ = _patch_existing_config(path, "polygon", 1.0, "2010-01-01", "single", ["SPY"])
        cfg = _config_dict(back)
        assert [t["symbol"] for t in cfg["comparison_tickers"]] == ["I:VIX", "I:TNX", "SPY", "QQQ"]
        assert (cfg["price_adjustment"], cfg["pit_warmup_days"]) == ("total_return", 400)

    def test_restore_without_trailing_comma_stays_valid_python(self):
        # Review #4: appending after a comma-less last entry wrote a syntax error.
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    "comparison_tickers": [\n        {"symbol": "SPY", "role": "both"},\n'
                '        {"symbol": "QQQ", "role": "benchmark"}\n    ],\n}\n')
        out, change = _patch_index_tickers(text, "yahoo", "databento")
        assert [t["symbol"] for t in _config_dict(out)["comparison_tickers"]] == ["I:VIX", "I:TNX", "SPY", "QQQ"]

    def test_restore_adds_only_missing_index_tickers(self):
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    "comparison_tickers": [\n        {"symbol": "SPY", "role": "both"},\n'
                '        {"symbol": "I:TNX", "role": "dependency"},\n    ],\n}\n')
        out, change = _patch_index_tickers(text, "yahoo", "databento")
        assert [t["symbol"] for t in _config_dict(out)["comparison_tickers"]] == ["I:VIX", "SPY", "I:TNX"]
        assert change == "comparison_tickers → I:VIX restored (after leaving Databento)"

    @pytest.mark.parametrize("layout", [
        # review #5: trailing comment hid the missing comma
        '        {"symbol": "SPY", "role": "both"},\n        {"symbol": "QQQ", "role": "benchmark"}  # bench\n',
        # comment line after a comma-less entry
        '        {"symbol": "SPY", "role": "both"}\n        # old stuff\n',
        # comment containing brackets
        '        {"symbol": "SPY", "role": "both"},  # see [notes] ]\n',
    ])
    def test_restore_survives_comments(self, layout):
        from helpers.init_wizard import _patch_index_tickers
        text = 'CONFIG = {\n    "comparison_tickers": [\n' + layout + '    ],\n    "other": [\n        1,\n    ],\n}\n'
        out, change = _patch_index_tickers(text, "yahoo", "databento")
        cfg = _config_dict(out)
        assert {"I:VIX", "I:TNX"} <= {t["symbol"] for t in cfg["comparison_tickers"]}
        assert cfg["other"] == [1]

    def test_one_line_list_is_patched_in_place(self):
        # review #5: a one-line list let the match run on into the next list.
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    "comparison_tickers": [{"symbol": "SPY", "role": "both"}, '
                '{"symbol": "I:VIX", "role": "dependency"}],\n    "other": [\n        1,\n    ],\n}\n')
        out, _ = _patch_index_tickers(text, "databento", "polygon")
        cfg = _config_dict(out)
        assert [t["symbol"] for t in cfg["comparison_tickers"]] == ["SPY"] and cfg["other"] == [1]
        back, _ = _patch_index_tickers(out, "yahoo", "databento")
        cfg = _config_dict(back)
        assert sorted(t["symbol"] for t in cfg["comparison_tickers"]) == ["I:TNX", "I:VIX", "SPY"]
        assert cfg["other"] == [1]

    def test_removal_ignores_brackets_in_comments(self):
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    "comparison_tickers": [\n        {"symbol": "SPY", "role": "both"},  # see [a] ]\n'
                '        {"symbol": "I:VIX", "role": "dependency"},\n    ],\n}\n')
        out, change = _patch_index_tickers(text, "databento", "polygon")
        assert [t["symbol"] for t in _config_dict(out)["comparison_tickers"]] == ["SPY"] and change

    def test_edit_that_misses_is_not_reported(self):
        # An entry the pattern can't remove (nested dict) must not be claimed as removed.
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    "comparison_tickers": [\n        {"symbol": "SPY", "role": "both"},\n'
                '        {"symbol": "I:VIX", "role": "dependency", "meta": {"a": 1}},\n    ],\n}\n')
        out, change = _patch_index_tickers(text, "databento", "polygon")
        assert out == text and "NOT changed" in change and "by hand" in change   # review #6: say so

    def test_decoy_key_earlier_in_file_does_not_mislead(self):
        # review #6: a commented-out old block used to make the restore skip silently.
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {\n    # "comparison_tickers": [ {"symbol": "OLD"},\n'
                '    "note": "comparison_tickers: [ not this ]",\n'
                '    "comparison_tickers": [\n        {"symbol": "SPY", "role": "both"},\n    ],\n}\n')
        out, change = _patch_index_tickers(text, "yahoo", "databento")
        assert [t["symbol"] for t in _config_dict(out)["comparison_tickers"]] == ["I:VIX", "I:TNX", "SPY"]
        assert _config_dict(out)["note"] == "comparison_tickers: [ not this ]"

    def test_unicode_before_the_list(self):
        from helpers.init_wizard import _patch_index_tickers
        text = ('CONFIG = {"name": "Café ✓", "comparison_tickers": [{"symbol": "SPY", "role": "both"}, '
                '{"symbol": "I:VIX", "role": "dependency"}]}\n')
        out, change = _patch_index_tickers(text, "databento", "polygon")
        assert [t["symbol"] for t in _config_dict(out)["comparison_tickers"]] == ["SPY"] and "removed" in change

    def test_unpatchable_layout_is_left_unchanged(self):
        from helpers.init_wizard import _patch_index_tickers
        text = 'CONFIG = {\n    "comparison_tickers": TICKERS,\n}\n'
        assert _patch_index_tickers(text, "yahoo", "databento") == (text, None)

    def test_index_tickers_untouched_for_other_providers(self, tmp_path):
        path = tmp_path / "config.py"
        path.write_text('CONFIG = {\n    "data_provider": "polygon",\n    "comparison_tickers": [\n'
                        '        {"symbol": "SPY", "role": "both"},\n'
                        '        {"symbol": "I:VIX", "role": "dependency"},\n    ],\n}\n', encoding="utf-8")
        text, _ = _patch_existing_config(path, "yahoo", 1.0, "2010-01-01", "single", ["SPY"])
        assert '"I:VIX"' in text

    def test_other_providers_leave_price_adjustment_alone(self, tmp_path):
        # A user's own "none" on a non-Databento config is their choice: keep it.
        path = tmp_path / "config.py"
        path.write_text('CONFIG = {\n    "price_adjustment": "none",\n}\n', encoding="utf-8")
        text, _ = _patch_existing_config(path, "yahoo", 1.0, "2010-01-01", "single", ["SPY"])
        assert '"price_adjustment": "none"' in text


class TestAppendEnvKey:
    def test_creates_file(self, tmp_path):
        env = tmp_path / ".env"
        assert _append_env_key(env, "DATABENTO_API_KEY", "db-abc")
        assert env.read_text() == "DATABENTO_API_KEY=db-abc\n"

    def test_appends_after_existing_keys_without_newline(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("POLYGON_API_KEY=p")
        assert _append_env_key(env, "DATABENTO_API_KEY", "db-abc")
        assert env.read_text() == "POLYGON_API_KEY=p\nDATABENTO_API_KEY=db-abc\n"

    def test_existing_key_not_overwritten(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("DATABENTO_API_KEY=old\n")
        assert not _append_env_key(env, "DATABENTO_API_KEY", "new")
        assert env.read_text() == "DATABENTO_API_KEY=old\n"

    def test_commented_example_line_does_not_count_as_set(self, tmp_path):
        # .env.example ships "# DATABENTO_API_KEY=..."; copying it must not block the write.
        env = tmp_path / ".env"
        env.write_text("# DATABENTO_API_KEY=your_databento_api_key_here\n")
        assert _append_env_key(env, "DATABENTO_API_KEY", "db-abc")
        assert "DATABENTO_API_KEY=db-abc" in env.read_text().splitlines()


class TestWizardFlow:
    def _run(self, inputs):
        written = {}

        def fake_write(self, text, encoding=None):
            written[self.name] = text

        with patch("builtins.input", side_effect=inputs), \
             patch.object(Path, "write_text", fake_write), \
             patch.object(Path, "exists", return_value=False), \
             patch("helpers.init_wizard._append_env_key", return_value=True) as env_write:
            run_init_wizard()
        return written, env_write

    def test_databento_key_goes_to_env_and_config_is_runnable(self, capsys):
        # provider, key, capital, start (Enter = default), mode, symbols, confirm
        written, env_write = self._run(["databento", "db-KEY", "100000", "", "single", "SPY", "y"])
        name, value = env_write.call_args.args[1:]
        assert (name, value) == ("DATABENTO_API_KEY", "db-KEY")
        cfg = _config_dict(written["config.py"])
        assert cfg["data_provider"] == "databento" and cfg["price_adjustment"] == "none"
        assert cfg["start_date"] == DATABENTO_DAILY_START   # default moves for Databento
        assert DATABENTO_DAILY_START in capsys.readouterr().out

    def test_databento_without_key_skips_env(self):
        _, env_write = self._run(["databento", "", "100000", "", "single", "SPY", "y"])
        env_write.assert_not_called()

    def test_refused_config_write_still_saves_the_key(self, capsys):
        # review #6: a refused config.py write used to return before the .env step.
        with patch("helpers.init_wizard._patch_existing_config", return_value=("CONFIG = {", ["x"])), \
             patch.object(Path, "exists", return_value=True), \
             patch.object(Path, "write_text") as write, \
             patch("builtins.input", side_effect=["databento", "db-KEY", "100000", "", "single", "SPY", "y"]), \
             patch("helpers.init_wizard._append_env_key", return_value=True) as env_write:
            run_init_wizard()
        write.assert_not_called()                      # config.py left alone
        assert env_write.call_args.args[1:] == ("DATABENTO_API_KEY", "db-KEY")
        assert "Not written" in capsys.readouterr().out

    def test_yahoo_default_start_unchanged(self):
        written, _ = self._run(["yahoo", "100000", "", "single", "SPY", "y"])
        assert _config_dict(written["config.py"])["start_date"] == "2010-01-01"
