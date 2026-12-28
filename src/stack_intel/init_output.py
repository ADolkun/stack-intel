"""The text ``init`` prints, as lines: pure functions from data to lines, no I/O.

Prose wraps at ``WIDTH`` columns under a hanging indent; a block (a command, TOML, a list of paths) never
wraps. Every text goes through ``terminal.printable`` before it is wrapped, so an escape cannot change the
length of a wrapped line afterwards. ``textwrap`` counts code points, not terminal cells, so a line with wide
characters can pass ``WIDTH`` cells.
"""

from __future__ import annotations

import re
import textwrap
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from stack_intel import config_text, repo_shape
from stack_intel.config import (
    CONFIG_REL,
    INIT_COMMAND,
    Config,
    DocsConfig,
    FrontendConfig,
    PagesConfig,
)
from stack_intel.init_text import Item
from stack_intel.repo_shape import Absent, LeftOut, Proven, Row
from stack_intel.shape_backend import PREFIXES_LABEL
from stack_intel.shape_frontend import CLIENTS_LABEL
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel import doc_check

WIDTH = 100
LABEL_CAP = 24
# The longest path init writes: .stack-intel/agent-card-subagent.json
FILE_LABEL_CAP = 37
TABLE_LABEL_MIN = 10
FINDINGS_SHOWN = 10
TOOL_DIR = ".stack-intel/"

DISPLAY_NAMES = {
    "agents": "routing block",
    "mcp": "MCP server",
    "hooks": "agent hooks",
    "git-hooks": "git hooks",
    "ci": "CI workflow",
}


@dataclass(frozen=True)
class FileLine:
    """A file the run writes: ``new`` when it does not exist yet, ``what`` the change in a few words."""

    rel: str
    new: bool
    what: str = ""


def display_name(piece: str) -> str:
    return DISPLAY_NAMES.get(piece, piece)


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def section(heading: str, lines: Sequence[str]) -> list[str]:
    return ["", heading, *lines]


_MARKER = re.compile(r"<!-- stack-intel:(?:begin|end) [\w-]+ -->")


def wrap(text: str, first: str, indent: int) -> list[str]:
    """``text`` after ``first`` on its first line, each further line at ``indent`` columns."""
    # A marker line is copied into a file, so it is not broken.
    lines = textwrap.wrap(
        _MARKER.sub(lambda found: found[0].replace(" ", "\xa0"), printable(text)),
        width=WIDTH,
        initial_indent=first,
        subsequent_indent=" " * indent,
        break_long_words=False,
        break_on_hyphens=False,
    )
    return [line.replace("\xa0", " ") for line in lines] or [first.rstrip()]


def item_lines(item: Item, indent: int, first: str) -> list[str]:
    """The text after ``first`` and wrapped at ``indent``, the block 2 columns deeper and unwrapped, then the
    ``after`` sentence at ``indent``.
    """
    lines = wrap(item.text, first, indent)
    lines += [f"{'':<{indent + 2}}{printable(line)}".rstrip() for line in item.block]
    if item.after:
        lines += wrap(item.after, " " * indent, indent)
    return lines


def labelled(entries: Sequence[tuple[str, Item]], indent: int = 2, cap: int = LABEL_CAP) -> list[str]:
    """Each ``(label, item)``: the item beside its label, in a column as wide as the longest label of at most
    ``cap`` columns. A longer label stands alone and its item starts on the next line, 2 columns deeper.
    """
    shown = [(printable(label), item) for label, item in entries]
    width = max((len(label) for label, _ in shown if len(label) <= cap), default=0) + 2
    lines: list[str] = []
    for label, item in shown:
        if len(label) > cap:
            lines.append(f"{'':<{indent}}{label}")
            lines += item_lines(item, indent + 2, " " * (indent + 2))
        else:
            lines += item_lines(item, indent + width, f"{'':<{indent}}{label:<{width}}")
    return lines


@dataclass(frozen=True)
class Candidate:
    """One reading a person may pick: ``summary`` on the line of its number, ``toml`` under it. Without a
    summary the TOML starts on the line of the number.
    """

    summary: str = ""
    toml: str = ""


@dataclass(frozen=True)
class Candidates:
    items: tuple[Candidate, ...]


@dataclass(frozen=True)
class Table:
    """One row of the tables block: ``parts`` in order, the first beside the label, the rest under it."""

    label: str
    parts: tuple[Item | Candidates, ...]


