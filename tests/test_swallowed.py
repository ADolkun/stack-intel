"""A handler that goes on past any exception would hide a bug from ``scripts/corpus.py``."""

import ast
from pathlib import Path

import pytest

from stack_intel.just_recipes import JustFile, _Parser, just_file_from_bytes

SOURCE = Path(__file__).resolve().parent.parent / "src" / "stack_intel"
# A handler that calls one of these, or raises, leaves the failure to be seen.
SEEN = {"raise_if_strict", "diagnostic", "from_exception", "_record_failure"}

# (file, function): why the corpus check needs nothing from it.
UNSEEN = {
    ("agent_frontmatter.py", "_is_list"): "PyYAML raises several types for text that is not a list",
    ("app_runs.py", "_compose"): "PyYAML raises several types for text that is not a compose file",
    ("analysis_runtime.py", "_load_counts"): "status answers with the error",
    ("cli.py", "_main"): "the command exits 2",
    ("doc_check.py", "evaluate"): "the run answers with no result",
    ("doc_impact_facts.py", "base_routes"): "doc-impact alone",
    ("hooks.py", "_serve"): "a hook",
    ("oracles/fastapi_oracle.py", "capture_library"): "capture answers with the reason",
    ("oracles/fastapi_oracle.py", "run_cases"): "the tests' oracle",
    ("oracles/fastapi_oracle.py", "exit_without_joining_threads"): "the process exits 1",
    ("router_facts.py", "summary"): "the cache: the readers compute it without the summary",
    ("router_facts.py", "_load_analysis"): "the cache: the builder counts it and builds again without it",
    ("summary.py", "section_rows"): "summary alone",
    ("tool_answers.py", "answer"): "the tool answers with the error",
    ("verify.py", "run_check"): "verify alone",
}


def _broad(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(isinstance(t, ast.Name) and t.id in {"Exception", "BaseException"} for t in types)


def _seen(handler: ast.ExceptHandler) -> bool:
    for node in (n for statement in handler.body for n in ast.walk(statement)):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in SEEN:
                return True
    return False


def _unseen(path: Path) -> list[tuple[str, str]]:
    found = []

    def walk(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if isinstance(node, ast.ExceptHandler) and _broad(node) and not _seen(node):
            found.append((path.relative_to(SOURCE).as_posix(), function))
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(ast.parse(path.read_bytes()), "")
    return found


def test_every_broad_handler_lets_a_failure_be_seen_or_says_why_not() -> None:
    found = {site for path in sorted(SOURCE.rglob("*.py")) for site in _unseen(path)}
    assert found - UNSEEN.keys() == set(), "call problems.raise_if_strict in it, or list why the corpus check need not"
    assert UNSEEN.keys() - found == set(), "no such handler is left: drop it from UNSEEN"


def test_a_reader_that_goes_on_raises_when_the_check_is_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: _Parser) -> None:
        raise TypeError("planted")

    monkeypatch.setattr(_Parser, "parse", fail)
    monkeypatch.delenv("STACK_INTEL_RAISE_SWALLOWED", raising=False)
    read = just_file_from_bytes("justfile", b"a:\n")
    assert isinstance(read, JustFile)
    assert read.opaque == "the docs check cannot read it (TypeError)"
    monkeypatch.setenv("STACK_INTEL_RAISE_SWALLOWED", "1")
    with pytest.raises(TypeError, match="planted"):
        just_file_from_bytes("justfile", b"a:\n")
