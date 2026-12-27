"""Docs that record past work or copy another site: their symbols, paths and commands are history."""

from __future__ import annotations

from pathlib import Path

import pytest

from stack_intel.doc_records import COPY, RECORD, Records


@pytest.mark.parametrize(
    ("doc", "head", "beside", "reason"),
    [
        pytest.param("docs/plans/a.md", "# A", [], RECORD, id="plans"),
        pytest.param("docs/Archive/old/a.md", "# A", [], RECORD, id="archive"),
        pytest.param("docs/notes/2026-03-17-cache.md", "# A", [], RECORD, id="dated"),
        pytest.param("docs/vendor/a.md", "# A\n\nSource: https://example.com/a", [], COPY, id="copy"),
        pytest.param("docs/vendor/a.md", "> **Source**: <https://example.com/a>", [], COPY, id="quoted"),
        pytest.param("docs/reference.md", "# A\n\nThe source: https://example.com", [], None, id="current"),
        pytest.param("docs/planning/a.md", "# A", [], None, id="planning-is-no-record"),
        pytest.param("docs/design/a.md", "# A", [], None, id="design-may-be-current"),
        pytest.param("docs/what-is-app.md", "# A", [], None, id="no-date"),
        pytest.param("src/plan/README.md", "# A", ["src/plan/run.py"], None, id="a-folder-of-code"),
        pytest.param("skills/plan/a.md", "# A", ["skills/plan/SKILL.md"], None, id="a-skill"),
        pytest.param(".claude/commands/plan/x.md", "# A", [], None, id="dot-folder"),
        pytest.param("docs/plans/AGENTS.md", "# A", [], None, id="agent-file"),
        pytest.param("docs/plans/current.md", "# A", [], None, id="imported-by-an-agent-file"),
    ],
)
def test_why_a_doc_is_a_record_or_a_copy(
    tmp_path: Path, doc: str, head: str, beside: list[str], reason: str | None
) -> None:
    (tmp_path / doc).parent.mkdir(parents=True)
    (tmp_path / doc).write_text(head + "\n", encoding="utf-8")
    assert Records(tmp_path, [doc, *beside], {"docs/plans/current.md"}).reason(doc) == reason
