"""Prepare a GitHub release body for a Discord embed description (#543).

Discord embeds render most Markdown but not tables, so a release-notes table
arrives as literal ``| ... |`` rows. This rewrites each table row as a bullet:

    | Setting | New behaviour | Compatibility |
    | --- | --- | --- |
    | `a` | does X | set `b` |

becomes

    • **`a`**: does X
      ↳ *Compatibility:* set `b`

Everything outside tables passes through unchanged. The result is truncated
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

_SEPARATOR_CELL = re.compile(r"^:?-{3,}:?$")


def split_row(line: str) -> list[str]:
    """Split a Markdown table row into stripped cells.

    A ``|`` inside an inline code span or escaped as ``\\|`` is part of the
    cell, not a column boundary.
    """
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    cells, current, in_code, i = [], [], False, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            current.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
        if ch == "|" and not in_code:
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
    for line in lines:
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
