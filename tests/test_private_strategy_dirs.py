"""Private strategy folders are discovered by convention, never by name.

The public repo must not record which private repos anyone uses, so the
registry finds them by the ``private*`` folder prefix under
``custom_strategies/`` and by ``STRATEGY_PATHS`` (environment or ``.env``).
"""
import importlib.util
import os
import re
import shutil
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
    """STRATEGY_PATHS empty (an empty environment value also hides any real
    ``.env``), and sys.path / sys.modules / the registry restored after.

    Real clones in ``custom_strategies/private*`` are hidden too. A test that
    loaded them earlier leaves ``custom_strategies/`` on sys.path, and a clone
    that imports its own package leaves it in sys.modules. Either way
    ``private`` is already an importable name, so the shadowing guard would
    skip this file's temporary ``private`` folders (#588 review).
    """
    # Earlier registry calls also add the parents of STRATEGY_PATHS folders.
    # Discover them before masking the real environment and .env settings.
    clones = os.path.join(ROOT, "custom_strategies")
    parents = {os.path.normcase(clones)}
    parents.update(os.path.normcase(os.path.dirname(p)) for p in private_strategy_dirs(clones))
    monkeypatch.setenv(PRIVATE_DIRS_ENV, "")
    path, modules = list(sys.path), set(sys.modules)
    reg = dict(registry._REGISTRY)
    sys.path[:] = [p for p in sys.path if os.path.normcase(os.path.abspath(p)) not in parents]
    for name in [m for m in sys.modules if m.startswith("private") and "." not in m]:
        monkeypatch.delitem(sys.modules, name)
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
    try:
        alias.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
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


def test_capitalised_private_folder_warns_and_is_not_loaded(tmp_path, caplog):
    good = _mk(tmp_path / "private")
    _mk(tmp_path / "Private_zz_caps")
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path)) == [good]
    assert "Private_zz_caps" in caplog.text and "lowercase" in caplog.text


def test_listed_folder_that_does_not_exist_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(tmp_path / "zz_missing"))
    with caplog.at_level("WARNING"):
        assert private_strategy_dirs(str(tmp_path / "cs")) == []
    assert "is not a directory" in caplog.text


def test_relative_entries_resolve_against_the_repo_root(tmp_path, monkeypatch):
    target = _mk(tmp_path / "zz_rel" / "zz_strats")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path / "zz_rel")  # cwd must not matter
    monkeypatch.setenv(PRIVATE_DIRS_ENV, os.path.join("zz_rel", "zz_strats"))
    assert private_strategy_dirs(str(tmp_path / "cs")) == [target]


