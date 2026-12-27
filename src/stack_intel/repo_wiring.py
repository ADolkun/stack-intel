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

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from stack_intel import (
    agent_card,
    agent_files,
    agent_frontmatter,
    agent_imports,
    config_text,
    doc_generate,
    doc_sync,
    generated_record,
    launcher,
    markdown_facts,
    repo_shape,
    wiring_git,
    wiring_json,
)
from stack_intel.config import (
    CONFIG_REL,
    DEFAULT_LAUNCHER,
    AgentsConfig,
    AgentTools,
    ConfigError,
    parse_config,
)
from stack_intel.doc_regions import MARKER_PREFIX, Region, Unavailable
from stack_intel.doc_rules import matches_any
from stack_intel.init_text import Item
from stack_intel.wiring_plan import Change, Piece, Setup, Stop, appended

AGENTS_REL = "AGENTS.md"
# The committed files Claude Code loads at the root; ``CLAUDE.local.md`` is one person's and never touched.
CLAUDE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md")
CLAUDE_LOCAL = "CLAUDE.local.md"
_NEW_AGENTS = "# Agent instructions\n\n"
_MARKERS = tuple(f"<!-- {MARKER_PREFIX}{verb} {agent_card.ROUTING_KIND} -->" for verb in ("begin", "end"))
_AGENTS_HEADER = re.compile(r"[ \t]*\[[ \t]*agents[ \t]*\][ \t]*(?:#.*)?")
_TABLE_HEADER = re.compile(r"[ \t]*\[")
_KEY_LINE = re.compile(r"[ \t]*([\w-]+)[ \t]*=")


def _has_region(rel: str, text: str) -> bool:
    facts, _ = markdown_facts.doc_facts_from_text(rel, text.removeprefix("\ufeff"))
    return facts is not None and any(region.kind == agent_card.ROUTING_KIND for region in facts.regions)


def _check_regions(rel: str, text: str) -> None:
    """``Stop`` when ``text`` would hold a generated region ``doc-sync`` refuses and ``doc-check`` reports."""
    facts, _ = markdown_facts.doc_facts_from_text(rel, text.removeprefix("\ufeff"))
    if facts is None:
        raise Stop(f"{rel} could not be parsed as Markdown, so init does not change it")
    if facts.region_problems:
        first = facts.region_problems[0]
        raise Stop(f"{rel}:{first.line}: {first.message}. Fix: {first.fix}, then run init again")


def _region_files(setup: Setup) -> list[str]:
    """The agent instruction files that hold the routing block's region, ``AGENTS.md`` first."""
    agents = setup.config.agents if setup.config is not None and setup.config.agents is not None else AgentsConfig()
    return [
        rel
        for rel in dict.fromkeys((AGENTS_REL, *agent_files.instruction_scope(setup.root, setup.files, agents)))
        if rel in setup.files.files and (text := setup.text(rel)) is not None and _has_region(rel, text)
    ]


def _unreadable(setup: Setup, rel: str) -> bool:
    return (rel in setup.pending or os.path.lexists(setup.root / rel)) and setup.text(rel) is None


def _seen(setup: Setup, rel: str) -> bool:
    """Whether ``rel`` is a file init may write: one git sees. An ignored one never reaches a teammate."""
    return rel in setup.pending or rel in setup.files.files


def _same_file(setup: Setup, rel: str, other: str) -> bool:
    """Whether ``rel`` and ``other`` are one file, through a symlink either way."""
    return os.path.realpath(setup.root / rel) == os.path.realpath(setup.root / other)


def _loads_agents(setup: Setup, claude: Sequence[str]) -> bool:
    """Whether Claude Code reads ``AGENTS.md`` through what it loads from ``claude``: as one file with it, or by import."""
    return any(_same_file(setup, rel, AGENTS_REL) for rel in _claude_loads(setup, claude))


