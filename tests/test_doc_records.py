"""Docs that record past work: their symbols, paths and commands are history."""

from __future__ import annotations

import pytest

from stack_intel.doc_records import RECORD, Records


@pytest.mark.parametrize(
    ("doc", "beside", "reason"),
    [
        pytest.param("docs/plans/a.md", [], RECORD, id="plans"),
        pytest.param("docs/Archive/old/a.md", [], RECORD, id="archive"),
        pytest.param("docs/notes/2026-03-17-cache.md", [], RECORD, id="dated"),
        pytest.param("docs/design/completed/003-errors.md", [], RECORD, id="completed"),
        pytest.param("docs/Daily-Logs/day-004.md", [], RECORD, id="daily-logs"),
        pytest.param("docs/logs/levels.md", [], None, id="logs-may-be-current"),
        pytest.param(
            "orders/completed/README.md", ["orders/completed/handler.py"], None, id="a-completed-folder-of-code"
        ),
        pytest.param("docs/plans/a.md", ["docs/plans/diagram.svg", "src/run.py"], RECORD, id="code-elsewhere"),
        pytest.param("docs/reference.md", [], None, id="current"),
        pytest.param("docs/vendor/a.md", [], None, id="a-copy-is-not-told-apart"),
        pytest.param("docs/planning/a.md", [], None, id="planning-is-no-record"),
        pytest.param("docs/design/a.md", [], None, id="design-may-be-current"),
        pytest.param("src/plan/README.md", ["src/plan/run.py"], None, id="a-folder-of-code"),
        pytest.param("infra/plan/README.md", ["infra/plan/main.tf"], None, id="a-folder-of-terraform"),
        pytest.param("infra/archive/README.md", ["infra/archive/Dockerfile.job"], None, id="a-folder-to-build"),
        pytest.param("skills/plan/a.md", ["skills/plan/SKILL.md"], None, id="a-skill"),
        pytest.param("skills/x/archive/a.md", ["skills/x/SKILL.md"], None, id="below-a-skill"),
        pytest.param(".claude/commands/plan/x.md", [], None, id="dot-folder"),
        pytest.param("docs/plans/agents.md", [], None, id="agent-file"),
        pytest.param("docs/plans/api.instructions.md", [], None, id="instructions-file"),
        pytest.param("docs/plans/GEMINI.md", [], None, id="another-tools-file"),
        pytest.param("docs/plans/current.md", [], None, id="imported-by-an-agent-file"),
    ],
)
def test_why_a_doc_is_a_record(doc: str, beside: list[str], reason: str | None) -> None:
    assert Records([doc, *beside], {"docs/plans/current.md"}).reason(doc) == reason
