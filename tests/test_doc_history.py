"""``doc_history``: an ADR's status and the role of each section of a doc."""

from __future__ import annotations

import textwrap

import pytest

from stack_intel.doc_history import adr_marks, adr_status, history_context, is_adr, section_role
from stack_intel.markdown_facts import parse_markdown


def _doc(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("---\ntitle: Queue\nstatus: Accepted\n---\n# Queue\n", "accepted"),
        ("# 0003. Roles\n\n- Status: Accepted\n- Date: 2026-05-27\n\n## Context\n", "accepted"),
        ("# 0004. Cache\n\nStatus: superseded by 0007\n\n## Context\n", "superseded"),
        ("# 0005. Queue\n\n**Status:** Proposed\n", "proposed"),
        ("# 0006. Store\n\n## Status\n\nDeprecated in favour of 0009.\n\n## Context\n", "deprecated"),
        ("# 0007. Store\n\n## Status\n\nAccepted\n\nSuperseded by 0010\n", "superseded"),
        ("# 0008. Store\n\n- Status: Accepted\n- Superseded by: 0011\n", "superseded"),
        ("# Guide\n\nSome text.\n\n## Usage\n\nStatus: green\n", None),
        ("# Guide\n\n```\nStatus: accepted\n```\n", None),
    ],
)
def test_adr_status_reads_front_matter_then_the_preamble_then_a_status_section(text: str, status: str | None) -> None:
    assert adr_status(text) == status


def test_an_adr_is_a_doc_in_an_adr_directory_or_one_with_context_and_decision_sections() -> None:
    assert is_adr("docs/adr/0001-x.md", adr_marks("# T\n"))
    assert is_adr("docs/decision-records/x.md", adr_marks("# T\n"))
    assert is_adr("notes/x.md", adr_marks("# T\n\n## Context\n\nx\n\n## Decision\n\ny\n"))
    assert is_adr("notes/x.md", adr_marks("# T\n\n## Context and Problem Statement\n\n## Decision Outcome\n"))
    assert not is_adr("docs/guide.md", adr_marks("# T\n"))
    assert not is_adr("docs/adr.md", adr_marks("# T\n"))
    assert not is_adr("notes/x.md", adr_marks("# T\n\n## Context\n\nx\n"))


@pytest.mark.parametrize(
    "text",
    [
        "---\nstatus: new\n---\n\n# CLI\n\n## Options\n\nCall `gone_helper`.\n",
        "# Widgetly\n\n**Status:** beta\n\n## Background\n\nCall `gone_helper`.\n",
        "# Tool\n\nStatus: superseded\n\n## Options\n\nCall `gone_helper`.\n",
    ],
)
def test_a_status_outside_an_adr_gives_no_section_a_role(text: str) -> None:
    facts = parse_markdown(text)
    assert history_context("docs/guide.md", facts, text.splitlines().index("Call `gone_helper`.") + 1) is None


NYGARD = _doc(
    """
    # 0003. Roles, and a gate on every write route

    - Status: Accepted
    - Date: 2026-05-27

    ## Context

    Before, `old_gate` checked each route.

    ## Decision

    Every write route reaches `require_write()`.

    ## Consequences

    A new route without a gate fails CI.

    ## Enforced by

    `tests/test_gates.py` walks every route.
    """
)

LIGHT = _doc(
    """
    # Lots are derived from the ledger, never stored

    We derive lots by replaying `ledger_rows` rather than adding a table.

    ## Considered options

    A `lots` table, kept in sync on every write.

    ## Consequences

    A holding with no trades has no lots.

    ## Amendment — 2026-11-01

    Lots also come from imports.
    """
)


