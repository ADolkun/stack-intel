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

A row the config cannot serve (its ``requires`` tables are missing) is not
rendered, so a docs-only repository gets no route lines. Moving a navigation
question to stack-intel is a change to ``PROVIDES`` and nothing else.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from stack_intel.config import DEFAULT_LAUNCHER, Config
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
ROUTING_MAX_LINES = 12
ROUTING_MAX_CHARS = 1200
CARD_MAX_CHARS: Mapping[Form, int] = {"session": 700, "subagent": 500}
INSTRUCTIONS_MAX_CHARS = 1500
INSTRUCTIONS_MAP_CHARS = 512

CARD_BUDGETS: Mapping[str, int] = {CARD_SESSION: CARD_MAX_CHARS["session"], CARD_SUBAGENT: CARD_MAX_CHARS["subagent"]}

# Placeholder in a CLI command; replaced with the `[agents] launcher`.
LAUNCHER = "{launcher}"

Surface = Literal["routing", "card", "instructions"]
_EVERYWHERE: tuple[Surface, ...] = ("routing", "card", "instructions")


@dataclass(frozen=True)
class Capability:
    """One question and what answers it. For a navigation row (``nav.*``) the
    question is the noun phrase the navigation lines join (``rename impact``).
    ``tools``: the MCP tools, or CLI commands starting with ``{launcher}``, that
    answer it when stack-intel is the provider. ``brief``: the wording of the
    cards and the instructions. ``requires``: config tables, all needed.
    ``languages``: the languages a navigation row covers. ``surfaces``: where the
    row is shown; none for a question no tool Claude Code has can answer."""

    key: str
    question: str
    brief: str
    tools: tuple[str, ...]
    requires: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    surfaces: tuple[Surface, ...] = _EVERYWHERE


NAV_LANGUAGES: tuple[str, ...] = ("python", "typescript")
LANGUAGE_NAMES: Mapping[str, str] = {"python": "Python", "typescript": "TypeScript"}
LANGUAGE_TABLES: Mapping[str, str] = {"python": "backend", "typescript": "frontend"}

CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        "routes.match",
        "Which backend handler a frontend call hits, and orphaned routes",
        "Frontend call to handler, orphan routes",
        ("route_match", "route_unmatched"),
        requires=("backend", "frontend"),
    ),
    Capability(
        "di.guards",
        "Which guards a route has, and which routes a dependency guards",
        "Route guards, routes a guard covers",
        ("di_deps", "di_reverse"),
        requires=("backend",),
    ),
    Capability(
        "docs.check",
        "Whether docs and agent files still match the code",
        "Docs and agent files vs code",
        (f"{LAUNCHER} doc-check",),
    ),
    Capability(
        "docs.impact",
        "What a change touches in docs and agent files",
        "Docs a change touches",
        (f"{LAUNCHER} doc-impact",),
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
        "Component render sites",
        ("jsx_usage",),
        requires=("frontend",),
        surfaces=("instructions",),
    ),
    Capability(
        "server.status",
        "Server health, staleness and analysis limits; refresh rebuilds every cache, to troubleshoot only",
        "Health and limits; refresh only to troubleshoot",
        ("status", "refresh"),
        surfaces=("instructions",),
    ),
    Capability(
        "nav.definition",
        "definitions",
        "definitions",
        ("symbol_resolve",),
        languages=NAV_LANGUAGES,
    ),
    Capability("nav.references", "references", "references", ("symbol_refs",), languages=NAV_LANGUAGES),
    Capability("nav.callers", "callers", "callers", ("symbol_refs",), languages=NAV_LANGUAGES),
    Capability("nav.rename_impact", "rename impact", "rename impact", ("symbol_refs",), languages=NAV_LANGUAGES),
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
# (config tables needed, text)
_INSTRUCTIONS_CAVEATS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("backend", "frontend"),
        'Results list what the analysis could not prove. A "confirmed" orphan is evidence, not proof: '
        "check a candidate with `rg` for string and non-call references.",
    ),
    ((), "Caches refresh themselves on file and config changes."),
)
_SUBAGENT_LEAD = "Use stack-intel:"
_SUBAGENT_REST = "Else: LSP (other languages, installed packages); known names or strings: `rg`."


def _tables(config: Config | None) -> frozenset[str]:
    """The config tables rows may require; None stands for a repository that has them all."""
    if config is None:
        return frozenset({"backend", "frontend", "docs"})
    return frozenset(config.tables)


def launcher_of(config: Config | None) -> str:
    return config.agents.launcher if config is not None and config.agents is not None else DEFAULT_LAUNCHER


def _provider(provides: Mapping[str, Mapping[str, Provider]], key: str, language: str) -> Provider:
    by_language = provides[key]
    return by_language.get(language, by_language["*"])


def _sentence_case(text: str) -> str:
    return text[:1].upper() + text[1:]


def _list(items: list[str], *, last: str = "and") -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} {last} {items[-1]}"


def _tools_text(tools: tuple[str, ...], launcher: str, prefix: str) -> str:
    """CLI commands as they are typed; MCP tools after ``prefix``."""
    spelled = [f"`{tool.replace(LAUNCHER, launcher)}`" for tool in tools]
    return ", ".join(spelled) if LAUNCHER in tools[0] else prefix + ", ".join(spelled)


Nav = Literal["both", "stack-intel", "lsp"]


