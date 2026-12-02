"""Prepare a GitHub release body for a Discord embed description (#543).

Discord embeds render most Markdown but not tables, so a release-notes table
arrives as literal ``| ... |`` rows. This rewrites each table row as a bullet:

    | Setting | New behaviour | Compatibility |
    | --- | --- | --- |
    | `a` | does X | set `b` |

becomes

    • **`a`**: does X
      ↳ *Compatibility:* set `b`

Everything outside tables passes through unchanged, including table-like lines
inside fenced code blocks. The result is truncated
(codepoint-safe; Python slices by codepoint) to ``limit`` characters with a
pointer to the full notes, matching the workflow's previous behaviour.

Stdlib only: the workflow runs it with the runner's system python3.

Usage: python3 discord_release_body.py < body.md > description.md
"""

from __future__ import annotations

import re
import sys

TRUNCATE_AT = 3500
TRUNCATED_NOTE = "\n\n_(truncated — see full notes on GitHub)_"

# GFM needs only one dash per separator cell (`|-|:-:|`), not three.
_SEPARATOR_CELL = re.compile(r"^:?-+:?$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def split_row(line: str) -> list[str]:
    """Split a Markdown table row into stripped cells.

    A ``|`` inside an inline code span (including double-backtick spans) or escaped as ``\\|`` is part of the cell, not a
    column boundary.
    """
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    cells, current, code_run, i = [], [], 0, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            current.append("|")
            i += 2
            continue
        if ch == "`":
            # A code span opens with a run of N backticks and closes only at a
            # run of exactly N, so measure the whole run.
            j = i
            while j < len(text) and text[j] == "`":
                j += 1
            run = j - i
            if code_run == 0:
                code_run = run
            elif run == code_run:
                code_run = 0
            current.append(text[i:j])
            i = j
            continue
        if ch == "|" and not code_run:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    cells.append("".join(current).strip())
    return cells


def _is_table_line(line: str) -> bool:
    return line.lstrip().startswith("|")


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(_SEPARATOR_CELL.match(c.replace(" ", "")) for c in cells)


def _table_to_bullets(rows: list[str]) -> list[str]:
    parsed = [split_row(r) for r in rows]
    if len(parsed) >= 2 and _is_separator(parsed[1]):
        header, body = parsed[0], parsed[2:]
    else:  # no separator: not a well-formed table, treat every row as data
        header, body = [], parsed
    out = []
    for cells in body:
        if not any(cells):
            continue
        label = cells[0]
        text = cells[1] if len(cells) > 1 else ""
        out.append(f"• **{label}**: {text}" if text else f"• **{label}**")
        for k in range(2, len(cells)):
            if not cells[k]:
                continue
            name = header[k] if k < len(header) and header[k] else ""
            out.append(f"  ↳ *{name}:* {cells[k]}" if name else f"  ↳ {cells[k]}")
    return out


def convert_tables(body: str) -> str:
    """Rewrite every Markdown table in ``body`` as bullet lines."""
    lines = body.splitlines()
    out, block = [], []
    fence = ""  # the opening fence marker while inside a fenced code block
    for line in lines:
        m = _FENCE.match(line)
        if fence:
            out.append(line)
            # Closes on the same character, at least as long as the opener.
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            continue
        if m:
            if block:
                out.extend(_table_to_bullets(block))
                block = []
            fence = m.group(1)
            out.append(line)
            continue
        if _is_table_line(line):
            block.append(line)
            continue
        if block:
            out.extend(_table_to_bullets(block))
            block = []
        out.append(line)
    if block:
        out.extend(_table_to_bullets(block))
    return "\n".join(out)


def prepare(body: str, limit: int = TRUNCATE_AT) -> str:
    """Convert tables, then truncate to ``limit`` codepoints with a note."""
    text = convert_tables(body or "")
    if len(text) > limit:
        text = text[:limit] + TRUNCATED_NOTE
    return text


if __name__ == "__main__":
    sys.stdout.write(prepare(sys.stdin.read()))
