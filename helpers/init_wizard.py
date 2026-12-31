# helpers/init_wizard.py
"""
Interactive first-run setup wizard (python main.py --init).

Guides the user through:
  Step 1 — Data provider + optional Polygon API key
  Step 2 — Capital & backtest dates
  Step 3 — What to test (single symbol / portfolio)
  Step 4 — Write config_starter.py (and optionally .env)

Design constraints
------------------
- stdlib only: sys, os, pathlib, textwrap, datetime — no pip installs.
- No network calls.
- Nothing written to disk without explicit user confirmation.
- Will not overwrite an existing config.py.
"""

from __future__ import annotations

import os
import ast as _ast
import re
import sys
import textwrap
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Colour / formatting helpers
# ---------------------------------------------------------------------------

# Disable ANSI on Windows cmd / non-TTY environments.
_USE_COLOR: bool = sys.stdout.isatty() and os.name != "nt"


def _ansi(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def bold(text: str) -> str:
    return _ansi("1", text)


def green(text: str) -> str:
    return _ansi("32", text)


def yellow(text: str) -> str:
    return _ansi("33", text)


def cyan(text: str) -> str:
    return _ansi("36", text)


def red(text: str) -> str:
    return _ansi("31", text)


# ---------------------------------------------------------------------------
# Low-level prompt helpers
# ---------------------------------------------------------------------------

def _section(title: str) -> None:
    """Print a bold section separator."""
    width = 60
    print()
    print(bold("=" * width))
    print(bold(f"  {title}"))
    print(bold("=" * width))


def _ask(prompt: str, choices: list[str] | None = None, default: str = "") -> str:
    """
    Prompt the user for input, validate against *choices* if supplied.

    Returns the stripped answer (or *default* on empty Enter). Only an answer
    checked against *choices* is lower-cased; free text such as a portfolio
    name is returned as typed.
    Exits cleanly on Ctrl-C / EOF.
    """
    choice_hint = f"[{'/'.join(choices)}]" if choices else ""
    default_hint = f" (default: {default})" if default else ""
    full_prompt = f"  {prompt} {choice_hint}{default_hint}: "

    while True:
        try:
            raw = input(full_prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)

        answer = raw or default

        if choices:
            answer = answer.lower()
            if answer not in [c.lower() for c in choices]:
                print(red(f"  Please enter one of: {', '.join(choices)}"))
                continue

        return answer


def _confirm(prompt: str) -> bool:
    """Prompt for y/n. Returns True for 'y'."""
    return _ask(prompt, choices=["y", "n"], default="y") == "y"


# ---------------------------------------------------------------------------
# Config builder
# ---------------------------------------------------------------------------

# Providers whose API key the wizard offers to write to .env.
PROVIDER_API_KEYS = {
    # provider: (env var, name in the explanation, name in the input prompt)
    "polygon": ("POLYGON_API_KEY", "Polygon.io", "Polygon"),
    "databento": ("DATABENTO_API_KEY", "Databento", "Databento"),
}

# Databento's official consolidated daily equity bars (EQUS.SUMMARY) begin here;
# earlier start dates are clamped by the provider (#609).
DATABENTO_DAILY_START = "2024-07-02"


# config.py's shipped default; restored when a user switches away from Databento.
DEFAULT_PIT_WARMUP_DAYS = 400


def _comparison_tickers_block(provider: str) -> str:
    """comparison_tickers for a generated config (main.py requires the key).

    Databento serves no index data, so its config leaves out I:VIX / I:TNX:
    they would only log warnings and skip VIX-filtered strategies.
    """
    rows = ['        {"symbol": "SPY", "role": "both"},',
            '        {"symbol": "QQQ", "role": "benchmark"},']
    if provider != "databento":
        rows += ['        {"symbol": "I:VIX", "role": "dependency"},',
                 '        {"symbol": "I:TNX", "role": "dependency"},']
    return '    "comparison_tickers": [\n' + "\n".join(rows) + '\n    ],\n'


_INDEX_ENTRY_RE = re.compile(
    r'\{\s*["\']symbol["\']\s*:\s*["\'](?:I:|\$|\^)[^"\']*["\'][^{}]*\}\s*,?[ \t]*(?:#[^\n]*)?')
_DEFAULT_INDEX_SYMBOLS = ("I:VIX", "I:TNX")


def _is_index_symbol(symbol) -> bool:
    return isinstance(symbol, str) and symbol.upper().startswith(("I:", "$", "^"))


def _comparison_list_span(text: str) -> tuple[int, int] | None:
    """(start, end) of the comparison_tickers list's contents, between its own brackets.

    Starts at the list the parsed code actually uses (a commented-out or quoted
    copy of the key earlier in the file can't mislead it), then scans for the
    matching ']' while skipping strings and comments.
    """
    node = _comparison_node(text)
    if node is None or not isinstance(node, _ast.List):
        return None
    line = text.splitlines(keepends=True)[node.lineno - 1]
    col = len(line.encode("utf-8")[:node.col_offset].decode("utf-8", errors="ignore"))
    open_at = sum(len(l) for l in text.splitlines(keepends=True)[:node.lineno - 1]) + col
    if text[open_at:open_at + 1] != "[":
        return None
    depth, i, n = 1, open_at + 1, len(text)
    start = i
    while i < n:
        c = text[i]
        if c == "#":
            nl = text.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return start, i
        i += 1
    return None


def _comparison_node(text: str):
    """The AST node of config's "comparison_tickers" value, or None."""
    try:
        tree = _ast.parse(text)
    except SyntaxError:
        return None
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, _ast.Constant) and key.value == "comparison_tickers":
                    return value
    return None


