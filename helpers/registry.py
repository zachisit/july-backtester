"""helpers/registry.py

Global strategy registry and @register_strategy decorator for auto-discovery.

A strategy is any module-level function with the signature:

    def my_strategy(df: pd.DataFrame, **kwargs) -> pd.DataFrame:
        ...

The function must add a ``Signal`` column to df before returning it:
  1  = enter / hold long
 -1  = exit / flat
  0  = no change (carry previous signal)

Public API
----------
register_strategy(name, dependencies, params, extra_symbols=None) -> decorator
load_strategies(directory) -> int   (number of modules loaded)
REGISTRY  -> StrategyRegistry       (dict-like view, read-only)
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from typing import Callable

from helpers.extra_symbols import normalize_extra_symbols

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal backing store
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, dict] = {}


class StrategyRegistry:
    """Read-only dict-like view over all registered strategies.

    Each entry has the shape expected by ``main.py::run_single_simulation``::

        {
            "logic"       : Callable[(df, **kwargs) -> df],
            "dependencies": list[str],   # e.g. ["spy", "vix"]
            "params"      : dict,        # static kwargs merged at runtime
        }

    The interface mirrors a plain ``dict`` so that code written against
    ``STRATEGIES: dict`` continues to work unchanged.
    """

    def __getitem__(self, key: str) -> dict:
        return _REGISTRY[key]

    def __len__(self) -> int:
        return len(_REGISTRY)

    def __iter__(self):
        return iter(_REGISTRY)

    def __contains__(self, key: str) -> bool:
        return key in _REGISTRY

    def __repr__(self) -> str:
        return f"StrategyRegistry({list(_REGISTRY.keys())})"

    def items(self):
        return _REGISTRY.items()

    def keys(self):
        return _REGISTRY.keys()

    def values(self):
        return _REGISTRY.values()

    def get(self, key: str, default=None):
        return _REGISTRY.get(key, default)


#: Singleton registry instance — import and use this directly.
REGISTRY: StrategyRegistry = StrategyRegistry()


# ---------------------------------------------------------------------------
# Decorator
# ---------------------------------------------------------------------------

# Strategy kinds. "signal" is the classic per-symbol plugin (returns a Signal
# column); "rotation" is a cross-sectional ranking plugin (see helpers/rotation.py).
SIGNAL = "signal"
ROTATION = "rotation"
# "target_weight" is a fully funded multi-asset basket plugin consumed by
# helpers/target_weight_portfolio.py (issue #487). Never handed to main.py's
# per-symbol pipeline.
TARGET_WEIGHT = "target_weight"


def register_strategy(
    name: str,
    dependencies: list[str] | None = None,
    params: dict | None = None,
    kind: str = SIGNAL,
    regime_gate: Callable | None = None,
    entry_gate: Callable | None = None,
    extra_symbols: dict[str, str] | list[str] | None = None,
) -> Callable:
    """Decorator that registers a strategy function in the global registry.

    The decorated function **must** accept ``(df, **kwargs)`` and return the
    DataFrame with a ``Signal`` column added.

    Injected kwargs
    ---------------
    The engine always injects ``kwargs["symbol"]`` — the ticker string for the
    DataFrame currently being processed (e.g. ``"AAPL"``) — before calling the
    logic function. This lets per-symbol / event-driven strategies (for example
    one keyed on a per-ticker earnings-date table) identify which symbol they
    are evaluating. Strategies that do not need it simply ignore the extra key.

    Parameters
    ----------
    name : str
        Display name shown in terminal reports and CSV output.
    dependencies : list[str], optional
        External dataframes required at runtime, resolved through
        ``CONFIG["comparison_tickers"]`` entries with role ``"dependency"`` /
        ``"both"`` (e.g. ``"spy"``, ``"vix"``). main.py injects these into
        **kwargs as ``<key>_df`` before calling the logic function.
    extra_symbols : dict[str, str] | list[str], optional
        Extra symbols this strategy needs that are NOT in
        ``comparison_tickers`` (issue #569), as ``{key: symbol}`` (e.g.
        ``{"efa": "EFA", "gld": "GLD"}``) or a list of symbols (key derived
        like a comparison-ticker dependency: ``["EFA", "I:VIX"]`` ->
        ``efa``, ``vix``). They are fetched only when this strategy is
        selected for the run, with the same provider / price adjustment /
        date range as ``comparison_tickers``, and injected as ``<key>_df``
        (aligned to the symbol's index) and ``<key>_raw_df`` (the download
        as is, not forward-filled; a new copy per call) into this strategy's
        kwargs only. They are never benchmarks and never added to
        ``CONFIG``. A key may not also appear in ``dependencies``. Validated
        at registration.
    params : dict, optional
        Static parameters stored alongside the strategy.  main.py merges
        these into **kwargs before calling the logic function so the function
        can access them via ``kwargs["key"]``.
    kind : str, optional
        ``"signal"`` (default) for the classic per-symbol plugin, or
        ``"rotation"`` for a cross-sectional ranking plugin consumed by
        :mod:`helpers.rotation`. The default keeps every existing plugin a
        signal strategy with no change. Prefer the :func:`register_rotation`
        sibling decorator for rotation plugins.
    regime_gate : Callable, optional
        Rotation-only. ``regime_gate(data, rebalance_date) -> bool`` — when it
        returns ``False`` the rotation liquidates to cash for that rebalance.
        Ignored for signal strategies.
    entry_gate : Callable, optional
        Rotation-only. ``entry_gate(data, rebalance_date) -> bool`` — when it
        returns ``False`` the rotation keeps its holdings but opens no new
        positions (and tops up none) for that rebalance; sells still run. See
        :func:`helpers.rotation.run_rotation`. Ignored for signal strategies.

    Examples
    --------
    ::

        from helpers.registry import register_strategy
        from helpers.timeframe_utils import get_bars_for_period
        from helpers.indicators import sma_crossover_logic
        from config import CONFIG

        _TF  = CONFIG.get("timeframe", "D")
        _MUL = CONFIG.get("timeframe_multiplier", 1)

        @register_strategy(
            name="SMA Crossover (20d/50d)",
            dependencies=[],
            params={
                "fast": get_bars_for_period("20d", _TF, _MUL),
                "slow": get_bars_for_period("50d", _TF, _MUL),
            },
        )
        def sma_crossover_20_50(df, **kwargs):
            return sma_crossover_logic(df, fast=kwargs["fast"], slow=kwargs["slow"])
    """
    if dependencies is None:
        dependencies = []
    if params is None:
        params = {}
    # Validated now so a bad declaration fails at import, not mid-run.
    extras = normalize_extra_symbols(extra_symbols, dependencies, name)

    def decorator(fn: Callable) -> Callable:
        _REGISTRY[name] = {
            "logic":         fn,
            "dependencies":  list(dependencies),
            "params":        dict(params),
            "kind":          kind,
            "regime_gate":   regime_gate,
            "entry_gate":    entry_gate,
            "extra_symbols": dict(extras),
        }
        return fn

    return decorator


def register_rotation(
    name: str,
    dependencies: list[str] | None = None,
    params: dict | None = None,
    regime_gate: Callable | None = None,
    entry_gate: Callable | None = None,
    extra_symbols: dict[str, str] | list[str] | None = None,
) -> Callable:
    """Register a cross-sectional **rotation** ranking plugin (issue #294).

    The decorated function is a *ranking* function, not a per-symbol signal
    function::

        rank_fn(data: dict[str, pd.DataFrame], rebalance_date, **params) -> ranking

    where ``ranking`` is an ordered list of symbols (best first) or a
    ``{symbol: score}`` dict / Series. The framework (``helpers/rotation.py``)
    owns top-N selection, weighting, rebalance / trim / add mechanics, sizing and
    all cost / accounting — the plugin supplies only the alpha.

    This is thin sugar over :func:`register_strategy` with ``kind="rotation"``.

    ``extra_symbols`` (issue #569) has the :func:`register_strategy` format.
    :func:`helpers.rotation.run_rotation_from_config` fetches them and passes
    each to the ranking function as the keyword ``<key>_df`` (the full
    fetched frame, not aligned: slice it to ``rebalance_date`` like ``data``).

    Examples
    --------
    ::

        from helpers.registry import register_rotation

        @register_rotation(name="Momentum Rotation (90d)", params={"lookback": 90})
        def momentum_rank(data, rebalance_date, lookback=90, **kwargs):
            scores = {}
            for sym, df in data.items():
                window = df.loc[:rebalance_date]
                if len(window) > lookback:
                    scores[sym] = window["Close"].iloc[-1] / window["Close"].iloc[-lookback] - 1
            return scores
    """
    return register_strategy(
        name=name,
        dependencies=dependencies,
        params=params,
        kind=ROTATION,
        regime_gate=regime_gate,
        entry_gate=entry_gate,
        extra_symbols=extra_symbols,
    )


# ---------------------------------------------------------------------------
# Auto-discovery loader
# ---------------------------------------------------------------------------

# Private strategy folders are found by convention, never by name, so the
# public repo carries no record of anyone's private repos:
#   * every directory directly under ``custom_strategies/`` whose name starts
#     with ``private`` (``private``, ``private2``, ``private_bonds`` ...), and
#   * every directory listed in ``STRATEGY_PATHS`` (environment, or ``.env``;
#     ``os.pathsep``-separated; relative entries resolve against the repo
#     root), for folders that live elsewhere.
# ``custom_strategies/private*`` is git-ignored: clone any private repo there.
# Import failures in these folders are logged and skipped rather than raised.
# Guide: docs/external_strategies.md.
PRIVATE_DIR_PREFIX = "private"
PRIVATE_DIRS_ENV = "STRATEGY_PATHS"

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _strategy_paths_setting() -> str:
    """Return the raw ``STRATEGY_PATHS`` value from the environment or ``.env``.

    The process environment wins. ``.env`` is read without loading it into
    ``os.environ`` (no side effects on other settings), and only if
    python-dotenv is installed.
    """
    raw = os.environ.get(PRIVATE_DIRS_ENV)
    if raw is not None:
        return raw
    env_file = os.path.join(_REPO_ROOT, ".env")
    if not os.path.isfile(env_file):
        return ""
    try:
        from dotenv import dotenv_values  # noqa: PLC0415
    except ImportError:
        return ""
    return dotenv_values(env_file).get(PRIVATE_DIRS_ENV) or ""


# main.py loads the strategies two or three times per run, and each load runs
# discovery again, so each warning about a skipped folder or file is logged
# only the first time in a process (#588 review).
_warned: set[str] = set()


def _warn_once(msg: str, *args) -> None:
    text = msg % args
    if text in _warned:
        return
    _warned.add(text)
    logger.warning(msg, *args)


def private_strategy_dirs(directory: str = "custom_strategies") -> list[str]:
    """Return the absolute paths of every private strategy folder to load.

    Folder names must be valid Python identifiers, because each folder is
    imported as a package (``<folder>.<module>``) in worker processes. A folder
    is skipped with a warning when its name isn't one, when it is the same
    folder as one already found (e.g. through a symlink), when another folder
    with the same name was already found, or when its name is already taken by
    an importable module or package elsewhere (``helpers``, ``json``, ...):
    worker processes would import that one instead.
    """
    found: list[str] = []
    directory = os.path.abspath(directory)
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            if not os.path.isdir(path):
                continue
            if name.startswith(PRIVATE_DIR_PREFIX):
                found.append(path)
            elif name.lower().startswith(PRIVATE_DIR_PREFIX):
                # Git-ignored on a case-insensitive filesystem, but not loaded.
                _warn_once(
                    "Strategy folder %s is not loaded: only folders whose names "
                    "start with lowercase %r are. Rename it.", path, PRIVATE_DIR_PREFIX,
                )
    for raw in _strategy_paths_setting().split(os.pathsep):
        raw = raw.strip()
        if not raw:
            continue
        path = os.path.expanduser(raw)
        if not os.path.isabs(path):
            path = os.path.join(_REPO_ROOT, path)
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            _warn_once("%s: %s is not a directory; skipping it.", PRIVATE_DIRS_ENV, path)
            continue
        if path not in found:
            found.append(path)

    usable: list[str] = []
    seen_names: dict[str, str] = {}
    seen_real: dict[str, str] = {}
    for path in found:
        name = os.path.basename(path)
        real = os.path.realpath(path)
        if real in seen_real:
            _warn_once(
                "Skipping private strategy folder %s: it is the same folder as "
                "%s, which is already loaded.", path, seen_real[real],
            )
            continue
        if not name.isidentifier():
            _warn_once(
                "Skipping private strategy folder %s: its name must be a valid "
                "Python identifier (letters, digits, underscores).", path,
            )
            continue
        if name in seen_names:
            _warn_once(
                "Skipping private strategy folder %s: another private folder "
                "named %r is already loaded from %s.", path, name, seen_names[name],
            )
            continue
        shadowed = _importable_elsewhere(name, real)
        if shadowed:
            _warn_once(
                "Skipping private strategy folder %s: the name %r is already an "
                "importable module at %s. Rename the folder.", path, name, shadowed,
            )
            continue
        seen_names[name] = path
        seen_real[real] = path
        usable.append(path)
    return usable


def _importable_elsewhere(name: str, real_path: str) -> str | None:
    """Return where *name* already imports from, if that isn't *real_path*.

    A private folder is imported as the top-level package *name*. If that name
    already resolves to something else (a public package such as ``helpers``,
    a stdlib module, an installed library), the folder's modules would load in
    this process but not in worker processes, or would shadow the other one.
    """
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    locations = list(spec.submodule_search_locations or [])
    if any(os.path.realpath(loc) == real_path for loc in locations):
        return None
    return spec.origin or (locations[0] if locations else "<built-in>")


def _load_private_dirs(directory: str) -> None:
    """Load every private strategy folder discovered for *directory*."""
    for private_dir in private_strategy_dirs(directory):
        load_strategies(private_dir, private=True)


def _load_all(directory: str) -> None:
    """Load *directory*, then every private strategy folder found for it.

    The one entry point for the signal, rotation and target-weight loaders,
    so the three cannot drift apart.
    """
    load_strategies(directory)
    _load_private_dirs(directory)


def load_strategies(directory: str, private: bool = False) -> int:
    """Dynamically import every ``*.py`` file in *directory*.

    Importing each module triggers the ``@register_strategy`` decorators it
    contains, which populate :data:`REGISTRY`.  Files whose names start with
    ``_`` (e.g. ``__init__.py``) are skipped.

    The function is idempotent: modules already present in ``sys.modules``
    are counted but not re-executed.

    Parameters
    ----------
    directory : str
        Path to the folder containing strategy modules.  May be absolute or
        relative to the current working directory.
    private : bool
        ``True`` for a private strategy folder: a module that fails to import
        is logged and skipped instead of raising.

    Returns
    -------
    int
        Number of modules loaded (including previously-cached ones).

    Raises
    ------
    ImportError
        If a module file exists but raises an exception when executed.
    """
    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        return 0

    # Ensure the *parent* directory is on sys.path so that
    #   ``import <pkg_name>.<module>`` resolves correctly in worker processes.
    # A private folder's parent can be any directory (STRATEGY_PATHS),
    # so it goes at the END of sys.path: its sibling folders must never take
    # precedence over real packages.
    parent = os.path.dirname(directory)
    if parent not in sys.path:
        if private:
            sys.path.append(parent)
        else:
            sys.path.insert(0, parent)

    pkg_name = os.path.basename(directory)
    loaded = 0

    for filename in sorted(os.listdir(directory)):
        if not filename.endswith(".py") or filename.startswith("_"):
            continue

        module_name = f"{pkg_name}.{filename[:-3]}"  # e.g. custom_strategies.sma_crossovers

        # Already imported — count it, don't re-execute.
        if module_name in sys.modules:
            loaded += 1
            continue

        module_path = os.path.join(directory, filename)
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            continue

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            _is_private = private or os.path.basename(directory).startswith(
                PRIVATE_DIR_PREFIX
            )
            if _is_private:
                _warn_once(
                    "load_strategies: skipping private module '%s': %s — "
                    "check that your private strategy clone is up to date "
                    "(see docs/external_strategies.md).",
                    module_path, exc,
                )
            else:
                raise ImportError(
                    f"load_strategies: failed to import '{module_path}': {exc}"
                ) from exc

        loaded += 1

    return loaded


def get_active_strategies(directory: str = "custom_strategies") -> dict:
    """Return the active strategies as a plain ``{name: config}`` dict.

    Calls :func:`load_strategies` on *directory* first so that any plugin
    files not yet imported are discovered and their ``@register_strategy``
    decorators fire.  Subsequent calls are fast because modules already in
    ``sys.modules`` are skipped by :func:`load_strategies`.

    **Private strategies**: every private strategy folder found by
    :func:`private_strategy_dirs` (``custom_strategies/private*/`` plus any in
    ``STRATEGY_PATHS``) is also scanned automatically.
    This allows interns to keep proprietary strategies in a separate private repo.

    The returned set is then filtered by ``CONFIG["strategies"]``:

    * ``"all"`` (or ``None``) — returns every registered strategy.
    * A list of strings — returns only the named strategies.  Any name not
      found in the registry is logged as a ``WARNING`` and skipped; a typo
      will not cause a crash.

    Parameters
    ----------
    directory : str
        Plugin directory to scan.  Defaults to ``"custom_strategies"``
        relative to the current working directory.

    Returns
    -------
    dict
        Filtered copy of the registry: ``{strategy_name: config_dict}``.
        Each value has the shape ``{"logic": callable, "dependencies": list,
        "params": dict}`` — identical to the old ``STRATEGIES`` dict format.
    """
    # Load the bundled strategies, then every private strategy folder.
    _load_all(directory)

    # Signal-kind only: the legacy per-symbol pipeline (main.py) must never be
    # handed a rotation plugin (different call signature). Rotation plugins are
    # accessed via get_rotation_strategies(). Entries default to kind="signal",
    # so every pre-#294 plugin is included exactly as before.
    signal_registry = {
        n: e for n, e in _REGISTRY.items() if e.get("kind", SIGNAL) == SIGNAL
    }

    # Lazy import avoids a circular dependency at module load time
    # (config.py does not import from helpers/).
    from config import CONFIG  # noqa: PLC0415
    selection = CONFIG.get("strategies", "all")

    if selection == "all" or selection is None:
        return dict(signal_registry)

    # --- Filtered mode ---
    if not isinstance(selection, list):
        logger.warning(
            "[WARNING] CONFIG['strategies'] must be 'all' or a list of names. "
            "Got %r — falling back to 'all'.",
            selection,
        )
        return dict(signal_registry)

    result = {}
    for name in selection:
        if name in signal_registry:
            result[name] = signal_registry[name]
        else:
            logger.warning(
                "[WARNING] Strategy '%s' requested in config but no matching "
                "plugin was found. Check the name matches the @register_strategy "
                "decorator exactly (case-sensitive).",
                name,
            )
    return result


def get_rotation_strategies(directory: str = "custom_strategies") -> dict:
    """Return the registered **rotation** plugins as ``{name: config_dict}``.

    Mirrors :func:`get_active_strategies` (loads *directory* + a ``private/``
    folders) but returns only ``kind == "rotation"`` entries. Each
    value has the shape ``{"logic": rank_fn, "dependencies": list, "params":
    dict, "kind": "rotation", "regime_gate": callable | None,
    "entry_gate": callable | None}``.

    Not filtered by ``CONFIG["strategies"]`` — rotation selection is driven by
    ``CONFIG["rotation"]["rank_strategy"]`` instead.
    """
    _load_all(directory)

    return {
        n: e for n, e in _REGISTRY.items() if e.get("kind", SIGNAL) == ROTATION
    }


def register_target_weight(
    name: str,
    symbols: list[str],
    cash_symbol: str,
    signal_symbols: dict[str, str] | None = None,
    exposure: dict[str, float] | None = None,
    cost_bps: dict[str, float] | None = None,
    band: float = 0.02,
    params: dict | None = None,
    portfolio_name: str | None = None,
    report_periods: dict | None = None,
    description: str = "",
    valid_from: tuple[str, str] | None = None,
    extra_symbols: dict[str, str] | list[str] | None = None,
) -> Callable:
    """Register a fully funded **target-weight** portfolio plugin (issue #487).

    The decorated function decides portfolio weights from completed sessions::

        weights_fn(data: dict[str, pd.DataFrame], **params) -> pd.DataFrame

    ``data`` holds the full fetched history (warm-up included) of every product
    in ``symbols`` + ``cash_symbol`` keyed by ticker, and of every
    ``signal_symbols`` entry keyed by its *role* (e.g. ``"spy"``, ``"vix"``).
    The return value is indexed by session date; row ``t`` holds the target
    weight of each risk product (one column per ``symbols`` entry, ``>= 0``,
    summing to ``<= 1``) decided at the close of ``t``. The engine executes it
    at the next open; the cash sleeve takes ``1 - sum(weights)``. With
    ``portfolio_allow_short=True`` weights may be negative (shorts in a margin
    account; long weights still sum to ``<= 1``, the sleeve takes
    ``1 - sum(long weights)``); see ``docs/TARGET_WEIGHT_PORTFOLIOS.md``. Extra
    columns (e.g. the signal's inputs and state) are kept as diagnostics and
    shown in the report.

    Parameters
    ----------
    symbols : risk products in purchase-priority order (e.g. ``["VIXY", "SVXY"]``)
    cash_symbol : idle-cash product (e.g. ``"SGOV"``)
    signal_symbols : ``{role: ticker}`` inputs that are not traded
    exposure : signed underlying exposure per unit value, used for the band
    cost_bps : default per-symbol cost in bps of traded notional
    band : rebalance tolerance (0.02 = 2 percentage points)
    portfolio_name : label for run folders/reports (default: joined tickers)
    report_periods : ``{label: (start, end_or_None)}`` sub-periods to report
    valid_from : ``(date, reason)``; the runner refuses a ``start_date`` before
        *date* (e.g. a product whose leverage, and so its ``exposure``
        coefficient, changed on that date)
    extra_symbols : same format as :func:`register_strategy` (issue #569).
        For a target-weight plugin these are simply extra non-traded inputs,
        merged into ``signal_symbols`` (``data[key]``), which is already a
        per-strategy fetch. A key that is also a ``signal_symbols`` role with a
        different ticker is refused.
    """
    signal_symbols = dict(signal_symbols or {})
    extras = normalize_extra_symbols(extra_symbols, name=name)
    for key, sym in extras.items():
        if key in signal_symbols and signal_symbols[key] != sym:
            raise ValueError(
                f"extra_symbols key {key!r} -> {sym!r} conflicts with signal_symbols "
                f"{key!r} -> {signal_symbols[key]!r} (strategy {name!r})")
        signal_symbols[key] = sym

    def decorator(fn: Callable) -> Callable:
        _REGISTRY[name] = {
            "logic":          fn,
            "dependencies":   [],
            "params":         dict(params or {}),
            "kind":           TARGET_WEIGHT,
            "regime_gate":    None,
            "symbols":        list(symbols),
            "cash_symbol":    cash_symbol,
            "signal_symbols": dict(signal_symbols),
            "extra_symbols":  dict(extras),   # also in signal_symbols; kept for the run record
            "exposure":       None if exposure is None else dict(exposure),
            "cost_bps":       dict(cost_bps or {}),
            "band":           float(band),
            "portfolio_name": portfolio_name or "-".join(list(symbols) + [cash_symbol]),
            "report_periods": dict(report_periods or {}),
            "description":    description,
            "name":           name,
            "valid_from":     None if valid_from is None else (str(valid_from[0]), str(valid_from[1])),
        }
        return fn

    return decorator


def get_target_weight_strategies(directory: str = "custom_strategies") -> dict:
    """Return the registered **target-weight** plugins as ``{name: entry}``.

    Loads *directory* (and every private strategy folder) like
    :func:`get_active_strategies`, but returns only ``kind == "target_weight"``
    entries. Selection is by ``CONFIG["portfolio_strategy"]``, not
    ``CONFIG["strategies"]``.
    """
    _load_all(directory)
    return {
        n: e for n, e in _REGISTRY.items() if e.get("kind", SIGNAL) == TARGET_WEIGHT
    }
