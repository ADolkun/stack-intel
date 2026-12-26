"""Whether a route the base served and the work tree does not is lost, or may only have gone where the
analysis cannot read. ``check`` asks it of a frontend call, ``doc-impact`` of a route a doc names.
"""

from __future__ import annotations

import ast
import posixpath
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any

from stack_intel import git_history, problems
from stack_intel.code_paths import PY_SUFFIXES, is_test_path

if TYPE_CHECKING:
    from stack_intel.config import BackendConfig

FRONTEND_STAGES = frozenset({"frontend routes", "route strings"})
_STATIC_METHODS = frozenset({"GET", "HEAD"})
_HOLE = re.compile(r"\{[^{}]*\}")
_ROUTE_DECORATORS = frozenset(
    {"api_route", "delete", "get", "head", "options", "patch", "post", "put", "route", "trace", "websocket"}
)


def shape(path: str) -> str:
    return _HOLE.sub("{}", path.partition("?")[0])


def text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def covers(gap: Mapping[str, Any], method: str, path: str) -> bool:
    """Whether ``gap`` may hide a route with ``method`` at ``path``, written as ``shape`` writes it."""
    if gap.get("static_files") is True and method not in _STATIC_METHODS:
        return False
    prefix = gap.get("prefix") if gap.get("static_files") is True else problems.hidden_under(gap)
    if not isinstance(prefix, str):
        return True
    prefix = shape(prefix).rstrip("/")
    return path == prefix or path.startswith(f"{prefix}/")


def gap_identity(root: Path, gap: Mapping[str, Any]) -> tuple[object, ...]:
    """A gap with the statement it stands at, so that one whose call or arguments changed is another gap."""
    message = re.sub(r"\d+", "", str(gap.get("message", "")))
    return gap.get("kind"), gap.get("file"), message, _statement(root, gap.get("file"), gap.get("line"))


def _statement(root: Path, file: object, line: object) -> str:
    if not isinstance(file, str) or not isinstance(line, int):
        return ""
    try:
        tree = ast.parse((root / file).read_bytes())
    except OSError, SyntaxError, ValueError:
        return ""
    holding = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt) and node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    return ast.dump(min(holding, key=lambda node: (node.end_lineno or node.lineno) - node.lineno)) if holding else ""


def within(path: str, root: str) -> bool:
    return root in (".", path) or path.startswith(f"{root}/")


def added_text(repo_root: Path, base: str, added: Sequence[str], backend: BackendConfig) -> str:
    """The lines the change adds to what a mount could read: the backend's own modules and config
    files, the ``added`` ones whole.
    """
    roots = {posixpath.normpath(backend.source_dir), posixpath.normpath(backend.root)}

    def read(path: str) -> bool:
        if not any(within(path, root) for root in roots) or is_test_path(path):
            return False
        return path.endswith((".toml", ".yaml", ".yml")) or (
            path.endswith(PY_SUFFIXES) and within(path, posixpath.normpath(backend.source_dir))
        )

    options = ("--unified=0", "--relative", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")
    diff = git_history.run_git(repo_root, "diff", *options, base) or ""
    lines: list[str] = []
    wanted = False
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            wanted = read(line.removeprefix("+++ b/"))
        elif wanted and line.startswith("+"):
            lines.append(line[1:])
    lines += [line for path in added if read(path) for line in text(repo_root / path).split("\n")]
    # An import of a name hands it to nothing.
    return "\n".join(line for line in lines if not line.lstrip().startswith(("from ", "import ")))


def declared_since(repo_root: Path, base: str, modified: Iterable[str]) -> list[str]:
    """A ``def`` line for each route handler the change newly declares in a Python file it ``modified``,
    in the package or outside it.
    """
    paths = sorted(path for path in modified if path.endswith(PY_SUFFIXES) and not is_test_path(path))
    before = git_history.blob_contents(repo_root, base, paths)
    return [
        f"def {name}("
        for path in paths
        for name in sorted(_handlers(text(repo_root / path)) - _handlers(before.get(path, b"")))
    ]


def _handlers(source: str | bytes) -> set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError, ValueError:
        return set()
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in _ROUTE_DECORATORS
    }


def within_reach(
    handlers: Iterable[tuple[str, str]],
    mounted: AbstractSet[tuple[str, str]],
    added: Callable[[], str],
    added_sources: Callable[[], Iterable[str]],
) -> bool:
    """Whether the change may have handed a route to a mount the analysis cannot read: it moved one of
    the ``(file, handler)`` pairs that served it, or newly names the handler's module.
    """
    for file, handler in handlers:
        # Still mounted, at another path: a rename, not a move.
        if (file, handler) in mounted:
            continue
        module = posixpath.splitext(file)[0].removesuffix("/__init__")
        stem = re.escape(posixpath.basename(module))
        dotted = rf"{re.escape(posixpath.basename(posixpath.dirname(module)))}\.{stem}\b"
        # A quoted name counts where a list or a call holds it, not where it is assigned.
        listed = rf"""(?:^|[\[({{,])\s*["']{stem}["']\s*(?:[,)\]}}]|$)"""
        if re.search(rf"""{dotted}|{listed}|^\s*-\s*{stem}\s*$""", added(), re.MULTILINE):
            return True
        defined = re.compile(rf"^\s*(?:async\s+)?def {re.escape(handler)}\(", re.MULTILINE)
        if any(defined.search(source) for source in added_sources()):
            return True
    return False
