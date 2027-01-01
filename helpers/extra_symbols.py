"""helpers/extra_symbols.py

Per-strategy extra symbols (issue #569).

A plugin declares the extra symbols it needs as inputs, for example a few ETFs
used as regime or relative-strength inputs::

    @register_strategy(
        name="My Strategy",
        extra_symbols={"efa": "EFA", "gld": "GLD"},   # key -> symbol
    )
    def my_strategy(df, **kwargs):
        efa = kwargs["efa_df"]   # aligned to df.index, like spy_df
        ...

The engine fetches them only when a strategy that declares them is selected
for the run, with the same provider, price adjustment and date range
(warm-up included) as the ``comparison_tickers`` dependencies, and injects
them into **that strategy's** kwargs only, as ``<key>_df`` and as
``<key>_raw_df`` (the download as is, not aligned or forward-filled; a new
copy per call). They are not benchmarks: no buy-and-hold column, no effect on
the run's data period, and they never touch ``CONFIG["comparison_tickers"]``.

String ``dependencies=[...]`` are unchanged: they still resolve through
``comparison_tickers`` entries with role ``"dependency"`` / ``"both"``.

Public API
----------
dependency_key(symbol) -> str
normalize_extra_symbols(extra_symbols, dependencies=None, name="") -> dict
collect_extra_symbol_requests(strategies) -> dict
fetch_spelling(symbol, provider) -> str
warmup_fetch_start(start_date, config) -> str
fetch_extra_symbols(requests, config, fetcher) -> (dfs, failed)
failed_fetch_warning(symbol, requests) -> str
snapshot_record(requests, dfs=None, failed=None, config=None) -> dict
"""

from __future__ import annotations

from typing import Callable, Iterable

import pandas as pd

#: Key under which the snapshot records the run's extra symbols.
SNAPSHOT_KEY = "_strategy_extra_symbols"


def dependency_key(symbol: str) -> str:
    """Default injection key for *symbol*: lowercase, index prefix stripped.

    Same rule as ``comparison_tickers`` dependency keys:
    ``I:VIX`` / ``^VIX`` / ``$VIX`` -> ``"vix"``, ``SPY`` -> ``"spy"``.
    """
    s = str(symbol)
    if s.upper().startswith("I:"):
        return s[2:].lower()
    if s.startswith("^") or s.startswith("$"):
        return s[1:].lower()
    return s.lower()


def normalize_extra_symbols(extra_symbols, dependencies: Iterable[str] | None = None,
                            name: str = "") -> dict[str, str]:
    """Validate a decorator's ``extra_symbols`` and return ``{key: symbol}``.

    Accepts ``None``, a ``{key: symbol}`` dict, or a list/tuple of symbols
    (each key derived with :func:`dependency_key`). Keys become the kwarg
    ``<key>_df``, so each must be a valid Python identifier. A key that is
    also a string dependency is refused: the two would both write ``<key>_df``.

    Raises
    ------
    ValueError / TypeError
        At registration time, so a bad declaration fails at import, not mid-run.
    """
    where = f" (strategy {name!r})" if name else ""
    if extra_symbols is None:
        return {}
    if isinstance(extra_symbols, str):
        raise TypeError(f"extra_symbols must be a dict or a list of symbols, not a string{where}")
    if isinstance(extra_symbols, dict):
        pairs = list(extra_symbols.items())
    elif isinstance(extra_symbols, (list, tuple)):
        pairs = []
        for sym in extra_symbols:
            if not isinstance(sym, str) or not sym.strip():
                raise ValueError(f"extra_symbols entries must be non-empty strings, got {sym!r}{where}")
            pairs.append((dependency_key(sym.strip()), sym))
    else:
        raise TypeError(f"extra_symbols must be a dict or a list of symbols, "
                        f"got {type(extra_symbols).__name__}{where}")

    out: dict[str, str] = {}
    for key, sym in pairs:
        if not isinstance(key, str) or not key.isidentifier():
            raise ValueError(f"extra_symbols key {key!r} must be a valid Python identifier "
                             f"(it is injected as '<key>_df'){where}")
        if not isinstance(sym, str) or not sym.strip():
            raise ValueError(f"extra_symbols[{key!r}] must be a non-empty symbol string, "
                             f"got {sym!r}{where}")
        if key in out:
            raise ValueError(f"extra_symbols key {key!r} is declared twice{where}")
        out[key] = sym.strip()

    clash = sorted(set(out) & set(dependencies or ()))
    if clash:
        raise ValueError(f"extra_symbols key(s) {clash} are also listed in dependencies; "
                         f"both would inject '<key>_df'. Use one or the other{where}")
    return out


def collect_extra_symbol_requests(strategies: dict) -> dict[str, dict[str, str]]:
    """``{strategy name: {key: symbol}}`` for the strategies that declare any.

    *strategies* is the ``{name: entry}`` dict of the strategies selected for
    this run (e.g. :func:`helpers.registry.get_active_strategies`). Strategies
    not selected are never passed in, so their symbols are never fetched.
    """
    out = {}
    for name, entry in (strategies or {}).items():
        extras = entry.get("extra_symbols") or {}
        if extras:
            out[name] = dict(extras)
    return out


