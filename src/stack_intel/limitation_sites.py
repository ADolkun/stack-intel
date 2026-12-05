"""What the source says about the places conditional and deferred limitations point at.

A `conditional_router_mount` or `conditional_import` limitation names a file
and line but not the branch that makes the include conditional, nor which
module it brings in. This reads those two facts from the source, so a reply
can say "mounted only when AGENTS_ENABLED" and show a route the limitation
that concerns it. Anything it cannot read is simply absent, and the reply then
shows the limitation without the detail.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from stack_intel import problems
from stack_intel.file_reads import read_regular_text

# A condition longer than this is cut: it is a hint, the file and line are the evidence.
_CONDITION_CHARS = 60
_ENV_ROOTS = frozenset({"os", "environ", "getenv"})


@dataclass(frozen=True)
class Site:
    condition: str | None
    modules: tuple[str, ...]


Sites = Mapping[tuple[str, int], Site]


def site_of(sites: Sites, lim: Mapping) -> Site | None:
    """The `Site` of a limitation, when it has a file and line and the source was read."""
    file, line = lim.get("file"), lim.get("line")
    return sites.get((file, line)) if isinstance(file, str) and isinstance(line, int) else None


def read_sites(repo_root: Path, limitations: Iterable[Mapping]) -> dict[tuple[str, int], Site]:
    """The `Site` of each mount-state limitation that has a file and line, by (file, line)."""
    wanted: dict[str, list[tuple[str, int]]] = {}
    for lim in limitations:
        kind, file, line = lim.get("kind"), lim.get("file"), lim.get("line")
        if (
            isinstance(kind, str)
            and kind in problems.MOUNT_STATE_KINDS
            and isinstance(file, str)
            and isinstance(line, int)
        ):
            wanted.setdefault(file, []).append((kind, line))
    sites: dict[tuple[str, int], Site] = {}
    for file, places in wanted.items():
        try:
            tree = ast.parse(read_regular_text(repo_root / file, repo_root, encoding="utf-8-sig"))
        except OSError, UnicodeDecodeError, SyntaxError, ValueError:
            continue
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        bindings = _import_bindings(tree)
        for kind, line in places:
            node = _node_at(tree, kind, line)
            if node is not None:
                sites[(file, line)] = Site(_condition(parents, node), _modules(node, bindings))
    return sites


def _node_at(tree: ast.Module, kind: str, line: int) -> ast.AST | None:
    wanted = (ast.Import, ast.ImportFrom) if kind == "conditional_import" else (ast.Call,)
    for node in ast.walk(tree):
        if getattr(node, "lineno", None) != line or not isinstance(node, wanted):
            continue
        if isinstance(node, ast.Call) and not (
            isinstance(node.func, ast.Attribute) and node.func.attr == "include_router"
        ):
            continue
        return node
    return None


def _import_bindings(tree: ast.Module) -> dict[str, tuple[str, ...]]:
    """Each name an absolute import binds, with the modules it may stand for: a
    name imported from a module is a submodule or a member of it."""
    bindings: dict[str, tuple[str, ...]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                bindings[alias.asname or alias.name] = (node.module, f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                bindings[bound] = (alias.name if alias.asname else bound,)
    return bindings


def _modules(node: ast.AST, bindings: Mapping[str, tuple[str, ...]]) -> tuple[str, ...]:
    if isinstance(node, ast.ImportFrom):
        if node.level or not node.module:
            return ()
        return (node.module, *(f"{node.module}.{alias.name}" for alias in node.names))
    if isinstance(node, ast.Import):
        return tuple(alias.name for alias in node.names)
    if isinstance(node, ast.Call):
        child = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "router"), None)
        while isinstance(child, ast.Attribute):
            child = child.value
        if isinstance(child, ast.Name):
            return bindings.get(child.id, ())
    return ()


def _condition(parents: Mapping[ast.AST, ast.AST], node: ast.AST) -> str | None:
    """The `if` tests the node sits under, outermost first, as the text a reader wants."""
    tests: list[str] = []
    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, ast.If) and child is not parent.test:
            text = _test_text(parent.test)
            tests.append(f"not {text}" if any(child is s for s in parent.orelse) else text)
        child, parent = parent, parents.get(parent)
    return " and ".join(reversed(tests)) or None


def _test_text(test: ast.expr) -> str:
    """The environment variable names when the test only reads them, else the test's source, cut short."""
    reads = {name for call in ast.walk(test) if (name := _env_read(call)) is not None}
    roots = {n.id for n in ast.walk(test) if isinstance(n, ast.Name)}
    if reads and roots <= _ENV_ROOTS:
        return " and ".join(sorted(reads))
    text = ast.unparse(test)
    return text if len(text) <= _CONDITION_CHARS else f"{text[: _CONDITION_CHARS - 1]}…"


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
