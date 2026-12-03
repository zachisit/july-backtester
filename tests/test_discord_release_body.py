"""Tests for .github/scripts/discord_release_body.py (#543): Markdown tables in a
release body are rewritten as bullets for Discord embeds, which don't render
tables."""

import importlib.util
import os
import subprocess
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "discord_release_body", os.path.join(_ROOT, ".github", "scripts", "discord_release_body.py"))
drb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drb)


TABLE = """\
## Upgrade

| Setting or behavior | v1.17.0 behavior | Compatibility option |
| --- | --- | --- |
| `rule:` price screen | `universe_min_price` defaults to `0.0`. | Set `universe_min_price: 5.0`. |
| Sizing at the open | Sized from open-marked equity. | None. |

Use the pinned requirements."""


def test_table_becomes_bullets_with_header_labelled_extra_columns():
    out = drb.convert_tables(TABLE)
    assert "|" not in out
    assert "• **`rule:` price screen**: `universe_min_price` defaults to `0.0`." in out
    assert "  ↳ *Compatibility option:* Set `universe_min_price: 5.0`." in out
    assert "• **Sizing at the open**: Sized from open-marked equity." in out
    assert "  ↳ *Compatibility option:* None." in out
    # The header and separator rows are not emitted as data.
    assert "Setting or behavior" not in out and "---" not in out


def test_text_outside_tables_is_unchanged():
    out = drb.convert_tables(TABLE)
    assert out.startswith("## Upgrade\n\n")
    assert out.endswith("\n\nUse the pinned requirements.")


def test_body_without_tables_passes_through():
    body = "# Title\n\n- **bold** item with `code`\n\nA paragraph | with a pipe."
    assert drb.convert_tables(body) == body


def test_pipe_inside_inline_code_or_escaped_is_not_a_column():
    row = "| `a|b` | x \\| y | z |"
    assert drb.split_row(row) == ["`a|b`", "x | y", "z"]
    out = drb.convert_tables("| H1 | H2 | H3 |\n|---|:---:|---:|\n" + row)
    assert out == "• **`a|b`**: x | y\n  ↳ *H3:* z"


def test_two_column_table_and_empty_cells():
    out = drb.convert_tables("| A | B |\n| --- | --- |\n| one | |\n| two | 2 |")
    assert out == "• **one**\n• **two**: 2"


def test_truncation_is_codepoint_safe_and_noted():
    body = "é" * 5000
    out = drb.prepare(body, limit=3500)
    assert out.startswith("é" * 3500)
    assert out.endswith(drb.TRUNCATED_NOTE)
    assert len(out) == 3500 + len(drb.TRUNCATED_NOTE)


def test_short_body_not_truncated_and_empty_body_safe():
    assert drb.prepare("short") == "short"
    assert drb.prepare("") == ""


def test_v1170_release_notes_have_no_table_rows_left():
    path = os.path.join(_ROOT, "docs", "releases", "v1.17.0.md")
    # A tracked fixture: a missing file must fail, not pass vacuously.
    assert os.path.exists(path), path
    with open(path, encoding="utf-8") as fh:
        out = drb.convert_tables(fh.read())
    assert not any(line.lstrip().startswith("|") for line in out.splitlines())
    assert "  ↳ *Compatibility option:* Set `gap_below_stop_on_entry: \"ignore\"`." in out


def test_short_gfm_separators_are_recognised():
    # GFM needs only one dash per separator cell; the separator must not be
    # emitted as a data row.
    for sep in ("|-|-|", "|--|:-:|", "| :- | -: |"):
        assert drb.convert_tables("| A | B |\n" + sep + "\n| x | y |") == "• **x**: y"


def test_tables_inside_fenced_code_blocks_are_left_alone():
    body = ("```text\n| a | b |\n|---|---|\n```\n"
            "~~~~\n| c | d |\n~~~\nstill code | e |\n~~~~\n"
            "| H | I |\n|---|---|\n| x | y |")
    out = drb.convert_tables(body)
    assert out == ("```text\n| a | b |\n|---|---|\n```\n"
                   "~~~~\n| c | d |\n~~~\nstill code | e |\n~~~~\n"
                   "• **x**: y")


def test_multi_backtick_code_span_keeps_its_pipe():
    assert drb.split_row("| ``a|b`` | `c` | ``d`e|f`` |") == ["``a|b``", "`c`", "``d`e|f``"]


def test_unmatched_backtick_does_not_swallow_the_row():
    # GFM: a backtick run with no matching closer is literal, so later pipes
    # still split cells.
    assert drb.split_row("| it's `x | y | z |") == ["it's `x", "y", "z"]
    assert drb.split_row("| ``a` | b |") == ["``a`", "b"]


def test_cli_reads_stdin_and_writes_converted_utf8_stdout():
    # The workflow pipes the release body through the script, so exercise that
    # path (stdin -> stdout, non-ASCII output) rather than only the functions.
    script = os.path.join(_ROOT, ".github", "scripts", "discord_release_body.py")
    proc = subprocess.run(
        [sys.executable, script], input="é\n| A | B | C |\n|---|---|---|\n| x | y | z |\n",
        capture_output=True, encoding="utf-8", errors="strict", timeout=30, check=True)
    assert proc.stdout == "é\n• **x**: y\n  ↳ *C:* z"


def test_pipeless_gfm_table_is_converted():
    # GFM tables need no leading/trailing pipes (Codex QA on #544).
    body = "Intro\n\nSetting | Behavior | Compat\n--- | :-: | ---\na | b | c\n`x|y` | z |\n\nAfter"
    assert drb.convert_tables(body) == (
        "Intro\n\n• **a**: b\n  ↳ *Compat:* c\n• **`x|y`**: z\n\nAfter")


def test_pipe_text_that_is_not_a_table_passes_through():
    for body in (
        "a | b\n---",                    # setext underline / rule, no pipe
        "a | b | c\n--- | ---",          # separator cell count != header
        "a | b\nplain line",             # no separator row
        "Title\n---\n\nx | y",         # rule then a lone piped line
    ):
        assert drb.convert_tables(body) == body, body


def test_table_ends_at_a_line_without_pipes():
    body = "| A | B |\n|---|---|\n| x | y |\nNot a row.\n| C | D |"
    assert drb.convert_tables(body) == "• **x**: y\nNot a row.\n| C | D |"


def test_fence_closes_only_on_a_bare_marker():
    # A closing fence may have only whitespace after it, so "```example" inside
    # a block is content and the table-like line after it stays code.
    body = "```\n```example\n| a | b |\n|---|---|\n```  \n| H | I |\n|---|---|\n| x | y |"
    assert drb.convert_tables(body) == (
        "```\n```example\n| a | b |\n|---|---|\n```  \n• **x**: y")


def test_indented_code_that_looks_like_a_table_is_unchanged():
    for indent in ("    ", "\t"):
        body = "Example:\n\n" + "\n".join(
            indent + row for row in ("| command | result |", "| --- | --- |", "| ls | ok |")
        )
        assert drb.convert_tables(body) == body


def test_leading_pipe_requires_a_matching_separator():
    for body in ("| status | ok |", "| status |\n---", "| A | B | C |\n|---|---|\n| x | y |"):
        assert drb.convert_tables(body) == body


def test_one_column_table_still_converts():
    assert drb.convert_tables("| Setting |\n| --- |\n| Enabled |") == "• **Enabled**"
