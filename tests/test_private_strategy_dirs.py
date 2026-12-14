"""Private strategy folders are discovered by convention, never by name.

The public repo must not record which private repos anyone uses, so the
registry finds them by the ``private*`` folder prefix under
``custom_strategies/`` and by the ``JULY_PRIVATE_STRATEGY_DIRS`` environment
variable.
"""
import importlib.util
import os
import re
import subprocess
import sys

import pytest

from helpers import registry
from helpers.registry import PRIVATE_DIRS_ENV, private_strategy_dirs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_script(name):
    spec = importlib.util.spec_from_file_location(
        f"_test_{name}", os.path.join(ROOT, "scripts", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


private_repos = _load_script("private_repos")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """No env var, and sys.path / sys.modules / the registry restored after."""
    monkeypatch.delenv(PRIVATE_DIRS_ENV, raising=False)
    path, modules = list(sys.path), set(sys.modules)
    reg = dict(registry._REGISTRY)
    yield
    sys.path[:] = path
    for name in set(sys.modules) - modules:
        del sys.modules[name]
    registry._REGISTRY.clear()
    registry._REGISTRY.update(reg)


def _mk(path):
    path.mkdir(parents=True)
    return str(path)


GOOD = (
    "from helpers.registry import register_strategy\n"
    "@register_strategy(name={name!r}, dependencies=[], params={{}})\n"
    "def strat(df, **kw):\n"
    "    return df\n"
)


# --- discovery ------------------------------------------------------------

def test_finds_every_private_prefixed_folder(tmp_path):
    a = _mk(tmp_path / "private")
    b = _mk(tmp_path / "private2")
    c = _mk(tmp_path / "private_zz_bonds")
    _mk(tmp_path / "public_examples")
    (tmp_path / "private_notes.py").write_text("")  # a file, not a folder
    assert private_strategy_dirs(str(tmp_path)) == [a, b, c]


def test_env_var_adds_folders_outside_custom_strategies(tmp_path, monkeypatch):
    inside = _mk(tmp_path / "cs" / "private")
    outside = _mk(tmp_path / "elsewhere" / "zz_research_repo")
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


def test_symlink_alias_of_a_found_folder_is_skipped(tmp_path, monkeypatch, caplog):
    real = _mk(tmp_path / "cs" / "private")
    alias = tmp_path / "elsewhere" / "zz_alias"
    alias.parent.mkdir()
    alias.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(alias))
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path / "cs")) == [real]
    assert "same folder" in caplog.text


@pytest.mark.parametrize("taken", ["helpers", "custom_strategies", "json"])
def test_folder_named_like_an_importable_package_is_skipped(
        tmp_path, monkeypatch, caplog, taken):
    _mk(tmp_path / "ext" / taken)
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(tmp_path / "ext" / taken))
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path / "cs")) == []
    assert "already an importable module" in caplog.text


def test_missing_directory_returns_nothing(tmp_path):
    assert private_strategy_dirs(str(tmp_path / "absent")) == []


# --- loading --------------------------------------------------------------

def test_env_folder_loads_and_a_broken_module_is_skipped(tmp_path, monkeypatch, caplog):
    # No "private" prefix: only the private=True path can make it lenient.
    repo = tmp_path / "zz_ext_strats_588"
    repo.mkdir()
    (repo / "good.py").write_text(GOOD.format(name="ZZ Env Strategy 588"))
    (repo / "broken.py").write_text("raise RuntimeError('boom')\n")
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(repo))
    with caplog.at_level("WARNING"):
        registry._load_private_dirs(str(tmp_path / "no_custom_strategies"))
    assert "ZZ Env Strategy 588" in registry._REGISTRY
    assert "zz_ext_strats_588.broken" not in sys.modules
    assert "skipping private module" in caplog.text
    # Its parent goes at the END of sys.path, never ahead of real packages.
    assert sys.path[-1] == str(tmp_path)


def test_broken_public_module_still_raises(tmp_path):
    pub = tmp_path / "public_zz_testpkg"
    pub.mkdir()
    (pub / "broken.py").write_text("raise RuntimeError('boom')\n")
    with pytest.raises(ImportError):
        registry.load_strategies(str(pub))


# --- the public repo names no private repo ----------------------------------