def _comparison_symbols(text: str) -> list | None:
    """The symbols config["comparison_tickers"] holds, or None if it can't be read."""
    node = _comparison_node(text)
    if node is None:
        return None
    try:
        return [d.get("symbol") for d in _ast.literal_eval(node)]
    except (ValueError, TypeError, AttributeError, SyntaxError):
        return None


def _patch_index_tickers(text: str, provider: str, previous_provider: str) -> tuple[str, str | None]:
    """Drop index tickers when switching to Databento; restore them when leaving it.

    Databento serves no index data, so I:VIX / I:TNX would only log warnings and
    skip the strategies that need them. Returns (text, change description or None).
    The edit is checked by parsing the result: if the list doesn't come out exactly
    as intended (an unusual layout), the text is returned unchanged.
    """
    before = _comparison_symbols(text)
    if before is None:
        return text, None
    if provider == "databento":
        needed = any(_is_index_symbol(s) for s in before)
    else:
        needed = previous_provider == "databento" and any(s not in before for s in _DEFAULT_INDEX_SYMBOLS)
    manual = ("comparison_tickers NOT changed (unusual layout): "
              + ("remove the I:VIX / I:TNX entries by hand" if provider == "databento"
                 else "add I:VIX / I:TNX back by hand"))
    span = _comparison_list_span(text)
    if span is None:
        return text, (manual if needed else None)
    start, end = span
    body = text[start:end]
    if provider == "databento":
        expected = [s for s in before if not _is_index_symbol(s)]
        if expected == before:
            return text, None
        new_body = _INDEX_ENTRY_RE.sub("", body)
        new_body = re.sub(r"\n[ \t]*(?=\n)", "", new_body)  # drop lines left empty
        change = "comparison_tickers → index tickers removed (Databento serves no index data)"
    elif previous_provider == "databento":
        missing = [s for s in _DEFAULT_INDEX_SYMBOLS if s not in before]
        if not missing:
            return text, None
        expected = missing + before
        # Right after '[': each inserted entry ends with its own comma, so this is
        # valid whatever follows (a comment, a comma-less last entry, a one-line list).
        new_body = "".join(f'\n        {{"symbol": "{s}", "role": "dependency"}},' for s in missing) + body
        change = f"comparison_tickers → {' / '.join(missing)} restored (after leaving Databento)"
    else:
        return text, None
    new_text = text[:start] + new_body + text[end:]
    if _comparison_symbols(new_text) != expected:
        return text, manual
    return new_text, change


