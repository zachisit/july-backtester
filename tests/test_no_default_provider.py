"""The backtester has no default data provider; each user picks one (#833)."""
import ast
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import services
import services.services as cached_services
from helpers.data_provider import configured_provider, require_provider

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _wrapper_harness as _harness  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NO_KEYS = {"POLYGON_API_KEY": "", "DATABENTO_API_KEY": ""}


@pytest.fixture
def shipped_config():
    """The committed config.py: the working copy usually has the user's own provider in it."""
    try:
        result = subprocess.run(["git", "show", "HEAD:config.py"], cwd=ROOT, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30)
    except OSError:
        pytest.skip("git is not installed")
    if result.returncode:
        pytest.skip(f"no committed config.py to read: {result.stderr.strip()}")
    return result.stdout


def test_shipped_config_names_no_provider(shipped_config):
    tree = ast.parse(shipped_config)
    values = [ast.literal_eval(v) for d in ast.walk(tree) if isinstance(d, ast.Dict)
              for k, v in zip(d.keys, d.values)
              if isinstance(k, ast.Constant) and k.value == "data_provider"]
    assert values == [""]


@pytest.mark.parametrize("config, expected", [
    ({}, ""), ({"data_provider": None}, ""), ({"data_provider": ""}, ""), ({"data_provider": "  "}, ""),
    ({"data_provider": " Yahoo "}, "yahoo"),
])
def test_configured_provider(config, expected):
    assert configured_provider(config) == expected


@pytest.mark.parametrize("value", ["", None])
@pytest.mark.parametrize("cli_args", [("--dry-run",), ()])
def test_run_without_a_provider_stops_and_lists_the_choices(tmp_path, value, cli_args):
    result = _harness.run_wrapper(tmp_path, {"data_provider": value}, cli_args, env=NO_KEYS)
    assert result.returncode == 1
    out = result.stdout
    assert "No data provider is set" in out
    for name in ("yahoo", "csv", "parquet", "polygon", "norgate", "databento"):
        assert f"    {name} " in out
    assert "free, no account or API key" in out
    assert "--init" in out and "--provider yahoo" in out
    assert "POLYGON_API_KEY" not in out
    assert "RUN SUMMARY" not in out + result.stderr


def test_provider_flag_is_enough_for_a_dry_run_without_a_key(tmp_path):
    result = _harness.run_wrapper(tmp_path, {"data_provider": ""}, ("--dry-run", "--provider", "yahoo"),
                                  env=NO_KEYS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Data provider : yahoo" in result.stderr
    assert "[DRY RUN]" in result.stderr


@pytest.mark.parametrize("config", [{}, {"data_provider": ""}, {"data_provider": None}])
@pytest.mark.parametrize("module, factory", [
    (services, "get_data_service"), (services, "get_previous_close_service"),
    (services, "get_last_n_bars_service"), (cached_services, "get_data_service"),
])
def test_service_factories_do_not_fall_back_to_polygon(module, factory, config):
    with patch.object(module, "CONFIG", config), pytest.raises(ValueError, match="No data provider is set"):
        getattr(module, factory)()


def test_require_provider_returns_the_name():
    assert require_provider({"data_provider": "CSV"}) == "csv"


def test_split_events_make_no_polygon_call_without_a_provider(monkeypatch):
    from helpers import split_events
    monkeypatch.setattr(split_events, "polygon_split_events",
                        lambda *a, **k: pytest.fail("asked Polygon for a run that never chose it"))
    config = {"price_adjustment": "total_return", "position_sizing_method": "fixed_risk"}
    assert split_events.get_split_events(["Y"], config) is None


def test_price_basis_without_a_provider_is_not_polygons():
    from helpers.target_weight_runner import AS_SUPPLIED, price_basis
    basis, text = price_basis({"price_adjustment": "total_return"})
    assert basis == AS_SUPPLIED
    assert "Polygon" not in text and "unknown" in text


def test_wizard_asks_again_when_no_provider_is_typed(capsys):
    """Enter alone used to pick Yahoo."""
    from helpers.init_wizard import run_init_wizard
    with patch("builtins.input", side_effect=["", EOFError]) as asked, pytest.raises(SystemExit):
        run_init_wizard()
    assert asked.call_count == 2
    assert "default" not in asked.call_args_list[0].args[0]
    assert "Please enter one of: yahoo" in capsys.readouterr().out


def test_wizard_fills_in_the_empty_provider(tmp_path, shipped_config):
    from helpers.init_wizard import _patch_existing_config
    path = tmp_path / "config.py"
    path.write_text(shipped_config, encoding="utf-8")
    text, changes = _patch_existing_config(path, "yahoo", 100000.0, "2020-01-01", "single", ["SPY"])
    assert '"data_provider": "yahoo"' in text
    assert any(c.startswith("data_provider") for c in changes)
