"""The pieces ``init`` wires besides the config: each one a set of files it creates or merges into.

A piece is on only where the repository proves it applies (``applies`` gives the
reason it does not). On a first run every applicable piece is planned, minus
``--skip``; on a later run only those already ``present``, plus ``--add``, so a
piece someone deleted stays deleted.

A piece plans whole file texts against ``Setup.text``, which holds what the
pieces before it planned, so two pieces may change one file. ``init`` turns
the texts into ``doc_sync`` writes, which refuse a target outside the
repository and a file that changed while it was written.
"""

from __future__ import annotations

import io
import os
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from stack_intel import (
    agent_card,
    agent_files,
    agent_imports,
    config_text,
    doc_sync,
    launcher,
    markdown_facts,
    repo_shape,
)
from stack_intel.config import (
    CONFIG_REL,
    DEFAULT_LAUNCHER,
    AgentsConfig,
    AgentTools,
    Config,
    ConfigError,
    ConfigFile,
    parse_config,
)
from stack_intel.doc_regions import MARKER_PREFIX
from stack_intel.file_reads import read_regular_file
from stack_intel.launcher import Launcher
from stack_intel.repo_files import RepoFiles


class Stop(Exception):
    """A piece refuses this run: ``init`` prints the message, writes nothing more and exits 2. Raised from
    ``applies``, ``plan`` or ``finish``."""


@dataclass(frozen=True)
class Change:
    """The whole new text of ``rel``; ``what`` names the change in the summary (``routing block``)."""

    rel: str
    text: str
    what: str = ""


@dataclass
class Setup:
    """The repository as this run leaves it. ``config``: the config the run ends with (the existing one, or the
    proposal; None when there is neither). ``first_run``: ``init`` had not recorded setting the repository up.
    ``pending``: the texts planned so far, by path. ``notes`` and ``next_steps``: lines a piece adds while
    planning, printed in the summary (a step may span lines). ``launcher``: the proved launcher the lines this
    run writes use, None when it writes none, with ``no_launcher`` the reason. ``init`` sets both before
    any piece is planned, and only when one may be, so ``present`` must not read them. ``pieces``: the names
    of the pieces this run sets up or brings up to date, set before any is planned."""

    root: Path
    files: RepoFiles
    config: Config | None
    first_run: bool
    pending: dict[str, Change] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    launcher: Launcher | None = None
    no_launcher: str = ""
    pieces: frozenset[str] = frozenset()

    def text(self, rel: str) -> str | None:
        """What ``rel`` holds once the planned changes are written: the planned text, else the file's own
        (None when it does not exist or is not UTF-8). A byte-order mark stays, as ``\ufeff``."""
        if rel in self.pending:
            return self.pending[rel].text
        try:
            return read_regular_file(self.root / rel, self.root).decode("utf-8")
        except OSError, UnicodeDecodeError:
            return None


class Piece(Protocol):
    name: str
    # Whether the files the piece writes start stack-intel (``mcp``, ``hooks``, ``git-hooks``, ``ci``): such a
    # piece is planned only with a ``Setup.launcher``, and skipped with ``Setup.no_launcher`` otherwise.
    launched: bool

    def applies(self, setup: Setup) -> str | None:
        """None when the piece applies to this repository; otherwise the reason it does not, printed."""
        ...

    def present(self, setup: Setup) -> bool:
        """Whether the repository already has this piece, in any form."""
        ...

    def plan(self, setup: Setup) -> Sequence[Change]:
        """The changes that set the piece up or bring it up to date; none when it is current."""
        ...

    def finish(self, setup: Setup) -> Sequence[str]:
        """Run after the writes (not on a dry run); the summary lines of what it did."""
        ...


AGENTS_REL = "AGENTS.md"
# The committed files Claude Code loads at the root; ``CLAUDE.local.md`` is one person's and never touched.
CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md")
_NEW_AGENTS = "# Agent instructions\n\n"
_MARKERS = tuple(f"<!-- {MARKER_PREFIX}{verb} {agent_card.ROUTING_KIND} -->" for verb in ("begin", "end"))
_AGENTS_HEADER = re.compile(r"[ \t]*\[[ \t]*agents[ \t]*\][ \t]*(?:#.*)?")
_TABLE_HEADER = re.compile(r"[ \t]*\[")
_KEY_LINE = re.compile(r"[ \t]*([\w-]+)[ \t]*=")


def _appended(text: str | None, lines: Sequence[str]) -> str:
    """``text`` with ``lines`` added after a blank line, each ended as the text's own lines are; the
    byte-order mark and every byte before the addition are kept."""
    bom = "﻿" if text is not None and text.startswith("﻿") else ""
    body = (text or "").removeprefix("﻿")
    end = "\r\n" if body.partition("\n")[0].endswith("\r") and "\n" in body else "\n"
    if body and not body.endswith("\n"):
        body += end
    if body.strip() and not body.endswith(end + end):
        body += end
    return bom + body + "".join(line + end for line in lines)


