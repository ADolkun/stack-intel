from __future__ import annotations

from pathlib import Path

import pytest

from stack_intel.config import DocRule
from stack_intel.doc_records import note_lines
from stack_intel.doc_report import Finding


def _findings(doc: str, count: int = 10, kind: str = "symbol") -> list[Finding]:
    return [Finding(doc, line, kind, "missing", "Gone", "symbol not found: Gone") for line in range(count)]


@pytest.mark.parametrize(
    ("doc", "head", "pattern"),
    [
        pytest.param("docs/plans/a.md", "# A", "docs/plans/**", id="plans"),
        pytest.param("docs/Archive/old/a.md", "# A", "docs/Archive/**", id="archive"),
        pytest.param("docs/notes/2026-03-17-cache.md", "# A", "docs/notes/????-??-??*", id="dated"),
        pytest.param("docs/vendor/a.md", "# A\n\nSource: https://example.com/a", "docs/vendor/a.md", id="copy"),
        pytest.param("docs/vendor/a.md", "> **Source**: <https://example.com/a>", "docs/vendor/a.md", id="quoted"),
        pytest.param("docs/reference.md", "# A\n\nThe source: https://example.com", None, id="current"),
        pytest.param("docs/planning/a.md", "# A", None, id="planning-is-no-record"),
        pytest.param("docs/design/a.md", "# A", None, id="design-may-be-current"),
    ],
)
def test_the_note_names_the_rule_for_records_and_copies(
    tmp_path: Path, doc: str, head: str, pattern: str | None
) -> None:
    (tmp_path / doc).parent.mkdir(parents=True)
    (tmp_path / doc).write_text(head + "\n", encoding="utf-8")
    lines = note_lines(tmp_path, _findings(doc), ())
    assert (f'paths = ["{pattern}"]' in lines) if pattern else lines == []


@pytest.mark.parametrize(
    ("findings", "rules", "noted"),
    [
        pytest.param(_findings("docs/plans/a.md", 9), (), False, id="few"),
        pytest.param(_findings("docs/plans/a.md", kind="link"), (), False, id="links-stay-checked"),
        pytest.param(
            _findings("docs/plans/a.md"), (DocRule(("docs/plans/**",), ("symbols",), "kept"),), False, id="ruled"
        ),
        pytest.param([*_findings("docs/plans/a.md"), *_findings("docs/api.md", 3)], (), True, id="of-all"),
    ],
)
def test_the_note_comes_only_for_many_findings_no_rule_covers(
    tmp_path: Path, findings: list[Finding], rules: tuple[DocRule, ...], noted: bool
) -> None:
    lines = note_lines(tmp_path, findings, rules)
    assert bool(lines) == noted
    if noted:
        assert lines[0].startswith(
            "10 of 13 findings are in records of past work or in copied pages: docs/plans/** 10."
        )