def _tracked_text_files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                         encoding="utf-8", errors="replace", timeout=60)
    if out.returncode != 0:
        pytest.skip("not a git checkout")
    for rel in out.stdout.splitlines():
        path = os.path.join(ROOT, rel)
        if os.path.isfile(path) and not os.path.islink(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    yield rel, fh.read()
            except (UnicodeDecodeError, OSError):
                continue


def test_no_gitmodules_entry_or_gitlink_for_private_strategies():
    assert not os.path.exists(os.path.join(ROOT, ".gitmodules"))
    out = subprocess.run(["git", "ls-files", "-s", "custom_strategies"],
                         cwd=ROOT, capture_output=True,
                         encoding="utf-8", errors="replace", timeout=60)
    if out.returncode != 0:
        pytest.skip("not a git checkout")
    assert not [ln for ln in out.stdout.splitlines() if ln.startswith("160000")]


def test_tracked_files_reference_no_other_repo_of_the_owner():
    """Owner-qualified references must be to the public repo only."""
    allowed = {"july-backtester", "july-backtester.git", "reviewers"}
    bad = []
    for rel, text in _tracked_text_files():
        for m in re.finditer(r"zachisit/([A-Za-z0-9_.-]+)", text):
            if m.group(1).rstrip(".") not in allowed:
                bad.append(f"{rel}: {m.group(0)}")
    assert not bad, bad


# --- scripts/entry_trigger_delta.py ---------------------------------------

def test_report_treats_every_non_public_plugin_as_private(tmp_path):
    D = _load_script("entry_trigger_delta")
    repo = tmp_path / "zz_report_588"
    repo.mkdir()
    (repo / "mod.py").write_text("def logic(df, **kw):\n    return df\n")
    spec = importlib.util.spec_from_file_location("zz_report_588.mod", repo / "mod.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    public_dir = os.path.join(ROOT, "custom_strategies")
    assert not D.is_public({"logic": mod.logic}, public_dir)

    from custom_strategies import sma_crossovers
    fn = next(v for v in vars(sma_crossovers).values()
              if callable(v) and getattr(v, "__module__", "") == sma_crossovers.__name__)
    assert D.is_public({"logic": fn}, public_dir)


# --- scripts/private_repos.py ----------------------------------------------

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
        "private --bare",                         # url read as a git option
        "private a.git --upload-pack=x",          # branch read as a git option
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


class TestPrivateReposSync:
    @pytest.fixture
    def origin(self, tmp_path):
        def git(*a, cwd):
            subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                           encoding="utf-8", errors="replace", timeout=60)
        src = tmp_path / "origin"
        src.mkdir()
        git("init", "-q", "-b", "main", cwd=src)
        (src / "s.py").write_text("x = 1\n")
        git("add", ".", cwd=src)
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=src)
        git("branch", "research", cwd=src)
        return src

    def _sync(self, tmp_path, monkeypatch, entries):
        mount = tmp_path / "mount"
        mount.mkdir(exist_ok=True)
        monkeypatch.setattr(private_repos, "MOUNT_DIR", str(mount))
        return private_repos.sync(entries), mount

    def test_clones_then_pulls(self, tmp_path, monkeypatch, origin):
        rc, mount = self._sync(tmp_path, monkeypatch, [("private", str(origin), None)])
        assert rc == 0 and (mount / "private" / "s.py").exists()
        rc, _ = self._sync(tmp_path, monkeypatch, [("private", str(origin), None)])
        assert rc == 0

    def test_configured_branch_mismatch_fails(self, tmp_path, monkeypatch, origin):
        self._sync(tmp_path, monkeypatch, [("private", str(origin), "main")])
        rc, mount = self._sync(tmp_path, monkeypatch, [("private", str(origin), "research")])
        assert rc == 1
        assert private_repos.current_branch(str(mount / "private")) == "main"

    def test_detached_head_fails(self, tmp_path, monkeypatch, origin):
        _, mount = self._sync(tmp_path, monkeypatch, [("private", str(origin), None)])
        subprocess.run(["git", "checkout", "-q", "--detach"], cwd=mount / "private",
                       check=True, encoding="utf-8", errors="replace", timeout=60)
        rc, _ = self._sync(tmp_path, monkeypatch, [("private", str(origin), None)])
        assert rc == 1
