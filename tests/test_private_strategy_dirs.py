"""Private strategy folders are discovered by convention, never by name.

The public repo must not record which private repos anyone uses, so the
registry finds them by the ``private*`` folder prefix under
``custom_strategies/`` and by the ``JULY_PRIVATE_STRATEGY_DIRS`` environment
variable.
"""
import os
import sys

import pytest

from helpers import registry
from helpers.registry import PRIVATE_DIRS_ENV, private_strategy_dirs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import private_repos  # noqa: E402


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv(PRIVATE_DIRS_ENV, raising=False)


def _mk(path):
    path.mkdir(parents=True)
    return str(path)


def test_finds_every_private_prefixed_folder(tmp_path):
    a = _mk(tmp_path / "private")
    b = _mk(tmp_path / "private2")
    c = _mk(tmp_path / "private_bonds")
    _mk(tmp_path / "public_examples")
    (tmp_path / "private_notes.py").write_text("")  # a file, not a folder
    assert private_strategy_dirs(str(tmp_path)) == [a, b, c]


def test_env_var_adds_folders_outside_custom_strategies(tmp_path, monkeypatch):
    inside = _mk(tmp_path / "cs" / "private")
    outside = _mk(tmp_path / "elsewhere" / "research_repo")
    missing = str(tmp_path / "nope")
    monkeypatch.setenv(PRIVATE_DIRS_ENV, os.pathsep.join([outside, missing, ""]))
    assert private_strategy_dirs(str(tmp_path / "cs")) == [inside, outside]


def test_non_identifier_folder_is_skipped(tmp_path, caplog):
    good = _mk(tmp_path / "private")
    _mk(tmp_path / "private-bonds")
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path)) == [good]
    assert "valid Python identifier" in caplog.text


def test_duplicate_folder_name_is_skipped(tmp_path, monkeypatch, caplog):
    first = _mk(tmp_path / "cs" / "private")
    _mk(tmp_path / "other" / "private")
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(tmp_path / "other" / "private"))
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path / "cs")) == [first]
    assert "already loaded" in caplog.text


def test_missing_directory_returns_nothing(tmp_path):
    assert private_strategy_dirs(str(tmp_path / "absent")) == []


def test_broken_module_in_any_private_folder_is_skipped(tmp_path, monkeypatch):
    priv = tmp_path / "private_zz_testpkg"
    priv.mkdir()
    (priv / "broken.py").write_text("raise RuntimeError('boom')\n")
    # Loaded via the env var so the folder name alone doesn't make it private.
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(priv))
    registry._load_private_dirs(str(tmp_path / "no_custom_strategies"))
    assert "private_zz_testpkg.broken" not in sys.modules


def test_broken_public_module_still_raises(tmp_path):
    pub = tmp_path / "public_zz_testpkg"
    pub.mkdir()
    (pub / "broken.py").write_text("raise RuntimeError('boom')\n")
    with pytest.raises(ImportError):
        registry.load_strategies(str(pub))


def test_repo_tracks_no_private_repo_names():
    """The public repo must not carry a .gitmodules entry for private strategies."""
    gitmodules = os.path.join(ROOT, ".gitmodules")
    if os.path.exists(gitmodules):
        with open(gitmodules, encoding="utf-8") as fh:
            assert "custom_strategies/" not in fh.read()


class TestPrivateReposConfig:
    def test_parses_entries_comments_and_branch(self, tmp_path):
        cfg = tmp_path / "private_repos.local"
        cfg.write_text(
            "# comment\n\n"
            "private  git@example.com:a/b.git\n"
            "private_bonds https://example.com/c.git main  # trailing\n"
        )
        assert private_repos.parse_config(str(cfg)) == [
            ("private", "git@example.com:a/b.git", None),
            ("private_bonds", "https://example.com/c.git", "main"),
        ]

    @pytest.mark.parametrize("line", [
        "bonds git@example.com:a/b.git",          # missing prefix
        "private-bonds git@example.com:a/b.git",  # not an identifier
        "private",                                # no url
        "private url branch extra",               # too many fields
    ])
    def test_rejects_bad_lines(self, tmp_path, line):
        cfg = tmp_path / "private_repos.local"
        cfg.write_text(line + "\n")
        with pytest.raises(ValueError):
            private_repos.parse_config(str(cfg))

    def test_rejects_duplicate_folder(self, tmp_path):
        cfg = tmp_path / "private_repos.local"
        cfg.write_text("private a.git\nprivate b.git\n")
        with pytest.raises(ValueError):
            private_repos.parse_config(str(cfg))