def _block_files(setup: Setup) -> list[str]:
    """The instruction files the routing block goes into. Claude Code reads a root ``AGENTS.md`` by itself only
    when no ``CLAUDE.md``, ``.claude/CLAUDE.md`` or ``CLAUDE.local.md`` exists, so the block goes into the
    files that exist: ``AGENTS.md`` (created when there is no instruction file), and the Claude file unless it
    already loads ``AGENTS.md``. Two unlinked files each get the block, and ``doc_sync`` keeps them equal.
    """
    claude = [rel for rel in CLAUDE_FILES if _seen(setup, rel)]
    has_agents = _seen(setup, AGENTS_REL)
    if has_agents and _loads_agents(setup, claude):
        # A block in another file the session loads stays the only one.
        elsewhere = _claude_has_block(setup, claude) and AGENTS_REL not in _region_files(setup)
        return [] if elsewhere else [AGENTS_REL]
    for_claude = [] if _claude_has_block(setup, claude) else claude[:1] or [AGENTS_REL]
    return list(dict.fromkeys([*([AGENTS_REL] if has_agents else []), *for_claude]))


def _claude_has_block(setup: Setup, claude: Sequence[str]) -> bool:
    """Whether a file Claude Code loads at the start of a session at the root already holds the block: a Claude
    file, a file a Claude file imports, or a rule under ``.claude/rules/`` without ``paths``. A nested
    ``CLAUDE.md`` loads only once Claude reads a file below it, a rule with ``paths`` only once it reads a file
    they match, and a nested ``AGENTS.md`` never, so none of them serves a session at the root.
    """
    loaded = _claude_loads(setup, claude)
    return any(rel in loaded for rel in _region_files(setup))


def _claude_loads(setup: Setup, claude: Sequence[str]) -> list[str]:
    """The Claude files, what they import and the rules without ``paths``."""
    rules = [
        rel
        for rel in agent_files.rule_files(setup.root, setup.files)
        if (text := setup.text(rel)) is not None and _loaded_always(text)
    ]
    tree = agent_imports.worktree(setup.root, lambda rel: _seen(setup, rel))._replace(read=setup.text)
    return list(dict.fromkeys((*claude, *agent_imports.loaded(tree, claude, rules), *sorted(rules))))


def _loaded_always(rule: str) -> bool:
    """Whether Claude Code loads a ``.claude/rules`` file into every session: it has no frontmatter, or
    frontmatter that parses without a ``paths`` key. Frontmatter that does not parse counts as scoped, so a
    block it may not load gets a copy where it is loaded.
    """
    read = agent_frontmatter.parse_frontmatter(rule.removeprefix("\ufeff"), claude=True)
    if not read.present:
        return True
    return read.error is None and read.meta is not None and "paths" not in read.meta.keys


def _not_seen(setup: Setup, rel: str) -> Item:
    path = setup.root / rel
    if path.is_dir() and not path.is_symlink():
        return Item(f"{rel} is a directory, not an instruction file, so init left it alone.")
    return Item(
        f"{rel} is ignored by git, so init does not write it.",
        after=(
            f"While it exists, Claude Code on this machine reads {AGENTS_REL} only if {rel} imports it with "
            f"@{AGENTS_REL}."
        ),
    )


def _claude_notes(setup: Setup, targets: Sequence[str]) -> None:
    """Notes for the Claude files init does not write that keep Claude Code from reading ``AGENTS.md``."""
    for rel in CLAUDE_FILES:
        if not _seen(setup, rel) and os.path.lexists(setup.root / rel) and not _loads_agents(setup, [rel]):
            setup.notes.append(_not_seen(setup, rel))
    if (
        targets == [AGENTS_REL]
        and not any(_seen(setup, rel) for rel in CLAUDE_FILES)
        and os.path.lexists(setup.root / CLAUDE_LOCAL)
        and not _loads_agents(setup, [CLAUDE_LOCAL])
    ):
        setup.notes.append(
            Item(
                f"{CLAUDE_LOCAL} stops Claude Code from reading {AGENTS_REL} for whoever has it.",
                after=f"Add @{AGENTS_REL} to it; teammates with their own {CLAUDE_LOCAL} do the same.",
            )
        )


