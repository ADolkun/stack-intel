r"""``stack-intel doc-sync [DOC...] [--check]``: write what stack-intel generates.

This is the one command that writes docs. It rewrites the text between the
markers of each generated region (``doc_regions``) and writes the two agent
card files (``agent_card``) and, with them, the record of what the routing
region and the cards were generated from (``generated_record``), and nothing
else: a byte outside a marked region or outside a card file is never touched,
and a region that is already current is not rewritten, so a second run changes
nothing. Without DOCs the record holds the texts of this run; with DOCs only
their entries change.

A DOC is a repository-relative path: a Markdown file whose regions to sync, or
a card file. Without DOCs it syncs the card files and the regions of every doc
in scope, the agent instruction files included. A card is optional: ``--check``
without DOCs skips one git does not see, as ``doc-check`` does.

A target is refused, with the reason and the fix, when it is not a regular file
inside the repository (a symlink out of it, a FIFO, a device), is not UTF-8, has
line ends other than ``\n`` and ``\r\n``, or holds an invalid region. A file
keeps its mode, byte-order mark, line ends and final newline; a symlink that
leads to another target inside the repository (``CLAUDE.md`` to ``AGENTS.md``)
updates that target once. The new content is written to a temporary file in the
same directory and moved over the target after checking that the target still
holds what was read.

A region of a kind ``doc_generate`` writes (``routes``, ``commands``, ``settings``,
``env``) gets the text the docs check compares it with: both read it from one
doc report. A region whose inputs are not complete is left as it is and named
on standard error (``<doc>:<line>: <kind> region not generated: <reason>``); so is
one whose analysis raised (a bad ``backend.root``), and every other region and
both cards are still written.

``--check`` reports a text that another release generated for the same config,
and a record that alone differs, as a note on standard error: neither is a change
in the repository.

Exit codes: 0 when everything is current or was written, whether or not a region
was not generated (that can depend on the machine); 1 with ``--check`` when
something other than such a note would change; 2 when a target was refused, an analysis a region needs
raised, or the command could not run; 3 with ``--strict`` when a region is not
generated and nothing else failed, for a CI that has the full toolchain.
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import json
import os
import posixpath
import re
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from stack_intel import agent_card, agent_files, doc_generate, generated_record, markdown_facts
from stack_intel.config import AgentsConfig, Config, ConfigError, ConfigFile, NotConfigured
from stack_intel.doc_regions import (
    DEFAULT_STALE_FIX,
    MARKER_PREFIX,
    Generated,
    Region,
    Unavailable,
    file_text,
    same_file,
    same_lines,
)
from stack_intel.doc_rules import is_markdown, matches_any
from stack_intel.file_reads import RefusedFile, read_regular_file
from stack_intel.repo_files import (
    RepoFiles,
    RepoFilesError,
    has_protocols,
    has_python,
    list_repo_files,
    one_listing,
)
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.cli import Context

EXIT_OK = 0
EXIT_STALE = 1
EXIT_REFUSED = 2
EXIT_UNAVAILABLE = 3

PROG = "doc-sync"
NEW_FILE_MODE = 0o644
_BARE_CR = re.compile(r"\r(?!\n)")


class Refused(Exception):
    """A target doc-sync does not write. ``line`` is 1 unless a marker is at fault."""

    def __init__(self, rel: str, reason: str, fix: str, line: int = 1) -> None:
        self.rel, self.line, self.reason, self.fix = rel, line, reason, fix
        super().__init__(f"{rel}:{line}: {reason}. Fix: {fix}")


class ChangedUnderUs(Refused):
    def __init__(self, rel: str, fix: str) -> None:
        super().__init__(rel, "it changed while it was being written, so it was left as it is", fix)


type Bodies = Mapping[tuple[str, str, tuple[str, ...], int], str | Unavailable]


@dataclass(frozen=True)
class NotGenerated:
    rel: str
    line: int
    kind: str
    reason: str
    failed: bool


@dataclass(frozen=True)
class Plan:
    """One file to write: ``before`` is None when it does not exist yet.
    ``changes`` are the ``(line, what)`` that differ.
    """

    rel: str
    target: Path
    before: bytes | None
    after: bytes
    mode: int
    changes: tuple[tuple[int, str], ...]
    fix: str = DEFAULT_STALE_FIX


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "docs",
        nargs="*",
        metavar="DOC",
        help="a Markdown file whose regions to sync, or a card file (default: the card files and every doc in scope)",
    )
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 when something would change")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 3 when a region could not be generated and nothing else failed (for a CI with the full toolchain)",
    )


def _locate(root: Path, rel: str) -> tuple[Path, bytes]:
    """The resolved target of ``rel`` and its bytes, read as the checks read a repository file."""
    path = root / rel
    if not Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root)):
        what = "is a symlink that points outside the repository" if path.is_symlink() else "is outside the repository"
        raise Refused(rel, what, "name a file inside the repository")
    try:
        data = read_regular_file(path, root)
    except RefusedFile as exc:
        raise Refused(
            rel, f"cannot be synced: {exc}", "keep generated regions in regular files inside the repository"
        ) from exc
    except FileNotFoundError as exc:
        raise Refused(rel, "does not exist", "name an existing file") from exc
    except OSError as exc:
        raise Refused(rel, f"cannot be read ({exc.strerror or exc})", "check the file's permissions") from exc
    return Path(os.path.realpath(path)), data


def _decode(rel: str, data: bytes) -> tuple[bool, str]:
    bom = data.startswith(codecs.BOM_UTF8)
    try:
        text = data[len(codecs.BOM_UTF8) :].decode("utf-8") if bom else data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line = data.count(b"\n", 0, exc.start) + 1
        raise Refused(
            rel,
            "is not UTF-8 text, so doc-sync does not touch it",
            "save it as UTF-8, or keep generated regions out of it",
            line,
        ) from exc
    if _BARE_CR.search(text):
        raise Refused(rel, "has line ends other than LF and CRLF", "convert the file to LF or CRLF line ends")
    return bom, text


@dataclass(frozen=True)
class Doc:
    """A Markdown file as read for syncing."""

    rel: str
    target: Path
    data: bytes
    bom: bool
    text: str
    regions: tuple[Region, ...]


def read_doc(root: Path, rel: str) -> Doc:
    """``rel`` read and parsed; ``Refused`` when doc-sync must not write it."""
    target, data = _locate(root, rel)
    bom, text = _decode(rel, data)
    facts, _ = markdown_facts.doc_facts_from_text(rel, text)
    if facts is None:
        raise Refused(rel, "could not be parsed as Markdown", "fix the file, then run doc-sync again")
    if facts.region_problems:
        first = facts.region_problems[0]
        raise Refused(rel, f"has an invalid generated region ({first.message})", first.fix, first.line)
    return Doc(rel, target, data, bom, text, facts.regions)


def plan_doc(
    doc: Doc, generated: Generated, bodies: Bodies | None = None, unavailable: list[NotGenerated] | None = None
) -> Plan | None:
    """The write that brings the regions of ``doc`` up to date, or None when they are current.
    ``bodies``: the text of the regions of the ``doc_generate`` kinds; a region it holds no text for
    is added to ``unavailable`` and left as it is.
    """
    text, changes = _filled(doc.text, doc.regions, _body_of(doc.rel, generated, bodies, unavailable))
    if not changes:
        return None
    after = (codecs.BOM_UTF8 if doc.bom else b"") + text.encode()
    mode = stat.S_IMODE(doc.target.stat().st_mode)
    return Plan(doc.rel, doc.target, doc.data, after, mode, tuple(sorted(changes)), generated.fix)


def _body_of(
    rel: str, generated: Generated, bodies: Bodies | None, unavailable: list[NotGenerated] | None
) -> Callable[[Region], str | None]:
    """The text a region of ``rel`` gets: ``generated``'s for its kind, or ``bodies``' for a ``doc_generate`` kind;
    None, with the region added to ``unavailable``, when ``bodies`` holds none for it.
    """

    def body(region: Region) -> str | None:
        if region.kind not in doc_generate.KINDS:
            return generated.body(region.kind)
        found = (bodies or {}).get((rel, region.kind, region.args, region.begin))
        if found is None:
            found = Unavailable(
                "doc-check reads no text for this region: put the doc in [docs] scope, or run doc-sync again "
                "if it changed"
            )
        if isinstance(found, Unavailable):
            if unavailable is not None:
                unavailable.append(NotGenerated(rel, region.begin, region.kind, found.reason, found.failed))
            return None
        return found

    return body


def _filled(
    text: str, regions: Iterable[Region], body: Callable[[Region], str | None]
) -> tuple[str, list[tuple[int, str]]]:
    """``text`` with each region whose ``body`` differs from what it holds rewritten, and the ``(line, what)``
    of each rewrite. A region ``body`` gives None for is left as it is.
    """
    lines = text.split("\n")
    changes: list[tuple[int, str]] = []
    for region in sorted(regions, key=lambda region: region.begin, reverse=True):
        new = body(region)
        if new is None or same_lines(new, region.body):
            continue
        lines[region.begin : region.end - 1] = _body_lines(lines[region.begin - 1], new)
        changes.append((region.begin, f"{region.kind} region"))
    return "\n".join(lines), changes


def regions_of(rel: str, text: str) -> tuple[Region, ...]:
    """The generated regions of ``text``, the whole of ``rel`` (a byte-order mark as ``\ufeff``); ``Refused``
    when ``doc-sync`` would refuse the file.
    """
    body = text.removeprefix("\ufeff")
    if _BARE_CR.search(body):
        raise Refused(rel, "has line ends other than LF and CRLF", "convert the file to LF or CRLF line ends")
    facts, _ = markdown_facts.doc_facts_from_text(rel, body)
    if facts is None:
        raise Refused(rel, "could not be parsed as Markdown", "fix the file, then run doc-sync again")
    if facts.region_problems:
        first = facts.region_problems[0]
        raise Refused(rel, f"has an invalid generated region ({first.message})", first.fix, first.line)
    return facts.regions


def generated_regions(
    rel: str, text: str, generated: Generated, bodies: Bodies, unavailable: list[NotGenerated]
) -> tuple[str, list[str]]:
    """``text``, the whole of ``rel`` (a byte-order mark as ``\ufeff``), with every region brought up to date as
    ``doc-sync`` writes it, and the kinds of the regions that changed. ``bodies`` and ``unavailable`` as for
    ``plan_doc``; ``Refused`` when ``doc-sync`` would refuse the file.
    """
    regions = regions_of(rel, text)
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    filled, changes = _filled(text.removeprefix("\ufeff"), regions, _body_of(rel, generated, bodies, unavailable))
    kinds = [what.removesuffix(" region") for _, what in sorted(changes)]
    return bom + filled, list(dict.fromkeys(kinds))


def region_bodies(root: Path, config_path: Path | None, docs: Sequence[str]) -> Bodies:
    """The text of the regions of ``docs`` that ``doc_generate`` writes, as ``doc-sync`` reads them."""
    return _generated_bodies(root, config_path, docs)


def is_analysis_failure(exc: Exception) -> bool:
    """Whether ``exc`` is an analysis a region needs that raised, which ``doc-sync`` reports and survives."""
    return _is_analysis_failure(exc)


def _body_lines(begin_line: str, body: str) -> list[str]:
    """The lines of a body, ended as the begin marker's line is."""
    end = "\r" if begin_line.endswith("\r") else ""
    return [line + end for line in body.split("\n")] if body else []


