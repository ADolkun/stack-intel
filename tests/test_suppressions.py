"""No comment may switch a type check off. pyrefly honors only its own (``enabled-ignores``), so another tool's only
misleads its reader, and this repository has none of pyrefly's. A lint suppression in a ``.cjs`` file covers one line,
names its rules and gives its reason."""

from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SUPPRESSION = re.compile(r"#\s*(?:(?:type|pyrefly|ty|pyright|mypy)\s*:\s*ignore|pyre-(?:ignore|fixme))(?![a-z])")
_JS_DISABLE = re.compile(r"(?:oxlint|eslint)-disable")
_JS_REASONED = re.compile(r"(?:oxlint|eslint)-disable(?:-next)?-line [\w@/-]+(?:, ?[\w@/-]+)* -- (?!\*/)\S")


def _wide_js_suppressions(source: str) -> list[int]:
    """The lines of ``source`` with a lint suppression that is not one line's, by rule, with a reason."""
    return [
        number
        for number, line in enumerate(source.splitlines(), 1)
        if len(_JS_DISABLE.findall(line)) > len(_JS_REASONED.findall(line))
    ]


def _suppressions(source: str) -> list[int]:
    """The lines of ``source`` with a suppression comment; one written inside a string is not a comment."""
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    return [token.start[0] for token in tokens if token.type == tokenize.COMMENT and _SUPPRESSION.search(token.string)]


@pytest.mark.parametrize(
    "source",
    [
        "x = 1  # type: ignore\n",
        "x = 1  # type:ignore[assignment]\n",
        "x = 1  #type: ignore\n",
        "x = 1  # noqa: E501  # type: ignore\n",
        "x = 1  # pyrefly: ignore\n",
        "x = 1  # pyrefly: ignore[bad-assignment]\n",
        "# pyrefly: ignore-errors\nx = 1\n",
        "x = 1  # ty: ignore[invalid-assignment]\n",
        "x = 1  # pyright: ignore\n",
        "# mypy: ignore-errors\n",
        "# pyre-ignore-all-errors\n",
        "x = 1  # pyre-fixme[9]\n",
    ],
)
def test_a_suppression_comment_is_found(source: str) -> None:
    assert _suppressions(source)


@pytest.mark.parametrize(
    "source",
    [
        "x = []  # type: list[int]\n",
        "x = 1  # the row's type: ignored ones are left out\n",
        "x = 1  # type: ignored rows are skipped\n",
        "x = 1  # noqa: BLE001 - one file must not stop the run\n",
        'FIXTURE = "x = 1  # type: ignore"\n',
        'FIXTURE = """\n# pyrefly: ignore-errors\n"""\n',
    ],
)
def test_other_comments_and_fixture_strings_are_not(source: str) -> None:
    assert not _suppressions(source)


@pytest.mark.parametrize(
    "source",
    [
        "/* oxlint-disable */\n",
        "/* eslint-disable no-empty -- why */\n",
        "// oxlint-disable-next-line\n",
        "// oxlint-disable-next-line -- why\n",
        "// oxlint-disable-next-line no-empty\n",
        "x(); // eslint-disable-line no-empty --\n",
        "/* eslint-disable-next-line no-empty -- */\n",
    ],
)
def test_a_wide_or_unexplained_lint_suppression_is_found(source: str) -> None:
    assert _wide_js_suppressions(source)


@pytest.mark.parametrize(
    "source",
    [
        "// oxlint-disable-next-line typescript/no-extraneous-class -- the walk tells it by `instanceof`\n",
        "x(); // eslint-disable-line no-empty, unicorn/no-array-sort -- why\n",
        "// a rule the lint leaves disabled\n",
    ],
)
def test_a_reasoned_one_line_lint_suppression_is_not(source: str) -> None:
    assert not _wide_js_suppressions(source)


def test_the_javascript_has_no_wide_lint_suppression() -> None:
    paths = [
        path
        for folder in ("src", "tests", "scripts")
        for path in sorted((ROOT / folder).rglob("*.cjs"))
        if "node_modules" not in path.parts
    ]
    assert paths
    found = [
        f"{path.relative_to(ROOT)}:{line}: write `oxlint-disable-next-line <rule> -- <reason>`"
        for path in paths
        for line in _wide_js_suppressions(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_the_code_has_no_type_check_suppression() -> None:
    found = [
        f"{path.relative_to(ROOT)}:{line}: fix the error; where its kind cannot be met in one file, turn it off for "
        "that file alone in a [[tool.pyrefly.sub-config]] of pyproject.toml and say why"
        for folder in ("src", "tests", "scripts")
        for path in sorted((ROOT / folder).rglob("*.py"))
        if "node_modules" not in path.parts
        for line in _suppressions(path.read_text(encoding="utf-8"))
    ]
    assert found == []