def _hand_written_routing(setup: Setup) -> bool:
    """Whether an instruction file routes agents to tools in its own words, noted with how to leave one answer:
    a block beside it would give one question two.
    """
    claude = [rel for rel in CLAUDE_FILES if _seen(setup, rel)]
    own: dict[str, tuple[str, int]] = {}
    for rel in (AGENTS_REL, *_claude_loads(setup, claude)):
        if not _seen(setup, rel) or (text := setup.text(rel)) is None:
            continue
        # A broken block could be read either way, so it is mended first.
        _check_regions(rel, text)
        if (line := doc_sync.own_routing(rel, text)) is not None:
            own.setdefault(os.path.realpath(setup.root / rel), (rel, line))
    if not own:
        return False
    where = " and ".join(f"{rel}:{line}" for rel, line in own.values())
    says = "say" if len(own) > 1 else "says"
    begin, end = _MARKERS
    if held := _region_files(setup):
        setup.notes.append(
            Item(
                f"{where} {says} which tool answers what, and so does the stack-intel block in {' and '.join(held)}.",
                after=f"Keep one: delete your own section, or the block from `{begin}` to `{end}`.",
            )
        )
        return True
    served = _other_servers(setup)
    also = f" .mcp.json also serves {', '.join(served)}, which the stack-intel block would not name." if served else ""
    each = " in one of them" if len(own) > 1 else ""
    setup.notes.append(
        Item(
            f"{where} already {says} which tool answers what, so init adds no second section.{also}",
            after=(
                f"To have stack-intel keep this section instead, replace all of it{each}, heading included, with "
                f"`{begin}` and `{end}` on lines of their own, {'remove the others, ' if each else ''}then run "
                "init again."
            ),
        )
    )
    return True


def _without_code_search(setup: Setup, targets: list[str]) -> list[str]:
    """``targets`` without each file that would answer beside a section on searching the code: its own, or,
    while no file the session loads holds the block, one of another such file. ``--add agents`` asks for both.
    """
    if "agents" in setup.added:
        return targets
    claude = [rel for rel in CLAUDE_FILES if _seen(setup, rel)]
    loaded = [rel for rel in dict.fromkeys((AGENTS_REL, *_claude_loads(setup, claude))) if _seen(setup, rel)]
    own: dict[str, tuple[str, int, str]] = {}
    for rel in loaded:
        if (text := setup.text(rel)) is None:
            continue
        _check_regions(rel, text)
        if (found := doc_sync.code_search_section(rel, text)) is not None:
            own.setdefault(os.path.realpath(setup.root / rel), (rel, *found))
    anywhere = bool(own) and not any(rel in _region_files(setup) for rel in loaded)
    left = [
        rel
        for rel in targets
        if ((text := setup.text(rel)) is None or not _has_region(rel, text))
        and (anywhere or os.path.realpath(setup.root / rel) in own)
    ]
    if left:
        theirs = [os.path.realpath(setup.root / rel) for rel in left]
        named = own if anywhere else {path: own[path] for path in theirs}
        where = " and ".join(f'{rel}:{line} ("{title}")' for rel, line, title in named.values())
        says = "have their own sections" if len(named) > 1 else "has its own section"
        setup.notes.append(
            Item(
                f"{where} {says} on searching the code, so init adds no routing block beside "
                f"{'them' if len(named) > 1 else 'it'}. To have stack-intel's as well, run:",
                block=(f"{launcher.UPGRADE} --add agents",),
            )
        )
    return [rel for rel in targets if rel not in left]


def _other_servers(setup: Setup) -> list[str]:
    try:
        servers = json.loads(setup.text(".mcp.json") or "{}").get("mcpServers", {})
    except json.JSONDecodeError, AttributeError:
        return []
    return sorted(name for name in servers if name != "stack-intel") if isinstance(servers, dict) else []


def _agents_marked(setup: Setup) -> list[Change]:
    """The routing block's markers in each file it goes into. ``doc_sync`` fills the regions later."""
    changes: list[Change] = []
    targets = _block_files(setup)
    for rel in targets:
        if _unreadable(setup, rel):
            raise Stop(f"{rel} is not a UTF-8 text file inside the repository, so init does not change it")
        # Before the sections are read: an unclosed block is not a section of the user's own.
        if (text := setup.text(rel)) is not None:
            _check_regions(rel, text)
    if _hand_written_routing(setup):
        targets = [rel for rel in targets if (text := setup.text(rel)) is not None and _has_region(rel, text)]
    else:
        targets = _without_code_search(setup, targets)
    for rel in targets:
        text = setup.text(rel)
        if text is not None and _has_region(rel, text):
            continue
        new = appended(text, _MARKERS) if text is not None else _NEW_AGENTS + "".join(f"{m}\n" for m in _MARKERS)
        _check_regions(rel, new)
        if not _has_region(rel, new):
            raise Stop(
                f"{rel}: the routing block added at its end would not read as a generated block; the file may end "
                "inside an open code fence or HTML block. Close it, then run init again."
            )
        changes.append(Change(rel, new, "the routing block" if text is None else "the routing block added"))
    _claude_notes(setup, targets)
    copilot = ".github/copilot-instructions.md"
    if any(
        change.rel == AGENTS_REL and setup.text(AGENTS_REL) is None for change in changes
    ) and copilot in _region_files(setup):
        setup.notes.append(
            Item(
                f"{copilot} holds the routing block too, and GitHub Copilot reads both it and {AGENTS_REL}; delete "
                f"the block's markers and lines from {copilot} to have it once."
            )
        )
    return changes