def _price_adjustment_for(provider: str) -> str:
    """Databento serves unadjusted bars only; main.py refuses anything else."""
    return "none" if provider == "databento" else "total_return"


def _warmup_line(provider: str) -> str:
    """Databento has no daily stock bars before its dataset start: skip warm-up."""
    if provider != "databento":
        return ""
    return ('    # No Databento daily bars exist before the start date, so no warm-up fetch.\n'
            '    "pit_warmup_days": 0,\n')


def _append_env_key(env_path: Path, name: str, value: str) -> bool:
    """Append ``NAME=value`` to *env_path* unless NAME is already set.

    Returns True when written, False when an entry for NAME already exists.
    """
    existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    if any(line.strip().startswith(f"{name}=") for line in existing.splitlines()):
        return False
    with env_path.open("a", encoding="utf-8") as fh:
        if existing and not existing.endswith("\n"):
            fh.write("\n")
        fh.write(f"{name}={value}\n")
    return True


def _build_config(
    provider: str,
    capital: float,
    start: str,
    end_expr: str,
    mode: str,
    symbols_or_portfolio: object,
) -> str:
    """
    Return the full text of config_starter.py.

    Parameters
    ----------
    provider             : one of 'yahoo', 'csv', 'parquet', 'polygon', 'norgate', 'databento'
    capital              : initial capital as a float
    start                : start_date string e.g. '2010-01-01'
    end_expr             : Python expression for end_date, e.g.
                           'datetime.now().strftime("%Y-%m-%d")'
    mode                 : 'single' or 'portfolio'
    symbols_or_portfolio : list[str] for single; dict for portfolio
    """
    # Build symbols / portfolios blocks
    # Use explicit double-quote formatting so ast.parse() can validate
    # the output and tests can assert on '"key": "value"' patterns.
    if mode == "single":
        # Single mode: put the ticker list directly in portfolios under "My Symbols"
        portfolio_dict = {"My Symbols": symbols_or_portfolio}
        portfolios_repr = repr(portfolio_dict)
        portfolios_block = f'"portfolios": {portfolios_repr},'
    else:
        portfolios_repr = repr(symbols_or_portfolio)
        portfolios_block = f'"portfolios": {portfolios_repr},'

    # Polygon-specific notes
    polygon_note = (
        '    # Set POLYGON_API_KEY in your .env file (see .env.example).\n'
        if provider == "polygon"
        else ""
    )
    if provider == "databento":
        polygon_note = (
            '    # Set DATABENTO_API_KEY in your .env file (see .env.example).\n'
            '    # Databento bars are unadjusted, so price_adjustment must be "none";\n'
            f'    # official daily stock bars start {DATABENTO_DAILY_START}. Index tickers\n'
            '    # (I:VIX, I:TNX) are not served. Each request is priced first and\n'
            '    # the run stops before its total exceeds databento_max_cost_usd.\n'
            '    "databento_max_cost_usd": 5.0,\n'
        )

    # Template string starts at column 0 so textwrap.dedent is not needed
    # and ast.parse() always succeeds on the output.
    config_text = (
f'# config_starter.py — generated by python main.py --init\n'
f'# Rename to config.py to activate, or copy sections you need into your existing config.py.\n'
f'\n'
f'from datetime import datetime\n'
f'\n'
f'CONFIG = {{\n'
f'    # ============================================================\n'
f'    # SECTION 1: DATA PROVIDER\n'
f'    # ============================================================\n'
f'    # Options: "polygon", "norgate", "yahoo", "csv", "parquet", "databento"\n'
f'    "data_provider": "{provider}",\n'
f'{polygon_note}'
f'\n'
f'    # --- CSV Data Directory (only used when data_provider = "csv") ---\n'
f'    "csv_data_dir": "csv_data",\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 2: BACKTEST PERIOD & CAPITAL\n'
f'    # ============================================================\n'
f'    "start_date": "{start}",\n'
f'    "end_date": {end_expr},\n'
f'\n'
f'    # --- Initial Capital (USD, no commas) ---\n'
f'    "initial_capital": {capital},\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 3: TIMEFRAME SERIES\n'
f'    # ============================================================\n'
f'    "timeframe": "D",  # Daily\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 4: PRICE ADJUSTMENT & BENCHMARKS\n'
f'    # ============================================================\n'
f'    "price_adjustment": "{_price_adjustment_for(provider)}",\n'
f'    "benchmark_symbol": "SPY",\n'
f'{_comparison_tickers_block(provider)}'
f'{_warmup_line(provider)}'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 5: FILE OUTPUT\n'
f'    # ============================================================\n'
f'    "save_individual_trades": True,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 6: BACKTEST FILTERING SETTINGS\n'
f'    # ============================================================\n'
f'    "mc_score_min_to_show_in_summary": -9999,\n'
f'    "min_pandl_to_show_in_summary": -9999,\n'
f'    "max_acceptable_drawdown": 1.0,\n'
f'    "min_performance_vs_spy": -9999,\n'
f'    "min_performance_vs_qqq": -9999,\n'
f'    "save_only_filtered_trades": False,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 7: PORTFOLIO SETTINGS\n'
f'    # ============================================================\n'
f'    "min_bars_required": 250,\n'
f'    {portfolios_block}\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 8: ALLOCATION, EXECUTION FILTERING\n'
f'    # ============================================================\n'
f'    "allocation_per_trade": 0.10,\n'
f'    "max_pct_adv": 0.05,\n'
f'    "execution_time": "open",\n'
f'    "roc_thresholds": [0.0, 0.5],\n'
f'    "show_qqq_losers": False,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 9: STOP LOSS SETTINGS\n'
f'    # ============================================================\n'
f'    "stop_loss_configs": [\n'
f'        {{"type": "none"}},\n'
f'    ],\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 10: MONTE CARLO SETTINGS\n'
f'    # ============================================================\n'
f'    "min_trades_for_mc": 50,\n'
f'    "num_mc_simulations": 1000,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 11: WALK-FORWARD ANALYSIS (WFA)\n'
f'    # ============================================================\n'
f'    # 0.80 -> first 80% IS, last 20% OOS. Set to None to disable.\n'
f'    "wfa_split_ratio": 0.80,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 12: TRADING COST SETTINGS\n'
f'    # ============================================================\n'
f'    "slippage_pct": 0.0005,\n'
f'    "commission_per_share": 0.002,\n'
f'    "risk_free_rate": 0.05,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 13: STRESS TESTING - PRICE NOISE INJECTION\n'
f'    # ============================================================\n'
f'    # 0.0 = disabled. 0.01 = +-1% uniform noise per bar.\n'
f'    "noise_injection_pct": 0.0,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 14: STRATEGY SELECTION\n'
f'    # ============================================================\n'
f'    # "all" -> run every registered strategy. Or pass a list of names.\n'
f'    "strategies": "all",\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 15: PARAMETER SENSITIVITY SWEEP\n'
f'    # ============================================================\n'
f'    "sensitivity_sweep_enabled": False,\n'
f'    "sensitivity_sweep_pct": 0.20,\n'
f'    "sensitivity_sweep_steps": 2,\n'
f'    "sensitivity_sweep_min_val": 2,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 16: ROLLING METRICS\n'
f'    # ============================================================\n'
f'    "rolling_sharpe_window": 126,\n'
f'\n'
f'    # ============================================================\n'
f'    # SECTION 17: SHORT SELLING\n'
f'    # ============================================================\n'
f'    # Hard-To-Borrow annual rate. 0.0 = disable borrow cost.\n'
f'    "htb_rate_annual": 0.02,\n'
f'}}\n'
    )

    return config_text