def _navigation(
    tables: frozenset[str],
    provides: Mapping[str, Mapping[str, Provider]],
    *,
    brief: bool,
    prefix: str,
    parts: Nav = "both",
    files: bool = True,
) -> list[str]:
    """The navigation lines: languages that share their providers share a line.
    Each line names what stack-intel answers, then what stays with LSP; the last
    names every other language, which is LSP's. ``parts`` keeps one of the two."""
    languages = [language for language in NAV_LANGUAGES if LANGUAGE_TABLES[language] in tables]
    rows = [row for row in CAPABILITIES if row.key.startswith("nav.") and row.surfaces]
    groups: dict[tuple[Provider, ...], list[str]] = {}
    for language in languages:
        signature = tuple(_provider(provides, row.key, language) for row in rows)
        groups.setdefault(signature, []).append(language)
    join = (lambda items: ", ".join(items)) if brief else _list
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
            tools = ", ".join(f"`{tool}`" for tool in dict.fromkeys(tool for row in mine for tool in row.tools))
            scope = ", repository files" if files else ""
            where = f"({names}{scope})" if brief else f"of a {names} name in repository files"
            sentences.append(f"{_sentence_case(topics)} {where}: {prefix}{tools}.")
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


def _is_cli(row: Capability) -> bool:
    return any(LAUNCHER in tool for tool in row.tools)


def _lines(
    config: Config | None,
    provides: Mapping[str, Mapping[str, Provider]],
    surface: Surface,
    *,
    brief: bool,
    prefix: str,
    cli: bool | None = None,
    nav: Nav = "both",
    files: bool = True,
) -> list[str]:
    """The ``question: answer`` lines of ``surface`` in registry order, the
    navigation lines (``nav`` says which parts) where the first navigation row
    stands. ``cli``: only the rows answered by a command (True) or only the others (False)."""
    tables = _tables(config)
    launcher = launcher_of(config)
    lines: list[str] = []
    navigated = False
    for row in CAPABILITIES:
        if row.key.startswith("nav."):
            if not navigated and cli is not True:
                lines.extend(_navigation(tables, provides, brief=brief, prefix=prefix, parts=nav, files=files))
            navigated = True
        elif (
            surface in row.surfaces
            and all(table in tables for table in row.requires)
            and (cli is None or cli == _is_cli(row))
        ):
            lines.append(f"{row.brief if brief else row.question}: {_tools_text(row.tools, launcher, prefix)}.")
    return lines


def tool_names(config: Config | None, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> tuple[str, ...]:
    """The MCP tools the instructions name for ``config``."""
    tables = _tables(config)
    languages = [language for language in NAV_LANGUAGES if LANGUAGE_TABLES[language] in tables]
    names: list[str] = []
    for row in CAPABILITIES:
        if row.key.startswith("nav."):
            if any(_provider(provides, row.key, language) == "stack-intel" for language in languages):
                names.extend(row.tools)
        elif "instructions" in row.surfaces and all(table in tables for table in row.requires) and not _is_cli(row):
            names.extend(row.tools)
    return tuple(dict.fromkeys(names))


def routing_body(config: Config | None, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> str:
    """The lines of the ``agents`` region."""
    lines = _lines(config, provides, "routing", brief=False, prefix="stack-intel ")
    return "\n".join(["", _ROUTING_TITLE, "", *(f"- {line}" for line in (*lines, _RG)), ""])


def content_lines(text: str) -> int:
    """Lines that are not blank: what the line budget of the routing block counts."""
    return sum(1 for line in text.split("\n") if line.strip())


def render_routing(config: Config | None, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> str:
    """The ``AGENTS.md`` block: the ``agents`` region with its markers."""
    return wrap(ROUTING_KIND, routing_body(config, provides))


def card_text(config: Config | None, form: Form, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> str:
    """The text an agent reads from a card. The subagent card names what stack-intel
    answers and sends everything else to LSP and `rg` in one line."""
    if form == "session":
        lines = [*_lines(config, provides, "card", brief=True, prefix=""), _RG_BRIEF]
        return "\n".join([_ROUTING_TITLE, "", *(f"- {line}" for line in lines), ""])
    tables = _tables(config)
    navigates = any(LANGUAGE_TABLES[language] in tables for language in NAV_LANGUAGES)
    lines = [
        *_lines(config, provides, "card", brief=True, prefix="", nav="stack-intel", files=False),
        _SUBAGENT_REST if navigates else _RG_BRIEF,
    ]
    return "\n".join([_SUBAGENT_LEAD, *(f"- {line}" for line in lines)])


def render_card(config: Config | None, form: Form, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> str:
    """The file of a card form: Markdown for ``session``; for ``subagent`` the
    JSON a ``SubagentStart`` hook prints."""
    text = card_text(config, form, provides)
    if form == "session":
        return text
    hook = {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}}
    return json.dumps(hook, indent=2, ensure_ascii=False) + "\n"


def render_instructions(config: Config | None, provides: Mapping[str, Mapping[str, Provider]] = PROVIDES) -> str:
    """The MCP server instructions. ``config`` None names every tool."""
    tools = _lines(config, provides, "instructions", brief=True, prefix="", cli=False, nav="stack-intel")
    stays = _navigation(_tables(config), provides, brief=True, prefix="", parts="lsp")
    commands = _lines(config, provides, "instructions", brief=True, prefix="", cli=True)
    lines = [
        _INSTRUCTIONS_LEAD,
        *(f"- {line}" for line in tools),
        *(f"- {line}" for line in (*stays, _RG_BRIEF, *commands)),
    ]
    tables = _tables(config)
    caveats = [text for needs, text in _INSTRUCTIONS_CAVEATS if all(table in tables for table in needs)]
    return "\n".join([*lines, *caveats])


def generated(config: Config | None) -> Generated:
    """The ``agents`` region body and the two card files for ``config``."""
    return Generated(
        regions=((ROUTING_KIND, routing_body(config)),),
        files=((CARD_SESSION, render_card(config, "session")), (CARD_SUBAGENT, render_card(config, "subagent"))),
        fix=f"run {launcher_of(config)} doc-sync",
    )