def _serves_mcp(setup: Setup) -> bool:
    """Whether the MCP server is there once this run ends: the ``mcp`` piece is set up now or was before."""
    mcp = next((piece for piece in PIECES if piece.name == "mcp"), None)
    return mcp is not None and (mcp.name in setup.pieces or mcp.present(setup))


def _with_agents_key(text: str, key: str, value: str, after: str | None = None) -> str | None:
    """``text`` with ``key = "value"`` in its ``[agents]`` table: the key's line replaced, else a line added
    after ``after``'s line or the header. None when the text has no ``[agents]`` header line.
    """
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


def _before_comments(text: str, table: str) -> str:
    """The config ``init`` creates, with ``table`` after its tables and before the left-out candidates,
    the comment lines that end it.
    """
    lines = text.splitlines(keepends=True)
    cut = len(lines)
    while cut and (not lines[cut - 1].strip() or lines[cut - 1].lstrip().startswith("#")):
        cut -= 1
    head, tail = "".join(lines[:cut]), "".join(lines[cut:])
    return appended(head, table.splitlines()) + ("\n" + tail.lstrip("\n") if tail.strip() else "")


def _skills_notes(setup: Setup, agents: AgentsConfig) -> tuple[Item, ...]:
    """How to have skill folders checked. Proposed, not written: the skill rules can fail a clean repository,
    and a skill may describe another project.
    """
    docs = setup.config.docs if setup.config is not None else None
    scope = docs.scope if docs is not None else ()
    # A skill the docs scope covers is checked more closely as a doc.
    uncovered = [rel for rel in setup.files.files if rel.endswith("/SKILL.md") and not matches_any(rel, scope)]
    folders = tuple(
        folder
        for folder in repo_shape.skill_folders(setup.files, agents)
        if any(rel.startswith(f"{folder}/") for rel in uncovered)
    )
    if not folders:
        return ()
    named = ", ".join(f"{folder}/" for folder in folders)
    rule = (
        "[[docs.rules]]",
        config_text.line("paths", tuple(f"{folder}/**" for folder in folders)),
        config_text.line("checks", ("paths", "symbols", "links", "commands", "routes")),
        config_text.line("reason", "these skills describe this project"),
    )
    return (
        Item(
            f"Not checked as skills: {named}. To check them (which may report new findings), set in [agents] of "
            f"{CONFIG_REL}:",
            block=(config_text.line("skill_dirs", (*agents.skill_dirs, *folders)),),
        ),
        Item(
            "A path outside a skill's own folder is judged only under a rule of yours. Where these skills describe "
            "this repository, add at the end of the file, or above the first [[docs.rules]] entry that matches them:",
            block=rule,
        ),
    )


