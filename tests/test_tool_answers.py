"""The tool answers live outside the MCP module: the server's tool list is
unchanged by the move, and the answers load without the SDK.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from no_clients_repo import NO_CLIENTS, no_clients_server

from stack_intel import server as mcp_server
from stack_intel import ts_bridge
from stack_intel.config import CLIENTS_FIX

TOOLS_LIST = Path(__file__).with_name("mcp_tools_list.json")


def _without_titles(value: object) -> object:
    """``value`` without its schemas' ``title`` annotations, which the MCP library derives from parameter names, or
    leaves out, as its version pleases. A parameter named ``title`` has a schema, not a string, and stays.
    """
    if isinstance(value, dict):
        return {k: _without_titles(v) for k, v in value.items() if k != "title" or not isinstance(v, str)}
    if isinstance(value, list):
        return [_without_titles(item) for item in value]
    return value


def test_the_tool_list_equals_the_snapshot_taken_before_the_answers_moved() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    listed = [{"name": t.name, "description": t.description, "inputSchema": t.input_schema} for t in tools]
    held = json.loads(TOOLS_LIST.read_text(encoding="utf-8"))
    # As text, so that the order of parameters and a `false` turned `0` still count.
    assert json.dumps(_without_titles(listed)) == json.dumps(_without_titles(held))


def test_only_a_title_annotation_is_left_out_of_the_tool_list_comparison() -> None:
    schema = {"title": "Args", "properties": {"title": {"title": "Title", "type": "string"}}, "anyOf": [{"title": "X"}]}

    assert _without_titles(schema) == {"properties": {"title": {"type": "string"}}, "anyOf": [{}]}


def test_importing_the_tool_answers_loads_neither_mcp_nor_pydantic() -> None:
    probe = (
        "import sys, stack_intel.tool_answers\n"
        "print(sorted({name.partition('.')[0] for name in sys.modules} & {'mcp', 'pydantic', 'pydantic_core'}))"
    )
    done = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_route_match_without_clients_answers_the_backend_and_claims_no_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_clients_server(tmp_path, monkeypatch)
    payload = json.loads(mcp_server.route_match(output_format="json"))
    assert payload["complete"] is False
    assert [(d["kind"], d["problem"], d["message"]) for d in payload["diagnostics"]] == [
        ("frontend_unavailable", "no_clients", NO_CLIENTS)
    ]
    assert payload["summary"]["backend_routes"] == 1
    assert payload["summary"]["backend_only"] is None
    assert payload["backend_only_confirmed"] is None
    text = mcp_server.route_match(path="/items")
    assert "GET /items  →  list_items()  [backend/service_backend/main.py:7]" in text
    assert "No frontend consumer can be confirmed or ruled out until the frontend is analyzed." in text


def test_route_unmatched_without_clients_refuses_and_names_the_missing_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_clients_server(tmp_path, monkeypatch)
    payload = json.loads(mcp_server.route_unmatched(output_format="json"))
    assert (payload["error"], payload["problem"], payload["missing"]) == ("frontend_unavailable", "no_clients", None)
    assert payload["fix"] == CLIENTS_FIX
    assert payload["message"] == f"Frontend analysis unavailable: {NO_CLIENTS}. Fix: {CLIENTS_FIX}."
    assert "backend_only" not in payload


_NOTE = f"{NO_CLIENTS}. Fix: {CLIENTS_FIX}"


def test_route_match_consumers_without_clients_name_the_missing_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_clients_server(tmp_path, monkeypatch)
    text = mcp_server.route_match(path="/items", consumers=True)
    assert f"not checked: consumers need the frontend calls ({_NOTE})" in text
    assert "TypeScript helper" not in text


def test_status_without_clients_reports_the_routes_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    no_clients_server(tmp_path, monkeypatch)
    payload = json.loads(mcp_server.status(load_counts=True, output_format="json"))
    assert payload["complete"] is False
    assert payload["counts"]["routes"] is None
    assert payload["counts"]["di"]["routes"] == 1
    error = payload["counts_errors"]["routes"]
    assert (error["error"], error["problem"], error["message"], error["fix"]) == (
        "frontend_unavailable",
        "no_clients",
        NO_CLIENTS,
        CLIENTS_FIX,
    )


def test_symbol_refs_on_a_handler_without_clients_does_not_count_its_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_clients_server(tmp_path, monkeypatch)
    text = mcp_server.symbol_refs("list_items", file_hint="backend/*")
    assert "FastAPI route handler: handles GET /items\n" in text
    assert f"not checked: frontend calls: {_NOTE}\n" in text


def test_symbol_refs_on_a_typescript_name_without_clients_has_no_route_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    no_clients_server(tmp_path, monkeypatch, typescript_toolchain)
    text = mcp_server.symbol_refs("items", file_hint="frontend/*")
    assert text.startswith("items  frontend/lib/api.ts:1\n")
    assert f"not checked: route lines: {_NOTE}\n" in text
