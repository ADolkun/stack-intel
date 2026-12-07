"""Where doc-check reports a generated region and a command of a shell fence,
and what ``verify``'s reference-line check accepts of them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fixture_repo import DOCS_ONLY_CONFIG, git_init, hermetic_git, write
from mcp_fixtures import CONFIG_FILE

from stack_intel import verify
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_commands import fence_command_mentions

DOC = """\
# Guide

<!-- stack-intel:begin agents -->

## Which tool answers what

- A known identifier: `rg` with a path.

<!-- stack-intel:end agents -->

Run the tests:

```sh
POSTGRES_TEST_URL=postgresql+asyncpg://u:p@127.0.0.1:55432/db \\
  uv run --no-sync pytest -n auto --dist loadfile \\
  tests/test_a.py tests/test_b.py
```

```sh
make lint \\
  V=1
```
"""


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AnalysisRuntime:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / CONFIG_FILE, DOCS_ONLY_CONFIG)
    write(root / "docs" / "guide.md", DOC)
    return AnalysisRuntime(root, ConfigFile.locate(root), [])


def reported(runtime: AnalysisRuntime) -> list[tuple[int, str, str]]:
    report = runtime.get_doc_report().report
    return [(ref.line, ref.kind, ref.text) for ref in report.docs["docs/guide.md"].references]


def test_a_region_is_reported_at_its_begin_marker_and_a_command_at_the_line_it_starts_on(
    runtime: AnalysisRuntime,
) -> None:
    assert reported(runtime) == [
        (3, "region", "agents region"),
        (15, "command", "uv run --no-sync pytest -n auto --dist loadfile tests/test_a.py tests/test_b.py"),
        (20, "command", "make lint V=1"),
    ]


def test_the_reference_line_check_passes_a_region_and_a_continued_command(runtime: AnalysisRuntime) -> None:
    [check] = [c for c in verify.CHECKS if c.name == "docs-reference-lines"]
    [outcome] = verify.verify(runtime, [check])
    assert (outcome.status, outcome.rows) == ("pass", ())
    assert outcome.detail == "3 references"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("A=1 \\\n  make lint", [(1, "lint")]),
        ("A=1 \\\n  B=2 \\\n  make lint \\\n  V=1", [(2, "lint")]),
        ("make build \\\n  V=1", [(0, "build")]),
        ("cd web && \\\n  npm run build", [(1, "build")]),
        ("make lint \\\n  && make test", [(0, "lint"), (1, "test")]),
        ("A=1 \\\n  make lint\nmake test", [(1, "lint"), (2, "test")]),
        ("$ A=1 \\\n  make lint", [(1, "lint")]),
    ],
)
def test_a_mention_is_at_the_line_where_its_command_word_starts(text: str, expected: list[tuple[int, str]]) -> None:
    found = fence_command_mentions(text.split("\n"))
    assert [(offset, mention.name) for offset, mention in found] == expected


def reference(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {"line": 1, "kind": "command", "text": "", "context": "fence"}
    return SimpleNamespace(**{**fields, **overrides})


def test_a_command_whose_text_continues_on_the_next_lines_is_on_its_first_line() -> None:
    lines = ["A=1 \\", "  uv run --no-sync pytest \\", "  tests/test_a.py"]
    text = "uv run --no-sync pytest tests/test_a.py"
    assert verify.reference_on_its_line(reference(text=text, line=2), lines)
    assert not verify.reference_on_its_line(reference(text=text, line=1), lines)
    assert not verify.reference_on_its_line(reference(text=text, line=3), lines)


@pytest.mark.parametrize(
    ("line", "text", "on_it"),
    [
        (1, "agents region", True),
        (1, "marker", True),
        (3, "marker", True),
        (3, "agents region", False),
        (2, "agents region", False),
        (1, "routes region", False),
        (4, "agents region", False),
        (5, "routes prefix=/api region", True),
        (6, "routes prefix=/api region", True),
        (5, "agents region", False),
    ],
)
def test_a_region_is_on_its_begin_marker_and_a_marker_problem_on_either_marker(
    line: int, text: str, on_it: bool
) -> None:
    lines = [
        "<!-- stack-intel:begin agents -->",
        "text",
        "<!-- stack-intel:end agents -->",
        "<!-- stack-intel:begin agents",
        "<!-- stack-intel:begin routes prefix=/api -->",
        "<!--stack-intel:begin   routes   prefix=/api-->",
    ]
    assert verify.reference_on_its_line(reference(kind="region", text=text, line=line), lines) is on_it