def plan_card(root: Path, rel: str, expected: str, fix: str = DEFAULT_STALE_FIX) -> Plan | None:
    """The write of a card file, or None when it already holds ``expected`` (line ends aside)."""
    after = expected.encode()
    path = root / rel
    if not os.path.lexists(path):
        parent = Path(os.path.realpath(path.parent))
        if not parent.is_relative_to(os.path.realpath(root)):
            raise Refused(rel, "its directory leads outside the repository", "keep the card inside the repository")
        return Plan(rel, parent / path.name, None, after, NEW_FILE_MODE, ((1, "file"),), fix)
    target, data = _locate(root, rel)
    if same_file(data, expected):
        return None
    return Plan(rel, target, data, after, stat.S_IMODE(target.stat().st_mode), ((1, "file"),), fix)


def _current(target: Path) -> bytes | None:
    try:
        return target.read_bytes()
    except FileNotFoundError:
        return None


def _discard(name: str | None) -> None:
    if name is not None:
        with contextlib.suppress(OSError):
            Path(name).unlink()


def write(plan: Plan) -> None:
    """Write ``plan.after`` over its target atomically. ``ChangedUnderUs`` when the target no longer
    holds ``before``; ``Refused`` when the directory or the file cannot be written.
    """
    name: str | None = None
    try:
        plan.target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=plan.target.parent, prefix=f".{plan.target.name}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as handle:
            handle.write(plan.after)
            handle.flush()
            os.fsync(handle.fileno())
        Path(name).chmod(plan.mode)
        if _current(plan.target) != plan.before:
            raise ChangedUnderUs(plan.rel, plan.fix)
        Path(name).replace(plan.target)
    except OSError as exc:
        _discard(name)
        raise Refused(
            plan.rel,
            f"cannot be written ({exc.strerror or exc})",
            "make the file and its directory writable, then run doc-sync again",
        ) from exc
    except BaseException:
        _discard(name)
        raise