# ---------------------------------------------------------------------------
# In-place patcher for existing config.py
# ---------------------------------------------------------------------------

def _patch_end_date(text: str) -> tuple[str, str]:
    """Make ``end_date`` follow today's date. Returns (text, change message or "").

    Only a quoted date or ``None`` is replaced: any other value is an expression
    somebody wrote (usually already "today"), so it is left alone. The value
    needs the ``datetime`` class, so the import is added when it is missing.
    """
    pattern = re.compile(
        r'^(?P<key>[ \t]*"end_date"[ \t]*:[ \t]*)(?P<val>"[^"\n]*"|\'[^\'\n]*\'|None)'
        r'(?P<comma>[ \t]*,?)[^\n]*$', re.MULTILINE)
    if not pattern.search(text):
        return text, ""

    if re.search(r"^from datetime import [^\n]*\bdatetime\b(?! as)", text, re.MULTILINE):
        expr = 'datetime.now().strftime("%Y-%m-%d")'
    elif re.search(r"^import datetime[ \t]*(#[^\n]*)?$", text, re.MULTILINE):
        expr = 'datetime.datetime.now().strftime("%Y-%m-%d")'
    else:
        expr = 'datetime.now().strftime("%Y-%m-%d")'
        text, n = re.subn(r"^(?=CONFIG\b[^\n=]*=)", "from datetime import datetime\n\n",
                          text, count=1, flags=re.MULTILINE)
        if not n:
            return text, "end_date NOT changed (set it to today's date by hand)"

    text = pattern.sub(lambda m: f"{m['key']}{expr}{m['comma']}", text)
    return text, "end_date → today (follows the date of each run)"