def test_dotenv_is_read_when_the_environment_is_unset(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    target = _mk(tmp_path / "zz_from_dotenv")
    (tmp_path / ".env").write_text(f"OTHER=1\nSTRATEGY_PATHS={target}\n")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv(PRIVATE_DIRS_ENV, raising=False)
    monkeypatch.delenv("OTHER", raising=False)
    assert private_strategy_dirs(str(tmp_path / "cs")) == [target]
    assert "OTHER" not in os.environ  # .env is read, not loaded


def test_environment_overrides_dotenv(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    from_env = _mk(tmp_path / "zz_env")
    _mk(tmp_path / "zz_dotenv")
    (tmp_path / ".env").write_text(f"STRATEGY_PATHS={tmp_path / 'zz_dotenv'}\n")
    monkeypatch.setattr(registry, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv(PRIVATE_DIRS_ENV, from_env)
    assert private_strategy_dirs(str(tmp_path / "cs")) == [from_env]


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


def test_each_skip_warning_is_logged_once_per_process(tmp_path, monkeypatch, caplog):
    """main.py loads the strategies two or three times per run. Each warning
    about a skipped folder or file must still appear once (#588 review)."""
    cs = tmp_path / "cs"
    _mk(cs / "Private_zz_upper")                             # capitalised
    _mk(cs / "private-zz-once")                              # not an identifier
    loaded = _mk(cs / "private_zz_once")
    (cs / "private_zz_once" / "broken.py").write_text("raise RuntimeError('boom')\n")
    _mk(tmp_path / "other" / "private_zz_once")              # name already loaded
    _mk(tmp_path / "ext" / "json")                           # importable elsewhere
    paths = [str(tmp_path / "zz_missing_once"),              # not a directory
             str(tmp_path / "other" / "private_zz_once"), str(tmp_path / "ext" / "json")]
    expected = ["lowercase", "valid Python identifier", "is not a directory",
                "is already loaded from", "already an importable module",
                "skipping private module"]
    alias = tmp_path / "zz_alias_once"
    try:
        alias.symlink_to(loaded, target_is_directory=True)  # the same folder again
        paths.append(str(alias))
        expected.append("same folder")
    except (OSError, NotImplementedError):
        pass  # no symlinks here: the other six warnings are still checked
    monkeypatch.setenv(PRIVATE_DIRS_ENV, os.pathsep.join(paths))
    with caplog.at_level("WARNING"):
        registry._load_private_dirs(str(cs))
        registry._load_private_dirs(str(cs))
    for text in expected:
        assert caplog.text.count(text) == 1, text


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


# Allowed before "#<n>": this repo, placeholders, and prose like "pre-#491".
_SHORT_REF_PREFIXES = {"data-repo", "july-backtester", "repo", "pre-", "post-", "pr", "issue"}


def _foreign_short_refs(text):
    """``<name>#<n>`` references to another repo (#598). ``x.md#..`` is an anchor."""
    return [m.group(0) for m in re.finditer(r"([A-Za-z][A-Za-z0-9_.-]*)#[0-9]+", text)
            if m.group(1).lower() not in _SHORT_REF_PREFIXES
            and not m.group(1).endswith(".md")]


def test_tracked_files_use_no_short_reference_to_another_repo():
    bad = [f"{rel}: {ref}" for rel, text in _tracked_text_files()
           for ref in _foreign_short_refs(text)]
    assert not bad, bad


def test_short_reference_guard_catches_a_made_up_name():
    ref = "zz-fake-private-repo" + "#2"  # split so this file passes the scan
    assert _foreign_short_refs(f"see {ref}.") == [ref]
    assert _foreign_short_refs("pre-#491, repo#3, PR#4 and HISTORY.md#119") == []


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


def test_hide_private_report_names_no_private_strategy_or_folder(tmp_path):
    """End to end: the real script under --hide-private, both discovery routes,
    one loaded and one skipped folder on each. Nothing private may reach
    stdout or stderr (#588 review: names, then skipped-folder paths)."""
    import uuid
    tag = uuid.uuid4().hex[:8]
    cs = os.path.join(ROOT, "custom_strategies")
    prefix_ok = os.path.join(cs, f"private_zz_e2e_{tag}")
    prefix_skip = os.path.join(cs, f"private-zz-skip-{tag}")
    env_ok = tmp_path / f"zz_env_e2e_{tag}"
    env_skip = tmp_path / f"zz-env-skip-{tag}"
    secrets = [f"SECRET_PREFIX_{tag}", f"SECRET_ENV_{tag}"]
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    try:
        for folder, name in ((prefix_ok, secrets[0]), (str(env_ok), secrets[1])):
            os.makedirs(folder)
            with open(os.path.join(folder, "s.py"), "w", encoding="utf-8") as fh:
                fh.write(GOOD.format(name=name))
        os.makedirs(prefix_skip)
        env_skip.mkdir()
        env = dict(os.environ, STRATEGY_PATHS=os.pathsep.join([str(env_ok), str(env_skip)]))
        out = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "entry_trigger_delta.py"),
             "--hide-private", "--corpus", str(corpus)],
            cwd=ROOT, env=env, capture_output=True,
            encoding="utf-8", errors="replace", timeout=600,
        )
    finally:
        import shutil
        for folder in (prefix_ok, prefix_skip):
            shutil.rmtree(folder, ignore_errors=True)
    assert out.returncode == 0, out.stderr[-2000:]
    both = out.stdout + out.stderr
    for leaked in secrets + [tag]:
        assert leaked not in both, f"{leaked!r} leaked under --hide-private"
    assert "private (not named)" in out.stdout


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

    def test_accepts_a_utf8_bom(self, tmp_path):
        cfg = tmp_path / "private_repos.local"
        cfg.write_bytes("\ufeffprivate a.git\n".encode("utf-8"))
        assert private_repos.parse_config(str(cfg)) == [("private", "a.git", None)]

    def test_utf16_file_gets_a_clear_error(self, tmp_path):
        cfg = tmp_path / "private_repos.local"
        cfg.write_bytes("private a.git\n".encode("utf-16"))
        with pytest.raises(ValueError, match="not UTF-8"):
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

    def test_piped_log_labels_git_output_and_names_failures(self, tmp_path, origin):
        """The real script with stdout and stderr in one pipe, as in CI: each
        [folder] label comes before git's output for it, and the last line
        names the folder that failed (#588 review)."""
        root = tmp_path / "zz_root"
        (root / "scripts").mkdir(parents=True)
        (root / "custom_strategies").mkdir()
        shutil.copy(os.path.join(ROOT, "scripts", "private_repos.py"), root / "scripts")
        # URLs relative to cwd (tmp_path), since a space in a path would split the line.
        (root / "private_repos.local").write_text(
            "private_zz_ok origin\nprivate_zz_bad zz_no_such_origin\n")
        out = subprocess.run(
            [sys.executable, str(root / "scripts" / "private_repos.py")], cwd=tmp_path,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=120,
        )
        lines = out.stdout.splitlines()
        assert out.returncode == 1, out.stdout
        ok_label = lines.index("[private_zz_ok] cloning")
        ok_git = next(i for i, ln in enumerate(lines) if "private_zz_ok" in ln and i != ok_label)
        bad_label = lines.index("[private_zz_bad] cloning")
        bad_git = next(i for i, ln in enumerate(lines) if "zz_no_such_origin" in ln)
        assert ok_label < ok_git < bad_label < bad_git, out.stdout
        assert lines[-1] == "failed: private_zz_bad", out.stdout


@pytest.mark.parametrize("loader", [registry.get_rotation_strategies,
                                    registry.get_target_weight_strategies])
def test_portfolio_loaders_scan_extra_folders(tmp_path, monkeypatch, loader):
    extra = tmp_path / "extra_strategies"
    extra.mkdir()
    monkeypatch.setenv(PRIVATE_DIRS_ENV, str(extra))
    calls = []

    def record(directory, private=False):
        calls.append((directory, private))
        return 0

    monkeypatch.setattr(registry, "load_strategies", record)
    loader(str(tmp_path))
    assert (str(extra), True) in calls
