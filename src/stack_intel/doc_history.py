"""Which parts of a doc describe history: architecture decision records (ADRs)
and their status, and the role of each section.

A section's role only ever lets a reference stop failing: a ``history`` or
``proposal`` section may name what no longer exists on purpose, so a reference
there that fails or resolves nowhere is ``historical``. A ``current`` section
is checked like any doc.

Pure text rules: ``adr_marks`` reads a doc's raw text once (``markdown_facts``
keeps the result on ``DocFacts``), and ``history_context`` reads those facts.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from stack_intel.markdown_facts import DocFacts

Role = Literal["current", "history", "proposal"]

ADR_DIRS = frozenset({"adr", "adrs", "decisions", "decision-records"})
_PAST_STATUSES = frozenset({"superseded", "deprecated", "rejected"})

_FRONT_MATTER_RE = re.compile(r"\A---[ \t]*\n(.*?\n)(?:---|\.\.\.)[ \t]*(?:\n|\Z)", re.DOTALL)
_FRONT_STATUS_RE = re.compile(r"^status[ \t]*:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
# `Status: Accepted`, `- Status: Accepted`, `**Status:** Accepted`, `* **Status**: Accepted`.
_STATUS_LINE_RE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*|__)?status(?:\*\*|__)?[ \t]*:(.*)$", re.IGNORECASE)
_SUPERSEDED_LINE_RE = re.compile(r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*|__)?superseded[ \t]+by\b", re.IGNORECASE)
_SUB_HEADING_RE = re.compile(r"^ {0,3}#{2,6}(?:[ \t]|$)")
_STATUS_HEADING_RE = re.compile(r"^ {0,3}#{2,6}[ \t]+status[ \t#]*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^ {0,3}(?:```|~~~)")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z-]*")

_ADR_CONTEXT_HEADINGS = frozenset({"context", "context and problem statement"})
_ADR_DECISION_HEADINGS = frozenset({"decision", "decision outcome"})
_ADR_HISTORY_HEADINGS = _ADR_CONTEXT_HEADINGS | {"background", "problem"}
_ADR_PROPOSAL_HEADINGS = frozenset({"considered options", "alternatives", "options", "pros and cons"})
# Whole titles only: "Database migrations", "Deprecation policy" or "Price history" are current.
_HISTORY_TITLES = frozenset(
    {
        *("history", "version history", "change history", "revision history", "release history"),
        *("changelog", "change log", "release notes"),
        *("breaking change", "breaking changes"),
        *("deprecated", "deprecations", "deprecated features", "removed", "removals", "removed features"),
        *("renamed", "superseded"),
    }
)
_HISTORY_FROM_RE = re.compile(r"(?:migration|migrating|upgrading) from \S.*")
_HEADING_EDGES = " \t*_`:.#"


@dataclass(frozen=True)
class AdrMarks:
    """What a doc's text says about it being an ADR. ``structured``: it has an
    ADR's sections, a ``Context`` (or ``Context and Problem Statement``) and a
    ``Decision`` (or ``Decision Outcome``) heading. ``status``: the first word
    of front matter ``status:``, else of a ``Status:`` line in the preamble
    (before the first ``##`` heading), else of the first line of a ``##
    Status`` section, lower case; ``superseded`` when a ``Superseded by`` line
    stands in the preamble or that section. It counts only in an ADR
    (``is_adr``): a docs site's ``status: new`` is no decision's status.
    """

    structured: bool = False
    status: str | None = None


NO_MARKS = AdrMarks()


def _first_word(text: str) -> str | None:
    match = _WORD_RE.search(text)
    return match.group(0).lower() if match else None


def _body_lines(lines: Sequence[str]) -> list[str]:
    """``lines`` without the ones inside fenced code blocks."""
    out: list[str] = []
    fenced = False
    for line in lines:
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return out


def adr_marks(text: str) -> AdrMarks:
    front = _FRONT_MATTER_RE.match(text)
    front_status = None
    if front is not None:
        found = _FRONT_STATUS_RE.search(front.group(1))
        if found is not None:
            front_status = _first_word(found.group(1)) or ""
        text = text[front.end() :]
    lines = _body_lines(text.split("\n"))
    first_sub = next((index for index, line in enumerate(lines) if _SUB_HEADING_RE.match(line)), len(lines))
    preamble = lines[:first_sub]
    line_status = next(
        (_first_word(match.group(1)) or "" for line in preamble if (match := _STATUS_LINE_RE.match(line))), None
    )
    superseded = any(_SUPERSEDED_LINE_RE.match(line) for line in preamble)
    section_status = None
    start = next((index for index, line in enumerate(lines) if _STATUS_HEADING_RE.match(line)), None)
    if start is not None:
        body: list[str] = []
        for line in lines[start + 1 :]:
            if _SUB_HEADING_RE.match(line):
                break
            body.append(line)
        section_status = next((_first_word(line) for line in body if line.strip()), None)
        superseded = superseded or any(_SUPERSEDED_LINE_RE.match(line) for line in body)
    status = front_status or line_status or section_status
    if superseded:
        status = "superseded"
    titles = {_plain(line.lstrip(" ").lstrip("#")) for line in lines if _SUB_HEADING_RE.match(line)}
    structured = bool(titles & _ADR_CONTEXT_HEADINGS) and bool(titles & _ADR_DECISION_HEADINGS)
    return AdrMarks(structured=structured, status=status or None)


def adr_status(text: str) -> str | None:
    """An ADR's status (``accepted``, ``superseded``…), from front matter
    ``status``, else the first ``Status:`` line of the preamble, else the first
    word of a ``## Status`` section; None when the doc states none.
    """
    return adr_marks(text).status


def is_adr(rel: str, marks: AdrMarks) -> bool:
    """A doc under an ``adr``, ``adrs``, ``decisions`` or ``decision-records``
    directory, or one with an ADR's sections (``AdrMarks.structured``).
    """
    return marks.structured or any(part.lower() in ADR_DIRS for part in rel.split("/")[:-1])


def _plain(heading: str) -> str:
    return " ".join(heading.strip(_HEADING_EDGES).lower().split())


def heading_role(heading: str, *, adr: bool) -> Role | None:
    """The role one heading gives its section, None when it gives none."""
    plain = _plain(heading)
    if adr and plain in _ADR_HISTORY_HEADINGS:
        return "history"
    if adr and plain in _ADR_PROPOSAL_HEADINGS:
        return "proposal"
    if plain in _HISTORY_TITLES or _HISTORY_FROM_RE.fullmatch(plain):
        return "history"
    return None


def section_role(headings: Sequence[str], *, is_adr: bool) -> Role:
    """The role of a section by its heading path (outermost first): the
    innermost heading that gives one decides, else the section is current.
    """
    for heading in reversed(headings):
        role = heading_role(heading, adr=is_adr)
        if role is not None:
            return role
    return "current"


@dataclass(frozen=True)
class HistoryContext:
    """A non-current part of a doc: its ``role`` and why, as a reference's detail says it."""

    role: Literal["history", "proposal"]
    reason: str


def history_context(rel: str, facts: DocFacts, line: int) -> HistoryContext | None:
    """The history context ``line`` of ``rel`` lies in; None in a current one."""
    adr = is_adr(rel, facts.adr)
    if adr and facts.adr.status in _PAST_STATUSES:
        return HistoryContext("history", f"an ADR whose status is {facts.adr.status}")
    index = bisect.bisect_right(facts.sections, line, key=lambda section: section.start_line) - 1
    if index < 0:
        return None
    headings = facts.sections[index].headings
    role = section_role(headings, is_adr=adr)
    if role == "current":
        return None
    if role == "proposal":
        return HistoryContext("proposal", "an option the ADR considered")
    return HistoryContext("history", "a history section")