def sync_candidates(root: Path, files: RepoFiles, config: Config) -> list[str]:
    """Every doc in scope and every agent instruction file, except the card files."""
    scope = config.docs.scope if config.docs is not None else ()
    instruction = agent_files.instruction_scope(root, files, config.agents or AgentsConfig())
    found = {*instruction, *(rel for rel in files.files if is_markdown(rel) and matches_any(rel, scope))}
    return sorted(found - set(agent_card.CARD_FILES))


def _checked_cards(root: Path, generated: Generated, files: RepoFiles) -> list[str]:
    """The card files ``--check`` compares: those git sees, as ``doc-check`` has it, and any path that is there but
    not a regular file (a directory), which git does not list and the write would refuse.
    """
    present = {rel for rel, _ in generated.present_files(files.files)}
    return [
        rel
        for rel, _ in generated.files
        if rel in present or (os.path.lexists(root / rel) and not (root / rel).is_file())
    ]


def holds_markers(root: Path, rel: str) -> bool:
    """Whether ``rel`` holds a stack-intel marker: the docs in scope ``doc-sync`` reads."""
    try:
        return b"stack-intel:" in read_regular_file(root / rel, root)
    except OSError:
        return False


def _generated_bodies(root: Path, config_path: Path | None, docs: Sequence[str]) -> Bodies:
    """The text of the regions of ``docs`` that ``doc_generate`` writes, from the doc report ``doc-check`` builds."""
    from stack_intel.analysis_runtime import AnalysisRuntime

    runtime = AnalysisRuntime(root, ConfigFile.locate(root, config_path), [])
    return runtime.get_doc_report(docs, keep_going=True, hints=False).report.region_bodies