def _patch_existing_config(
    config_path: Path,
    provider: str,
    capital: float,
    start: str,
    mode: str,
    symbols_or_portfolio: object,
) -> tuple[str, list[str]]:
    """
    Patch only the wizard-collected keys in an existing config.py.

    Returns (patched_text, list_of_human_readable_changes).
    Keys not matched in the file are silently skipped so that exotic
    formatting or commented-out blocks never cause a crash.
    """
    text = config_path.read_text(encoding="utf-8")
    changes: list[str] = []
    _prev = re.search(r'"data_provider"\s*:\s*"([^"]*)"', text)
    previous_provider = _prev.group(1).lower() if _prev else ""

    # --- data_provider ---
    new_text, n = re.subn(
        r'("data_provider"\s*:\s*)"[^"]*"',
        rf'\1"{provider}"',
        text,
    )
    if n:
        text = new_text
        changes.append(f'data_provider → "{provider}"')

    # --- Databento-specific keys: set when switching to it, restored when leaving ---
    if provider == "databento":
        adj, warm, why = "none", 0, "(Databento bars are unadjusted; no data before the start)"
    elif previous_provider == "databento":
        adj, warm, why = "total_return", DEFAULT_PIT_WARMUP_DAYS, "(restored after leaving Databento)"
    else:
        adj = None
    text, _idx_change = _patch_index_tickers(text, provider, previous_provider)
    if _idx_change:
        changes.append(_idx_change)
    if adj is not None:
        new_text, n = re.subn(r'("price_adjustment"\s*:\s*)"[^"]*"', rf'\1"{adj}"', text)
        if n:
            text = new_text
            changes.append(f'price_adjustment → "{adj}" {why}')
        new_text, n = re.subn(r'("pit_warmup_days"\s*:\s*)(None|\d+)', rf'\g<1>{warm}', text)
        if n:
            text = new_text
            changes.append(f"pit_warmup_days → {warm} {why}")

    # --- initial_capital ---
    new_text, n = re.subn(
        r'("initial_capital"\s*:\s*)[\d.]+',
        rf'\g<1>{capital}',
        text,
    )
    if n:
        text = new_text
        changes.append(f"initial_capital → {capital}")

    # --- start_date ---
    new_text, n = re.subn(
        r'("start_date"\s*:\s*)"[^"]*"',
        rf'\1"{start}"',
        text,
    )
    if n:
        text = new_text
        changes.append(f'start_date → "{start}"')

    # --- end_date ---
    text, _end_change = _patch_end_date(text)
    if _end_change:
        changes.append(_end_change)

    # --- portfolios ---
    if mode == "single":
        portfolio_dict = {"My Symbols": symbols_or_portfolio}
        portfolios_repr = repr(portfolio_dict)
    else:
        portfolios_repr = repr(symbols_or_portfolio)
    new_text, n = re.subn(
        r'"portfolios"\s*:\s*\{[^}]*\}',
        f'"portfolios": {portfolios_repr}',
        text,
    )
    if n:
        text = new_text
        changes.append(f"portfolios → {portfolios_repr}")

    return text, changes


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run_init_wizard() -> None:
    """Interactive wizard — called when `python main.py --init` is invoked."""
    project_root = Path(__file__).resolve().parent.parent

    print()
    print(bold(cyan("  July Backtester — First-Time Setup Wizard")))
    print(cyan("  Press Ctrl-C at any time to exit without writing files."))

    # ------------------------------------------------------------------ #
    # Step 1 — Data provider                                              #
    # ------------------------------------------------------------------ #
    _section("Step 1 of 4 — Data Provider")
    print(textwrap.dedent("""\
      Available providers:
        yahoo     — free, no API key needed (default)
        csv       — load OHLCV CSV files from a local folder (csv_data/)
        parquet   — load Parquet files from a local folder (parquet_data/data/)
        polygon   — Polygon.io REST API (free tier available)
        norgate   — Norgate Data subscription required
        databento — Databento API, pay per use (unadjusted bars; daily stocks from 2024-07-02)
    """))

    provider = _ask("Which provider?", choices=["yahoo", "csv", "parquet", "polygon", "norgate", "databento"],
                    default="yahoo")

    api_key = ""
    api_key_name = ""
    if provider in PROVIDER_API_KEYS:
        api_key_name, vendor, prompt_name = PROVIDER_API_KEYS[provider]
        print()
        print(f"  Your {vendor} API key will be written to .env ({api_key_name}=...).")
        print("  Press Enter to skip (you can add it manually later).")
        try:
            api_key = input(f"  {prompt_name} API key: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)

    # ------------------------------------------------------------------ #
    # Step 2 — Capital & dates                                            #
    # ------------------------------------------------------------------ #
    _section("Step 2 of 4 — Capital & Dates")

    # initial_capital
    while True:
        raw_capital = _ask("Initial capital (USD)", default="100000")
        try:
            capital = float(raw_capital.replace(",", ""))
            if capital <= 0:
                raise ValueError
            break
        except ValueError:
            print(red("  Must be a positive number (e.g. 100000)."))

    # start_date
    while True:
        if provider == "databento":
            print(f"  Databento's official daily stock bars start {DATABENTO_DAILY_START}; "
                  f"earlier dates are moved forward.")
        start_default = DATABENTO_DAILY_START if provider == "databento" else "2010-01-01"
        start_date = _ask("Start date (YYYY-MM-DD)", default=start_default)
        try:
            datetime.strptime(start_date, "%Y-%m-%d")
            break
        except ValueError:
            print(red("  Invalid date. Use YYYY-MM-DD format."))

    # end_date — always today, in a new file and in a patched one (_patch_end_date)
    end_expr = 'datetime.now().strftime("%Y-%m-%d")'
    print(f"\n  {yellow('End date')}: today (dynamic — always runs to the latest available bar)")

    # ------------------------------------------------------------------ #
    # Step 3 — What to test                                               #
    # ------------------------------------------------------------------ #
    _section("Step 3 of 4 — What to Test")
    print(textwrap.dedent("""\
      single    — one or more individual symbols (e.g. AAPL, MSFT)
      portfolio — a named basket (Nasdaq 100 JSON or custom list)
    """))

    mode = _ask("Mode?", choices=["single", "portfolio"], default="single")

    if mode == "single":
        print()
        print("  Enter one or more ticker symbols separated by commas.")
        raw_tickers = _ask("Symbols", default="SPY")
        symbols: list[str] = [t.strip().upper() for t in raw_tickers.split(",") if t.strip()]
        symbols_or_portfolio: object = symbols
    else:
        print()
        print(textwrap.dedent("""\
          Portfolio options:
            nasdaq100  — uses the bundled nasdaq_100.json file
            custom     — enter a comma-separated list of tickers
        """))
        port_choice = _ask("Portfolio type?", choices=["nasdaq100", "custom"], default="nasdaq100")

        if port_choice == "nasdaq100":
            symbols_or_portfolio = {"Nasdaq 100": "nasdaq_100.json"}
        else:
            raw_tickers = _ask("Tickers (comma-separated)", default="AAPL,MSFT,GOOGL")
            tickers: list[str] = [t.strip().upper() for t in raw_tickers.split(",") if t.strip()]
            portfolio_name = _ask("Portfolio name", default="My Portfolio")
            symbols_or_portfolio = {portfolio_name: tickers}

    # ------------------------------------------------------------------ #
    # Step 4 — Confirm & write                                            #
    # ------------------------------------------------------------------ #
    _section("Step 4 of 4 — Review & Write")

    config_path = project_root / "config.py"
    config_exists = config_path.exists()

    print(f"\n  {bold('Will write:')}")
    print(f"    {green(str(config_path))}", end="")
    if config_exists:
        print(yellow("  (existing file — wizard values will be patched in-place)"))
    else:
        print()
    if api_key:
        print(f"    {green(str(project_root / '.env'))}  ({api_key_name})")

    print()
    if not _confirm("Proceed and write files?"):
        print(yellow("  Aborted. No files written."))
        return

    # Write or patch config.py
    if config_exists:
        patched_text, changes = _patch_existing_config(
            config_path, provider, capital, start_date, mode, symbols_or_portfolio
        )
        try:
            compile(patched_text, str(config_path), "exec")
        except SyntaxError as exc:  # never overwrite a working config with a broken one
            print(red(f"\n  Not written: the patched config.py would not be valid Python ({exc}). "
                      f"{config_path} is unchanged; edit it by hand."))
        else:
            config_path.write_text(patched_text, encoding="utf-8")
            print(green(f"\n  Updated: {config_path}"))
            for ch in changes:
                colour = yellow if "NOT changed" in ch else str
                print(f"    {cyan('→')} {colour(ch)}")
            if not changes:
                print(yellow("  (no keys matched — no changes made)"))
    else:
        config_text = _build_config(provider, capital, start_date, end_expr, mode, symbols_or_portfolio)
        config_path.write_text(config_text, encoding="utf-8")
        print(green(f"\n  Written: {config_path}"))

    # Write .env if an API key was supplied
    if api_key:
        env_path = project_root / ".env"
        if _append_env_key(env_path, api_key_name, api_key):
            print(green(f"  Written: {env_path}  ({api_key_name} appended)"))
        else:
            print(yellow(f"  Skipped: {env_path}  ({api_key_name} already present)"))

    # Next steps
    print()
    print(bold("  Next steps:"))
    if config_exists:
        print(f"  1. Review {cyan('config.py')} — all other settings are unchanged.")
    else:
        print(f"  1. Review {cyan('config.py')} and adjust any other settings you need.")
    print(f"  2. Run:  {cyan('python main.py')}")
    print()
