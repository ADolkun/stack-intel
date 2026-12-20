"""The text ``init`` prints, as lines: pure functions from data to lines, no I/O.

Prose wraps at ``WIDTH`` columns under a hanging indent; a block (a command, TOML, a list of paths) never
wraps. Every text goes through ``terminal.printable`` before it is wrapped, so an escape cannot change the
length of a wrapped line afterwards. ``textwrap`` counts code points, not terminal cells, so a line with wide
characters can pass ``WIDTH`` cells.
"""

from __future__ import annotations

import textwrap
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stack_intel.init_text import Item
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel import doc_check

WIDTH = 100
LABEL_CAP = 24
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


def wrap(text: str, first: str, indent: int) -> list[str]:
    """``text`` after ``first`` on its first line, each further line at ``indent`` columns."""
    lines = textwrap.wrap(
        printable(text),
        width=WIDTH,
        initial_indent=first,
        subsequent_indent=" " * indent,
        break_long_words=False,
        break_on_hyphens=False,
    )
    return lines or [first.rstrip()]


def item_lines(item: Item, indent: int, first: str) -> list[str]:
    """The text after ``first`` and wrapped at ``indent``, the block 2 columns deeper and unwrapped, then the
    ``after`` sentence at ``indent``."""
    lines = wrap(item.text, first, indent)
    lines += [f"{'':<{indent + 2}}{printable(line)}".rstrip() for line in item.block]
    if item.after:
        lines += wrap(item.after, " " * indent, indent)
    return lines


def labelled(entries: Sequence[tuple[str, Item]], indent: int = 2) -> list[str]:
    """Each ``(label, item)``: the item beside its label, in a column as wide as the longest label of at most
    ``LABEL_CAP`` columns. A longer label stands alone and its item starts on the next line, 2 columns deeper."""
    shown = [(printable(label), item) for label, item in entries]
    width = max((len(label) for label, _ in shown if len(label) <= LABEL_CAP), default=0) + 2
    lines: list[str] = []
    for label, item in shown:
        if len(label) > LABEL_CAP:
            lines.append(f"{'':<{indent}}{label}")
            lines += item_lines(item, indent + 2, " " * (indent + 2))
        else:
            lines += item_lines(item, indent + width, f"{'':<{indent}}{label:<{width}}")
    return lines


def not_set_up(left: Sequence[tuple[str, Item]]) -> list[str]:
    """The pieces this run leaves out, those with an equal reason under one label."""
    reasons: dict[Item, list[str]] = {}
    for piece, reason in left:
        reasons.setdefault(reason, []).append(display_name(piece))
    if not reasons:
        return []
    return section("Not set up", labelled([(", ".join(names), reason) for reason, names in reasons.items()]))


def files_block(heading: str, files: Sequence[FileLine], *, verbose: bool = False) -> list[str]:
    """``heading`` and each file with what the run does to it. The files under ``.stack-intel/`` share one
    line unless ``verbose``."""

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
    return section(f"{heading} {plural(len(files), 'file')}", labelled(entries))


def nothing_to_write(set_up: Sequence[str]) -> list[str]:
    names = ", ".join(display_name(piece) for piece in set_up)
    return ["", f"Already set up: {names}. Nothing to write." if names else "Nothing to write."]


def check_lines(checked: doc_check.Checked | doc_check.CannotRun, *, proposed: bool, verbose: bool) -> list[str]:
    """The ``Docs check`` line, its first findings and, when the check is incomplete, why. ``proposed``: the
    check read the config the run would write, not the one in the repository."""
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
        inside += f"; {result.reference_count} references, {result.checked_count} checked"
    if not result.docs_configured:
        inside += "; the config has no [docs]"
    problems = len(result.findings)
    if not problems:
        verdict = "incomplete, no problems so far" if not result.complete else "no problems"
    else:
        verdict = (
            f"incomplete, {plural(problems, 'problem')} so far" if not result.complete else plural(problems, "problem")
        )
    lines = [f"{label}: {verdict} ({inside})"]
    findings, notes = doc_presenters.doc_check_lines(result)
    lines += [f"  {line}" for line in findings[:FINDINGS_SHOWN]]
    if problems > FINDINGS_SHOWN:
        lines.append(f"  … and {problems - FINDINGS_SHOWN} more.")
    incomplete = notes[: 1 + len(result.diagnostics)] if not result.complete else []
    limitations = notes[len(incomplete) :]
    lines += [f"  {line}" for line in "\n".join(incomplete).splitlines()]
    if verbose:
        lines += [f"  {line}" for line in "\n".join(limitations).splitlines()]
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
