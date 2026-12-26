"""The capability registry and the texts rendered from it: the AGENTS.md block,
the two agent cards and the MCP server instructions.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest
from fixture_repo import git_init, write

from stack_intel import agent_card, cli, doc_regions, launcher
from stack_intel.agent_card import (
    CAPABILITIES,
    CARD_MAX_CHARS,
    INSTRUCTIONS_MAP_CHARS,
    INSTRUCTIONS_MAX_CHARS,
    PROVIDES,
    ROUTING_MAX_CHARS,
    ROUTING_MAX_LINES,
    Form,
    Provider,
)
from stack_intel.config import Config, ConfigError, parse_config
from stack_intel.repo_files import list_repo_files

BACKEND = 'root = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n'
FRONTEND_TABLE = 'root = "frontend"\ntsconfig = "frontend/tsconfig.json"\n'
FRONTEND = f'{FRONTEND_TABLE}\n[[frontend.clients]]\nkind = "global"\nname = "fetch"\n'
DOCS = 'scope = ["docs/**/*.md"]\n'

SHAPES = {
    "docs-only": f"[docs]\n{DOCS}",
    "backend-only": f"[backend]\n{BACKEND}",
    "frontend-only": f"[frontend]\n{FRONTEND}",
    "backend-and-frontend": f"[backend]\n{BACKEND}\n[frontend]\n{FRONTEND}\n[docs]\n{DOCS}",
    "no-clients": f"[backend]\n{BACKEND}\n[frontend]\n{FRONTEND_TABLE}\n[docs]\n{DOCS}",
}
ALL_TOOLS = (
    "route_match",
    "route_unmatched",
    "di_deps",
    "di_reverse",
    "protocol_implementers",
    "registry_lookup",
    "doc_refs",
    "jsx_usage",
    "status",
    "refresh",
    "symbol_resolve",
    "symbol_refs",
)


def config(shape: str, agents: str = "") -> Config:
    return parse_config(SHAPES[shape] + agents)


FULL = config("backend-and-frontend")
REGISTRY = '\n[[registries]]\nname = "plugin"\nconstructor = "PluginSpec"\nkey = "name"\n'


def flipped(*keys: str, language: str = "python") -> Mapping[str, Mapping[str, Provider]]:
    """The registry with only ``keys`` of ``language`` at stack-intel, among the reference questions."""
    changed = {key: dict(by_language) for key, by_language in unflipped().items()}
    for key in keys:
        changed[key][language] = "stack-intel"
    return changed


NAV_KEYS = ("nav.references", "nav.callers", "nav.rename_impact")


def both_flipped() -> Mapping[str, Mapping[str, Provider]]:
    changed = {key: dict(by_language) for key, by_language in flipped(*NAV_KEYS).items()}
    for key in NAV_KEYS:
        changed[key]["typescript"] = "stack-intel"
    return changed


def unflipped() -> Mapping[str, Mapping[str, Provider]]:
    """The registry with every reference question at LSP, as it was before `symbol_refs`."""
    changed = {key: dict(by_language) for key, by_language in PROVIDES.items()}
    for key in NAV_KEYS:
        changed[key]["python"] = changed[key]["typescript"] = "lsp"
    return changed


FLIP_STATES: dict[str, Mapping[str, Mapping[str, Provider]]] = {
    "none-flipped": unflipped(),
    "today": PROVIDES,
    "python-flipped": flipped(*NAV_KEYS),
    "both-flipped": both_flipped(),
}
LAUNCHERS = ("stack-intel", "uv run stack-intel")
REAL_LAUNCHERS = (*LAUNCHERS, "uv run --project tools/stack-intel --frozen stack-intel")
CLI = '\n[agents]\ntools = "cli"\n'


def content(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def lines_only_in(first: str, second: str) -> list[str]:
    return [line for line in first.splitlines() if line not in second.splitlines()]


def test_every_capability_has_providers_and_keys_are_unique() -> None:
    keys = [capability.key for capability in CAPABILITIES]
    assert len(keys) == len(set(keys))
    assert set(PROVIDES) == set(keys)


def test_a_language_without_a_stack_intel_analyzer_stays_with_lsp() -> None:
    assert {by_language["*"] for key, by_language in PROVIDES.items() if key.startswith("nav.")} == {"lsp"}


def test_navigation_rows_cover_python_and_typescript() -> None:
    nav = [capability for capability in CAPABILITIES if capability.key.startswith("nav.")]
    assert {capability.languages for capability in nav} == {("python", "typescript")}
    assert {key: PROVIDES[key]["python"] for key in ("nav.definition", *NAV_KEYS)} == {
        "nav.definition": "stack-intel",
        "nav.references": "stack-intel",
        "nav.callers": "stack-intel",
        "nav.rename_impact": "lsp",
    }
    assert {key: PROVIDES[key]["typescript"] for key in NAV_KEYS} == {
        "nav.references": "stack-intel",
        "nav.callers": "stack-intel",
        "nav.rename_impact": "lsp",
    }


ROUTING_FULL = """\
<!-- stack-intel:begin agents -->

