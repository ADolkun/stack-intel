"""The branch a conditional route's mount sits under, read from the source.

The analysis lists the places that decide whether a route runs (an include or
an import under a branch, the registration itself) by file and line, but not
the `if` they sit under. This reads that test, so a reply can say "mounted only
when FEATURE_X_ENABLED". A place it cannot read is absent from the result, and
the reply then says only that the route is mounted conditionally.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from pathlib import Path

from stack_intel.code_paths import parse_python
from stack_intel.file_reads import read_regular_text
from stack_intel.terminal import printable

# A condition longer than this is cut: it is a hint, the file and line are the evidence.
CONDITION_CHARS = 60
_ENV_ROOTS = frozenset({"os", "environ", "getenv"})

# (file, line) -> the `if` tests the code there sits under, outermost first
# (None: it sits under none).
Conditions = Mapping[tuple[str, int], str | None]


def read_conditions(repo_root: Path, positions: Iterable[tuple[str, int]]) -> dict[tuple[str, int], str | None]:
    wanted: dict[str, set[int]] = {}
    for file, line in positions:
        wanted.setdefault(file, set()).add(line)
    found: dict[tuple[str, int], str | None] = {}
    for file, lines in wanted.items():
        try:
            source = read_regular_text(repo_root / file, repo_root, encoding="utf-8-sig")
            tree = parse_python(source)
            parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        except OSError, UnicodeDecodeError, SyntaxError, ValueError, RecursionError, MemoryError:
            continue
        nodes = _first_nodes(tree, lines)
        for line, node in nodes.items():
            try:
                found[(file, line)] = _condition(source, parents, node)
            except RecursionError, MemoryError:
                continue
    return found


def _first_nodes(tree: ast.Module, lines: set[int]) -> dict[int, ast.AST]:
    """The outermost call or import starting at each line."""
    nodes: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if line in lines and line not in nodes and isinstance(node, ast.Call | ast.Import | ast.ImportFrom):
            nodes[line] = node
    return nodes


def _condition(source: str, parents: Mapping[ast.AST, ast.AST], node: ast.AST) -> str | None:
    tests: list[str] = []
    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, ast.If) and child is not parent.test:
            text = _test_text(source, parent.test)
            tests.append(f"not {text}" if any(child is s for s in parent.orelse) else text)
        child, parent = parent, parents.get(parent)
    return _short(" and ".join(reversed(tests))) if tests else None


def _short(text: str) -> str:
    text = printable(" ".join(text.split()))
    return text if len(text) <= CONDITION_CHARS else f"{text[: CONDITION_CHARS - 1]}…"


def _test_text(source: str, test: ast.expr) -> str:
    """The environment variable names when the test only reads them, else the test as written."""
    reads = {name for call in ast.walk(test) if (name := _env_read(call)) is not None}
    roots = {n.id for n in ast.walk(test) if isinstance(n, ast.Name)}
    if reads and roots <= _ENV_ROOTS:
        return " and ".join(sorted(reads))
    return ast.get_source_segment(source, test) or "?"


def _env_read(node: ast.AST) -> str | None:
    """The variable of ``os.getenv("X")``, ``os.environ.get("X")`` and ``os.environ["X"]``."""
    if isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute | ast.Name):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        target = node.func.value if isinstance(node.func, ast.Attribute) else None
        if name == "getenv" or (name == "get" and _dotted(target).endswith("environ")):
            return _literal(node.args[0])
    if isinstance(node, ast.Subscript) and _dotted(node.value).endswith("environ"):
        return _literal(node.slice)
    return None


def _dotted(node: ast.AST | None) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _literal(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