@dataclass(frozen=True)
class Planned:
    """``notes``: what ``--check`` reports as a note rather than a change, by the ``(path, line)`` of the
    change: text another release generated (``generated_record``), and a record that alone differs.
    """

    plans: list[Plan]
    refused: list[Refused]
    has_agents_region: bool
    unavailable: list[NotGenerated]
    notes: dict[tuple[str, int], str]
    ignored: str | None = None


def _plans(
    root: Path,
    config: Config,
    generated: Generated,
    docs: list[str],
    config_path: Path | None = None,
    *,
    check: bool = False,
) -> Planned:
    cards = dict(generated.files)
    plans: dict[Path, Plan] = {}
    refused: list[Refused] = []
    named = bool(docs)
    files = list_repo_files(root)
    if not docs:
        card_docs = _checked_cards(root, generated, files) if check else list(cards)
        docs = [*card_docs, *(rel for rel in sync_candidates(root, files, config) if holds_markers(root, rel))]
    has_agents_region = False
    read: dict[str, Doc] = {}
    for rel in docs:
        if rel in cards:
            continue
        try:
            doc = read_doc(root, rel)
        except Refused as exc:
            refused.append(exc)
            continue
        has_agents_region = has_agents_region or any(r.kind == agent_card.ROUTING_KIND for r in doc.regions)
        read[rel] = doc
    wanting = [rel for rel, doc in read.items() if any(region.kind in doc_generate.KINDS for region in doc.regions)]
    bodies = _generated_bodies(root, config_path, wanting) if wanting else {}
    unavailable: list[NotGenerated] = []
    for rel in docs:
        try:
            if rel in cards:
                plan = plan_card(root, rel, cards[rel], generated.fix)
            elif rel in read:
                plan = plan_doc(read[rel], generated, bodies, unavailable)
            else:
                continue
        except Refused as exc:
            refused.append(exc)
            continue
        if plan is not None and plan.target not in plans:
            plans[plan.target] = plan
    record = generated_record.read(root, files.files)
    notes = _other_release(generated, record, read.values(), plans.values())
    unwritable = {exc.rel for exc in refused}
    synced = _entries(generated, read.values(), [rel for rel in docs if rel in cards and rel not in unwritable])
    entries = {**record, **synced} if named else synced
    if entries and generated_record.RECORD_REL not in files.files and files.ignored([generated_record.RECORD_REL]):
        ignored = generated_record.ignored_note(generated.record_fix)
    else:
        ignored = None
    if entries != record:
        try:
            plan = plan_card(root, generated_record.RECORD_REL, generated_record.render(entries), generated.fix)
        except Refused as exc:
            refused.append(exc)
        else:
            if plan is not None:
                plan = replace(plan, changes=((1, "record"),))
                texts = [generated_record.text_name(key) for key in sorted(entries) if entries[key] != record.get(key)]
                # A record that only drops entries (a text no longer generated) names no text to note.
                if texts and not plans and not refused and ignored is None:
                    notes[(plan.rel, 1)] = generated_record.unrecorded_note(texts, generated.record_fix)
                plans[plan.target] = plan
    return Planned(list(plans.values()), refused, has_agents_region, unavailable, notes, ignored)


