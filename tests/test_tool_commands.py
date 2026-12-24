"""The commands named after the tools answer exactly as the tools do: the
same reply on stdout for the same arguments, and exit 2 for an error body.
"""

from __future__ import annotations

import argparse
import inspect
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fixture_repo import FRONTEND_ONLY_CONFIG
from mcp_fixtures import (
    FakeAnalyzers,
    FakeCandidate,
    FakeSymbolResult,
    backend_side,
    dep,
    di_result,
    di_route,
    frontend_side,
    make_repo,
    make_runtime,
    pair,
    routes_result,
    use,
    write_config,
)
from no_clients_repo import no_clients_repo

from stack_intel import cli, tool_answers, tool_commands

pytestmark = pytest.mark.usefixtures("ctime_follows_mtime")

GET_DB = "service_backend.core.database:get_db"
PERM = "service_backend.core.auth:require_permission"

ARGUMENT_SETS: dict[str, list[dict[str, Any]]] = {
    "route_match": [
        {},
        {"path": "/items/{item_id}"},
        {"handler": "get_item"},
        {"frontend_func": "createItem"},
        {"path": "items", "match": "contains", "limit": 1},
        {"handler": "orphan"},
        {"handler": "get_item", "consumers": True},
        {"limit": None},
        {"path": " "},
    ],
    "route_unmatched": [{}, {"side": "backend"}, {"side": "frontend", "limit": 0}, {"limit": None}],
    "di_deps": [
        {},
        {"handler": "d"},
        {"path": "/x", "method": "GET"},
        {"path": "r", "match": "suffix"},
        {"limit": 1},
        {"method": "GET"},
    ],
    "di_reverse": [
        {"dep_function": "get_db"},
        {"dep_function": "require_permission(A)", "detail": True},
        {"dep_function": PERM, "limit": 2},
        {"dep_function": "get_dbb"},
        {"dep_function": "require_permission(A) or"},
        {"dep_function": " "},
    ],
    "symbol_resolve": [
        {"name": "list_items"},
        {"name": "list_items", "side": "backend"},
        {"name": "list_items", "kind": "function", "file_hint": "backend/*"},
        {"name": "list_items", "limit": 1},
        {"name": " "},
    ],
}

CASES = [
    pytest.param(tool, arguments, output_format, id=f"{tool}-{index}-{output_format}")
    for tool, sets in ARGUMENT_SETS.items()
    for index, arguments in enumerate(sets)
    for output_format in ("text", "json")
]


def corpus() -> FakeAnalyzers:
    fakes = FakeAnalyzers()
    fakes.di = di_result(
        [dep(PERM, kind="factory_result"), dep(GET_DB), dep("m:helper", sub=[PERM])],
        [
            di_route("d", "/d", deps=[use(PERM, "require_permission(A)", "direct")], all_deps=[PERM]),
            di_route("r", "/r", deps=[use(PERM, "require_permission(C)", "router")], all_deps=[PERM]),
            di_route("t", "/t", deps=[use("m:helper", "helper", "direct")], all_deps=["m:helper", PERM]),
            di_route("x", "/x", deps=[use(GET_DB, "get_db", "direct")]),
        ],
    )
    fakes.routes = routes_result(
        [pair("/items/{id}", "get_item", "getItem"), pair("/items", "create_item", "createItem", method="POST")],
        backend_only=[backend_side("GET", "/orphan", "orphan")],
        frontend_only=[frontend_side("GET", "/missing", "fetchMissing")],
    )
    fakes.symbols = FakeSymbolResult(
        [
            FakeCandidate("list_items", "backend/x.py", 1, 3, "function", "def list_items()", "python"),
            FakeCandidate("list_items", "frontend/lib/api.ts", 5, 9, "function", "function list_items()", "typescript"),
        ]
    )
    return fakes


def command_line(tool: Callable[..., str], arguments: dict[str, Any]) -> list[str]:
    """``arguments`` spelled by the rule the commands document."""
    argv = [tool.__name__.replace("_", "-")]
    for name, value in arguments.items():
        if inspect.signature(tool).parameters[name].default is inspect.Parameter.empty:
            argv.append(value)
        elif name == "output_format":
            argv += ["--json"] if value == "json" else []
        elif value is True:
            argv.append("--" + name.replace("_", "-"))
        else:
            argv += ["--" + name.replace("_", "-"), "all" if value is None else str(value)]
    return argv


@pytest.fixture
def runtimes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str | None], Path]:
    """A repository whose runtimes answer from the fake corpus, the tool's and each command's alike."""
    monkeypatch.setattr(tool_answers, "runtime", None)

    def prepare(config: str | None = None) -> Path:
        repo = make_repo(tmp_path / "repo")
        if config is not None:
            write_config(repo, config, 2000)
        monkeypatch.setattr(tool_commands, "one_shot_runtime", lambda root, path: make_runtime(root, corpus()))
        return repo

    return prepare


