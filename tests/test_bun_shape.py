"""Acceptance on a Bun-only project: every command and MCP tool answers on a
repository whose frontend Bun runs, with no node and no npm on PATH, and
answers what it answers under Node.js (`bun_shape`, `bun_env`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from bun_env import TRAP_MARKER, bin_directory, bun_binary, sprung
from bun_shape import write_bun_shape
from fixture_repo import GIT_ENV

from stack_intel import ts_bridge

pytestmark = pytest.mark.os_dependent

# Runs in a process of its own, whose PATH holds one runtime and git: every
# command through `cli.main`, then the MCP tools on one server.
_DRIVER = r"""
import contextlib, io, json, shutil, sys
from pathlib import Path

from stack_intel import cli, server
from stack_intel.config import ConfigFile

repo = Path(sys.argv[1])


def command(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return {"exit": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


commands = {
    "setup": ["setup"],
    "doc-check": ["doc-check", "--json"],
    "verify": ["verify"],
    "summary": ["summary"],
    "dump routes": ["dump", "routes", "--json"],
    "dump jsx": ["dump", "jsx", "--all", "--json"],
    "dump symbols": ["dump", "symbols", "--dump-ts", "--json"],
    "dump di": ["dump", "di", "--json"],
}
tools = {
    "route_match": {},
    "route_unmatched": {},
    "jsx_usage": {"component_name": "ItemList"},
    "symbol_resolve": {"name": "ItemList"},
    "status": {},
}
results = {
    "on_path": {name: shutil.which(name) for name in ("node", "npm", "bun")},
    "cli": {name: command(*argv) for name, argv in commands.items()},
}
server.configure(repo, ConfigFile.locate(repo, None), prefix=repo.parent / "env")
results["mcp"] = {name: getattr(server, name)(**kwargs, output_format="json") for name, kwargs in tools.items()}
json.dump(results, sys.stdout)
"""

JSON_COMMANDS = ("doc-check", "dump routes", "dump jsx", "dump symbols", "dump di")
# Clock readings: the only values that differ between two runs of one runtime.
_TIMING_KEYS = frozenset({"timings_ms", "last_runtime_ms", "last_success_at", "last_helper_ms"})


@dataclass(frozen=True)
class Run:
    """One driver run: what was on PATH, each command's result and each tool's JSON text."""

    on_path: dict[str, str | None]
    cli: dict[str, dict[str, Any]]
    mcp: dict[str, str]

    def json(self, command: str) -> Any:
        return json.loads(self.cli[command]["stdout"])

    def tool(self, name: str) -> Any:
        return json.loads(self.mcp[name])

    def text(self) -> str:
        """Everything the run printed or answered."""
        printed = [result[stream] for result in self.cli.values() for stream in ("stdout", "stderr")]
        return "\n".join([*printed, *self.mcp.values()])


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, env={**os.environ, **GIT_ENV}, check=True, capture_output=True)


def _path_with(directory: Path, **binaries: str) -> str:
    """A PATH of one directory holding ``binaries`` and git, and nothing else."""
    git = shutil.which("git")
    assert git is not None
    directory.mkdir()
    for name, target in binaries.items():
        (directory / name).symlink_to(target)
    # A script, not a link: git finds its own programs from the path it is started by.
    wrapper = directory / "git"
    wrapper.write_text(f'#!/bin/sh\nexec "{git}" "$@"\n')
    wrapper.chmod(0o755)
    return str(directory)


def _drive(repo: Path, path: str, root: Path) -> Run:
    env = {
        **{name: value for name, value in os.environ.items() if not name.startswith("STACK_INTEL_")},
        **GIT_ENV,
        "PATH": path,
        "HOME": str(root / "home"),
        ts_bridge.CACHE_ENV: str(root / "cache"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER, str(repo)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return Run(**json.loads(proc.stdout))


@dataclass(frozen=True)
class Shape:
    repo: Path
    bun: Run
    node: Run | None  # None on a machine without Node.js


@pytest.fixture(scope="module")
def shape(tmp_path_factory: pytest.TempPathFactory) -> Shape:
    bun = bun_binary()
    root = tmp_path_factory.mktemp("bun-shape")
    (root / "home").mkdir()
    repo = write_bun_shape(root / "repo")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    under_bun = _drive(repo, _path_with(root / "bun-bin", bun=bun), root)
    here = ts_bridge.find_toolchain(repo)
    if here.runtime is None or here.runtime_kind != "node":
        return Shape(repo, under_bun, None)
    # The same cache: the TypeScript Bun installed is the one Node.js runs.
    return Shape(repo, under_bun, _drive(repo, _path_with(root / "node-bin", node=here.runtime), root))


def test_the_run_has_bun_and_neither_node_nor_npm(shape: Shape) -> None:
    assert shape.bun.on_path["node"] is None
    assert shape.bun.on_path["npm"] is None
    assert shape.bun.on_path["bun"] is not None


def test_setup_installs_typescript_with_bun(shape: Shape) -> None:
    setup = shape.bun.cli["setup"]
    assert setup["exit"] == 0, setup["stderr"]
    assert re.fullmatch(
        r"ok: typescript \S+ installed at \S+/node_modules/typescript "
        r"with bun (\d+\.\d+\.\d+) \(runtime: bun \1\)\n",
        setup["stdout"],
    )


def test_status_reports_bun_as_the_runtime_and_the_installer(shape: Shape) -> None:
    toolchain = shape.bun.tool("status")["toolchain"]
    assert (toolchain["state"], toolchain["problem"], toolchain["helper_failures"]) == ("ok", None, {})
    assert toolchain["runtime"]["kind"] == "bun"
    assert toolchain["runtime"]["source"] == "path"
    assert Path(toolchain["runtime"]["path"]).name == "bun"
    assert toolchain["typescript"]["installer"] == "bun"
    assert toolchain["typescript"]["source"] == "helper"


def test_every_command_succeeds(shape: Shape) -> None:
    assert {name: result["exit"] for name, result in shape.bun.cli.items()} == dict.fromkeys(shape.bun.cli, 0)
    for name in JSON_COMMANDS:
        payload = shape.bun.json(name)
        assert (payload["complete"], payload["diagnostics"]) == (True, []), name


def test_the_docs_check_resolves_the_route_the_component_and_the_bun_command(shape: Shape) -> None:
    report = shape.bun.json("doc-check")
    assert report["finding_count"] == 0
    assert report["reference_counts"] == {
        "command": {"ok": 1},
        "path": {"ok": 1},
        "route": {"ok": 2},
        "symbol": {"ok": 1},
    }


def test_verify_passes_with_both_oracles_run_by_bun(shape: Shape) -> None:
    lines = shape.bun.cli["verify"]["stdout"].splitlines()
    verdicts = {line.split()[1]: line.split()[0] for line in lines[:-1]}
    assert verdicts.pop("library-capture") == "SKIPPED"
    assert len(verdicts) == 15, lines
    assert set(verdicts.values()) == {"PASS"}, lines
    assert "jsx-oracle" in verdicts
    assert "declaration-oracle" in verdicts


def test_the_routes_match_through_both_clients(shape: Shape) -> None:
    routes = shape.bun.json("dump routes")
    assert routes["summary"] == {
        "backend_routes": 3,
        "library_routes": 0,
        "matched_library_routes": 0,
        "frontend_calls": 5,
        "matched_routes": 2,
        "matched_calls": 4,
        "match_rows": 4,
        "backend_only": 1,
        "backend_only_string_referenced": 0,
        "frontend_only": 1,
        "test_calls_skipped": 0,
        "coverage_pct": 66.7,
    }
    exact = {
        (
            match["backend"]["method"],
            match["backend"]["path"],
            match["frontend"]["function"],
            match["frontend"]["client"],
        )
        for match in routes["matches"]
        if match["confidence"] == "exact"
    }
    assert exact == {("GET", "/api/items", "listItems", "api"), ("POST", "/api/items", "createItem", "api")}
    assert shape.bun.tool("route_match")["summary"] == routes["summary"]
    unmatched = shape.bun.tool("route_unmatched")
    assert [row["handler"] for row in unmatched["backend_only"]] == ["delete_item"]
    assert [(row["client"], row["path"]) for row in unmatched["frontend_only"]] == [("fetch", "/api/nothere")]


def test_the_frontend_facts_are_found_through_ts_suffixed_imports(shape: Shape) -> None:
    elements = shape.bun.json("dump jsx")["elements"]
    assert [(e["file"], e["tag"], e["line"], e["parent"]) for e in elements] == [
        ("web/src/components/ItemList.tsx", "ul", 5, "ItemList"),
        ("web/src/index.tsx", "ItemList", 6, "App"),
    ]
    assert shape.bun.json("dump symbols")["counts"] == {"component": 2, "const": 1, "function": 5}
    usage = shape.bun.tool("jsx_usage")
    assert [(u["file"], u["line"], u["parent_function"]) for u in usage["usages"]] == [("web/src/index.tsx", 6, "App")]
    [candidate] = shape.bun.tool("symbol_resolve")["candidates"]
    assert (candidate["file"], candidate["line"], candidate["kind"]) == (
        "web/src/components/ItemList.tsx",
        3,
        "component",
    )


def test_the_backend_side_is_untouched_by_the_runtime(shape: Shape) -> None:
    di = shape.bun.json("dump di")
    assert [(r["method"], r["path"], r["direct_deps"]) for r in di["routes"]] == [
        ("GET", "/api/items", ["current_user"]),
        ("POST", "/api/items", ["current_user"]),
        ("DELETE", "/api/items/{item_id}", ["current_user"]),
    ]
    summary = shape.bun.cli["summary"]["stdout"]
    assert "| Frontend calls | 5 (global 3, instance 2) |" in summary
    assert re.search(r"\| Facts helper, cold \| \d+ ms \(typescript \S+, bun \d+\.\d+\.\d+\) \|", summary)


def test_the_repository_s_traps_stay_shut(shape: Shape) -> None:
    """The repository has a ``bunfig.toml`` preload, ``.env`` files, a
    ``tsconfig.json`` that maps every script to one of its own, and a file of
    its own under each name a script could ask for. None of its code ran, and
    nothing of it shows in what a command or a tool answers.
    """
    assert (shape.repo / "bunfig.toml").is_file()
    assert (shape.repo / "web" / "bunfig.toml").is_file()
    assert "hijack.cjs" in (shape.repo / "tsconfig.json").read_text()
    for directory in (shape.repo, shape.repo / "web"):
        assert "imported.cjs" in (directory / "package.json").read_text()
        assert (directory / "node_modules" / "typescript" / "index.js").is_file()
        assert (bin_directory(directory) / "bun").is_file()
    text = shape.bun.text()
    assert TRAP_MARKER not in text
    assert "from-dotenv" not in text
    assert sprung(shape.repo) == []
    assert sprung(shape.repo / "web") == []


def _without_timings(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_timings(item) for key, item in value.items() if key not in _TIMING_KEYS}
    if isinstance(value, list):
        return [_without_timings(item) for item in value]
    return value


def _comparable(run: Run) -> dict[str, Any]:
    """A run with what names the runtime, every clock reading and the fact store's counters taken out."""
    status = run.tool("status")
    del status["toolchain"]["runtime"]
    # Both runs share one store, so the second reuses rows the first wrote (TypeScript facts are keyed
    # by runtime, so those miss): the answers must agree, the counters cannot.
    for counter in ("hits", "misses", "written"):
        del status["cache"]["fact_store"][counter]
    summary = re.sub(r"\d+(\.\d+)? ms", "N ms", run.cli["summary"]["stdout"])
    summary = re.sub(r"\(typescript (\S+), (node|bun) [\d.]+\)", r"(typescript \1)", summary)
    return {
        **{name: _without_timings(run.json(name)) for name in JSON_COMMANDS},
        "verify": run.cli["verify"]["stdout"],
        "summary": summary,
        **{name: _without_timings(run.tool(name)) for name in run.mcp if name != "status"},
        "status": _without_timings(status),
        "exits": {name: result["exit"] for name, result in run.cli.items()},
        "stderr": {name: result["stderr"] for name, result in run.cli.items() if name != "setup"},
    }


def test_every_answer_equals_the_one_under_node(shape: Shape) -> None:
    if shape.node is None:
        pytest.skip("no Node.js on this machine to compare with")
    assert shape.node.on_path["bun"] is None
    assert shape.node.on_path["node"] is not None
    assert shape.node.tool("status")["toolchain"]["runtime"]["kind"] == "node"
    assert _comparable(shape.bun) == _comparable(shape.node)