def _agents_config(setup: Setup) -> list[Change]:
    """``[agents]`` with the launcher this run proved: a table appended when there is none, its ``tools``
    what something serves; in one ``init`` wrote (its launcher is ``init``'s form), the launcher moved and
    ``tools`` turned to ``"mcp"`` once the ``mcp`` piece is set up, never back. A table of the repository's
    own is left as it is.
    """
    tools: AgentTools = "mcp" if _serves_mcp(setup) else "cli"
    proved = setup.launcher.text if setup.launcher is not None else DEFAULT_LAUNCHER
    text = setup.text(CONFIG_REL)
    if text is None and os.path.lexists(setup.root / CONFIG_REL):
        return []
    agents = setup.config.agents if setup.config is not None else None
    setup.notes.extend(_skills_notes(setup, agents or AgentsConfig()))
    if agents is None:
        proposed = AgentsConfig(launcher=proved, tools=tools)
        table = config_text.render(replace(repo_shape.empty_config(setup.root / CONFIG_REL), agents=proposed))
        if setup.launcher is None:
            setup.notes.append(
                Item(
                    f"[agents] in {CONFIG_REL} has no launcher, so the routing block and the cards run stack-intel "
                    "from PATH.",
                    after="Set launcher to the command this repository runs stack-intel with.",
                )
            )
        if text is None:
            return [Change(CONFIG_REL, table)]
        if not os.path.lexists(setup.root / CONFIG_REL):
            return [Change(CONFIG_REL, _before_comments(text, table))]
        return [Change(CONFIG_REL, appended(text, table.splitlines()), "[agents] added")]
    if setup.launcher is None:
        return []
    if launcher.parse(agents.launcher) is None:
        setup.notes.append(
            Item(
                f"[agents] in {CONFIG_REL} has no launcher, so the routing block and the cards run stack-intel "
                "from PATH. To run the release init proved, add:",
                block=(f'launcher = "{proved}"',),
            )
        )
        return []
    tools = "mcp" if agents.tools == "mcp" or "mcp" in setup.pieces else "cli"
    wanted = replace(agents, launcher=proved, tools=tools)
    changed = [key for key in ("launcher", "tools") if getattr(wanted, key) != getattr(agents, key)]
    if not changed:
        return []
    new: str | None = text or ""
    for key in changed:
        new = _with_agents_key(new, key, getattr(wanted, key), "launcher") if new is not None else None
    try:
        same = new is not None and parse_config(new.removeprefix("\ufeff")).agents == wanted
    except ConfigError:
        same = False
    if new is None or not same:
        setup.notes.append(
            Item(
                f"init could not edit [agents] in {CONFIG_REL}. Set these there:",
                block=(f'launcher = "{proved}"', f'tools = "{tools}"'),
            )
        )
        return []
    return [Change(CONFIG_REL, new, f"[agents] {', '.join(changed)} updated")]


def _generated(setup: Setup, config_changes: Sequence[Change], marked: Sequence[Change]) -> list[Change]:
    """Every file ``doc-sync`` writes, from the config the run leaves, so the plan names each file the run writes:
    the generated regions brought up to date in each doc and agent file that holds one or gets the routing block
    (``marked``), the two cards, and the record of what they are generated from. Only ``marked`` when that
    config does not parse, with a note saying why.
    """
    text = config_changes[-1].text if config_changes else setup.text(CONFIG_REL)
    try:
        config = parse_config(text.removeprefix("\ufeff")) if text is not None else setup.config
    except ConfigError as exc:
        setup.notes.append(Item(f"The routing block and the cards are not written: {exc}"))
        return list(marked)
    python, protocols = setup.files.has_python, setup.files.has_protocols
    generated = agent_card.generated(config, python=python, protocols=protocols)
    entry = generated_record.region_entry(generated.inputs, generated.body(agent_card.ROUTING_KIND) or "")
    # A symlink (CLAUDE.md to AGENTS.md) is one file: written once, recorded under each name, as doc-sync does.
    planned = {os.path.realpath(setup.root / change.rel): change for change in marked}
    scope = doc_sync.sync_candidates(setup.root, setup.files, config) if config is not None else []
    texts: dict[str, tuple[str | None, str, tuple[Region, ...]]] = {}
    for rel in dict.fromkeys([*(change.rel for change in marked), *_region_files(setup), *scope]):
        target = os.path.realpath(setup.root / rel)
        before = setup.text(rel)
        current = planned[target].text if target in planned else before
        if target not in planned and not doc_sync.holds_markers(setup.root, rel):
            continue
        try:
            if current is None:
                doc_sync.read_doc(setup.root, rel)  # the refusal doc-sync gives a file init cannot read as text
                continue
            regions = doc_sync.regions_of(rel, current)
        except doc_sync.Refused as exc:
            setup.notes.append(Item(f"{exc}; init left it as it is"))
            continue
        if regions:
            texts[rel] = (before, current, regions)
    bodies = _region_bodies(setup, text, {rel: regions for rel, (_, _, regions) in texts.items()})
    unavailable: list[doc_sync.NotGenerated] = []
    filled: list[Change] = []
    entries: dict[str, str] = {}
    targets: set[str] = set()
    for rel, (before, current, regions) in texts.items():
        if any(region.kind == agent_card.ROUTING_KIND for region in regions):
            entries[generated_record.region_key(rel, agent_card.ROUTING_KIND)] = entry
        target = os.path.realpath(setup.root / rel)
        if target in targets:
            continue
        targets.add(target)
        new, kinds = doc_sync.generated_regions(rel, current, generated, bodies, unavailable)
        if new != before:
            what = [f"{kind} region updated" for kind in kinds if kind != agent_card.ROUTING_KIND]
            if target in planned:
                what.insert(0, planned[target].what)
            elif agent_card.ROUTING_KIND in kinds or not what:
                what.insert(0, "the routing block updated")
            filled.append(Change(rel, new, ", ".join(what)))
    setup.notes.extend(
        Item(f"{gap.rel}:{gap.line}: {gap.kind} region not generated: {gap.reason}") for gap in unavailable
    )
    entries.update({rel: generated_record.digest(generated.inputs, card) for rel, card in generated.files})
    record = generated_record.RECORD_REL
    if record not in setup.files.files and setup.files.ignored([record]):
        setup.notes.append(Item(generated_record.ignored_note(generated.record_fix)))
    if config is not None:
        setup.notes.extend(
            Item(warning) for warning in doc_sync.budget_warnings(config, python=python, protocols=protocols)
        )
    return [
        *filled,
        *(Change(rel, card) for rel, card in generated.files),
        Change(generated_record.RECORD_REL, generated_record.render(entries)),
    ]