def reply_and_command(
    repo: Path, tool: Callable[..., str], arguments: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> tuple[str, int, str]:
    tool_answers.runtime = make_runtime(repo, corpus())
    reply = tool(**arguments)
    status = cli.main([*command_line(tool, arguments), "--repo-root", str(repo)])
    return reply, status, capsys.readouterr().out


@pytest.mark.parametrize(("tool_name", "arguments", "output_format"), CASES)
def test_a_command_prints_its_tools_reply_and_exits_2_for_an_error_body(
    runtimes: Callable[[str | None], Path],
    capsys: pytest.CaptureFixture[str],
    tool_name: str,
    arguments: dict[str, Any],
    output_format: str,
) -> None:
    tool = getattr(tool_answers, tool_name)
    arguments = {**arguments, "output_format": output_format}
    reply, status, out = reply_and_command(runtimes(None), tool, arguments, capsys)
    assert out == reply + "\n"
    assert status == (2 if isinstance(reply, tool_answers.ErrorText) else 0)


def test_the_corpus_has_replies_and_error_bodies_of_every_tool(runtimes: Callable[[str | None], Path]) -> None:
    repo = runtimes(None)
    for tool_name, sets in ARGUMENT_SETS.items():
        tool = getattr(tool_answers, tool_name)
        errors = []
        for arguments in sets:
            tool_answers.runtime = make_runtime(repo, corpus())
            errors.append(isinstance(tool(**arguments), tool_answers.ErrorText))
        assert False in errors, tool_name
        assert True in errors or tool_name == "route_unmatched", tool_name


@pytest.mark.parametrize(
    ("config", "tool", "arguments", "error", "message"),
    [
        (
            FRONTEND_ONLY_CONFIG,
            tool_answers.di_reverse,
            {"dep_function": "get_db"},
            "not_configured",
            "di_reverse needs the [backend] table",
        ),
        (None, tool_answers.di_deps, {"method": "GET"}, "invalid_argument", "method needs handler or path"),
    ],
)
@pytest.mark.parametrize("output_format", ["text", "json"])
def test_an_error_body_is_printed_on_stdout_with_exit_2(
    runtimes: Callable[[str | None], Path],
    capsys: pytest.CaptureFixture[str],
    config: str | None,
    tool: Callable[..., str],
    arguments: dict[str, Any],
    error: str,
    message: str,
    output_format: str,
) -> None:
    arguments = {**arguments, "output_format": output_format}
    reply, status, out = reply_and_command(runtimes(config), tool, arguments, capsys)
    assert isinstance(reply, tool_answers.ErrorText)
    assert (out, status) == (reply + "\n", 2)
    assert message in out
    assert f'"error": "{error}"' in out if output_format == "json" else not out.startswith("{")


@pytest.mark.parametrize("command", sorted(tool_commands.TOOLS))
def test_a_commands_flags_are_its_tools_parameters(command: str) -> None:
    tool = tool_commands.TOOLS[command]
    assert command == tool.__name__.replace("_", "-")
    assert cli.COMMANDS[command][0] == "tool_commands"
    parser = argparse.ArgumentParser(prog=f"stack-intel {command}")
    tool_commands.add_arguments(parser)
    flags = {action.dest.removeprefix("tool."): action.option_strings for action in parser._actions[1:]}
    expected: dict[str, list[str]] = {
        name: []
        if parameter.default is inspect.Parameter.empty
        else ["--json"]
        if name == "output_format"
        else ["--" + name.replace("_", "-")]
        for name, parameter in inspect.signature(tool).parameters.items()
    }
    assert flags == expected


def test_a_parameter_added_to_a_tool_becomes_a_flag() -> None:
    def tool(
        name: str, scope: str | None = None, deep: bool = False, limit: int | None = 5, output_format: str = "text"
    ) -> str:
        """A tool.

        Args:
            name: The name.
            scope: Where to look.
        """
        return ""

    parser = argparse.ArgumentParser(prog="stack-intel tool")
    tool_commands.add_tool_arguments(parser, tool)
    args = parser.parse_args(["n", "--scope", "s", "--deep", "--limit", "all", "--json"])
    assert tool_commands.tool_arguments(args) == {
        "name": "n",
        "scope": "s",
        "deep": True,
        "limit": None,
        "output_format": "json",
    }
    assert tool_commands.tool_arguments(parser.parse_args(["n"])) == {"name": "n"}
    assert "Where to look." in parser.format_help()


def test_a_negative_or_wordy_limit_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    for value in ("-1", "x", "²"):
        with pytest.raises(SystemExit) as exited:
            cli.main(["route-match", "--limit", value])
        assert exited.value.code == 2
    assert "is not a number of rows (0 or more) or 'all'" in capsys.readouterr().err


@pytest.mark.parametrize("command", sorted(tool_commands.TOOLS))
def test_the_help_of_a_command_does_not_import_mcp(command: str) -> None:
    probe = (
        "import sys\n"
        "from stack_intel import cli\n"
        "try:\n"
        f"    cli.main([{command!r}, '--help'])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0\n"
        "print(sorted({name.partition('.')[0] for name in sys.modules} & {'mcp', 'pydantic'}), file=sys.stderr)"
    )
    done = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=True)
    assert "usage: stack-intel " + command in done.stdout
    assert done.stderr.strip() == "[]"


def test_a_command_builds_its_runtime_from_the_config_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(tool_answers, "runtime", None)
    repo = make_repo(tmp_path / "repo")
    docs_only = tmp_path / "docs-only.toml"
    docs_only.write_text('[docs]\nscope = ["README.md"]\n')
    status = cli.main(["route-unmatched", "--repo-root", str(repo), "--config", str(docs_only)])
    reply = capsys.readouterr().out
    assert status == 2
    assert "docs-only.toml has neither" in reply


def test_route_unmatched_without_clients_exits_2_with_the_error_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = no_clients_repo(tmp_path, monkeypatch)
    assert cli.main(["route-unmatched", "--json", "--repo-root", str(repo)]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert (payload["error"], payload["problem"]) == ("frontend_unavailable", "no_clients")
    assert cli.main(["route-match", "--path", "/items", "--repo-root", str(repo)]) == 0
    assert "GET /items  →  list_items()" in capsys.readouterr().out