## Which tool answers what

- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`.
- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- Definitions, references and callers of a Python or TypeScript name in repository files: stack-intel \
`symbol_resolve`, `symbol_refs`. Rename impact, types of expressions, errors while editing, every other language and \
installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with \
`rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
"""


def test_the_routing_block_of_a_full_repository() -> None:
    assert agent_card.render_routing(FULL) == ROUTING_FULL


def test_a_docs_only_repository_gets_no_route_di_or_navigation_lines() -> None:
    block = agent_card.render_routing(config("docs-only"))
    assert content(block)[2:-1] == [
        "- Whether docs and agent files still match the code: `stack-intel doc-check`.",
        "- What a change touches in docs and agent files: `stack-intel doc-impact`.",
        "- A known identifier or literal: `rg` with a path.",
    ]


def test_a_backend_only_repository_names_python_and_no_route_match() -> None:
    block = agent_card.render_routing(config("backend-only"))
    assert "`di_deps`" in block
    assert "route_match" not in block
    assert (
        "Definitions, references and callers of a Python name in repository files: "
        "stack-intel `symbol_resolve`, `symbol_refs`. Rename impact, types of expressions" in block
    )
    assert "TypeScript" not in block
    assert "plugins for Python;" in block


def test_a_frontend_without_clients_gets_no_route_match_anywhere() -> None:
    cfg = config("no-clients")
    assert not {"route_match", "route_unmatched"} & set(agent_card.tool_names(cfg))
    texts = [agent_card.render_routing(cfg), agent_card.render_instructions(cfg)]
    texts += [agent_card.render_card(cfg, form) for form in ("session", "subagent")]
    for text in texts:
        assert "route_match" not in text
        assert "route_unmatched" not in text
        assert "`di_deps`" in text
        assert "orphan" not in text
    assert "orphan" in agent_card.render_instructions(FULL)
    route_row = (
        "- Which backend handler a frontend call hits, and orphaned routes: "
        "stack-intel `route_match`, `route_unmatched`.\n"
    )
    assert route_row in ROUTING_FULL
    assert agent_card.render_routing(cfg) == ROUTING_FULL.replace(route_row, "")


def test_python_files_without_a_backend_table_get_the_protocol_row_and_python_navigation() -> None:
    cfg = config("docs-only")
    assert "protocol_implementers" not in agent_card.render_routing(cfg)
    block = agent_card.render_routing(cfg, python=True)
    assert (
        "- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`."
        in block
    )
    assert "Definitions, references and callers of a Python name in repository files" in block
    assert "protocol_implementers" in agent_card.tool_names(cfg, python=True)
    assert "protocol_implementers" in agent_card.card_text(cfg, "subagent", python=True)
    assert '"python": true' in agent_card.inputs(cfg, python=True)
    assert agent_card.generated(cfg, python=True) != agent_card.generated(cfg)


def test_a_registries_entry_gets_the_registry_row_everywhere() -> None:
    cfg = config("docs-only", REGISTRY)
    for text in (agent_card.render_routing(FULL), agent_card.render_instructions(FULL), agent_card.inputs(FULL)):
        assert "registry_lookup" not in text
    block = agent_card.render_routing(cfg)
    assert "- Which class provides a registry key: stack-intel `registry_lookup`." in block
    assert "- Registry keys: `registry_lookup`." in agent_card.render_instructions(cfg)
    for form in ("session", "subagent"):
        assert "Registry keys: `registry_lookup`." in agent_card.card_text(cfg, form)
    cli = config("docs-only", '\n[agents]\ntools = "cli"\n' + REGISTRY)
    assert "- Which class provides a registry key: `registry-lookup --key <key>`." in agent_card.render_routing(cli)
    assert '"registries": true' in agent_card.inputs(cfg)
    assert agent_card.generated(cfg) != agent_card.generated(config("docs-only"))


def test_a_backend_table_in_a_repository_without_python_files_gets_no_python_row() -> None:
    cfg = config("backend-only")
    for text in (agent_card.render_routing(cfg, python=False), agent_card.render_instructions(cfg, python=False)):
        assert "protocol_implementers" not in text
        assert "symbol_resolve" not in text
        assert "`di_deps`" in text


def test_a_frontend_only_repository_names_typescript_and_no_di() -> None:
    block = agent_card.render_routing(config("frontend-only"))
    assert "di_deps" not in block
    assert "route_match" not in block
    assert (
        "Definitions, references and callers of a TypeScript name in repository files: "
        "stack-intel `symbol_resolve`, `symbol_refs`. Rename impact, types of expressions" in block
    )
    assert "Python" not in block


@pytest.mark.parametrize("shape", SHAPES)
def test_the_routing_block_stays_within_its_budget(shape: str) -> None:
    block = agent_card.render_routing(config(shape))
    assert agent_card.content_lines(block) <= ROUTING_MAX_LINES
    assert len(block) <= ROUTING_MAX_CHARS


def test_the_routing_block_is_spaced_the_way_a_formatter_leaves_it() -> None:
    lines = agent_card.render_routing(FULL).split("\n")
    assert lines[1] == ""
    assert lines[2].startswith("## ")
    assert lines[3] == ""
    assert lines[4].startswith("- ")
    assert lines[-3] == ""
    assert lines[-2].startswith("<!-- stack-intel:end")
    assert lines[-1] == ""


def test_a_region_without_the_blank_lines_is_still_current() -> None:
    generated = agent_card.generated(FULL)
    squeezed = "\n".join(content(generated.regions[0][1]))
    assert squeezed != generated.regions[0][1]
    assert doc_regions.same_lines(squeezed, generated.regions[0][1])


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("form", ["session", "subagent"])
def test_a_card_stays_within_its_budget(shape: str, form: Form) -> None:
    assert len(agent_card.card_text(config(shape), form)) <= CARD_MAX_CHARS[form]


@pytest.mark.parametrize("launcher", LAUNCHERS)
@pytest.mark.parametrize("state", FLIP_STATES)
@pytest.mark.parametrize("shape", SHAPES)
def test_every_text_fits_its_budget_in_every_flip_state_with_a_realistic_launcher(
    shape: str, state: str, launcher: str
) -> None:
    cfg = config(shape, f'\n[agents]\nlauncher = "{launcher}"\n')
    provides = FLIP_STATES[state]
    block = agent_card.render_routing(cfg, provides)
    assert len(block) <= ROUTING_MAX_CHARS
    assert agent_card.content_lines(block) <= ROUTING_MAX_LINES
    for form in ("session", "subagent"):
        assert len(agent_card.card_text(cfg, form, provides)) <= CARD_MAX_CHARS[form], form
    text = agent_card.render_instructions(cfg, provides)
    assert len(text) <= INSTRUCTIONS_MAX_CHARS
    names = agent_card.tool_names(cfg, provides)
    assert [name for name in names if f"`{name}`" not in text[:INSTRUCTIONS_MAP_CHARS]] == []


def test_the_session_card_is_markdown_under_a_heading() -> None:
    text = agent_card.render_card(FULL, "session")
    assert text.startswith("## Which tool answers what\n\n- ")
    assert text.endswith("\n")
    assert "- Frontend call to handler, orphan routes: `route_match`, `route_unmatched`." in text
    assert (
        "- Definitions, references, callers (Python or TypeScript, repository files): `symbol_resolve`, "
        "`symbol_refs`. Rename impact, types, errors, other languages, installed packages: LSP." in text
    )


def test_the_subagent_card_is_the_json_a_hook_prints() -> None:
    text = agent_card.render_card(FULL, "subagent")
    assert text.endswith("\n")
    assert json.loads(text) == {
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": agent_card.card_text(FULL, "subagent"),
        }
    }
    assert agent_card.card_text(FULL, "subagent").startswith(
        "Use stack-intel MCP tools; commands: `stack-intel <command>`:\n- "
    )


def test_the_subagent_card_sends_everything_else_to_lsp_and_rg() -> None:
    lines = agent_card.card_text(FULL, "subagent").splitlines()
    assert lines[-1] == "- Else: LSP (other languages, packages); names or strings: `rg`."
    assert not any("LSP" in line for line in lines[:-1])


def test_the_cards_name_the_same_tools_as_the_block() -> None:
    for tool in ("route_match", "di_reverse", "symbol_resolve", "doc-check", "doc-impact"):
        assert f"`{tool}`" in agent_card.card_text(FULL, "subagent")
        assert tool in agent_card.render_routing(FULL)
    for command in ("stack-intel doc-check", "stack-intel doc-impact"):
        assert f"`{command}`" in agent_card.render_routing(FULL)


@pytest.mark.parametrize("shape", SHAPES)
def test_the_instructions_name_every_configured_tool_in_their_first_512_characters(shape: str) -> None:
    cfg = config(shape)
    text = agent_card.render_instructions(cfg)
    head = text[:INSTRUCTIONS_MAP_CHARS]
    names = agent_card.tool_names(cfg)
    assert names
    assert [name for name in names if f"`{name}`" not in head] == []
    assert len(text) <= INSTRUCTIONS_MAX_CHARS


def test_the_instructions_of_a_full_repository_name_all_twelve_tools() -> None:
    assert agent_card.tool_names(config("backend-and-frontend", REGISTRY)) == ALL_TOOLS
    assert agent_card.tool_names(None) == ALL_TOOLS
    assert agent_card.tool_names(FULL) == tuple(name for name in ALL_TOOLS if name != "registry_lookup")


def test_the_instructions_of_a_docs_only_repository_name_no_analysis_tool() -> None:
    names = agent_card.tool_names(config("docs-only"))
    assert names == ("doc_refs", "status", "refresh")
    text = agent_card.render_instructions(config("docs-only"))
    assert not any(name in text for name in ("di_deps", "route_match", "jsx_usage", "symbol_resolve"))


def test_the_instructions_are_honest_about_what_stays_with_lsp() -> None:
    text = agent_card.render_instructions(FULL)
    assert "- Rename impact, types, errors, other languages, installed packages: LSP." in text
    assert "(Python or TypeScript, repository files): `symbol_resolve`, `symbol_refs`." in text
    assert 'A "confirmed" orphan is evidence, not proof' in text
    assert "confirmed" not in agent_card.render_instructions(config("docs-only"))


@pytest.mark.parametrize("shape", SHAPES)
def test_the_texts_are_byte_for_byte_the_same_on_every_run(shape: str) -> None:
    first, second = config(shape), config(shape)
    assert agent_card.generated(first) == agent_card.generated(second)
    assert agent_card.render_routing(first) == agent_card.render_routing(second)
    assert agent_card.render_instructions(first) == agent_card.render_instructions(second)


@pytest.mark.parametrize("shape", SHAPES)
def test_the_texts_hold_no_run_dependent_value(shape: str) -> None:
    generated = agent_card.generated(config(shape))
    for text in (body for _, body in generated.regions + generated.files):
        assert "\r" not in text
        assert "\t" not in text
        assert not any(line != line.rstrip() for line in text.splitlines())
        assert "/Users/" not in text
        assert "/tmp/" not in text


def test_generated_holds_the_agents_region_and_both_card_files() -> None:
    generated = agent_card.generated(FULL)
    assert generated.body("agents") == agent_card.routing_body(FULL)
    assert generated.file(agent_card.CARD_SESSION) == agent_card.render_card(FULL, "session")
    assert generated.file(agent_card.CARD_SUBAGENT) == agent_card.render_card(FULL, "subagent")
    assert generated.body("routes") is None
    assert generated.file("elsewhere.md") is None


def test_moving_one_navigation_question_to_stack_intel_changes_only_the_navigation_lines() -> None:
    start = unflipped()
    changed = {key: dict(by_language) for key, by_language in start.items()}
    changed["nav.references"]["python"] = "stack-intel"
    outputs = {
        "routing": (agent_card.render_routing(FULL, start), agent_card.render_routing(FULL, changed)),
        "session": (
            agent_card.render_card(FULL, "session", start),
            agent_card.render_card(FULL, "session", changed),
        ),
        "subagent": (
            agent_card.render_card(FULL, "subagent", start),
            agent_card.render_card(FULL, "subagent", changed),
        ),
        "instructions": (agent_card.render_instructions(FULL, start), agent_card.render_instructions(FULL, changed)),
    }
    for name, (before, after) in outputs.items():
        assert "symbol_refs" not in before, name
        assert "symbol_refs" in after, name
        for line in (*lines_only_in(before, after), *lines_only_in(after, before)):
            assert (
                "LSP" in line or "symbol_" in line or "name:" in line or "(Python" in line or "(TypeScript" in line
            ), (
                name,
                line,
            )
        assert len(before.splitlines()) <= len(after.splitlines()) <= len(before.splitlines()) + 3, name


def test_the_lsp_sentence_of_a_language_names_the_language_first_after_a_flip() -> None:
    block = agent_card.render_routing(FULL, flipped("nav.references", "nav.callers", "nav.rename_impact"))
    assert "For a Python name, types of expressions and errors while editing: LSP." in block
    assert (
        "For a TypeScript name, references, callers, rename impact, types of expressions and errors while editing: LSP."
        in block
    )
    assert " of a Python name: LSP" not in block


def test_python_and_typescript_render_on_separate_lines_between_the_two_flips() -> None:
    changed = flipped("nav.references", "nav.callers", "nav.rename_impact")
    block = agent_card.render_routing(FULL, changed)
    python = next(line for line in block.splitlines() if "Python name" in line)
    assert "symbol_refs" in python
    assert "TypeScript" not in python
    assert "Every other language and installed packages: LSP." in block
    assert (
        "TypeScript name in repository files: stack-intel `symbol_resolve`. For a TypeScript name, references" in block
    )


def test_when_both_languages_move_the_navigation_is_one_line_with_both_tools() -> None:
    both = flipped("nav.references", "nav.callers", "nav.rename_impact")
    both = {key: dict(by_language) for key, by_language in both.items()}
    for key in ("nav.references", "nav.callers", "nav.rename_impact"):
        both[key]["typescript"] = "stack-intel"
    block = agent_card.render_routing(FULL, both)
    navigation = [line for line in block.splitlines() if "symbol_refs" in line]
    assert navigation == [
        (
            "- Definitions, references, callers and rename impact of a Python or TypeScript name in repository files: "
            "stack-intel `symbol_resolve`, `symbol_refs`. Types of expressions, errors while editing, "
            "every other language and installed packages: LSP."
        )
    ]
    assert "symbol_refs" in agent_card.tool_names(FULL, both)


def test_the_launcher_is_the_command_prefix_every_text_shows() -> None:
    cfg = config("backend-and-frontend", '\n[agents]\nlauncher = "uv run stack-intel"\n')
    assert cfg.agents is not None
    assert cfg.agents.launcher == "uv run stack-intel"
    for text in (
        agent_card.render_routing(cfg),
        agent_card.card_text(cfg, "session"),
        agent_card.render_instructions(cfg),
    ):
        assert "`uv run stack-intel doc-check`" in text
        assert "`uv run stack-intel doc-impact`" in text
        assert "`stack-intel doc-check`" not in text
    subagent = agent_card.card_text(cfg, "subagent")
    assert subagent.startswith("Use stack-intel MCP tools; commands: `uv run stack-intel <command>`:\n")
    assert "`doc-check`" in subagent
    assert "`doc-impact`" in subagent
    assert "`route_match`" in agent_card.render_routing(cfg)


def test_the_stale_fix_names_the_launcher() -> None:
    cfg = config("docs-only", '\n[agents]\nlauncher = "uv run stack-intel"\n')
    assert agent_card.generated(cfg).fix == "run uv run stack-intel doc-sync"
    assert agent_card.generated(FULL).fix == "run stack-intel doc-sync"


def test_the_stale_fix_of_a_launcher_at_another_release_runs_init(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "running_version", lambda: "0.3.0rc7")
    cfg = config("docs-only", "\n[agents]\nlauncher = \"uvx -p 3.14 'stack-intel[locked]@0.3.0rc6'\"\n")
    assert agent_card.generated(cfg).fix.startswith("run uvx stack-intel@latest init (")


def test_the_launcher_defaults_to_stack_intel() -> None:
    assert agent_card.launcher_of(FULL) == agent_card.launcher_of(None) == "stack-intel"
    agents = config("docs-only", "\n[agents]\nstrict = true\n").agents
    assert agents is not None
    assert agents.launcher == "stack-intel"


@pytest.mark.parametrize("launcher", ["", "  ", " stack-intel", "stack`intel", "stack\\nintel"])
def test_a_launcher_that_cannot_sit_in_a_code_span_is_a_config_error(launcher: str) -> None:
    with pytest.raises(ConfigError, match="launcher"):
        config("docs-only", f'\n[agents]\nlauncher = "{launcher}"\n')


@pytest.mark.parametrize("state", FLIP_STATES)
def test_no_text_routes_a_rename_edit_or_promises_a_partial_first_answer(state: str) -> None:
    provides = FLIP_STATES[state]
    texts = [
        agent_card.render_routing(FULL, provides),
        agent_card.render_instructions(FULL, provides),
        *(agent_card.card_text(FULL, form, provides) for form in ("session", "subagent")),
    ]
    for text in texts:
        assert "rename edit" not in text.lower()
        assert "retry once" not in text
        assert "partial" not in text


def test_the_routing_block_says_how_to_confirm_a_no_references_answer() -> None:
    assert "confirm a no-references answer with `rg`" in agent_card.render_routing(FULL)


def test_doc_refs_is_named_only_where_a_docs_table_exists() -> None:
    assert "doc_refs" not in agent_card.tool_names(config("backend-only"))
    assert "doc_refs" not in agent_card.render_instructions(config("frontend-only"))
    assert "doc_refs" in agent_card.tool_names(config("docs-only"))
    assert "doc_refs" in agent_card.tool_names(None)


# sha256 of each text as 0.3.0rc3 rendered it, plus the Protocol row of a repository with Python and the registry
# row of one with every table, with the shorter health and JSX briefs of the instructions, except the subagent
# card, which states the launcher once since init's launchers, and the instructions' first line, which says
# what the server is for: shape|launcher|flip state|text.
MCP_SNAPSHOT: Mapping[str, str] = json.loads((Path(__file__).parent / "agent_texts_mcp.json").read_text())


def _texts(cfg: Config | None, provides: Mapping[str, Mapping[str, Provider]]) -> dict[str, str]:
    return {
        "block": agent_card.render_routing(cfg, provides),
        "session": agent_card.render_card(cfg, "session", provides),
        "subagent": agent_card.render_card(cfg, "subagent", provides),
        "instructions": agent_card.render_instructions(cfg, provides),
    }


SNAPSHOT_CASES = sorted({key.rpartition("|")[0] for key in MCP_SNAPSHOT})


@pytest.mark.parametrize(
    ("case", "tools"),
    [
        (case, tools)
        for case in SNAPSHOT_CASES
        for tools in ("absent", "mcp")
        if not (case.startswith("none|") and tools == "mcp")
    ],
)
def test_without_the_key_or_with_mcp_every_text_is_the_one_rc3_wrote(case: str, tools: str) -> None:
    shape, launcher, state = case.split("|")
    keys = [
        *([] if launcher == "-" else [f'launcher = "{launcher}"']),
        *([] if tools == "absent" else ['tools = "mcp"']),
    ]
    cfg = (
        None
        if shape == "none"
        else config(shape, "".join(f"{line}\n" for line in ["\n[agents]", *keys]) if keys else "")
    )
    for name, text in _texts(cfg, FLIP_STATES[state]).items():
        assert hashlib.sha256(text.encode()).hexdigest() == MCP_SNAPSHOT[f"{case}|{name}"], name


ROUTING_FULL_CLI = """\
<!-- stack-intel:begin agents -->

