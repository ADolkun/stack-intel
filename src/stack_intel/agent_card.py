"""What an agent is told about stack-intel, generated from one capability registry.

``CAPABILITIES`` lists the questions stack-intel or the language server (LSP)
answers, and ``PROVIDES`` says which of the two answers each navigation
question, per language. Four texts are rendered from them, byte for byte
the same on every run:

- ``render_routing``: the block of an ``AGENTS.md`` or ``CLAUDE.md`` region of kind ``agents``;
- ``render_card``: the session card (Markdown) and the subagent card (the JSON
  a ``SubagentStart`` hook prints), under ``.stack-intel/``;
- ``render_instructions``: the MCP server instructions, whose first 512
  characters hold the question to tool map (a client that reads only those
  still gets every tool name).

A row the repository cannot serve (its ``requires`` tables are missing) is not
rendered, so a docs-only repository gets no route lines. ``python`` stands for
a repository that tracks a ``.py`` file of its own, whatever its config says: the
Python tools answer with or without ``[backend]``. Moving a navigation
question to stack-intel is a change to ``PROVIDES`` and nothing else.

``[agents] tools`` picks what the block and the cards name: MCP tools
(``"mcp"``, the default), or CLI commands (``"cli"``) after a lead line that
states the launcher once. The instructions name tools in both, since only an
MCP client receives them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, cast

from stack_intel.config import DEFAULT_LAUNCHER, AgentTools, Config
from stack_intel.doc_regions import Generated, wrap

Provider = Literal["stack-intel", "lsp"]
Form = Literal["session", "subagent"]

ROUTING_KIND = "agents"
CARD_SESSION = ".stack-intel/agent-card.md"
CARD_SUBAGENT = ".stack-intel/agent-card-subagent.json"
CARD_FILES = (CARD_SESSION, CARD_SUBAGENT)

# Characters. The routing block counts its marker lines but not its blank lines, a card its text
# (for the subagent card, the `additionalContext` string), the instructions
# their whole text; the first 512 of the instructions hold the tool map.
ROUTING_MAX_LINES = 13
ROUTING_MAX_CHARS = 1300
CARD_MAX_CHARS: Mapping[Form, int] = {"session": 700, "subagent": 600}
INSTRUCTIONS_MAX_CHARS = 1500
INSTRUCTIONS_MAP_CHARS = 512

CARD_BUDGETS: Mapping[str, int] = {CARD_SESSION: CARD_MAX_CHARS["session"], CARD_SUBAGENT: CARD_MAX_CHARS["subagent"]}

Surface = Literal["routing", "card", "instructions"]
_EVERYWHERE: tuple[Surface, ...] = ("routing", "card", "instructions")


@dataclass(frozen=True)
class Capability:
    """One question and what answers it. For a navigation row (``nav.*``) the
    question is the noun phrase the navigation lines join (``rename impact``).
    ``tools``: the MCP tools that answer it when stack-intel is the provider;
    none for a question only a command answers. ``commands``: the CLI commands
    that answer it, with their main argument and without the launcher; a brief
    text shows their first word. ``brief``: the wording of the cards and the
    instructions. ``requires``: config tables (or ``python``), all needed.
    ``languages``: the languages a navigation row covers. ``surfaces``: where the
    row is shown; none for a question no tool Claude Code has can answer.
    """

    key: str
    question: str
    brief: str
    tools: tuple[str, ...]
    commands: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    surfaces: tuple[Surface, ...] = _EVERYWHERE


NAV_LANGUAGES: tuple[str, ...] = ("python", "typescript")
LANGUAGE_NAMES: Mapping[str, str] = {"python": "Python", "typescript": "TypeScript"}
LANGUAGE_TABLES: Mapping[str, str] = {"python": "python", "typescript": "frontend"}

CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        "routes.match",
        "Which backend handler a frontend call hits, and orphaned routes",
        "Frontend call to handler, orphan routes",
        ("route_match", "route_unmatched"),
        ("route-match --path <path>", "route-unmatched"),
        requires=("backend", "frontend", "frontend.clients"),
    ),
    Capability(
        "di.guards",
        "Which guards a route has, and which routes a dependency guards",
        "Route guards, routes a guard covers",
        ("di_deps", "di_reverse"),
        ("di-deps --path <path>", "di-reverse <dependency>"),
        requires=("backend",),
    ),
    Capability(
        "code.protocols",
        "Which classes implement a Python Protocol, and the near misses",
        "Protocol implementers",
        ("protocol_implementers",),
        ("protocol-implementers --protocol <protocol>",),
        requires=("protocols",),
    ),
    Capability(
        "code.registries",
        "Which class provides a registry key",
        "Registry keys",
        ("registry_lookup",),
        ("registry-lookup --key <key>",),
        requires=("registries",),
    ),
    Capability(
        "docs.check",
        "Whether docs and agent files still match the code",
        "Docs and agent files vs code",
        (),
        ("doc-check",),
    ),
    Capability(
        "docs.impact",
        "What a change touches in docs and agent files",
        "Docs a change touches",
        (),
        ("doc-impact",),
    ),
    Capability(
        "docs.lookup",
        "Which docs name a file, route or symbol, and whether the mention still matches",
        "Docs naming a file, route or symbol",
        ("doc_refs",),
        requires=("docs",),
        surfaces=("instructions",),
    ),
    Capability(
        "jsx.usage",
        "Where a React component renders",
        "JSX render sites",
        ("jsx_usage",),
        requires=("frontend",),
        surfaces=("instructions",),
    ),
    Capability(
        "server.status",
        "Server health, staleness and analysis limits; refresh rebuilds every cache, to troubleshoot only",
        "Health, limits; refresh to troubleshoot",
        ("status", "refresh"),
        surfaces=("instructions",),
    ),
    Capability(
        "nav.definition",
        "definitions",
        "definitions",
        ("symbol_resolve",),
        ("symbol-resolve <name>",),
        languages=NAV_LANGUAGES,
    ),
    Capability(
        "nav.references", "references", "references", ("symbol_refs",), ("refs <name>",), languages=NAV_LANGUAGES
    ),
    Capability(
        "nav.callers", "callers", "callers", ("symbol_refs",), ("refs <name> --callers",), languages=NAV_LANGUAGES
    ),
    Capability(
        "nav.rename_impact",
        "rename impact",
        "rename impact",
        ("symbol_refs",),
        ("refs <name>",),
        languages=NAV_LANGUAGES,
    ),
    Capability("nav.rename_edits", "rename edits", "rename edits", (), languages=NAV_LANGUAGES, surfaces=()),
    Capability("nav.type", "types of expressions", "types", (), languages=NAV_LANGUAGES),
    Capability("nav.diagnostics", "errors while editing", "errors", (), languages=NAV_LANGUAGES),
)

# key -> language -> provider; "*" is every language not listed, which stays
# with LSP because no stack-intel analyzer reads it. The navigation questions
# of Python (`ty`) and TypeScript (the helper's `nav` mode) move to stack-intel by changing their entries.
_LSP: Mapping[str, Provider] = {"python": "lsp", "typescript": "lsp", "*": "lsp"}
_REFS: Mapping[str, Provider] = {"python": "stack-intel", "typescript": "stack-intel", "*": "lsp"}
PROVIDES: Mapping[str, Mapping[str, Provider]] = {
    **{c.key: {"*": "stack-intel"} for c in CAPABILITIES if not c.key.startswith("nav.")},
    "nav.definition": {"python": "stack-intel", "typescript": "stack-intel", "*": "lsp"},
    "nav.references": _REFS,
    "nav.callers": _REFS,
    # At LSP until `symbol_refs` tells an override from an unrelated same-named method and one real
    # rename has been checked against it.
    "nav.rename_impact": _LSP,
    "nav.rename_edits": _LSP,
    "nav.type": _LSP,
    "nav.diagnostics": _LSP,
}

_RG = "A known identifier or literal: `rg` with a path."
_RG_BRIEF = "Known identifier or literal: `rg`."
_ROUTING_TITLE = "## Which tool answers what"
_INSTALL_LSP = (
    "LSP needs the Claude Code code-intelligence plugins for {languages}; confirm a no-references answer with `rg`."
)
_INSTRUCTIONS_LEAD = "Call these by exact name:"
# Codex lists a server with deferred tools by the first line of its instructions alone, cut at 250
# characters, so that line says what the server is for.
INSTRUCTIONS_LEAD_CHARS = 250
_NAVIGATION_LEAD = "To trace code, get {navigation} Text: `rg`."
_DOCS_LEAD = "Before renaming or removing code, find the docs that name it: `doc_refs`. Text: `rg`."
# (config tables needed, text)
_INSTRUCTIONS_CAVEATS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("backend", "frontend", "frontend.clients"),
        (
            'Results list what the analysis could not prove. A "confirmed" orphan is evidence, not proof: '
            "check a candidate with `rg` for string and non-call references."
        ),
    ),
    ((), "Caches refresh themselves on file and config changes."),
)
_SUBAGENT_LEAD = "Use stack-intel MCP tools; commands: `{launcher} <command>`:"
_CLI_LEAD = "stack-intel runs as `{launcher} <command>`; `--help` after a command lists its options."
_CLI_SUBAGENT_LEAD = "Use stack-intel, as `{launcher} <command>`:"
# `init`'s locked launcher fails when uv finds no solution for the newest release's locked set (a yanked or
# refused pin); the same release unlocked then runs.
_UNLOCKED = "If uv finds no solution for `stack-intel[locked]`, use `{unlocked}`."
_SUBAGENT_REST = "Else: LSP (other languages, packages); names or strings: `rg`."


def _tables(config: Config | None, *, python: bool | None, protocols: bool | None = None) -> frozenset[str]:
    """The config tables rows may require (``frontend.clients`` included), ``python`` when the repository
    has Python and ``protocols`` when a class of it is a Protocol; None stands for a repository that has them
    all. ``python`` None follows ``[backend]``, for a caller that has no repository to look at, and
    ``protocols`` None follows ``python``.
    """
    if config is None:
        return frozenset({"backend", "frontend", "frontend.clients", "docs", "python", "protocols", "registries"})
    has_python = "backend" in config.tables if python is None else python
    return frozenset(
        {
            *config.tables,
            *(() if config.missing("frontend.clients") else ("frontend.clients",)),
            *(("python",) if has_python else ()),
            *(("protocols",) if has_python and protocols is not False else ()),
        }
    )


def launcher_of(config: Config | None) -> str:
    return config.agents.launcher if config is not None and config.agents is not None else DEFAULT_LAUNCHER


def tools_of(config: Config | None) -> AgentTools:
    return config.agents.tools if config is not None and config.agents is not None else "mcp"


def _provider(provides: Mapping[str, Mapping[str, Provider]], key: str, language: str) -> Provider:
    by_language = provides[key]
    return by_language.get(language, by_language["*"])


def _sentence_case(text: str) -> str:
    return text[:1].upper() + text[1:]


def _list(items: list[str], *, last: str = "and") -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} {last} {items[-1]}"


@dataclass(frozen=True)
class _Spelling:
    """How a text names what answers a row: ``tools`` says MCP tools or CLI
    commands; ``prefix`` goes before MCP tools; ``brief`` shows a command's first word.
    """

    tools: AgentTools
    launcher: str
    prefix: str
    brief: bool
    launcher_once: bool = False

    def answer(self, rows: Sequence[Capability]) -> str:
        """In MCP texts a row only a command answers shows it after the launcher;
        CLI texts and the MCP subagent card state the launcher once, in their lead line.
        """
        if self.tools == "cli":
            names = (command.split(" ", 1)[0] if self.brief else command for row in rows for command in row.commands)
            return ", ".join(f"`{name}`" for name in dict.fromkeys(names))
        tools = dict.fromkeys(tool for row in rows for tool in row.tools)
        if tools:
            return self.prefix + ", ".join(f"`{tool}`" for tool in tools)
        launcher = "" if self.launcher_once else f"{self.launcher} "
        return ", ".join(f"`{launcher}{command}`" for row in rows for command in row.commands)


def _spelling(config: Config | None, *, prefix: str, brief: bool, tools: AgentTools | None = None) -> _Spelling:
    return _Spelling(tools or tools_of(config), launcher_of(config), prefix, brief)


Nav = Literal["both", "stack-intel", "lsp"]


def _navigation(
    tables: frozenset[str],
    provides: Mapping[str, Mapping[str, Provider]],
    spelling: _Spelling,
    *,
    parts: Nav = "both",
    files: bool = True,
) -> list[str]:
    """The navigation lines: languages that share their providers share a line.
    Each line names what stack-intel answers, then what stays with LSP; the last
    names every other language, which is LSP's. ``parts`` keeps one of the two.
    """
    brief = spelling.brief
    languages = [language for language in NAV_LANGUAGES if LANGUAGE_TABLES[language] in tables]
    rows = [row for row in CAPABILITIES if row.key.startswith("nav.") and row.surfaces]
    groups: dict[tuple[Provider, ...], list[str]] = {}
    for language in languages:
        signature = tuple(_provider(provides, row.key, language) for row in rows)
        groups.setdefault(signature, []).append(language)
    join = ", ".join if brief else _list
    lines: list[str] = []
    for index, (signature, group) in enumerate(groups.items()):
        names = _list([LANGUAGE_NAMES[language] for language in group], last="or")
        mine = [row for row, provider in zip(rows, signature, strict=True) if provider == "stack-intel"]
        theirs = [row for row, provider in zip(rows, signature, strict=True) if provider == "lsp"]
        rest = [row.brief if brief else row.question for row in theirs]
        other = "other languages, installed packages" if brief else "every other language and installed packages"
        closes = index == len(groups) - 1
        if closes and len(groups) == 1:
            rest.extend(
                ["other languages", "installed packages"] if brief else ["every other language", "installed packages"]
            )
        sentences: list[str] = []
        if mine and parts != "lsp":
            topics = join([row.brief if brief else row.question for row in mine])
            scope = ", repository files" if files else ""
            where = f"({names}{scope})" if brief else f"of a {names} name in repository files"
            sentences.append(f"{_sentence_case(topics)} {where}: {spelling.answer(mine)}.")
        if rest and parts != "stack-intel":
            if mine and len(groups) == 1:
                sentences.append(f"{_sentence_case(join(rest))}: LSP.")
            elif brief:
                sentences.append(f"{_sentence_case(join(rest))} ({names}): LSP.")
            else:
                sentences.append(f"For a {names} name, {join(rest)}: LSP.")
            if closes and len(groups) > 1:
                sentences.append(f"{_sentence_case(other)}: LSP.")
        if sentences:
            lines.append(" ".join(sentences))
    if lines and not brief and parts != "stack-intel":
        installed = _list([LANGUAGE_NAMES[language] for language in languages])
        lines.append(_INSTALL_LSP.format(languages=installed))
    return lines


def _lines(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]],
    surface: Surface,
    spelling: _Spelling,
    *,
    python: bool | None,
    protocols: bool | None = None,
    answered_by: Literal["tool", "command"] | None = None,
    nav: Nav = "both",
    files: bool = True,
) -> list[str]:
    """The ``question: answer`` lines of ``surface`` in registry order, the
    navigation lines (``nav`` says which parts) where the first navigation row
    stands. ``answered_by``: only the rows an MCP tool answers, or only those only a command answers.
    """
    tables = _tables(config, python=python, protocols=protocols)
    lines: list[str] = []
    navigated = False
    for row in CAPABILITIES:
        if row.key.startswith("nav."):
            if not navigated and answered_by != "command":
                lines.extend(_navigation(tables, provides, spelling, parts=nav, files=files))
            navigated = True
        elif (
            surface in row.surfaces
            and all(table in tables for table in row.requires)
            and (answered_by is None or answered_by == ("tool" if row.tools else "command"))
        ):
            lines.append(f"{row.brief if spelling.brief else row.question}: {spelling.answer([row])}.")
    return lines


def tool_names(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> tuple[str, ...]:
    """The MCP tools the instructions name for ``config``."""
    tables = _tables(config, python=python, protocols=protocols)
    languages = [language for language in NAV_LANGUAGES if LANGUAGE_TABLES[language] in tables]
    names: list[str] = []
    for row in CAPABILITIES:
        if row.key.startswith("nav."):
            if any(_provider(provides, row.key, language) == "stack-intel" for language in languages):
                names.extend(row.tools)
        elif "instructions" in row.surfaces and all(table in tables for table in row.requires):
            names.extend(row.tools)
    return tuple(dict.fromkeys(names))


def _cli_lead(config: Config | None) -> list[str]:
    """The line that states the launcher once, in a CLI text; none in an MCP text."""
    return [_CLI_LEAD.format(launcher=launcher_of(config))] if tools_of(config) == "cli" else []


def _unlocked(config: Config | None) -> list[str]:
    """The line that gives ``init``'s launcher's unlocked fallback; none for any other launcher. A CLI text
    adds it to the lead line, which names the launcher.
    """
    # Imported here: the launcher module's imports lead back to this one.
    from stack_intel import launcher

    at = launcher.parse(launcher_of(config))
    return [_UNLOCKED.format(unlocked=at.unlocked)] if at is not None else []


def routing_body(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> str:
    """The lines of the ``agents`` region."""
    lines = _lines(
        config,
        provides,
        "routing",
        _spelling(config, prefix="stack-intel ", brief=False),
        python=python,
        protocols=protocols,
    )
    lead, unlocked = _cli_lead(config), _unlocked(config)
    if lead and unlocked:
        lead, unlocked = [f"{lead[0]} {unlocked[0]}"], cast("list[str]", [])
    every = (*lead, *lines, *unlocked, _RG)
    return "\n".join(["", _ROUTING_TITLE, "", *(f"- {line}" for line in every), ""])


def content_lines(text: str) -> int:
    """Lines that are not blank: what the line budget of the routing block counts."""
    return sum(1 for line in text.split("\n") if line.strip())


def render_routing(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> str:
    """The ``AGENTS.md`` block: the ``agents`` region with its markers."""
    return wrap(ROUTING_KIND, routing_body(config, provides, python=python, protocols=protocols))


def card_text(
    config: Config | None,
    form: Form,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> str:
    """The text an agent reads from a card. The subagent card names what stack-intel
    answers and sends everything else to LSP and `rg` in one line.
    """
    spelling = _spelling(config, prefix="", brief=True)
    if form == "session":
        lines = [
            *_cli_lead(config),
            *_lines(config, provides, "card", spelling, python=python, protocols=protocols),
            _RG_BRIEF,
        ]
        return "\n".join([_ROUTING_TITLE, "", *(f"- {line}" for line in lines), ""])
    tables = _tables(config, python=python, protocols=protocols)
    navigates = any(LANGUAGE_TABLES[language] in tables for language in NAV_LANGUAGES)
    spelling = replace(spelling, launcher_once=True)
    lines = [
        *_lines(config, provides, "card", spelling, python=python, protocols=protocols, nav="stack-intel", files=False),
        _SUBAGENT_REST if navigates else _RG_BRIEF,
    ]
    lead = (_CLI_SUBAGENT_LEAD if spelling.tools == "cli" else _SUBAGENT_LEAD).format(launcher=spelling.launcher)
    return "\n".join([lead, *(f"- {line}" for line in lines)])


def render_card(
    config: Config | None,
    form: Form,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> str:
    """The file of a card form: Markdown for ``session``; for ``subagent`` the
    JSON a ``SubagentStart`` hook prints.
    """
    text = card_text(config, form, provides, python=python, protocols=protocols)
    if form == "session":
        return text
    hook = {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}}
    return json.dumps(hook, indent=2, ensure_ascii=False) + "\n"


def render_instructions(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]] = PROVIDES,
    *,
    python: bool | None = None,
    protocols: bool | None = None,
) -> str:
    """The MCP server instructions. ``config`` None names every tool."""
    spelling = _spelling(config, prefix="", brief=True, tools="mcp")
    tools = _lines(
        config,
        provides,
        "instructions",
        spelling,
        python=python,
        protocols=protocols,
        answered_by="tool",
        nav="stack-intel",
    )
    stays = _navigation(_tables(config, python=python, protocols=protocols), provides, spelling, parts="lsp")
    commands = _lines(
        config, provides, "instructions", spelling, python=python, protocols=protocols, answered_by="command"
    )
    navigation = _navigation(
        _tables(config, python=python, protocols=protocols), provides, spelling, parts="stack-intel"
    )
    lead = [_INSTRUCTIONS_LEAD]
    rest = [*stays, _RG_BRIEF, *commands]
    if len(navigation) == 1:
        line = navigation[0]
        lead = [_NAVIGATION_LEAD.format(navigation=line[0].lower() + line[1:])]
        tools = [tool for tool in tools if tool != line]
    elif not navigation and "docs" in _tables(config, python=python, protocols=protocols):
        lead = [_DOCS_LEAD, _INSTRUCTIONS_LEAD]
    lines = [
        *lead,
        *(f"- {line}" for line in tools),
        *(f"- {line}" for line in rest),
    ]
    tables = _tables(config, python=python, protocols=protocols)
    caveats = [text for needs, text in _INSTRUCTIONS_CAVEATS if all(table in tables for table in needs)]
    return "\n".join([*lines, *caveats])


def inputs(config: Config | None, *, python: bool | None = None) -> str:
    """What of ``config`` and the repository the routing block and the cards depend on, scheme v1 of
    ``generated_record``. Every value shows in the texts, so a change that moves one also changes them. ``launcher`` and
    ``tools`` are what the config sets, None when it sets nothing, so a release that changes a default words the text
    differently for the same inputs. A renderer that starts reading anything else needs a new scheme. Whether the
    repository has a Protocol class is left out on purpose: the first one would then fail the docs check of a
    repository that changed no setup, and without it the old text reads as another release's, a note.
    """
    tables = _tables(config, python=python)
    routes = next(row for row in CAPABILITIES if row.key == "routes.match")
    launcher, tools = launcher_of(config), tools_of(config)
    given = config.agents.given if config is not None and config.agents is not None else frozenset()
    shown = {
        "backend": "backend" in tables,
        "frontend": "frontend" in tables,
        "python": "python" in tables,
        "registries": "registries" in tables,
        "routes": all(table in tables for table in routes.requires),
        "launcher": launcher if "launcher" in given or launcher != DEFAULT_LAUNCHER else None,
        "tools": tools if "tools" in given or tools != "mcp" else None,
    }
    return json.dumps(shown, ensure_ascii=False)


def generated(config: Config | None, *, python: bool | None = None, protocols: bool | None = None) -> Generated:
    """The ``agents`` region body and the two card files for ``config``, in a repository that has Python
    when ``python`` says so (None: when ``config`` has ``[backend]``).
    """
    # Imported here: the launcher module's imports lead back to this one.
    from stack_intel import launcher

    return Generated(
        regions=((ROUTING_KIND, routing_body(config, python=python, protocols=protocols)),),
        files=(
            (CARD_SESSION, render_card(config, "session", python=python, protocols=protocols)),
            (CARD_SUBAGENT, render_card(config, "subagent", python=python, protocols=protocols)),
        ),
        fix=launcher.sync_fix(launcher_of(config)),
        record_fix=launcher.record_fix(launcher_of(config)),
        inputs=inputs(config, python=python),
    )
