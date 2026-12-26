"""The stack-intel MCP server (``stack-intel mcp``).

Exposes FastAPI dependency mapping, frontend-to-backend route matching, JSX
render-site scanning, symbol disambiguation and a code-to-docs lookup as MCP
tools over stdio, for the repository ``--repo-root`` names (default: the git
work tree containing the current directory).

Architecture notes:
  • This module holds the SDK: it registers the tools, refuses arguments the
    schema rejects, and serves ``status`` and ``refresh``, which belong to the
    server's lifecycle. The answer of every other tool is in `tool_answers`,
    which the tool commands call too. `analysis_runtime` owns every cache and
    its freshness; `queries` (`doc_queries` for the docs) holds the pure
    filtering and suggestion logic; `presenters` (`doc_presenters`) renders
    text and JSON through one envelope.
  • Backend analysis runs in-process; frontend analysis runs the TypeScript
    helper (`ts/helper.cjs`) with Node.js or Bun.
  • Each cache is keyed by a fingerprint of the files it reads and of the
    config file, so results refresh themselves on file and config changes.
    Package code is imported once, so an edit to it, or a change of what
    starts the server, needs a server restart; every response warns
    when that happens (`analysis_runtime.CodeWatch`, fed by `loaded_code`, which
    records the bytes each module was compiled from). The pin is watched in
    `.stack-intel/requirements.txt`, in the config's `[agents] launcher` (where
    `init` moves the launcher) and, when the server runs from a uv project's
    virtual environment, in the `stack-intel` entry of that project's `uv.lock`
    (`analysis_runtime.watched_pins`).
"""

from __future__ import annotations

import argparse
import functools
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, override

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, InputRequiredResult, TextContent
from pydantic import ValidationError

from stack_intel import agent_card, analysis_runtime, loaded_code, presenters, provision, tool_answers
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.cli import Context as CliContext
from stack_intel.config import ConfigFile
from stack_intel.repo_files import has_protocols, has_python
from stack_intel.tool_answers import (
    TEXT_BUDGETS,
    ErrorText,
    OutputFormat,
    answer,
    backend_refusal,
    current_runtime,
    di_deps,
    di_reverse,
    doc_refs,
    jsx_usage,
    protocol_implementers,
    registry_lookup,
    respond,
    route_match,
    route_unmatched,
    symbol_refs,
    symbol_resolve,
)


class _StrictServer(MCPServer):
    """An MCP server that rejects argument names a tool does not declare.

    The SDK builds each tool's argument model with extra keys allowed and drops
    them, so a misspelled argument (`hanlder=`) would silently return an
    unfiltered answer. It also refuses a value the schema rejects (`limit=-1`,
    an unknown enum value, a missing required argument) with a bare validation
    message before the tool runs, which a caller asking for JSON cannot parse.
    The raw arguments are only visible here, before that model runs, so both
    become the documented `invalid_argument` body.
    """

    def set_instructions(self, text: str) -> None:
        """Replace the instructions the client receives (``agent_card.render_instructions``)."""
        self._lowlevel_server.instructions = text

    @override
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        tool = self._tool_manager.get_tool(name)
        if tool is not None:
            properties = tool.parameters.get("properties", {})
            # Models write "null" for an argument they leave out; mcp up to 2.3 read it as None, 2.4 as text.
            arguments = {
                key: None if value == "null" and {"type": "null"} in properties.get(key, {}).get("anyOf", ()) else value
                for key, value in arguments.items()
            }
            allowed = sorted(properties)
            unknown = sorted(set(arguments) - set(allowed))
            if unknown:
                body = presenters.unknown_arguments(name, unknown, arguments[unknown[0]], allowed)
                return _argument_error(body, arguments)
            if (refused := _schema_refusal(tool, arguments)) is not None:
                return _argument_error(refused, arguments)
        return await super().call_tool(name, arguments, context)


def _schema_refusal(tool: Tool, arguments: dict[str, Any]) -> presenters.Body | None:
    """The first argument the tool's schema refuses, as an `invalid_argument`
    body, validated exactly as the SDK is about to (JSON strings pre-parsed).
    """
    try:
        tool.fn_metadata.validate_arguments(arguments)
    except ValidationError as exc:
        error = exc.errors()[0]
        argument = str(error["loc"][0]) if error["loc"] else "arguments"
        schema = tool.parameters.get("properties", {}).get(argument, {})
        return presenters.invalid_argument(argument, arguments.get(argument), _schema_choices(schema), error["msg"])
    return None


