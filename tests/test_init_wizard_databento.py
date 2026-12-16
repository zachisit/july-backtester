"""`python main.py --init` with the Databento provider (#609)."""

from __future__ import annotations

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

    def test_other_providers_leave_price_adjustment_alone(self, tmp_path):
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

    def test_yahoo_default_start_unchanged(self):
        written, _ = self._run(["yahoo", "100000", "", "single", "SPY", "y"])
        assert _config_dict(written["config.py"])["start_date"] == "2010-01-01"
