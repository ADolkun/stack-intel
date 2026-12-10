"""The tool answers live outside the MCP module: the server's tool list is
unchanged by the move, and the answers load without the SDK."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fixture_repo import git_init, hermetic_git
from mcp_fixtures import toolchain, write, write_config

from stack_intel import analysis_runtime, tool_answers
from stack_intel import server as mcp_server
from stack_intel.config import CLIENTS_FIX, ConfigFile

TOOLS_LIST = Path(__file__).with_name("mcp_tools_list.json")


def test_the_tool_list_equals_the_snapshot_taken_before_the_answers_moved() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    listed = [{"name": t.name, "description": t.description, "inputSchema": t.input_schema} for t in tools]
    assert json.dumps(listed, indent=2, ensure_ascii=False) + "\n" == TOOLS_LIST.read_text(encoding="utf-8")


def test_importing_the_tool_answers_loads_neither_mcp_nor_pydantic() -> None:
    probe = (
        "import sys, stack_intel.tool_answers\n"
        "print(sorted({name.partition('.')[0] for name in sys.modules} & {'mcp', 'pydantic', 'pydantic_core'}))"
    )
    done = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


_NO_CLIENTS_CONFIG = """\
[backend]
root = "backend"
package = "service_backend"
app = "service_backend.main:app"
python_version_file = ".python-version"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"
"""

_MAIN_PY = """\
from fastapi import FastAPI

app = FastAPI()


@app.get("/items")
def list_items():
    return []
"""


def _no_clients_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real repository whose config has ``[frontend]`` and no ``[[frontend.clients]]``, analyzed by the real
    analyzers; the toolchain is reported usable, so only the missing clients keep the frontend out."""
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    write_config(root, _NO_CLIENTS_CONFIG)
    write(root / ".python-version", "3.14\n")
    write(root / "backend" / "service_backend" / "__init__.py", "")
    write(root / "backend" / "service_backend" / "main.py", _MAIN_PY)
    write(root / "frontend" / "tsconfig.json", "{}\n")
    write(root / "frontend" / "lib" / "api.ts", 'export const items = () => fetch("/items");\n')
    rt = analysis_runtime.AnalysisRuntime(
        root, ConfigFile.locate(root), [], clock=lambda: 10**19, find_toolchain=lambda r: toolchain(r)
    )
    monkeypatch.setattr(tool_answers, "runtime", rt)


_NO_CLIENTS = "[frontend] has no [[frontend.clients]] entry, so no frontend call to the backend can be found"


def test_route_match_without_clients_answers_the_backend_and_claims_no_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_clients_runtime(tmp_path, monkeypatch)
    payload = json.loads(mcp_server.route_match(output_format="json"))
    assert payload["complete"] is False
    assert [(d["kind"], d["problem"], d["message"]) for d in payload["diagnostics"]] == [
        ("frontend_unavailable", "no_clients", _NO_CLIENTS)
    ]
    assert payload["summary"]["backend_routes"] == 1
    assert payload["summary"]["backend_only"] is None and payload["backend_only_confirmed"] is None
    text = mcp_server.route_match(path="/items")
    assert "GET /items  →  list_items()  [backend/service_backend/main.py:7]" in text
    assert "No frontend consumer can be confirmed or ruled out until the frontend is analyzed." in text


def test_route_unmatched_without_clients_refuses_and_names_the_missing_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_clients_runtime(tmp_path, monkeypatch)
    payload = json.loads(mcp_server.route_unmatched(output_format="json"))
    assert (payload["error"], payload["problem"], payload["missing"]) == ("frontend_unavailable", "no_clients", None)
    assert payload["fix"] == CLIENTS_FIX
    assert payload["message"] == f"Frontend analysis unavailable: {_NO_CLIENTS}. Fix: {CLIENTS_FIX}."
    assert "backend_only" not in payload