def _region_bodies(setup: Setup, config: str | None, docs: Mapping[str, Sequence[Region]]) -> doc_sync.Bodies:
    """The text of the regions of ``docs`` the doc report writes, read with the config the run leaves (written
    outside the repository, as the dry run's first check reads it). When an analysis a region needs raised,
    each such region answers with that failure and stays as it is, as ``doc-sync`` leaves it.
    """
    analysed = {rel: [r for r in regions if r.kind in doc_generate.KINDS] for rel, regions in docs.items()}
    analysed = {rel: regions for rel, regions in analysed.items() if regions}
    if not analysed or config is None:
        return {}
    with tempfile.TemporaryDirectory(prefix="stack-intel-init-") as scratch:
        path = Path(scratch) / "config.toml"
        path.write_text(config, encoding="utf-8")
        try:
            return doc_sync.region_bodies(setup.root, path, list(analysed))
        except Exception as exc:
            if not doc_sync.is_analysis_failure(exc):
                raise
            failure = Unavailable(f"the analysis failed: {getattr(exc, 'message', None) or exc}", failed=True)
            return {(rel, r.kind, r.args, r.begin): failure for rel, regions in analysed.items() for r in regions}


@dataclass
class AgentsPiece:
    """The routing block in the instruction files Claude Code and Copilot read, ``[agents]`` and the two cards."""

    name: str = "agents"
    launched: bool = False

    def applies(self, setup: Setup) -> Item | None:  # noqa: ARG002 -- Piece's signature
        return None

    def present(self, setup: Setup) -> bool:
        return bool(_region_files(setup)) or any(os.path.lexists(setup.root / rel) for rel in agent_card.CARD_FILES)

    def plan(self, setup: Setup) -> Sequence[Change]:
        config = _agents_config(setup)
        return [*config, *_generated(setup, config, _agents_marked(setup))]

    def finish(self, setup: Setup) -> Sequence[str]:  # noqa: ARG002 -- Piece's signature
        return []


PIECES: tuple[Piece, ...] = (
    AgentsPiece(),
    wiring_json.McpPiece(),
    wiring_json.HooksPiece(),
    wiring_git.GitHooksPiece(),
    wiring_git.CiPiece(),
)


def recorded_version(root: Path) -> str | None:
    """The release ``init`` recorded (``launcher.RECORD_REL``), which makes a run a later one; None when
    ``init`` has not set the repository up. ``Stop`` when the record cannot be read.
    """
    try:
        return launcher.read_record(root)
    except launcher.RecordError as exc:
        raise Stop(f"{exc}; init writes it, so delete it and run init again") from exc