def _schema_choices(schema: dict[str, Any]) -> tuple[str, ...]:
    """The fixed values an argument's schema accepts (a Literal, optional or
    not), or none for a free-form argument.
    """
    for option in (schema, *schema.get("anyOf", ())):
        if "enum" in option:
            return tuple(option["enum"])
    return ()


def _argument_error(body: presenters.Body, arguments: dict[str, Any]) -> CallToolResult:
    requested = arguments.get("output_format")
    output_format = requested if requested in presenters.OUTPUT_FORMATS else "text"
    text = respond(body, output_format)
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


mcp = _StrictServer("stack-intel", instructions=agent_card.render_instructions(None))


def configure(repo_root: Path, config_file: ConfigFile, prefix: Path = Path(sys.prefix)) -> AnalysisRuntime:
    """The runtime the tools answer from, for ``repo_root`` and its config, started
    from the virtual environment ``prefix`` (where its pin is watched).
    """
    tool_answers.runtime = AnalysisRuntime(
        repo_root,
        config_file,
        analysis_runtime.watched_files(),
        pin_files=analysis_runtime.watched_pins(repo_root, config_file.path, prefix),
        find_toolchain=functools.partial(provision.find_toolchain, background=True),
        code_loaded_at_ns=loaded_code.LOADED_AT_NS,
        code_imported=loaded_code.IMPORTED,
    )
    return tool_answers.runtime


def _tool(fn: Callable[..., str]) -> None:
    """Register ``fn`` as a text-only MCP tool whose error bodies reach the
    client with ``isError=True``; direct callers of ``fn`` get the text whether
    it is an error or not.
    """

    @functools.wraps(fn)
    def registered(*args: object, **kwargs: object) -> str | CallToolResult:
        result = fn(*args, **kwargs)
        if isinstance(result, ErrorText):
            return CallToolResult(content=[TextContent(type="text", text=str(result))], is_error=True)
        return result

    mcp.tool(structured_output=False)(registered)


def status(load_counts: bool = False, output_format: OutputFormat = "text") -> str:  # noqa: FBT001, FBT002 -- a tool's parameters are public
    """Is the server healthy and its analysis complete? Reports completeness,
    cache freshness, stale analyzer code, git SHA, Python, the config, the
    frontend toolchain (Node.js or Bun, and TypeScript), diagnostics and
    analysis limitations.

    Args:
        load_counts: If true, run DI and routes to include their counts. Each
            analyzer reports its own failure; on an old interpreter none runs.
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        snapshot = current_runtime().status(load_counts=load_counts)
        reply = presenters.status(snapshot, budget=TEXT_BUDGETS["status"])
        return respond(reply, output_format, snapshot.analysis, banners=False)

    return answer("status", output_format, body)


def refresh(output_format: OutputFormat = "text") -> str:
    """Rebuild every cache, to troubleshoot a stale answer: drops every cache
    and rebuilds DI and routes. Caches already refresh themselves on source and
    config changes. Does not reload
    analyzer code (restart the server for that).

    Args:
        output_format: "text" (default) or "json".
    """

    def body() -> str:
        if refusal := backend_refusal():
            return respond(refusal, output_format)
        result = current_runtime().refresh()
        return respond(presenters.refresh(result), output_format, result.analysis)

    return answer("refresh", output_format, body)


# The order of `tools/list`.
for tool in (
    di_deps,
    di_reverse,
    route_match,
    route_unmatched,
    status,
    jsx_usage,
    symbol_resolve,
    symbol_refs,
    protocol_implementers,
    registry_lookup,
    doc_refs,
    refresh,
):
    _tool(tool)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """No options beyond ``--repo-root`` and ``--config``."""


def run(args: argparse.Namespace, context: CliContext) -> int:
    configure(context.repo_root, ConfigFile.locate(context.repo_root, args.config))
    instructions = agent_card.render_instructions(
        context.config, python=has_python(context.repo_root), protocols=has_protocols(context.repo_root)
    )
    mcp.set_instructions(instructions)
    mcp.run(transport="stdio")
    return 0