CLIENTS_UNSET = "none configured, so the frontend's calls are not matched to routes"
_DESCRIBE = dict(repo_shape.TABLES)


def _candidate_lines(candidates: Candidates, column: int) -> list[str]:
    lines: list[str] = []
    for number, candidate in enumerate(candidates.items, 1):
        first = f"{'':<{column + 2}}{number}. "
        indent = len(first)
        toml = [printable(line) for line in candidate.toml.splitlines()]
        if candidate.summary:
            lines += wrap(candidate.summary, first, indent)
            lines += [f"{'':<{indent + 2}}{line}".rstrip() for line in toml]
        elif toml:
            lines.append(f"{first}{toml[0]}".rstrip())
            lines += [f"{'':<{indent}}{line}".rstrip() for line in toml[1:]]
        else:
            lines.append(first.rstrip())
    return lines


def tables_block(heading: str, tables: Sequence[Table]) -> list[str]:
    """``heading`` and each table beside its label, in a column as wide as the longest label plus 2 (at least
    ``TABLE_LABEL_MIN``). Nothing when there is no table.
    """
    if not tables:
        return []
    width = max(TABLE_LABEL_MIN, max(len(printable(table.label)) for table in tables) + 2)
    column = 2 + width
    lines: list[str] = []
    for table in tables:
        lead = f"  {printable(table.label):<{width}}"
        for part in table.parts:
            if isinstance(part, Candidates):
                lines += _candidate_lines(part, column)
            else:
                lines += item_lines(part, column, lead)
            lead = " " * column
    return section(heading, lines)


def table_toml(row: Row[Any], value: object, base: Config) -> str:
    """``value`` as the TOML table it would be."""
    # A client goes into a [frontend] that ``base`` may not have yet.
    if row.label == CLIENTS_LABEL:
        frontend = base.frontend or FrontendConfig(".", None, None, (), PagesConfig())
        placed = row.place(replace(base, frontend=frontend), value).require_frontend()
        return config_text.render_clients(placed.clients, placed.unread)
    return config_text.render(row.place(base, value))


def _described(label: str, config: Config) -> str:
    text = _DESCRIBE[label](config)
    assert text is not None, f"{label} is not in the config it was placed into"
    return text


def _evidence(row: Row[Any]) -> tuple[Item, ...]:
    return (*(Item(line) for line in row.lines), *row.blocks)


def _details(row: Row[Any]) -> tuple[Item, ...]:
    return tuple(Item(line) for line in row.detail)


def _sourced(text: str, row: Row[Any]) -> str:
    return f"{text} ({row.source})" if row.source else text


def detected_tables(rows: Sequence[Row[Any]], base: Config, *, verbose: bool = False) -> list[Table]:
    """What detection found, in detector order, each proven value placed into the proposal so far."""
    tables: list[Table] = []
    config = base
    for row in rows:
        finding = row.finding
        evidence = _evidence(row)
        detail = _details(row) if verbose else ()
        match finding:
            case Proven(value):
                config = row.place(config, value)
                text = _described(row.label, config)
                headline = Item(text if detail else _sourced(text, row))
                tables.append(Table(row.label, (headline, *detail, *evidence)))
            case LeftOut(reason, candidates):
                parts: list[Item | Candidates] = [Item(f"left out: {reason}")]
                if candidates:
                    texts = [_described(row.label, row.place(config, candidate)) for candidate in candidates]
                    alike = len(set(texts)) < len(texts)
                    shown = tuple(
                        Candidate("" if alike else text, table_toml(row, candidate, base) if alike or verbose else "")
                        for text, candidate in zip(texts, candidates, strict=True)
                    )
                    parts.append(Candidates(shown))
                tables.append(Table(row.label, (*parts, *detail, *evidence)))
            case Absent() if evidence:
                tables.append(Table(row.label, evidence))
    return tables


def _prefixes_block(prefixes: tuple[str, ...], base: Config) -> tuple[str, ...]:
    docs = DocsConfig(scope=(), route_prefixes=prefixes, reachability=None, rules=(), ignore=())
    return tuple(config_text.render(replace(base, docs=docs)).splitlines()[1:])