## Which tool answers what

- stack-intel runs as `stack-intel <command>`; `--help` after a command lists its options.
- Which backend handler a frontend call hits, and orphaned routes: `route-match --path <path>`, `route-unmatched`.
- Which guards a route has, and which routes a dependency guards: `di-deps --path <path>`, `di-reverse <dependency>`.
- Which classes implement a Python Protocol, and the near misses: `protocol-implementers --protocol <protocol>`.
- Whether docs and agent files still match the code: `doc-check`.
- What a change touches in docs and agent files: `doc-impact`.
- Definitions, references and callers of a Python or TypeScript name in repository files: `symbol-resolve <name>`, \
`refs <name>`, `refs <name> --callers`. Rename impact, types of expressions, errors while editing, every other \
language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with \
`rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
"""


def test_the_cli_routing_block_of_a_full_repository() -> None:
    assert agent_card.render_routing(config("backend-and-frontend", CLI)) == ROUTING_FULL_CLI


def test_a_docs_only_cli_block_states_the_launcher_and_names_the_doc_commands_and_rg() -> None:
    block = agent_card.render_routing(
        config("docs-only", '\n[agents]\nlauncher = "uv run stack-intel"\ntools = "cli"\n')
    )
    assert content(block)[2:-1] == [
        "- stack-intel runs as `uv run stack-intel <command>`; `--help` after a command lists its options.",
        "- Whether docs and agent files still match the code: `doc-check`.",
        "- What a change touches in docs and agent files: `doc-impact`.",
        "- A known identifier or literal: `rg` with a path.",
    ]


def test_the_cli_cards_state_the_launcher_once_and_name_commands_without_arguments() -> None:
    cfg = config("backend-and-frontend", '\n[agents]\nlauncher = "uv run stack-intel"\ntools = "cli"\n')
    session = agent_card.card_text(cfg, "session")
    assert "- stack-intel runs as `uv run stack-intel <command>`" in session
    assert "- Route guards, routes a guard covers: `di-deps`, `di-reverse`." in session
    assert "(Python or TypeScript, repository files): `symbol-resolve`, `refs`. Rename impact" in session
    subagent = agent_card.card_text(cfg, "subagent")
    assert subagent.startswith("Use stack-intel, as `uv run stack-intel <command>`:\n- ")
    for text in (session, subagent):
        assert text.count("uv run stack-intel") == 1
        assert "_" not in text
        assert "<path>" not in text


# Python's navigation moved alone, with TypeScript's references back at LSP, is no state the registry can reach
# again (TypeScript's moved first); with the Protocol row it leaves a full config's CLI texts no room.
CLI_BUDGET_CASES = [
    (state, launcher) for state in FLIP_STATES if state != "python-flipped" for launcher in REAL_LAUNCHERS
]


@pytest.mark.parametrize(("state", "launcher"), CLI_BUDGET_CASES)
@pytest.mark.parametrize("shape", SHAPES)
def test_every_cli_text_fits_its_budget(shape: str, state: str, launcher: str) -> None:
    cfg = config(shape, f'\n[agents]\nlauncher = "{launcher}"\ntools = "cli"\n')
    provides = FLIP_STATES[state]
    block = agent_card.render_routing(cfg, provides)
    assert len(block) <= ROUTING_MAX_CHARS
    assert agent_card.content_lines(block) <= ROUTING_MAX_LINES
    for form in ("session", "subagent"):
        assert len(agent_card.card_text(cfg, form, provides)) <= CARD_MAX_CHARS[form], form


def questions(text: str, lead: int) -> list[str]:
    return [line.split(": ", 1)[0] for line in content(text)[lead:]]


@pytest.mark.parametrize("state", FLIP_STATES)
@pytest.mark.parametrize("shape", SHAPES)
def test_cli_texts_render_the_same_rows_in_the_same_order_and_the_same_instructions(shape: str, state: str) -> None:
    provides = FLIP_STATES[state]
    mcp, cli_ = config(shape), config(shape, CLI)
    assert questions(agent_card.render_routing(cli_, provides), 3) == questions(
        agent_card.render_routing(mcp, provides), 2
    )
    assert questions(agent_card.card_text(cli_, "session", provides), 2) == questions(
        agent_card.card_text(mcp, "session", provides), 1
    )
    assert questions(agent_card.card_text(cli_, "subagent", provides), 1) == questions(
        agent_card.card_text(mcp, "subagent", provides), 1
    )
    assert agent_card.render_instructions(cli_, provides) == agent_card.render_instructions(mcp, provides)


PLACEHOLDERS = {"<path>": "/items/{item_id}", "<name>": "get_user", "<dependency>": "get_current_user"}


def shown_commands() -> set[str]:
    """Every command a CLI text names, as it is shown, without the lead line and `rg`."""
    found: set[str] = set()
    for shape in SHAPES:
        for provides in FLIP_STATES.values():
            cfg = config(shape, CLI)
            texts = (
                agent_card.render_routing(cfg, provides).split("\n")[5:],
                agent_card.card_text(cfg, "session", provides).split("\n")[3:],
                agent_card.card_text(cfg, "subagent", provides).split("\n")[1:],
            )
            found.update(span for lines in texts for line in lines for span in re.findall(r"`([^`]+)`", line))
    return found - {"rg"}


def test_every_command_a_cli_text_names_exists_and_its_shown_arguments_parse() -> None:
    shown = shown_commands()
    assert {"route-match --path <path>", "di-reverse <dependency>", "refs <name> --callers", "doc-check"} <= shown
    for command in sorted(shown):
        argv = [PLACEHOLDERS.get(word, word) for word in shlex.split(command)]
        assert argv[0] in cli.COMMANDS, command
        if len(argv) == 1:
            continue
        args = cli.build_parser().parse_args([*argv, "--repo-root", "."])
        assert args.command == argv[0], command


def _recorded_texts(cfg: Config) -> tuple[str, ...]:
    generated = agent_card.generated(cfg)
    return (*(body for _, body in generated.regions), *(text for _, text in generated.files))


def test_two_configs_render_the_same_texts_exactly_when_their_v1_inputs_are_equal() -> None:
    # A [docs] table changes only the MCP instructions, which are never stored: its two shapes share inputs.
    shapes = [*SHAPES.values(), f"{SHAPES['backend-only']}\n[docs]\n{DOCS}"]
    configs = [
        parse_config(f'{shape}\n[agents]\nlauncher = "{launcher}"\ntools = "{tools}"\n')
        for shape in shapes
        for launcher in LAUNCHERS
        for tools in ("mcp", "cli")
    ]
    for first in configs:
        for second in configs:
            same_inputs = agent_card.inputs(first) == agent_card.inputs(second)
            assert same_inputs == (_recorded_texts(first) == _recorded_texts(second))
    assert len({agent_card.inputs(cfg) for cfg in configs}) < len(configs)


@pytest.mark.parametrize(
    ("shape", "agents", "expected"),
    [
        (
            "docs-only",
            "",
            (
                '{"backend": false, "frontend": false, "python": false, "registries": false, "routes": false, '
                '"launcher": null, "tools": null}'
            ),
        ),
        (
            "backend-only",
            '\n[agents]\ntools = "cli"\n',
            (
                '{"backend": true, "frontend": false, "python": true, "registries": false, "routes": false, '
                '"launcher": null, "tools": "cli"}'
            ),
        ),
        (
            "no-clients",
            '\n[agents]\nlauncher = "uv run stack-intel"\n',
            (
                '{"backend": true, "frontend": true, "python": true, "registries": false, "routes": false, '
                '"launcher": "uv run stack-intel", "tools": null}'
            ),
        ),
        (
            "backend-and-frontend",
            '\n[agents]\nlauncher = "stack-intel"\ntools = "mcp"\n',
            (
                '{"backend": true, "frontend": true, "python": true, "registries": false, "routes": true, '
                '"launcher": "stack-intel", "tools": "mcp"}'
            ),
        ),
    ],
)
def test_the_v1_inputs_of_four_configs(shape: str, agents: str, expected: str) -> None:
    assert agent_card.inputs(config(shape, agents)) == expected


class _Reads:
    """A config stand-in that logs every attribute a renderer reads (``agents.launcher``), and the arguments
    of ``missing``.
    """

    def __init__(self, target: object, log: set[str], prefix: str = "") -> None:
        self._target, self._log, self._prefix = target, log, prefix

    def __getattr__(self, name: str) -> object:
        value = getattr(self._target, name)
        self._log.add(self._prefix + name)
        if name == "missing":
            return lambda *tables: self._log.update(f"missing({t})" for t in tables) or value(*tables)
        if name == "agents" and value is not None:
            return _Reads(value, self._log, "agents.")
        return value


@pytest.mark.parametrize("tools", ["mcp", "cli"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_routing_block_and_the_cards_read_only_what_the_v1_inputs_cover(shape: str, tools: str) -> None:
    cfg = config(shape, f'\n[agents]\nlauncher = "uv run stack-intel"\ntools = "{tools}"\n')
    rendered: set[str] = set()
    stand_in = cast("Config", _Reads(cfg, rendered))
    agent_card.routing_body(stand_in)
    for form in ("session", "subagent"):
        agent_card.render_card(stand_in, form)
    covered: set[str] = set()
    agent_card.inputs(cast("Config", _Reads(cfg, covered)))
    assert rendered <= covered, f"the texts read {sorted(rendered - covered)}, which the v1 inputs do not cover"
    assert covered - {"agents.given"} == {
        "tables",
        "missing",
        "missing(frontend.clients)",
        "agents",
        "agents.launcher",
        "agents.tools",
    }


@pytest.mark.parametrize("tools", ["mcp", "cli"])
def test_the_block_gives_inits_launcher_its_unlocked_fallback(tools: str) -> None:
    def block(launcher: str) -> str:
        return agent_card.render_routing(
            parse_config(f'[docs]\n[agents]\nlauncher = "{launcher}"\ntools = "{tools}"\n')
        )

    fallback = "If uv finds no solution for `stack-intel[locked]`, use `uvx -p 3.15 stack-intel@latest`.\n"
    assert fallback in block("uvx -p 3.15 'stack-intel[locked]@latest'")
    assert "no solution" not in block("uv run stack-intel")


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ("from typing import Protocol\n\n\nclass Store(Protocol):\n    pass\n", True),
        ("import typing\n\n\nclass Store(\n    typing.Protocol[T],\n):\n    pass\n", True),
        ('from typing import Protocol\n\n\nclass Fake:\n    """Not a Protocol."""\n', False),
        ("def run():\n    return 1\n", False),
        ("class Repo[T: int](Protocol):\n    pass\n", True),
        ("class A[\n    T,\n](Protocol):\n    pass\n", True),
        ("from typing import Protocol as P\n\n\nclass A(P):\n    pass\n", True),
        ("import asyncio\n\n\nclass A(asyncio.Protocol):\n    pass\n", False),
        ("from asyncio import Protocol\n\n\nclass A(Protocol):\n    pass\n", False),
        ("class Protocol:\n    def (:\n", True),
        ("from asyncio import Protocol as A\nfrom typing import Protocol\n\n\nclass B(Protocol):\n    pass\n", True),
        ("from typing import Protocol\nfrom asyncio import Protocol as A\n\n\nclass B(A):\n    pass\n", False),
    ],
)
def test_the_protocol_row_is_only_for_a_repository_with_a_protocol_class(
    tmp_path: Path, source: str, *, found: bool
) -> None:
    write(tmp_path / "pkg/a.py", source)
    write(tmp_path / "venv/b.py", "class Vendored(Protocol):\n    pass\n")
    git_init(tmp_path)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    assert list_repo_files(tmp_path).has_protocols is found
    cfg = config("docs-only")
    for text in (
        agent_card.render_routing(cfg, python=True, protocols=found),
        agent_card.render_instructions(cfg, python=True, protocols=found),
        agent_card.card_text(cfg, "session", python=True, protocols=found),
        agent_card.card_text(cfg, "subagent", python=True, protocols=found),
    ):
        assert ("rotocol" in text) is found
    assert agent_card.inputs(cfg, python=True) == agent_card.generated(cfg, python=True, protocols=found).inputs


def test_the_protocol_scan_prints_no_warning_about_the_code_it_parses(tmp_path: Path) -> None:
    write(tmp_path / "pkg/a.py", 'PATTERN = "\\d"\n\n\nclass Store(Protocol):\n    pass\n')
    git_init(tmp_path)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    script = "import pathlib, sys\nfrom stack_intel import repo_files\nprint(repo_files.has_protocols(pathlib.Path(sys.argv[1])))\n"
    ran = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, check=True)
    assert (ran.stdout, ran.stderr) == ("True\n", "")