def _entries(generated: Generated, docs: Iterable[Doc], cards: Iterable[str]) -> dict[str, str]:
    """The record entries of the texts this run brings up to date: each region kind ``generated`` holds that a doc
    has, and ``cards``.
    """
    found: dict[str, str] = {}
    for doc in docs:
        for region in doc.regions:
            body = generated.body(region.kind)
            if body is not None and region.kind not in doc_generate.KINDS:
                found[generated_record.region_key(doc.rel, region.kind)] = generated_record.region_entry(
                    generated.inputs, body
                )
    for rel in cards:
        text = generated.file(rel)
        if text is not None:
            found[rel] = generated_record.digest(generated.inputs, text)
    return found


def _other_release(
    generated: Generated, record: Mapping[str, str], docs: Iterable[Doc], plans: Iterable[Plan]
) -> dict[tuple[str, int], str]:
    """The notes of the texts that differ from what this release generates but that the record proves another
    release generated for the same inputs.
    """
    notes: dict[tuple[str, int], str] = {}
    for doc in docs:
        for region in doc.regions:
            body = generated.body(region.kind)
            if body is None or region.kind in doc_generate.KINDS or same_lines(body, region.body):
                continue
            key = generated_record.region_key(doc.rel, region.kind)
            if record.get(key) == generated_record.region_entry(generated.inputs, region.body):
                notes[(doc.rel, region.begin)] = generated_record.other_release_note(
                    doc.rel, region.begin, generated.fix
                )
    for plan in plans:
        if generated.file(plan.rel) is None or plan.before is None:
            continue
        text = file_text(plan.before)
        if text is not None and record.get(plan.rel) == generated_record.digest(generated.inputs, text):
            notes[(plan.rel, 1)] = generated_record.other_release_note(plan.rel, 1, generated.fix)
    return notes


def _normalize_docs(root: Path, docs: list[str]) -> list[str]:
    """Repository-relative POSIX paths; a path outside the repository is refused later by name."""
    resolved = os.path.realpath(root)
    out: list[str] = []
    for given in docs:
        doc = given
        path = Path(doc)
        if path.is_absolute() and Path(os.path.realpath(path.parent)).is_relative_to(resolved):
            doc = (Path(os.path.realpath(path.parent)) / path.name).relative_to(resolved).as_posix()
        out.append(doc)
    return out