def kept_tables(
    rows: Sequence[Row[Any]], existing: Config, base: Config, *, verbose: bool = False
) -> tuple[list[Table], bool]:
    """What the kept config checks, table by table, and for each table it lacks what detection found: what
    init proves with its TOML, or the readings a person may pick. Whether any proven value is suggested.
    """
    by_label = {row.label: row for row in rows}
    tables: list[Table] = []
    suggested = False
    config = existing
    for label, describe in repo_shape.TABLES:
        row = by_label.get(label)
        evidence = _evidence(row) if row is not None else ()
        if (text := describe(existing)) is not None:
            # Only the docs row's detail is about the kept table: the others describe what detection proposed.
            kept_detail = _details(row) if verbose and row is not None and label == "docs" else ()
            # What proves a detected value holds for the kept one only when the two read alike.
            if (
                row is not None
                and row.source
                and isinstance(row.finding, Proven)
                and describe(row.place(existing, row.finding.value)) == text
            ):
                text = _sourced(text, row)
            tables.append(Table(label, (Item(text), *kept_detail, *evidence)))
            continue
        if row is None or (label == PREFIXES_LABEL and existing.docs is None):
            continue
        unset = Item(CLIENTS_UNSET if label == CLIENTS_LABEL else "not set")
        detail = _details(row) if verbose else ()
        match row.finding:
            case Proven(value) if label == PREFIXES_LABEL:
                suggested = True
                found = Item(
                    f"init found that every route is under {', '.join(value)}. To use it, add under [docs]:",
                    block=_prefixes_block(value, base),
                )
                tables.append(Table(label, (unset, *detail, found, *evidence)))
            case Proven(value):
                suggested = True
                config = row.place(config, value)
                toml = table_toml(row, value, base)
                clause = ", whose calls match the backend's routes" if label == CLIENTS_LABEL else ""
                found = Item(
                    f"init found {_described(label, config)}{clause}. To use it, add:",
                    block=tuple(toml.splitlines()),
                )
                tables.append(Table(label, (unset, *detail, found, *evidence)))
            case LeftOut(reason, candidates):
                parts: list[Item | Candidates] = [unset, Item(reason), *evidence]
                if candidates:
                    parts.append(Candidates(tuple(Candidate("", table_toml(row, c, base)) for c in candidates)))
                tables.append(Table(label, tuple(parts)))
            case Absent() if evidence:
                tables.append(Table(label, (unset, *evidence)))
    return tables, suggested


def use_what_init_found() -> Item:
    return Item(
        f"To use what init found, add it to {CONFIG_REL}, then run:",
        block=(INIT_COMMAND,),
        after="Running init again brings the generated text up to date with the config.",
    )


def row_notes(rows: Sequence[Row[Any]]) -> list[Item]:
    return [note for row in rows for note in row.notes]


def _by_reason(heading: str, left: Sequence[tuple[str, Item]]) -> list[str]:
    reasons: dict[Item, list[str]] = {}
    for piece, reason in left:
        reasons.setdefault(reason, []).append(display_name(piece))
    if not reasons:
        return []
    return section(heading, labelled([(", ".join(names), reason) for reason, names in reasons.items()]))


def not_set_up(left: Sequence[tuple[str, Item]]) -> list[str]:
    """The pieces this run leaves out that the repository does not have, those with an equal reason under one
    label.
    """
    return _by_reason("Not set up", left)


def left_as_is(left: Sequence[tuple[str, Item]]) -> list[str]:
    """The pieces this run leaves out that the repository has: it neither updates nor removes them."""
    return _by_reason("Left as it is", left)


def files_block(heading: str, files: Sequence[FileLine], *, verbose: bool = False) -> list[str]:
    """``heading`` and each file with what the run does to it. The files under ``.stack-intel/`` share one
    line unless ``verbose``.
    """

    def how(file: FileLine) -> str:
        if file.new:
            return f"new, with {file.what}" if file.what else "new"
        return file.what or "updated"

    entries: list[tuple[str, Item]] = []
    tool = [file for file in files if file.rel.startswith(TOOL_DIR)]
    for file in files:
        if file.rel.startswith(TOOL_DIR) and not verbose:
            if file is tool[0]:
                names = [f"{f.rel.removeprefix(TOOL_DIR)}{f' ({f.what})' if f.what else ''}" for f in tool]
                entries.append((TOOL_DIR, Item(", ".join(names))))
        else:
            entries.append((file.rel, Item(how(file))))
    return section(f"{heading} {plural(len(files), 'file')}", labelled(entries, cap=FILE_LABEL_CAP))


