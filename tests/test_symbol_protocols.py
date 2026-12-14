"""`symbol_resolve`'s Protocols of a method follow the matcher's verdicts: implementers and undecided
classes are listed, near misses that only share the method's name are not."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fixture_repo import git_init

from stack_intel import presenters, queries, symbol_resolve, ts_bridge, ts_facts
from stack_intel.symbol_resolve import SymbolCandidate

pytestmark = pytest.mark.usefixtures("module_git")

LAYOUT = symbol_resolve.SymbolLayout(None, None, ())

FILES = {
    "pkg/__init__.py": "",
    "pkg/runner.py": (
        "from collections.abc import AsyncIterator\n"
        "from typing import Protocol\n"
        "\n"
        "\n"
        "class RunRequest: ...\n"
        "\n"
        "\n"
        "class Event: ...\n"
        "\n"
        "\n"
        "class Runner(Protocol):\n"
        "    def run(self, request: RunRequest) -> AsyncIterator[Event]: ...\n"
    ),
    "pkg/impls.py": (
        "import ast\n"
        "from collections.abc import AsyncIterator\n"
        "\n"
        "from external_lib import traced\n"
        "\n"
        "from .runner import Event, RunRequest\n"
        "\n"
        "\n"
        "class Response: ...\n"
        "\n"
        "\n"
        "class Words: ...\n"
        "\n"
        "\n"
        "class Streams:\n"
        "    async def run(self, request: RunRequest) -> AsyncIterator[Event]:\n"
        "        yield Event()\n"
        "\n"
        "\n"
        "class TakesContext:\n"
        "    def run(self, context, request: RunRequest) -> Response:\n"
        "        return Response()\n"
        "\n"
        "\n"
        "class WalksTree:\n"
        "    def run(self, tree: ast.AST) -> Words:\n"
        "        return Words()\n"
        "\n"
        "\n"
        "class Traced:\n"
        "    @traced\n"
        "    def run(self, request: RunRequest) -> AsyncIterator[Event]: ...\n"
    ),
}


def no_toolchain() -> ts_bridge.Toolchain:
    raise AssertionError("the layout has no frontend")


@pytest.fixture
def runs(tmp_path: Path) -> dict[str | None, SymbolCandidate]:
    for rel, text in FILES.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    index = symbol_resolve.SymbolIndex(git_init(tmp_path), ts_facts.FactsCache(tmp_path, no_toolchain), LAYOUT)
    result = index.resolve("run", side="backend")
    return {c.container: c for c in result.candidates}


def listed(candidate: SymbolCandidate) -> list[tuple[str, str, str | None]]:
    return [(m.name, m.match, m.confidence) for m in candidate.protocols]


def test_a_two_parameter_sync_run_implements_no_protocol(runs) -> None:
    """Runner passes one positional argument; this `run` needs two, so ty rejects it."""
    assert listed(runs["TakesContext"]) == []


def test_a_run_whose_parameter_has_another_name_implements_no_protocol(runs) -> None:
    """Runner's `request` is callable by keyword, so a `run(self, tree)` is rejected by ty."""
    assert listed(runs["WalksTree"]) == []


def test_an_async_generator_run_implements_the_protocol(runs) -> None:
    assert listed(runs["Streams"]) == [("Runner", "structural", "high")]


def test_a_run_behind_an_unread_decorator_is_listed_as_undecided(runs) -> None:
    assert listed(runs["Traced"]) == [("Runner", "undecided", None)]


def test_the_protocol_method_itself_lists_nothing(runs) -> None:
    assert (runs["Runner"].protocol_method, runs["Runner"].protocols) == (True, [])


def render(runs: dict[str | None, SymbolCandidate], *owners: str) -> str:
    found = symbol_resolve.SymbolResult([runs[owner] for owner in owners], True, [], None)
    resolution = queries.symbol_resolution("run", found, side="backend", kind=None, file_hint=None, limit=None)
    return presenters.symbol_resolution(resolution).text


def test_the_text_names_implemented_and_undecided_protocols_apart(runs) -> None:
    text = render(runs, "Streams", "Traced", "TakesContext")
    assert "calls typed as a Protocol it implements resolve to: Runner.run (pkg/runner.py:12)" in text
    assert "calls typed as a Protocol it may implement (undecided) resolve to: Runner.run (pkg/runner.py:12)" in text
    assert text.count("calls typed as a Protocol") == 2, "TakesContext lists none"


def test_the_json_carries_match_and_confidence(runs) -> None:
    found = symbol_resolve.SymbolResult([runs["Streams"], runs["Traced"]], True, [], None)
    resolution = queries.symbol_resolution("run", found, side="backend", kind=None, file_hint=None, limit=None)
    rows = presenters.symbol_resolution(resolution).payload["candidates"]
    assert [[(p["match"], p["confidence"]) for p in row["protocols"]] for row in rows] == [
        [("structural", "high")],
        [("undecided", None)],
    ]
