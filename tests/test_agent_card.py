"""The capability registry and the texts rendered from it: the AGENTS.md block,
the two agent cards and the MCP server instructions."""

from __future__ import annotations

import json
from collections.abc import Mapping

import pytest

from stack_intel import agent_card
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
from stack_intel.config import ConfigError, parse_config

BACKEND = 'root = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n'
FRONTEND = 'root = "frontend"\ntsconfig = "frontend/tsconfig.json"\n'
DOCS = 'scope = ["docs/**/*.md"]\n'

SHAPES = {
    "docs-only": f"[docs]\n{DOCS}",
    "backend-only": f"[backend]\n{BACKEND}",
    "frontend-only": f"[frontend]\n{FRONTEND}",
    "backend-and-frontend": f"[backend]\n{BACKEND}\n[frontend]\n{FRONTEND}\n[docs]\n{DOCS}",
}
ALL_TOOLS = (
    "route_match",
    "route_unmatched",
    "di_deps",
    "di_reverse",
    "doc_refs",
    "jsx_usage",
    "symbol_resolve",
    "status",
    "refresh",
)


def config(shape: str, agents: str = ""):
    return parse_config(SHAPES[shape] + agents)


FULL = config("backend-and-frontend")


def flipped(*keys: str, language: str = "python") -> Mapping[str, Mapping[str, Provider]]:
    changed = {key: dict(by_language) for key, by_language in PROVIDES.items()}
    for key in keys:
        changed[key][language] = "stack-intel"
    return changed


def lines_only_in(first: str, second: str) -> list[str]:
    return [line for line in first.splitlines() if line not in second.splitlines()]


# ── The registry ─────────────────────────────────────────────────────────


def test_every_capability_has_providers_and_keys_are_unique() -> None:
    keys = [capability.key for capability in CAPABILITIES]
    assert len(keys) == len(set(keys))
    assert set(PROVIDES) == set(keys)


def test_a_language_without_a_stack_intel_analyzer_stays_with_lsp() -> None:
    assert {by_language["*"] for key, by_language in PROVIDES.items() if key.startswith("nav.")} == {"lsp"}


def test_navigation_rows_cover_python_and_typescript() -> None:
    nav = [capability for capability in CAPABILITIES if capability.key.startswith("nav.")]
    assert {capability.languages for capability in nav} == {("python", "typescript")}
    assert {key: PROVIDES[key]["python"] for key in ("nav.definition", "nav.references")} == {
        "nav.definition": "stack-intel",
        "nav.references": "lsp",
    }


# ── The routing block ────────────────────────────────────────────────────

ROUTING_FULL = """\
<!-- stack-intel:begin agents -->
## Which tool answers what
- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- Definitions of a Python or TypeScript name: stack-intel `symbol_resolve`. References, callers, rename impact, rename edits, types of expressions, errors while editing and every other language: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; its first answer can be partial, so retry once.
- A known identifier or literal: `rg` with a path.
<!-- stack-intel:end agents -->
"""


def test_the_routing_block_of_a_full_repository() -> None:
    assert agent_card.render_routing(FULL) == ROUTING_FULL


def test_a_docs_only_repository_gets_no_route_di_or_navigation_lines() -> None:
    block = agent_card.render_routing(config("docs-only"))
    assert block.splitlines()[2:-1] == [
        "- Whether docs and agent files still match the code: `stack-intel doc-check`.",
        "- What a change touches in docs and agent files: `stack-intel doc-impact`.",
        "- A known identifier or literal: `rg` with a path.",
    ]


def test_a_backend_only_repository_names_python_and_no_route_match() -> None:
    block = agent_card.render_routing(config("backend-only"))
    assert "`di_deps`" in block and "route_match" not in block
    assert "Definitions of a Python name: stack-intel `symbol_resolve`." in block
    assert "TypeScript" not in block
    assert "plugins for Python;" in block


def test_a_frontend_only_repository_names_typescript_and_no_di() -> None:
    block = agent_card.render_routing(config("frontend-only"))
    assert "di_deps" not in block and "route_match" not in block
    assert "Definitions of a TypeScript name" in block and "Python" not in block


@pytest.mark.parametrize("shape", SHAPES)
def test_the_routing_block_stays_within_its_budget(shape: str) -> None:
    block = agent_card.render_routing(config(shape))
    assert len(block.splitlines()) <= ROUTING_MAX_LINES
    assert len(block) <= ROUTING_MAX_CHARS


# ── The cards ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("form", ["session", "subagent"])
def test_a_card_stays_within_its_budget(shape: str, form: Form) -> None:
    assert len(agent_card.card_text(config(shape), form)) <= CARD_MAX_CHARS[form]


def test_the_session_card_is_markdown_under_a_heading() -> None:
    text = agent_card.render_card(FULL, "session")
    assert text.startswith("## Which tool answers what\n") and text.endswith("\n")
    assert "- Frontend call to backend handler, orphan routes: `route_match`, `route_unmatched`." in text
    assert "- Definitions (Python or TypeScript): `symbol_resolve`. References, callers" in text


def test_the_subagent_card_is_the_json_a_hook_prints() -> None:
    text = agent_card.render_card(FULL, "subagent")
    assert text.endswith("\n")
    assert json.loads(text) == {
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": agent_card.card_text(FULL, "subagent"),
        }
    }
    assert agent_card.card_text(FULL, "subagent").startswith("stack-intel answers what grep and LSP cannot:\n")


def test_the_cards_name_the_same_tools_as_the_block() -> None:
    for tool in ("route_match", "di_reverse", "symbol_resolve", "stack-intel doc-check", "stack-intel doc-impact"):
        assert tool in agent_card.card_text(FULL, "subagent")
        assert tool in agent_card.render_routing(FULL)