@pytest.mark.parametrize(
    ("text", "line_of", "role"),
    [
        (NYGARD, "`old_gate`", "history"),
        (NYGARD, "`require_write()`", None),
        (NYGARD, "A new route", None),
        (NYGARD, "`tests/test_gates.py`", None),
        (NYGARD, "- Status", None),
        (LIGHT, "`ledger_rows`", None),
        (LIGHT, "A `lots` table", "proposal"),
        (LIGHT, "no trades", None),
        (LIGHT, "Lots also come", None),
    ],
)
def test_the_two_adr_shapes_give_context_history_and_options_proposal_and_the_rest_current(
    text: str, line_of: str, role: str | None
) -> None:
    facts = parse_markdown(text)
    line = next(number for number, row in enumerate(text.splitlines(), 1) if line_of in row)
    context = history_context("docs/adr/0003-roles.md", facts, line)
    assert (context.role if context else None) == role


def test_a_version_heading_under_breaking_changes_is_history() -> None:
    text = _doc(
        """
        # Library

        ## Breaking changes

        ### 0.1.0

        `classify` became `classify_id`.

        ## Usage

        Call `classify_id`.
        """
    )
    facts = parse_markdown(text)
    lines = text.splitlines()
    assert history_context("docs/library.md", facts, lines.index("`classify` became `classify_id`.") + 1) is not None
    assert history_context("docs/library.md", facts, lines.index("Call `classify_id`.") + 1) is None


@pytest.mark.parametrize(
    ("headings", "adr", "role"),
    [
        (("Guide", "Migrating from 1.x"), False, "history"),
        (("Guide", "Migration from v2"), False, "history"),
        (("Guide", "Deprecated"), False, "history"),
        (("Guide", "Removed"), False, "history"),
        (("Guide", "Breaking changes"), False, "history"),
        (("Guide", "Version history"), False, "history"),
        (("Guide", "Release notes"), False, "history"),
        (("Guide", "Change log"), False, "history"),
        (("Guide", "Superseded"), False, "history"),
        (("Price history",), False, "current"),
        (("Guide", "Database migrations"), False, "current"),
        (("Guide", "Upgrading dependencies"), False, "current"),
        (("Guide", "Upgrading"), False, "current"),
        (("Guide", "Deprecation policy"), False, "current"),
        (("Guide", "Deprecated APIs"), False, "current"),
        (("Guide", "Updating the changelog"), False, "current"),
        (("Guide", "Cleaning up removed workers"), False, "current"),
        (("Migrating to v3", "The new API"), False, "current"),
        (("Guide", "Context"), False, "current"),
        (("Guide", "Context"), True, "history"),
        (("Guide", "Context and Problem Statement"), True, "history"),
        (("Guide", "Background"), True, "history"),
        (("Guide", "Alternatives"), True, "proposal"),
        (("Guide", "Pros and Cons"), True, "proposal"),
        (("Guide", "Alternatives"), False, "current"),
        (("Guide", "Decision Outcome"), True, "current"),
        (("Guide", "Context", "Decision"), True, "history"),
        (("Guide", "Considered options", "Background"), True, "history"),
        (("Guide", "Background", "Options"), True, "proposal"),
    ],
)
def test_the_innermost_heading_with_a_role_decides(headings: tuple[str, ...], adr: bool, role: str) -> None:
    assert section_role(headings, is_adr=adr) == role


@pytest.mark.parametrize("status", ["superseded", "deprecated", "rejected"])
def test_a_past_adr_is_history_from_its_preamble_to_its_last_section(status: str) -> None:
    text = f"# 0004. Cache\n\n- Status: {status}\n\nUses `cache_rows`.\n\n## Decision\n\nKeep `cache_rows`.\n"
    facts = parse_markdown(text)
    for line in (5, 9):
        context = history_context("docs/adr/0004-cache.md", facts, line)
        assert context is not None
        assert context.role == "history"
        assert status in context.reason


def test_a_superseded_status_outside_an_adr_changes_nothing() -> None:
    text = "# Guide\n\n## Status\n\nSuperseded by the new guide.\n\n## Usage\n\nCall `x_y`.\n"
    assert history_context("docs/guide.md", parse_markdown(text), 9) is None
