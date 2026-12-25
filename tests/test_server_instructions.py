"""The MCP server instructions: they come from the capability registry, name
every tool in their first 512 characters, and reach the client.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Generator
from pathlib import Path

import pytest
from mcp import Client

from stack_intel import agent_card, cli
from stack_intel import server as mcp_server
from stack_intel.agent_card import INSTRUCTIONS_MAP_CHARS, INSTRUCTIONS_MAX_CHARS
from stack_intel.config import CONFIG_REL, Config, parse_config

DOCS_ONLY = parse_config('[docs]\nscope = ["docs/**/*.md"]\n', CONFIG_REL)
BACKEND_AND_FRONTEND_TEXT = (
    '[backend]\nroot = "backend"\npackage = "service_backend"\napp = "service_backend.main:app"\n'
    '[frontend]\nroot = "frontend"\ntsconfig = "frontend/tsconfig.json"\n'
)
BACKEND_AND_FRONTEND = parse_config(BACKEND_AND_FRONTEND_TEXT, CONFIG_REL)
WITH_CLIENT = parse_config(
    BACKEND_AND_FRONTEND_TEXT + '[[frontend.clients]]\nkind = "global"\nname = "fetch"\n', CONFIG_REL
)


@pytest.fixture
def restore_instructions() -> Generator[None]:
    saved = mcp_server.mcp.instructions
    yield
    assert saved is not None
    mcp_server.mcp.set_instructions(saved)


def registered_tools() -> set[str]:
    return {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}


def test_the_registry_names_exactly_the_tools_the_server_registers() -> None:
    assert set(agent_card.tool_names(None)) == registered_tools()


def test_the_first_512_characters_hold_every_tool_name() -> None:
    text = mcp_server.mcp.instructions or ""
    head = text[:INSTRUCTIONS_MAP_CHARS]
    assert [name for name in sorted(registered_tools()) if f"`{name}`" not in head] == []
    assert len(text) <= INSTRUCTIONS_MAX_CHARS


def test_the_server_starts_with_the_instructions_of_a_repository_that_has_every_table() -> None:
    assert mcp_server.mcp.instructions == agent_card.render_instructions(None)


def test_the_first_lines_map_questions_to_tools_and_say_what_stays_with_lsp() -> None:
    text = mcp_server.mcp.instructions or ""
    assert text.splitlines()[0] == (
        "To trace code, get definitions, references, callers (Python or TypeScript, repository files): "
        "`symbol_resolve`, `symbol_refs`. Text: `rg`."
    )
    assert len(text.splitlines()[0]) <= agent_card.INSTRUCTIONS_LEAD_CHARS
    assert "- Frontend call to handler, orphan routes: `route_match`, `route_unmatched`." in text
    assert "- Rename impact, types, errors, other languages, installed packages: LSP." in text


_NAVIGATION = "To trace code, get definitions, references, callers ({} repository files): "
_SYMBOLS = "`symbol_resolve`, `symbol_refs`. Text: `rg`."
_DOCS = "Before renaming or removing code, find the docs that name it: `doc_refs`. Text: `rg`."


@pytest.mark.parametrize(
    ("config", "python", "first"),
    [
        (DOCS_ONLY, False, _DOCS),
        (DOCS_ONLY, True, _NAVIGATION.format("Python,") + _SYMBOLS),
        (BACKEND_AND_FRONTEND, None, _NAVIGATION.format("Python or TypeScript,") + _SYMBOLS),
        (WITH_CLIENT, None, _NAVIGATION.format("Python or TypeScript,") + _SYMBOLS),
    ],
)
def test_the_first_line_alone_says_what_the_server_is_for(config: Config, python: bool | None, first: str) -> None:
    assert agent_card.render_instructions(config, python=python).splitlines()[0] == first


def test_set_instructions_replaces_what_the_client_receives(restore_instructions: None) -> None:
    mcp_server.mcp.set_instructions(agent_card.render_instructions(DOCS_ONLY))
    assert "route_match" not in (mcp_server.mcp.instructions or "")

    async def initialized() -> str | None:
        async with Client(mcp_server.mcp) as client:
            return client.instructions

    assert asyncio.run(initialized()) == agent_card.render_instructions(DOCS_ONLY)


def test_the_command_serves_the_instructions_of_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_instructions: None
) -> None:
    served: list[str | None] = []
    monkeypatch.setattr(mcp_server, "configure", lambda root, config_file: None)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda transport: served.append(mcp_server.mcp.instructions))
    args = argparse.Namespace(config=None)
    assert mcp_server.run(args, cli.Context(tmp_path, DOCS_ONLY)) == 0
    assert mcp_server.run(args, cli.Context(tmp_path, BACKEND_AND_FRONTEND)) == 0
    assert served == [
        agent_card.render_instructions(DOCS_ONLY),
        agent_card.render_instructions(BACKEND_AND_FRONTEND),
    ]


def test_the_route_tools_are_served_only_with_a_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_instructions: None
) -> None:
    served: list[str] = []
    monkeypatch.setattr(mcp_server, "configure", lambda root, config_file: None)
    monkeypatch.setattr(mcp_server.mcp, "run", lambda transport: served.append(mcp_server.mcp.instructions or ""))
    args = argparse.Namespace(config=None)
    for config in (BACKEND_AND_FRONTEND, WITH_CLIENT):
        assert mcp_server.run(args, cli.Context(tmp_path, config)) == 0
    without, with_client = served
    assert "route_match" not in without
    assert "route_unmatched" not in without
    assert "`di_deps`" in without
    assert "- Frontend call to handler, orphan routes: `route_match`, `route_unmatched`." in with_client


def test_each_tool_description_opens_with_the_question_it_answers() -> None:
    tools = {tool.name: (tool.description or "") for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert set(tools) == registered_tools()
    for name in (
        "di_deps",
        "di_reverse",
        "route_match",
        "route_unmatched",
        "jsx_usage",
        "symbol_resolve",
        "symbol_refs",
        "doc_refs",
    ):
        assert tools[name].split("?")[0].count(".") == 0, name
        assert "?" in tools[name].split("\n\n")[0], name