# ── The MCP instructions ─────────────────────────────────────────────────


@pytest.mark.parametrize("shape", SHAPES)
def test_the_instructions_name_every_configured_tool_in_their_first_512_characters(shape: str) -> None:
    cfg = config(shape)
    text = agent_card.render_instructions(cfg)
    head = text[:INSTRUCTIONS_MAP_CHARS]
    names = agent_card.tool_names(cfg)
    assert names
    assert [name for name in names if f"`{name}`" not in head] == []
    assert len(text) <= INSTRUCTIONS_MAX_CHARS


def test_the_instructions_of_a_full_repository_name_all_nine_tools() -> None:
    assert agent_card.tool_names(FULL) == ALL_TOOLS
    assert agent_card.tool_names(None) == ALL_TOOLS


def test_the_instructions_of_a_docs_only_repository_name_no_analysis_tool() -> None:
    names = agent_card.tool_names(config("docs-only"))
    assert names == ("doc_refs", "status", "refresh")
    text = agent_card.render_instructions(config("docs-only"))
    assert not any(name in text for name in ("di_deps", "route_match", "jsx_usage", "symbol_resolve"))


def test_the_instructions_are_honest_about_what_stays_with_lsp() -> None:
    text = agent_card.render_instructions(FULL)
    assert "References, callers, rename impact, rename edits, types, errors, other languages: LSP." in text
    assert 'A "confirmed" orphan is evidence, not proof' in text
    assert "confirmed" not in agent_card.render_instructions(config("docs-only"))


# ── Stability ────────────────────────────────────────────────────────────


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
        assert "\r" not in text and "\t" not in text
        assert not any(line != line.rstrip() for line in text.splitlines())
        assert "/Users/" not in text and "/tmp/" not in text


def test_generated_holds_the_agents_region_and_both_card_files() -> None:
    generated = agent_card.generated(FULL)
    assert generated.body("agents") == agent_card.routing_body(FULL)
    assert generated.file(agent_card.CARD_SESSION) == agent_card.render_card(FULL, "session")
    assert generated.file(agent_card.CARD_SUBAGENT) == agent_card.render_card(FULL, "subagent")
    assert generated.body("routes") is None and generated.file("elsewhere.md") is None


# ── The navigation contract ──────────────────────────────────────────────


def test_moving_one_navigation_question_to_stack_intel_changes_only_the_navigation_lines() -> None:
    changed = flipped("nav.references")
    outputs = {
        "routing": (agent_card.render_routing(FULL), agent_card.render_routing(FULL, changed)),
        "session": (agent_card.render_card(FULL, "session"), agent_card.render_card(FULL, "session", changed)),
        "subagent": (agent_card.render_card(FULL, "subagent"), agent_card.render_card(FULL, "subagent", changed)),
        "instructions": (agent_card.render_instructions(FULL), agent_card.render_instructions(FULL, changed)),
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


def test_python_and_typescript_render_on_separate_lines_between_the_two_flips() -> None:
    changed = flipped("nav.references", "nav.callers", "nav.rename_impact")
    block = agent_card.render_routing(FULL, changed)
    python = next(line for line in block.splitlines() if "Python name" in line)
    assert "symbol_refs" in python and "TypeScript" not in python
    assert "Every other language: LSP." in block
    assert "TypeScript name: stack-intel `symbol_resolve`. References" in block


def test_when_both_languages_move_the_navigation_is_one_line_with_both_tools() -> None:
    both = flipped("nav.references", "nav.callers", "nav.rename_impact")
    both = {key: dict(by_language) for key, by_language in both.items()}
    for key in ("nav.references", "nav.callers", "nav.rename_impact"):
        both[key]["typescript"] = "stack-intel"
    block = agent_card.render_routing(FULL, both)
    navigation = [line for line in block.splitlines() if "symbol_refs" in line]
    assert navigation == [
        "- Definitions, references, callers and rename impact of a Python or TypeScript name: "
        "stack-intel `symbol_resolve`, `symbol_refs`. Rename edits, types of expressions, errors while editing "
        "and every other language: LSP."
    ]
    assert "symbol_refs" in agent_card.tool_names(FULL, both)


# ── The launcher ─────────────────────────────────────────────────────────


def test_the_launcher_is_the_command_prefix_every_text_shows() -> None:
    cfg = config("backend-and-frontend", '\n[agents]\nlauncher = "uv run stack-intel"\n')
    assert cfg.agents is not None and cfg.agents.launcher == "uv run stack-intel"
    for text in (
        agent_card.render_routing(cfg),
        agent_card.card_text(cfg, "session"),
        agent_card.card_text(cfg, "subagent"),
        agent_card.render_instructions(cfg),
    ):
        assert "`uv run stack-intel doc-check`" in text
        assert "`uv run stack-intel doc-impact`" in text
        assert "`stack-intel doc-check`" not in text
    assert "`route_match`" in agent_card.render_routing(cfg)


def test_the_launcher_defaults_to_stack_intel() -> None:
    assert agent_card.launcher_of(FULL) == agent_card.launcher_of(None) == "stack-intel"
    agents = config("docs-only", "\n[agents]\nstrict = true\n").agents
    assert agents is not None and agents.launcher == "stack-intel"


@pytest.mark.parametrize("launcher", ["", "  ", " stack-intel", "stack`intel", "stack\\nintel"])
def test_a_launcher_that_cannot_sit_in_a_code_span_is_a_config_error(launcher: str) -> None:
    with pytest.raises(ConfigError, match="launcher"):
        config("docs-only", f'\n[agents]\nlauncher = "{launcher}"\n')