def _is_provider_refusal(exc: BaseException, provider: str) -> bool:
    """A Databento refusal the user must fix, which must not be swallowed as a failed symbol."""
    if str(provider).lower() != "databento":
        return False
    from services.databento_service import DatabentoRefusal
    return isinstance(exc, DatabentoRefusal)


def fetch_spelling(symbol: str, provider: str) -> str:
    """The spelling passed to the fetcher for a comparison / dependency / extra symbol.

    Parquet gets the symbol UNCHANGED (#521, PR #522 review). The parquet
    reader resolves index prefixes itself (``I:VIX`` -> ``I_VIX`` -> ``$VIX``,
    and bare only when ``parquet_bare_index_files`` is set). Pre-normalising
    here stripped ``I:`` and handed it a bare ``VIX``, which it then took as a
    plain ticker: VIX the stock, not the index. Every other provider keeps
    the provider spelling it always got.
    """
    from helpers.ticker_normalizer import normalize_ticker
    if str(provider).lower() == "parquet":
        return symbol
    return normalize_ticker(symbol, provider)


def warmup_fetch_start(start_date, config) -> str:
    """Fetch start with warm-up: ``start_date - pit_warmup_days`` (#433).

    Indicators need history before ``start_date``; the simulation, benchmarks and
    WFA dates all stay anchored to ``start_date``. ``pit_warmup_days`` of 0/None
    disables warm-up (fetch from ``start_date``).
    """
    days = config.get("pit_warmup_days") or 0
    if days <= 0:
        return start_date
    return (pd.Timestamp(start_date) - pd.Timedelta(days=int(days))).strftime("%Y-%m-%d")


def fetch_extra_symbols(requests: dict, config: dict, fetcher: Callable,
                        already_fetched: dict | None = None) -> tuple[dict, list]:
    """Fetch every unique symbol in *requests* once.

    Uses the same call shape as the ``comparison_tickers`` dependency fetch:
    ``fetcher(fetch_spelling(symbol), warmup_fetch_start(start), end, config)``,
    so provider, price adjustment and date range match exactly.

    ``already_fetched`` (``{symbol: df}``) is reused when a symbol was already
    fetched *with warm-up* (a ``comparison_tickers`` dependency), so the same
    series is not downloaded twice.

    Returns ``(dfs, failed)``: ``{symbol: DataFrame}`` and a sorted list of
    symbols that returned no data (or raised), or no bar on or after
    ``start_date``: warm-up bars alone would be forward-filled over the window.
    """
    symbols = sorted({s for extras in requests.values() for s in extras.values()})
    provider = config.get("data_provider", "polygon")
    start = warmup_fetch_start(config["start_date"], config)
    first_day = pd.Timestamp(config["start_date"]).date()
    dfs, failed = {}, []
    for sym in symbols:
        if already_fetched and sym in already_fetched:
            df = already_fetched[sym]
        else:
            try:
                df = fetcher(fetch_spelling(sym, provider), start, config.get("end_date"), config)
            except Exception as exc:  # a broken symbol must not abort the run; reported as failed
                if _is_provider_refusal(exc, provider):
                    raise  # cost cap / price basis / symbol spec: the user must fix it (#609)
                df = None
        if df is not None and not df.empty and df.index.max().date() >= first_day:
            dfs[sym] = df
        else:
            failed.append(sym)
    return dfs, failed


def failed_fetch_warning(symbol: str, requests: dict) -> str:
    """Warning for a failed extra-symbol fetch, naming the strategies it skips."""
    users = [(name, key) for name, extras in requests.items()
             for key, sym in extras.items() if sym == symbol]
    who = ", ".join(f"'{n}' ({k}_df)" for n, k in users)
    return (
        f"  -> Extra symbol '{symbol}' could not be fetched, or has no bar on or after start_date. "
        f"It is declared via extra_symbols by "
        f"{who}. Those strategies are SKIPPED for every symbol (zero trades) rather than run "
        "without their input — check for a silently-empty result before concluding the "
        "strategy has no edge."
    )


def snapshot_record(requests: dict, dfs: dict | None = None, failed: list | None = None,
                    config: dict | None = None) -> dict:
    """The ``config_snapshot.json`` record of the run's extra symbols.

    ``requested`` is always present. ``fetched`` / ``failed`` are added once
    the fetch has run, so the output folder alone says which series the
    strategies saw.
    """
    rec: dict = {"requested": {n: dict(e) for n, e in requests.items()}}
    if config is not None:
        rec["fetch"] = {
            "provider": config.get("data_provider"),
            "price_adjustment": config.get("price_adjustment"),
            "start": warmup_fetch_start(config["start_date"], config) if config.get("start_date") else None,
            "end": config.get("end_date"),
        }
    if dfs is not None:
        rec["fetched"] = {
            sym: {"rows": int(len(df)),
                  "first": str(df.index[0]) if len(df) else None,
                  "last": str(df.index[-1]) if len(df) else None}
            for sym, df in sorted(dfs.items())
        }
    if failed is not None:
        rec["failed"] = sorted(failed)
    return rec
