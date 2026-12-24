"""Where doc-check reports a generated region and a command of a shell fence,
and what ``verify``'s reference-line check accepts of them.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from fixture_repo import DOCS_ONLY_CONFIG, git_init, hermetic_git, write
from mcp_fixtures import CONFIG_FILE

from stack_intel import verify
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.config import ConfigFile
from stack_intel.doc_commands import continues, fence_command_mentions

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

if TYPE_CHECKING:
    from stack_intel.doc_report import Reference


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
        ("# note \\\nmake lint", [(1, "lint")]),
        ("make lint # build \\\nmake test", [(0, "lint"), (1, "test")]),
        ("$ make lint\nusage: tool \\\n$ make test", [(0, "lint"), (2, "test")]),
        ("$ make lint \\\n$ make test", [(0, "lint"), (1, "test")]),
        ("$ make lint \\\n  V=1\n$ make test", [(0, "lint"), (2, "test")]),
        ("out \\\n$ make test", [(1, "test")]),
        ("make lint `#x` \\\n  V=1", [(0, "lint")]),
    ],
)
def test_a_mention_is_at_the_line_where_its_command_word_starts(text: str, expected: list[tuple[int, str]]) -> None:
    found = fence_command_mentions(text.split("\n"))
    assert [(offset, mention.name) for offset, mention in found] == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("echo `#x` \\", True),
        ("echo `ls`#x \\", True),
        ("echo `ls` # x \\", False),
        ("# x \\", False),
        ("echo a\\\\", False),
    ],
)
def test_a_backslash_continues_unless_a_comment_holds_it(line: str, expected: bool) -> None:
    assert continues(line) is expected


def reference(**overrides: Any) -> Reference:
    fields: dict[str, Any] = {"line": 1, "kind": "command", "text": "", "context": "fence", "detail": None}
    return cast("Reference", SimpleNamespace(**{**fields, **overrides}))


def test_a_command_whose_text_continues_on_the_next_lines_is_on_its_first_line() -> None:
    lines = ["A=1 \\", "  uv run --no-sync pytest \\", "  tests/test_a.py"]
    text = "uv run --no-sync pytest tests/test_a.py"
    assert verify.reference_on_its_line(reference(text=text, line=2), lines)
    assert not verify.reference_on_its_line(reference(text=text, line=1), lines)
    assert not verify.reference_on_its_line(reference(text=text, line=3), lines)


def test_a_command_continued_over_many_lines_is_on_its_first_line() -> None:
    names = [f"tests/t{n}.py" for n in range(9)]
    lines = ["A=1 \\", "  uv run pytest \\", *(f"  {name} \\" for name in names), "  -x"]
    text = " ".join(["uv run pytest", *names, "-x"])
    assert verify.reference_on_its_line(reference(text=text, line=2), lines)
    assert not verify.reference_on_its_line(reference(text=text, line=3), lines)


@pytest.mark.parametrize(
    ("line", "text", "detail", "on_it"),
    [
        (1, "agents region", None, True),
        (1, "marker", "unknown region kind 'agents'", True),
        (1, "marker", "unknown region kind 'routes'", False),
        (3, "marker", "the end marker for 'agents' has no begin marker", True),
        (3, "marker", "the 'routes' region is never closed", False),
        (3, "agents region", None, False),
        (2, "agents region", None, False),
        (1, "routes region", None, False),
        (4, "agents region", None, False),
        (5, "routes prefix=/api region", None, True),
        (6, "routes prefix=/api region", None, True),
        (5, "routes region", None, False),
        (5, "routes side=frontend region", None, False),
        (5, "agents region", None, False),
        (7, "marker", "the begin marker names no kind", True),
        (7, "marker", "unknown region kind 'routes'", False),
        (7, "marker", "the end marker for '' has no begin marker", True),
        (1, "marker", "unknown region kind 'agents-x'", False),
        (1, "marker", "the begin marker names no kind", False),
        (5, "marker", "unknown region kind 'routes-env'", False),
        (8, "marker", "the 'environment' region is never closed", False),
        (8, "marker", "the 'env' region is never closed", True),
    ],
)
def test_a_region_is_on_its_begin_marker_and_a_marker_problem_on_a_marker_the_finding_names(
    line: int, text: str, detail: str | None, on_it: bool
) -> None:
    lines = [
        "<!-- stack-intel:begin agents -->",
        "text",
        "<!-- stack-intel:end agents -->",
        "<!-- stack-intel:begin agents",
        "<!-- stack-intel:begin routes prefix=/api -->",
        "<!--stack-intel:begin   routes   prefix=/api-->",
        "<!-- stack-intel:begin -->",
        "<!-- stack-intel:begin env -->",
    ]
    ref = reference(kind="region", text=text, line=line, detail=detail)
    assert verify.reference_on_its_line(ref, lines) is on_it


ENCODED = """\
# Badges

<p align="center">
  <a href="https://example.com/p?a=1&amp;b=2&#0045;3"><img
    alt="Follow"
    src="https://img.shields.io/badge/Follow%20 on%20@us-blue" /></a>
</p>