def nothing_to_write(set_up: Sequence[str]) -> list[str]:
    names = ", ".join(display_name(piece) for piece in set_up)
    return ["", f"Already set up: {names}. Nothing to write." if names else "Nothing to write."]


def _notes_lines(notes: Sequence[str], scratch: str) -> list[str]:
    """The banner lines, indented 2 and wrapped under the text that follows their bullet. ``scratch``: the
    file the proposed config was checked from, which the banner names as the config it stands for.
    """
    lines: list[str] = []
    text = "\n".join(notes)
    for line in (text.replace(scratch, CONFIG_REL) if scratch else text).splitlines():
        lead = len(line) - len(line.lstrip())
        lines += wrap(line.strip(), " " * (lead + 2), lead + 4)
    return lines


def check_lines(
    checked: doc_check.Checked | doc_check.CannotRun,
    *,
    proposed: bool,
    verbose: bool,
    scratch: str = "",
    unread: Sequence[str] = (),
) -> list[str]:
    """The ``Docs check`` line, its first findings and, when the check is incomplete, why. ``proposed``: the
    check read the config the run would write, not the one in the repository, from the file ``scratch``.
    ``unread``: planned files the check could not read because they are not written yet.
    """
    from stack_intel import doc_check, doc_presenters

    label = "Docs check, against the config init would write" if proposed else "Docs check"
    if isinstance(checked, doc_check.CannotRun):
        lines = [f"{label}: did not run.", *wrap(checked.message, "  ", 2)]
        if checked.exc is not None:
            trace = "".join(traceback.format_exception(checked.exc)).splitlines()
            lines += [f"  {printable(line)}" for line in trace]
        return ["", *lines]

    result = checked.result
    covered = result.agent_files.files
    counts = [plural(covered, "agent file")]
    if result.docs_configured:
        counts.insert(0, plural(result.doc_count, "doc"))
    inside = ", ".join(counts)
    if verbose:
        inside += f"; {doc_check.references_text(result, breakdown=True)}"
    if not result.docs_configured:
        inside += "; the config has no [docs]"
    problems = len(result.findings)
    if not problems:
        verdict = "incomplete, no problems so far" if not result.complete else "no problems"
    else:
        verdict = (
            f"incomplete, {plural(problems, 'problem')} so far" if not result.complete else plural(problems, "problem")
        )
    if result.unread_routes:
        verdict += f", {plural(result.unread_routes, 'route reference')} not checked"
    lines = [f"{label}: {verdict} ({inside})"]
    if unread_routes := doc_presenters.unread_routes_line(result):
        lines += wrap(f"{unread_routes}.", "  ", 4)
    if unread:
        lines += wrap(f"Not read yet, as init has not written them: {', '.join(unread)}.", "  ", 4)
    findings, notes = doc_presenters.doc_check_lines(result)
    lines += [f"  {line}" for line in findings[:FINDINGS_SHOWN]]
    if problems > FINDINGS_SHOWN:
        lines.append(f"  … and {problems - FINDINGS_SHOWN} more.")
    incomplete = notes[: 1 + len(result.diagnostics)] if not result.complete else []
    limitations = notes[len(incomplete) :]
    lines += _notes_lines(incomplete, scratch)
    if result.in_records:
        lines.append(f"  {plural(result.in_records, 'reference')} passed as records of past work")
    if verbose:
        lines += _notes_lines(limitations, scratch)
        if result.default_rule_docs:
            lines.append(f"  {plural(result.default_rule_docs, 'doc')} under default rules")
    return ["", *lines]


def worth_a_look(items: Sequence[Item]) -> list[str]:
    """One item unbulleted; two or more as ``- `` bullets."""
    if not items:
        return []
    if len(items) == 1:
        return section("Worth a look", item_lines(items[0], 2, "  "))
    return section("Worth a look", [line for item in items for line in item_lines(item, 4, "  - ")])


def next_steps(steps: Sequence[Item]) -> list[str]:
    """One step as it is; two or more numbered."""
    if not steps:
        return []
    if len(steps) == 1:
        return section("Next", item_lines(steps[0], 2, "  "))
    numbered = [(f"  {n}. ", step) for n, step in enumerate(steps, 1)]
    return section("Next", [line for first, step in numbered for line in item_lines(step, len(first), first)])
