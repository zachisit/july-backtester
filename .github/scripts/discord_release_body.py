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


def _code_span_mask(text: str) -> list[bool]:
    """Mark which characters of ``text`` lie inside an inline code span.

    As in GFM, a span opens at a run of N backticks and closes at the next run
    of exactly N; a run with no matching closer is literal text.
    """
    mask = [False] * len(text)
    i = 0
    while i < len(text):
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < len(text) and text[j] == "`":
            j += 1
        run, k = j - i, j
        close = -1
        while k < len(text):
            if text[k] == "`":
                m = k
                while m < len(text) and text[m] == "`":
                    m += 1
                if m - k == run:
                    close = m
                    break
                k = m
            else:
                k += 1
        if close < 0:  # unmatched: literal backticks, not a span
            i = j
            continue
        for q in range(i, close):
            mask[q] = True
        i = close
    return mask


def split_row(line: str) -> list[str]:
    """Split a Markdown table row into stripped cells.

    A ``|`` inside an inline code span (including double-backtick spans) or
    escaped as ``\\|`` is part of the cell, not a column boundary. An unmatched
    backtick is literal and does not swallow the rest of the row.
    """
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    in_code = _code_span_mask(text)
    cells, current, i = [], [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            current.append("|")
            i += 2
            continue
        if ch == "|" and not in_code[i]:
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    cells.append("".join(current).strip())
    return cells


def _is_table_line(line: str) -> bool:
    return line.lstrip().startswith("|")


def _is_row(line: str) -> bool:
    """A table row: leading ``|``, or at least one column-separating ``|``.

    GFM rows need neither a leading nor a trailing pipe (``a | b``).
    """
    return _is_table_line(line) or len(split_row(line)) > 1


def _starts_pipeless_table(line: str, nxt: str | None) -> bool:
    """A GFM table whose header has no leading pipe: ``A | B`` then ``--- | ---``.

    As in GFM, the separator must match the header's cell count. That also
    rules out a bare ``---`` (a thematic break or setext underline), which
    splits into a single cell.
    """
    if nxt is None:
        return False
    header, sep = split_row(line), split_row(nxt)
    return len(header) > 1 and len(sep) == len(header) and _is_separator(sep)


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
    """Rewrite every Markdown table in ``body`` as bullet lines.

    A table starts at a line with a leading ``|``, or at a pipeless header
    followed by its separator row, and runs until a blank line or a line with
    no column-separating ``|``.
    """
    lines = body.splitlines()
    out, block = [], []
    fence = ""  # the opening fence marker while inside a fenced code block
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if fence:
            out.append(line)
            # Closes on the same character, at least as long as the opener, with
            # only whitespace after it (```` ```example ```` is content).
            if (m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence)
                    and not line[m.end():].strip()):
                fence = ""
            continue
        if m:
            if block:
                out.extend(_table_to_bullets(block))
                block = []
            fence = m.group(1)
            out.append(line)
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if line.strip() and (
                _is_table_line(line)
                or (block and _is_row(line))
                or _starts_pipeless_table(line, nxt)):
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
    # Release notes are UTF-8 and the bullets add `•`/`↳`: don't depend on the
    # runner's locale for either direction.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdout.write(prepare(sys.stdin.read()))