Write to <team@example.com>.
"""

SETTINGS = """\
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "\\"$CLAUDE_PROJECT_DIR\\"/.claude/hooks/start.sh"}]}
    ]
  }
}
"""


def test_references_written_encoded_are_on_the_line_they_are_read_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write(root / CONFIG_FILE, DOCS_ONLY_CONFIG)
    write(root / "docs" / "badges.md", ENCODED)
    write(root / ".claude" / "settings.json", SETTINGS)
    write(root / ".claude" / "hooks" / "start.sh", "#!/bin/sh\n")
    runtime = AnalysisRuntime(root, ConfigFile.locate(root), [])
    docs = runtime.get_doc_report().report.docs
    assert [(ref.line, ref.kind, ref.text) for ref in docs["docs/badges.md"].references] == [
        (4, "link", "https://example.com/p?a=1&b=2-3"),
        (4, "link", "https://img.shields.io/badge/Follow  on @us-blue"),
        (9, "link", "mailto:team@example.com"),
    ]
    assert [(ref.line, ref.text) for ref in docs[".claude/settings.json"].references] == [
        (4, "$CLAUDE_PROJECT_DIR/.claude/hooks/start.sh")
    ]
    [check] = [c for c in verify.CHECKS if c.name == "docs-reference-lines"]
    [outcome] = verify.verify(runtime, [check])
    assert (outcome.status, outcome.rows) == ("pass", ())


@pytest.mark.parametrize(
    ("line", "text", "on_it"),
    [
        (1, "https://example.com/p?a=1&b=2-3", True),
        (1, "https://img.shields.io/badge/Follow  on @us-blue", True),
        (3, "https://img.shields.io/badge/Follow  on @us-blue", False),
        (4, "https://example.com/p?a=1&b=2-3", False),
        (4, "https://example.com/next", True),
        (1, "https://example.com/next", False),
    ],
)
def test_an_html_link_is_on_the_line_its_tag_opens_with_its_attribute_decoded(
    line: int, text: str, on_it: bool
) -> None:
    lines = [
        '<a href="https://example.com/p?a=1&amp;b=2&#0045;3"><img',
        '  alt="Follow"',
        '  src="https://img.shields.io/badge/Follow%20 on%20%40us-blue" /></a>',
        '<a href="https://example.com/next">next</a>',
    ]
    ref = reference(kind="link", context="html", text=text, line=line)
    assert verify.reference_on_its_line(ref, lines) is on_it


def test_an_email_autolink_is_on_the_line_that_holds_it() -> None:
    lines = ["Write to <team@example.com>.", "or to team@example.com"]
    ref = reference(kind="link", context="prose", text="mailto:team@example.com")
    assert verify.reference_on_its_line(ref, lines)
    assert not verify.reference_on_its_line(reference(**{**vars(ref), "line": 2}), lines)


@pytest.mark.parametrize(
    ("line", "kind", "context", "text", "on_it"),
    [
        (1, "path", "project", "$CLAUDE_PROJECT_DIR/.claude/hooks/start.sh", True),
        (2, "path", "project", "$CLAUDE_PROJECT_DIR/.claude/hooks/end.sh", True),
        (3, "path", "project", "$CLAUDE_PROJECT_DIR/.claude/hooks/start.sh", False),
        (3, "command", "allow", 'git commit -m "wip"', True),
        (1, "command", "allow", 'git commit -m "wip"', False),
    ],
)
def test_a_json_reference_is_read_from_a_decoded_string_of_its_line(
    line: int, kind: str, context: str, text: str, on_it: bool
) -> None:
    lines = [
        '"command": "\\"$CLAUDE_PROJECT_DIR\\"/.claude/hooks/start.sh"',
        '"command": "$CLAUDE_PROJECT_DIR/.claude/hooks/end.sh --quiet"',
        '"allow": ["Bash(git commit -m \\"wip\\")"]',
    ]
    ref = reference(kind=kind, context=context, text=text, line=line)
    assert verify.reference_on_its_line(ref, lines) is on_it


@pytest.mark.parametrize(
    ("line", "kind", "context", "text"),
    [
        (2, "link", "html", "https://example.com/p?a=1&amp;amp;b=2"),
        (2, "link", "html", "https://example.com/p"),
        (3, "link", "html", "https://example.com/logo.png"),
        (4, "link", "prose", "https://example.com/doc"),
        (4, "command", "fence", "make lin"),
        (5, "path", "project", "allow"),
    ],
)
def test_a_reference_is_a_whole_token_of_its_line_not_part_of_one(
    line: int, kind: str, context: str, text: str
) -> None:
    lines = [
        "# Title",
        '<a href="https://example.com/p?a=1&amp;amp;b=2"><img',
        '  src="https://example.com/logo.png" /></a>',
        "See https://example.com/docs and run make lint:fix.",
        '"allow": ["Bash(make test)"]',
    ]
    ref = reference(kind=kind, context=context, text=text, line=line)
    assert not verify.reference_on_its_line(ref, lines)


def test_a_token_may_end_at_a_markdown_escape() -> None:
    lines = ["| `GET /export?format=json\\|csv` | Export. |"]
    assert verify.reference_on_its_line(reference(kind="route", context="table", text="GET /export?format=json"), lines)
