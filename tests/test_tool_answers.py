"""The tool answers live outside the MCP module: the server's tool list is
unchanged by the move, and the answers load without the SDK."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from stack_intel import server as mcp_server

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