def _has_region(rel: str, text: str) -> bool:
    facts, _ = markdown_facts.doc_facts_from_text(rel, text.removeprefix("﻿"))
    return facts is not None and any(region.kind == agent_card.ROUTING_KIND for region in facts.regions)


def _region_file(setup: Setup) -> str | None:
    """The agent instruction file that holds the routing block's region, ``AGENTS.md`` first."""
    agents = setup.config.agents if setup.config is not None and setup.config.agents is not None else AgentsConfig()
    for rel in dict.fromkeys((AGENTS_REL, *agent_files.instruction_files(setup.files.files, agents))):
        if (text := setup.text(rel)) is not None and _has_region(rel, text):
            return rel
    return None


def _unreadable(setup: Setup, rel: str) -> bool:
    return (rel in setup.pending or os.path.lexists(setup.root / rel)) and setup.text(rel) is None


def _loads_agents(setup: Setup, rel: str) -> bool:
    """Whether Claude Code reads ``AGENTS.md`` through ``rel``: a symlink to it, or an import of it."""
    path = setup.root / rel
    if path.is_symlink() and os.path.realpath(path) == os.path.realpath(setup.root / AGENTS_REL):
        return True
    text = setup.text(rel)
    return text is not None and AGENTS_REL in agent_imports.claude_imports(rel, text)


def _claude_import(setup: Setup) -> list[Change]:
    """The import that makes Claude Code read ``AGENTS.md``. Claude Code reads ``AGENTS.md`` by itself only
    when no ``CLAUDE.md``, ``.claude/CLAUDE.md`` or ``CLAUDE.local.md`` exists, so a committed file always
    imports it: a teammate's own ``CLAUDE.local.md`` would otherwise switch the block off for them."""
    present = [rel for rel in CLAUDE_FILES if rel in setup.pending or os.path.lexists(setup.root / rel)]
    if not present:
        return [Change(CLAUDE_FILES[0], f"@{AGENTS_REL}\n", f"@{AGENTS_REL}")]
    if any(_loads_agents(setup, rel) for rel in present):
        return []
    rel = present[0]
    token = "@" + posixpath.relpath(AGENTS_REL, posixpath.dirname(rel) or ".")
    text = setup.text(rel)
    if text is None:
        setup.notes.append(f"{rel} is not UTF-8 text init can read; add {token} to it so Claude Code reads AGENTS.md.")
        return []
    new = _appended(text, [token])
    if AGENTS_REL not in agent_imports.claude_imports(rel, new):
        raise Stop(
            f"{rel}: {token} added at its end would not be an import (does it end inside a code fence?); "
            "close it, then run init again"
        )
    return [Change(rel, new, token)]


def _agents_marked(setup: Setup) -> list[Change]:
    """The routing block's markers, and Claude Code's way to them. ``doc_sync`` fills the region later."""
    holder = _region_file(setup)
    if holder is None:
        if _unreadable(setup, AGENTS_REL):
            raise Stop(f"{AGENTS_REL} is not a UTF-8 text file inside the repository, so init does not change it")
        text = setup.text(AGENTS_REL)
        new = _appended(text, _MARKERS) if text is not None else _NEW_AGENTS + "".join(f"{m}\n" for m in _MARKERS)
        if not _has_region(AGENTS_REL, new):
            raise Stop(
                f"{AGENTS_REL}: the routing block's markers added at its end would not be a region (does it end "
                "inside a code fence or an HTML block?); close it, then run init again"
            )
        return [Change(AGENTS_REL, new, "routing block"), *_claude_import(setup)]
    if holder == AGENTS_REL:
        return _claude_import(setup)
    if holder not in CLAUDE_FILES:
        setup.notes.append(
            f"The routing block is in {holder}, which Claude Code does not read. Move its markers into "
            f"{AGENTS_REL} and run init again, and init makes Claude Code read it."
        )
    return []


def _serves_mcp(setup: Setup) -> bool:
    """Whether the MCP server is there once this run ends: the ``mcp`` piece is set up now or was before."""
    mcp = next((piece for piece in PIECES if piece.name == "mcp"), None)
    return mcp is not None and (mcp.name in setup.pieces or mcp.present(setup))


