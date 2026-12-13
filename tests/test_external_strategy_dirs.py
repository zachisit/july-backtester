"""Extra strategy folders: custom_strategies/private/ and STRATEGY_PATHS.

The public repo carries no reference to any private strategies repository.
Strategies kept outside it are loaded from a gitignored ``private/`` folder
under the strategy directory and from the folders listed in the
``STRATEGY_PATHS`` environment variable (or ``.env``). See
docs/external_strategies.md.
"""
import os
import sys

import pytest

from helpers import registry
from helpers.registry import (
    STRATEGY_PATHS_ENV,
    _REGISTRY,
    extra_strategy_dirs,
    get_active_strategies,
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """Snapshot the registry and sys.modules; no .env leaks into the tests."""
    saved_registry = dict(_REGISTRY)
    saved_modules = set(sys.modules)
    monkeypatch.delenv(STRATEGY_PATHS_ENV, raising=False)
    monkeypatch.setattr(registry, "_REPO_ROOT", "/nonexistent-repo-root")
    yield
    _REGISTRY.clear()
    _REGISTRY.update(saved_registry)
    for name in set(sys.modules) - saved_modules:
        sys.modules.pop(name, None)


def _strategy(folder, filename, name, body=None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(
        body
        if body is not None
        else (
            "from helpers.registry import register_strategy\n\n"
            f"@register_strategy(name={name!r}, dependencies=[])\n"
            "def _s(df, **kw):\n    return df\n"
        )
    )


def _bundled(tmp_path):
    base = tmp_path / "bundled_strats"
    _strategy(base, "pub.py", f"Public {tmp_path.name}")
    return base


def test_private_subfolder_is_loaded(tmp_path):
    base = _bundled(tmp_path)
    _strategy(base / "private", "mine.py", "Private One")
    assert extra_strategy_dirs(str(base)) == [str(base / "private")]
    assert "Private One" in get_active_strategies(str(base))


def test_no_extra_folders_by_default(tmp_path):
    assert extra_strategy_dirs(str(_bundled(tmp_path))) == []


def test_strategy_paths_env_loads_each_folder(tmp_path, monkeypatch):
    base = _bundled(tmp_path)
    a, b = tmp_path / "team_a", tmp_path / "team_b"
    _strategy(a, "a.py", "Team A")
    _strategy(b, "b.py", "Team B")
    monkeypatch.setenv(STRATEGY_PATHS_ENV, os.pathsep.join([str(a), " ", str(b)]))
    assert extra_strategy_dirs(str(base)) == [str(a), str(b)]
    strategies = get_active_strategies(str(base))
    assert {"Team A", "Team B"} <= set(strategies)


def test_relative_paths_resolve_against_repo_root(tmp_path, monkeypatch):
    base = _bundled(tmp_path)
    _strategy(tmp_path / "rel_strats", "r.py", "Relative")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv(STRATEGY_PATHS_ENV, "rel_strats")
    assert extra_strategy_dirs(str(base)) == [str(tmp_path / "rel_strats")]


def test_env_file_is_read_when_env_var_unset(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    base = _bundled(tmp_path)
    _strategy(tmp_path / "from_dotenv", "d.py", "Dotenv")
    (tmp_path / ".env").write_text(f"{STRATEGY_PATHS_ENV}=from_dotenv\n")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    assert extra_strategy_dirs(str(base)) == [str(tmp_path / "from_dotenv")]
    assert STRATEGY_PATHS_ENV not in os.environ  # read, not loaded


def test_env_var_overrides_env_file(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    base = _bundled(tmp_path)
    _strategy(tmp_path / "from_file", "f.py", "File")
    (tmp_path / ".env").write_text(f"{STRATEGY_PATHS_ENV}=from_file\n")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv(STRATEGY_PATHS_ENV, "")
    assert extra_strategy_dirs(str(base)) == []


def test_missing_folder_warns_and_is_skipped(tmp_path, monkeypatch, caplog):
    base = _bundled(tmp_path)
    monkeypatch.setenv(STRATEGY_PATHS_ENV, str(tmp_path / "nope"))
    assert extra_strategy_dirs(str(base)) == []
    assert "is not a directory" in caplog.text


def test_duplicates_are_loaded_once(tmp_path, monkeypatch):
    base = _bundled(tmp_path)
    _strategy(base / "private", "mine.py", "Private Dup")
    monkeypatch.setenv(STRATEGY_PATHS_ENV, os.pathsep.join(
        [str(base / "private"), str(base / "private"), str(base)]))
    assert extra_strategy_dirs(str(base)) == [str(base / "private")]


def test_folder_name_collision_is_skipped_with_warning(tmp_path, monkeypatch, caplog):
    base = _bundled(tmp_path)
    _strategy(base / "private", "mine.py", "First Private")
    _strategy(tmp_path / "elsewhere" / "private", "other.py", "Shadowed")
    monkeypatch.setenv(STRATEGY_PATHS_ENV, str(tmp_path / "elsewhere" / "private"))
    assert extra_strategy_dirs(str(base)) == [str(base / "private")]
    assert "already named 'private'" in caplog.text
    assert "Shadowed" not in get_active_strategies(str(base))


def test_broken_extra_module_is_skipped_not_fatal(tmp_path, monkeypatch, caplog):
    base = _bundled(tmp_path)
    ext = tmp_path / "ext_broken"
    _strategy(ext, "bad.py", None, body="raise RuntimeError('boom')\n")
    _strategy(ext, "good.py", "Survivor")
    monkeypatch.setenv(STRATEGY_PATHS_ENV, str(ext))
    strategies = get_active_strategies(str(base))
    assert "Survivor" in strategies
    assert "boom" in caplog.text


def test_broken_bundled_module_still_raises(tmp_path):
    base = _bundled(tmp_path)
    _strategy(base, "bad.py", None, body="raise RuntimeError('boom')\n")
    with pytest.raises(ImportError):
        get_active_strategies(str(base))


def test_rotation_and_target_weight_loaders_scan_extra_folders(tmp_path, monkeypatch):
    base = _bundled(tmp_path)
    ext = tmp_path / "ext_kinds"
    monkeypatch.setenv(STRATEGY_PATHS_ENV, str(ext))
    calls = []
    monkeypatch.setattr(
        registry, "load_strategies",
        lambda d, optional=None: calls.append((os.path.abspath(d), optional)) or 0,
    )
    ext.mkdir()
    registry.get_rotation_strategies(str(base))
    registry.get_target_weight_strategies(str(base))
    assert calls.count((str(ext), True)) == 2


def test_public_repo_declares_no_submodules():
    """The public repo must not point at any private repository."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert not os.path.exists(os.path.join(root, ".gitmodules"))
