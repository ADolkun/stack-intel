"""A table row with more or fewer cells than its header. GitHub drops the extra ones, and a `|` in a code span splits
a cell, so write it as `\\|`.
"""

import re
import subprocess
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parent.parent
MARKDOWN = MarkdownIt("commonmark").enable("table")
# The quote and list markers a table row can sit behind.
_CONTAINER = re.compile(r"^(?:[ \t>]|(?:[-*+]|\d{1,9}[.)])(?=[ \t]))*")


def cell_count(row: str) -> int:
    # markdown-it takes a row as a header only above exactly as many delimiter cells as it has cells, so this is its own
    # split of the row.
    row = _CONTAINER.sub("", row)
    return next(
        (n for n in range(1, row.count("|") + 2) if MARKDOWN.parse(f"{row}\n{'|-' * n}|\n")[0].type == "table_open"), 1
    )


def uneven_rows(text: str) -> list[int]:
    # markdown-it numbers lines by newlines alone, and `splitlines` also breaks at a form feed.
    lines = text.split("\n")
    uneven: list[int] = []
    width = 0
    in_head = False
    for token in MARKDOWN.parse(text):
        if token.type in ("thead_open", "thead_close"):
            in_head = token.type == "thead_open"
        elif token.type == "tr_open" and token.map:
            cells = cell_count(lines[token.map[0]])
            if in_head:
                width = cells
            elif cells != width:
                uneven.append(token.map[0] + 1)
    return uneven


@pytest.mark.parametrize(
    ("text", "uneven"),
    [
        pytest.param("| a | b |\n| - | - |\n| 1 | 2 |\n", [], id="even"),
        pytest.param("| a | b |\n| - | - |\n| `x|y` | 2 |\n", [3], id="pipe-in-code"),
        pytest.param("| a | b |\n| - | - |\n| `x\\|y` | 2 |\n", [], id="escaped-pipe"),
        pytest.param("| a | b |\n| - | - |\n| 1 |\n", [3], id="too-few"),
        pytest.param("| a | b |\n| - | - |\n1\n", [3], id="row-without-pipe"),
        pytest.param("> | a | b |\n> | - | - |\n> | 1 | 2 | 3 |\n", [3], id="quoted"),
        pytest.param("- item\n\n  | a |\n  | - |\n  | 1 | 2 |\n", [5], id="in-list"),
        pytest.param("- | a | b |\n  | - | - |\n  | 1 | 2 |\n", [], id="opens-list-item"),
        pytest.param("1. | a | b |\n   | - | - |\n   | 1 | 2 | 3 |\n", [3], id="opens-numbered-item"),
        pytest.param("x\x0c\n\n| a |\n| - |\n| 1 | 2 |\n", [5], id="form-feed"),
        pytest.param("a | b\n--- | ---\n1 | 2 | 3\n", [3], id="no-outer-pipes"),
        pytest.param("```\n| a |\n| - |\n| 1 | 2 |\n```\n", [], id="fenced"),
    ],
)
def test_uneven_rows(text: str, uneven: list[int]) -> None:
    assert uneven_rows(text) == uneven


def test_every_table_row_in_the_markdown_files_matches_its_header() -> None:
    listed = subprocess.run(["git", "ls-files", "-z", "*.md"], cwd=ROOT, check=True, capture_output=True, text=True)
    paths = [path for path in listed.stdout.split("\0") if path]
    assert paths
    found = [
        f"{path}:{line}: the row has not as many cells as its header; write a | inside a cell as \\|"
        for path in paths
        for line in uneven_rows((ROOT / path).read_text(encoding="utf-8"))
    ]
    assert found == []