def budget_warnings(config: Config, *, python: bool | None, protocols: bool | None) -> list[str]:
    cards = agent_card.generated(config, python=python, protocols=protocols).files
    out: list[str] = []
    for rel, text in cards:
        limit = agent_card.CARD_BUDGETS[rel]
        size = len(json.loads(text)["hookSpecificOutput"]["additionalContext"]) if rel.endswith(".json") else len(text)
        if size > limit:
            out.append(f"{rel} is {size} characters, over its {limit} budget; shorten [agents] launcher")
    block = agent_card.render_routing(config, python=python, protocols=protocols)
    if len(block) > agent_card.ROUTING_MAX_CHARS or agent_card.content_lines(block) > agent_card.ROUTING_MAX_LINES:
        out.append(
            f"the agents region is {len(block)} characters, over its {agent_card.ROUTING_MAX_CHARS} budget; "
            "shorten [agents] launcher"
        )
    return out


_CODE_SEARCH = re.compile(
    r"code (search|navigation|exploration|intelligence)( (and|&) (search|navigation|exploration|intelligence))?"
)
# A paragraph that names one of these tools and speaks of finding something sends the agent to it for that.
_CODE_TOOL = re.compile(
    # Not \b before a name: an MCP tool's full name joins the server's to it with "__".
    r"(?<![A-Za-z0-9])(route_match|route_unmatched|symbol_refs|symbol_resolve|doc_refs|protocol_implementers|di_reverse"
    r"|jsx_usage|registry_lookup|find_symbol|find_referencing_symbols|LSP|language servers?|serena|ast-grep|codegraph"
    r"|(code|symbol)[- ]search (tools?|servers?))\b",
    re.IGNORECASE,
)
_FINDING = re.compile(
    r"\b(grep\w*|find(s|ing)?|search(es|ing)?|look(s|ing)? (up|for)|locat(e|es|ing)|who calls|callers?|references?"
    r"|definitions?)\b",
    re.IGNORECASE,
)


def own_routing(rel: str, text: str) -> int | None:
    """The line of a section ``rel`` writes itself under the routing block's title, outside the block."""
    title = _plain_title(agent_card.ROUTING_TITLE.lstrip("# "))
    found = _own_heading(rel, text, lambda heading: heading == title)
    return None if found is None else found[0]


def code_search_section(rel: str, text: str) -> tuple[int, str] | None:
    """The line and title of a section of ``rel`` on how to search the code, outside the routing block: one so
    titled, or one that sends the agent to a tool for it.
    """
    # A first-level heading of an instruction file names the project, which may be a code search.
    least = 2 if posixpath.basename(rel) in ("AGENTS.md", "CLAUDE.md") else 1
    titled = _own_heading(rel, text, lambda heading: _CODE_SEARCH.fullmatch(heading) is not None, least)
    return titled or _section_sending_to_a_tool(rel, text, least)


def _section_sending_to_a_tool(rel: str, text: str, least: int) -> tuple[int, str] | None:
    text = text.removeprefix("\ufeff")
    facts, _ = markdown_facts.doc_facts_from_text(rel, text)
    if facts is None:
        return None
    lines = text.splitlines()
    for region in facts.regions:
        if region.kind == agent_card.ROUTING_KIND:
            lines[region.begin - 1 : region.end] = [""] * (region.end - region.begin + 1)
    # A file tree or a sample names tools without sending the agent to one.
    for fence in facts.fences:
        lines[fence.content_line - 1 : fence.content_line - 1 + len(fence.lines)] = [""] * len(fence.lines)
    headings = [h for h in facts.headings if lines[h.line - 1] != ""]
    for at, heading in enumerate(headings):
        end = headings[at + 1].line - 1 if at + 1 < len(headings) else len(lines)
        section = "\n".join(lines[heading.line : end])
        if heading.level >= least and any(
            # The tool's own name is not the paragraph speaking of finding: ast-grep, a search server.
            _CODE_TOOL.search(part) and _FINDING.search(_CODE_TOOL.sub(" ", part))
            for part in re.split(r"\n\s*\n", section)
        ):
            return heading.line, heading.text
    return None