def _with_agents_key(text: str, key: str, value: str, after: str | None = None) -> str | None:
    """``text`` with ``key = "value"`` in its ``[agents]`` table: the key's line replaced, else a line added
    after ``after``'s line or the header. None when the text has no ``[agents]`` header line."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _AGENTS_HEADER.fullmatch(line.rstrip("\r\n"))), None)
    if start is None:
        return None
    stop = next((i for i in range(start + 1, len(lines)) if _TABLE_HEADER.match(lines[i])), len(lines))
    end = "\r\n" if lines[start].endswith("\r\n") else "\n"
    entry = f'{key} = "{value}"'
    keys: dict[str, int] = {}
    for i in range(start + 1, stop):
        if match := _KEY_LINE.match(lines[i]):
            keys.setdefault(match[1], i)
    if (index := keys.get(key)) is not None:
        lines[index] = entry + (end if lines[index].endswith("\n") else "")
    else:
        anchor = keys.get(after) if after is not None else None
        index = anchor + 1 if anchor is not None else start + 1
        if not lines[index - 1].endswith("\n"):
            lines[index - 1] += end
        lines.insert(index, entry + end)
    return "".join(lines)


def _agents_config(setup: Setup) -> list[Change]:
    """``[agents]`` with the launcher this run proved and the tools something serves: a table appended when
    there is none; in one ``init`` wrote (its launcher is ``init``'s form), the two lines moved. A table of
    the repository's own is left as it is."""
    tools: AgentTools = "mcp" if _serves_mcp(setup) else "cli"
    proved = setup.launcher.text if setup.launcher is not None else DEFAULT_LAUNCHER
    text = setup.text(CONFIG_REL)
    if text is None and os.path.lexists(setup.root / CONFIG_REL):
        return []
    agents = setup.config.agents if setup.config is not None else None
    if agents is None:
        table = config_text.render(
            replace(repo_shape.empty_config(setup.root / CONFIG_REL), agents=AgentsConfig(launcher=proved, tools=tools))
        )
        if setup.launcher is None:
            setup.notes.append(
                f"[agents] in {CONFIG_REL} has no launcher, so the routing block and the cards run `stack-intel` "
                "from PATH; set launcher to the command this repository runs stack-intel with."
            )
        return [Change(CONFIG_REL, _appended(text, table.splitlines()) if text is not None else table, "[agents]")]
    if setup.launcher is None:
        return []
    if launcher.parse(agents.launcher) is None:
        setup.notes.append(
            f"[agents] in {CONFIG_REL} has no launcher, so the routing block and the cards run `stack-intel` "
            f'from PATH. To run the release init proved, add: launcher = "{proved}"'
        )
        return []
    wanted = replace(agents, launcher=proved, tools=tools)
    if wanted == agents:
        return []
    new = _with_agents_key(text or "", "launcher", proved)
    new = _with_agents_key(new, "tools", tools, "launcher") if new is not None and tools != agents.tools else new
    try:
        same = new is not None and parse_config(new.removeprefix("﻿")).agents == wanted
    except ConfigError:
        same = False
    if new is None or not same:
        setup.notes.append(
            f'Set launcher = "{proved}" and tools = "{tools}" in [agents] of {CONFIG_REL}; init could not edit it.'
        )
        return []
    return [Change(CONFIG_REL, new, "[agents] launcher")]


@dataclass
class AgentsPiece:
    """The routing block in ``AGENTS.md``, Claude Code's import of it, ``[agents]`` and the two cards."""

    name: str = "agents"
    launched: bool = False

    def applies(self, setup: Setup) -> str | None:
        return None

    def present(self, setup: Setup) -> bool:
        return _region_file(setup) is not None or any(
            os.path.lexists(setup.root / rel) for rel in agent_card.CARD_FILES
        )

    def plan(self, setup: Setup) -> Sequence[Change]:
        return [*_agents_config(setup), *_agents_marked(setup)]

    def finish(self, setup: Setup) -> Sequence[str]:
        """``doc-sync``: the block and the cards, from the config the run left."""
        file = ConfigFile.locate(setup.root)
        try:
            config = file.parse(file.read_bytes())
        except ConfigError as exc:
            return [f"routing block and cards not written: {exc}"]
        new = {rel for rel in agent_card.CARD_FILES if not os.path.lexists(setup.root / rel)}
        out, err = io.StringIO(), io.StringIO()
        doc_sync.sync(setup.root, config, [], check=False, out=out, err=err)
        return [*(_written(line, new) for line in out.getvalue().splitlines()), *err.getvalue().splitlines()]


def _written(line: str, new: set[str]) -> str:
    """A ``doc-sync`` line (``AGENTS.md: updated agents region``) as a line of the summary's file list."""
    rel, found, what = line.partition(": updated ")
    if not found:
        return line
    what = {"file": "", f"{agent_card.ROUTING_KIND} region": "routing block"}.get(what, what)
    return f"{'created' if rel in new else 'updated':<14}{rel}{f' ({what})' if what else ''}"


PIECES: tuple[Piece, ...] = (AgentsPiece(),)


def recorded_version(root: Path) -> str | None:
    """The release ``init`` recorded (``launcher.RECORD_REL``), which makes a run a later one; None when
    ``init`` has not set the repository up. ``Stop`` when the record cannot be read."""
    try:
        return launcher.read_record(root)
    except launcher.RecordError as exc:
        raise Stop(f"{exc}; init writes it, so delete it and run init again") from exc
