"""The commands that answer as the tools of the same names: ``route-match``,
``route-unmatched``, ``di-deps``, ``di-reverse``, ``symbol-resolve``,
``protocol-implementers`` and ``registry-lookup``.

A command is its tool's name with dashes, and its flags come from the tool
function's signature, so a tool argument cannot exist without its flag: a
required argument is positional, an optional one is ``--its-name``, a boolean
is a switch, ``limit`` takes ``N|all``, and ``output_format="json"`` is
``--json``. A flag left out passes nothing, so the tool's default applies, and
with it the text budget of a default ``limit``.

Each run builds its own runtime, so a route or DI command builds its model on
every run. Stdout is the tool's reply. Exit 0 for a reply, 2 for a reply the
server marks ``isError`` and for a usage error.
"""

from __future__ import annotations

import argparse
import inspect
import re
import types
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from stack_intel import tool_answers
from stack_intel.analysis_runtime import AnalysisRuntime
from stack_intel.cli import Context
from stack_intel.config import ConfigFile

TOOLS: dict[str, Callable[..., str]] = {
    "route-match": tool_answers.route_match,
    "route-unmatched": tool_answers.route_unmatched,
    "di-deps": tool_answers.di_deps,
    "di-reverse": tool_answers.di_reverse,
    "symbol-resolve": tool_answers.symbol_resolve,
    "protocol-implementers": tool_answers.protocol_implementers,
    "registry-lookup": tool_answers.registry_lookup,
}

_ARG_LINE = re.compile(r"^ {4}(\w+): (.*)$")


def _limit(value: str) -> int | None:
    if value == "all":
        return None
    if value.isascii() and value.isdigit():
        return int(value)
    raise argparse.ArgumentTypeError(f"{value!r} is not a number of rows (0 or more) or 'all'")


def _argument_help(tool: Callable[..., str]) -> dict[str, str]:
    """The text of each argument in the ``Args:`` section of ``tool``'s docstring."""
    found: dict[str, str] = {}
    name = None
    for line in inspect.cleandoc(tool.__doc__ or "").partition("\nArgs:\n")[2].splitlines():
        if (start := _ARG_LINE.match(line)) is not None:
            name = start[1]
            found[name] = start[2]
        elif name is not None and line.startswith(" " * 8):
            found[name] += " " + line.strip()
    return {key: text.replace("%", "%%") for key, text in found.items()}


def _choices(annotation: object) -> tuple[str, ...] | None:
    """The values of a ``Literal``, optional or not; None for any other type."""
    for option in _options(annotation):
        if typing.get_origin(option) is Literal:
            return typing.get_args(option)
    return None


def _options(annotation: object) -> tuple[object, ...]:
    return typing.get_args(annotation) if isinstance(annotation, types.UnionType) else (annotation,)


# The parser's own defaults (`handler`, the command's module) share the namespace.
_DEST = "tool."


def add_tool_arguments(parser: argparse.ArgumentParser, tool: Callable[..., str]) -> None:
    parser.description = inspect.cleandoc(tool.__doc__ or "").partition("\n\nArgs:")[0]
    hints = typing.get_type_hints(tool)
    helps = _argument_help(tool)
    for name, parameter in inspect.signature(tool).parameters.items():
        flag = "--" + name.replace("_", "-")
        annotation = hints[name]
        given: dict[str, Any] = {"dest": _DEST + name, "default": argparse.SUPPRESS, "help": helps.get(name)}
        if name == "output_format":
            given["help"] = "print the reply as JSON"
            parser.add_argument("--json", action="store_const", const="json", **given)
        elif name == "limit":
            given["help"] = (given["help"] or "").replace("null", "all")
            parser.add_argument(flag, type=_limit, metavar="N|all", **given)
        elif annotation is bool:
            action = "store_true" if parameter.default is False else argparse.BooleanOptionalAction
            parser.add_argument(flag, action=action, **given)
        elif str not in _options(annotation) and _choices(annotation) is None:
            raise TypeError(f"{tool.__name__}: no flag form for {name}: {annotation}")
        elif parameter.default is inspect.Parameter.empty:
            parser.add_argument(_DEST + name, metavar=name.upper(), choices=_choices(annotation), help=given["help"])
        else:
            choices = _choices(annotation)
            parser.add_argument(flag, choices=choices, metavar=None if choices else name.upper(), **given)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    # The parser of a subcommand is named "stack-intel <command>".
    add_tool_arguments(parser, TOOLS[parser.prog.rpartition(" ")[2]])


def tool_arguments(args: argparse.Namespace) -> dict[str, Any]:
    """The tool arguments a command line gave, by parameter name."""
    return {key.removeprefix(_DEST): value for key, value in vars(args).items() if key.startswith(_DEST)}


def one_shot_runtime(repo_root: Path, config: Path | None) -> AnalysisRuntime:
    """A runtime for one answer, which installs TypeScript on first use as every command but ``refs`` does."""
    return AnalysisRuntime(repo_root, ConfigFile.locate(repo_root, config), [])


def run(args: argparse.Namespace, context: Context) -> int:
    tool = TOOLS[args.command]
    tool_answers.runtime = one_shot_runtime(context.repo_root, args.config)
    reply = tool(**tool_arguments(args))
    print(reply)
    return 2 if isinstance(reply, tool_answers.ErrorText) else 0