def _own_heading(rel: str, text: str, wanted: Callable[[str], bool], least: int = 1) -> tuple[int, str] | None:
    facts, _ = markdown_facts.doc_facts_from_text(rel, text.removeprefix("\ufeff"))
    if facts is None:
        return None
    blocks = [(r.begin, r.end) for r in facts.regions if r.kind == agent_card.ROUTING_KIND]
    return next(
        (
            (h.line, h.text)
            for h in facts.headings
            if h.level >= least and wanted(_plain_title(h.text)) and not any(a < h.line < b for a, b in blocks)
        ),
        None,
    )


def _plain_title(heading: str) -> str:
    return " ".join(heading.split()).rstrip("?:. ").casefold()


def _routes_by_hand(root: Path, config: Config) -> bool:
    """Whether an instruction file has its own routing section, beside which no block belongs."""
    for rel in agent_files.instruction_scope(root, list_repo_files(root), config.agents or AgentsConfig()):
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            continue
        if own_routing(rel, text) is not None:
            return True
    return False


def sync(
    root: Path,
    config: Config,
    docs: list[str],
    *,
    check: bool,
    out: TextIO,
    err: TextIO,
    config_path: Path | None = None,
    strict: bool = False,
) -> int:
    """``config_path``: the config file the doc report reads, for the regions that need analysis (default: the
    repository's).
    """
    with one_listing():
        python = has_python(root)
        protocols = has_protocols(root)
        generated = agent_card.generated(config, python=python, protocols=protocols)
        try:
            planned = _plans(root, config, generated, _normalize_docs(root, docs), config_path, check=check)
        except RepoFilesError as exc:
            print(f"{PROG}: {exc}", file=err)
            return EXIT_REFUSED
        except Exception as exc:
            if not _is_analysis_failure(exc):
                raise
            print(printable(f"{PROG}: {getattr(exc, 'message', None) or exc}"), file=err)
            return EXIT_REFUSED
        plans, refused = planned.plans, planned.refused
        stale = False
        for plan in plans:
            if check:
                for line, what in plan.changes:
                    if note := planned.notes.get((plan.rel, line)):
                        print(note, file=err)
                    elif plan.rel != generated_record.RECORD_REL:
                        stale = True
                        print(f"{plan.rel}:{line}: stale generated {what}. Fix: {plan.fix}", file=out)
                continue
            try:
                write(plan)
            except Refused as exc:
                refused.append(exc)
            else:
                print(f"{plan.rel}: updated {', '.join(what for _, what in plan.changes)}", file=out)
        for exc in refused:
            print(f"{exc.rel}:{exc.line}: {exc.reason}. Fix: {exc.fix}", file=err)
        for gap in planned.unavailable:
            print(printable(f"{gap.rel}:{gap.line}: {gap.kind} region not generated: {gap.reason}"), file=err)
        if planned.ignored is not None:
            print(planned.ignored, file=err)
        for warning in budget_warnings(config, python=python, protocols=protocols):
            print(f"{PROG}: {warning}", file=err)
        if plans and not docs and not check and not planned.has_agents_region and not refused:
            root_doc = next((rel for rel in ("AGENTS.md", "CLAUDE.md") if (root / rel).is_file()), None)
            if root_doc is not None and not _routes_by_hand(root, config):
                begin, end = (f"<!-- {MARKER_PREFIX}{verb} {agent_card.ROUTING_KIND} -->" for verb in ("begin", "end"))
                print(
                    f"{PROG}: {root_doc} has no agents region; add `{begin}` and `{end}` on lines of their own "
                    "where the routing block belongs, then run doc-sync again",
                    file=err,
                )
        if refused or any(gap.failed for gap in planned.unavailable):
            return EXIT_REFUSED
        if stale:
            return EXIT_STALE
        return EXIT_UNAVAILABLE if strict and planned.unavailable else EXIT_OK


def _is_analysis_failure(exc: Exception) -> bool:
    from stack_intel.analysis_runtime import AnalysisFailed

    return isinstance(exc, AnalysisFailed | ConfigError | NotConfigured)


def run(args: argparse.Namespace, context: Context) -> int:
    return sync(
        context.repo_root,
        context.config,
        list(args.docs),
        check=args.check,
        out=sys.stdout,
        err=sys.stderr,
        config_path=args.config,
        strict=args.strict,
    )
