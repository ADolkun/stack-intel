"""Whether a route the base served and the work tree does not is lost, or may only have gone where the
analysis cannot read. ``check`` asks it of a frontend call, ``doc-impact`` of a route a doc names.
"""

from __future__ import annotations

import ast
import bisect
import posixpath
import re
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from stack_intel import git_history, problems
from stack_intel.code_paths import PARSE_ERRORS, PY_SUFFIXES, TS_SUFFIXES, decode_python, is_test_path, parse_python

if TYPE_CHECKING:
    from stack_intel.config import BackendConfig, Config

FRONTEND_STAGES = frozenset({"frontend routes", "route strings"})
_STATIC_METHODS = frozenset({"GET", "HEAD"})
_HOLE = re.compile(r"\{[^{}]*\}")
_ROUTE_DECORATORS = frozenset(
    {"api_route", "delete", "get", "head", "options", "patch", "post", "put", "route", "trace", "websocket"}
)
# Only a file that may declare one is parsed.
_ROUTE_CALL = re.compile(rb"\.(?:%s)\(" % "|".join(sorted(_ROUTE_DECORATORS)).encode())


def other_apps(routers: Iterable[tuple[str, str, bool]]) -> frozenset[str]:
    """The ids of the FastAPI apps in ``(id, kind, served)`` routers that the configured app does not
    serve, or none when no app is served: then the configured one is not known.
    """
    apps = [(node, served) for node, kind, served in routers if kind == "FastAPI"]
    if not any(served for _, served in apps):
        return frozenset()
    return frozenset(node for node, served in apps if not served)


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


def gap_identities(root: Path, gaps: Sequence[Mapping[str, Any]]) -> list[tuple[object, ...]]:
    """Each gap with the statement it stands at, so that one whose call or arguments changed is another gap."""
    statements = _statements(root, [(gap.get("file"), gap.get("line")) for gap in gaps])
    return [
        (
            gap.get("kind"),
            gap.get("file"),
            re.sub(r"\d+", "", str(gap.get("message", ""))),
            statements.get((gap.get("file"), gap.get("line")), ""),
        )
        for gap in gaps
    ]


def _statements(root: Path, places: Iterable[tuple[object, object]]) -> dict[tuple[object, object], str]:
    """The smallest statement holding each ``(file, line)`` that one holds, each file parsed once."""
    wanted: dict[str, set[int]] = {}
    for file, line in places:
        if isinstance(file, str) and isinstance(line, int):
            wanted.setdefault(file, set()).add(line)
    found: dict[tuple[object, object], str] = {}
    for file, lines in wanted.items():
        try:
            tree = ast.parse((root / file).read_bytes())
        except OSError, SyntaxError, ValueError:
            continue
        ordered = sorted(lines)
        holding: dict[int, tuple[int, ast.stmt]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.stmt):
                continue
            end = node.end_lineno or node.lineno
            span = end - node.lineno
            for line in ordered[bisect.bisect_left(ordered, node.lineno) : bisect.bisect_right(ordered, end)]:
                if line not in holding or span < holding[line][0]:
                    holding[line] = span, node
        dumped = {node: ast.dump(node) for _, node in holding.values()}
        found.update(((file, line), dumped[node]) for line, (_, node) in holding.items())
    return found


def within(path: str, root: str) -> bool:
    return root in (".", path) or path.startswith(f"{root}/")


def compares(config: Config) -> bool:
    """Whether calls are compared with routes here."""
    return config.backend is not None and config.frontend is not None and bool(config.frontend.clients)


def call_read_from(config: Config, path: str) -> bool:
    """Whether a frontend call is read from ``path``, where calls are compared with routes."""
    frontend = config.frontend
    assert frontend is not None
    roots = [frontend.root, *(client.module for client in frontend.clients if client.module)]
    read = (*TS_SUFFIXES, ".json", ".jsonc")
    return path.endswith(read) and any(within(path, root) for root in map(posixpath.normpath, roots))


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


class Declared(NamedTuple):
    """A route handler as its decorator declares it: None where the decorator does not say."""

    handler: str
    method: str | None
    path: str | None

    def may_be(self, handler: str, method: str, path: str) -> bool:
        return (
            self.handler == handler
            and self.method in (None, method)
            and (self.path is None or shape(path).rstrip("/").endswith(self.path))
        )


def declared_since(repo_root: Path, base: str, modified: Iterable[str], backend: BackendConfig) -> list[Declared]:
    """The route handlers the change newly declares in a Python file it ``modified`` outside the package.
    The analysis reads the package itself, so a handler it moved within is where the analysis says.
    """
    package = posixpath.normpath(backend.source_dir)
    paths = sorted(
        path for path in modified if path.endswith(PY_SUFFIXES) and not is_test_path(path) and not within(path, package)
    )
    before = git_history.blob_contents(repo_root, base, paths)
    found: list[Declared] = []
    for path in paths:
        now = _read_bytes(repo_root / path)
        if path not in before or not _ROUTE_CALL.search(now):
            continue
        had = _declared(before[path])
        # A base that does not parse says nothing about what is new.
        if had is not None:
            found += sorted((_declared(now) or set()) - had, key=repr)
    return found


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _declared(source: bytes) -> set[Declared] | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = parse_python(decode_python(source))
    except (*PARSE_ERRORS, LookupError):
        return None
    return {
        declared
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for decorator in node.decorator_list
        if (declared := _declaration(node.name, decorator)) is not None
    }


def _declaration(handler: str, decorator: ast.expr) -> Declared | None:
    if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
        return None
    verb = decorator.func.attr
    if verb not in _ROUTE_DECORATORS:
        return None
    method = None if verb in ("api_route", "route", "websocket") else verb.upper()
    given = [*decorator.args[:1], *(k.value for k in decorator.keywords if k.arg == "path")]
    if not given:
        return None
    if not isinstance(given[0], ast.Constant):
        return Declared(handler, method, None)
    path = given[0].value
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    # A route at its router's root, or at parameters alone, ends any such path: it says nothing of this one.
    tail = shape(path).rstrip("/")
    return Declared(handler, method, tail) if tail.replace("/{}", "") else None


def within_reach(
    handlers: Iterable[tuple[str, str, str, str]],
    mounted: AbstractSet[tuple[str, str]],
    added: Callable[[], str],
    added_sources: Callable[[], Iterable[str]],
    declared: Callable[[], Iterable[Declared]],
) -> bool:
    """Whether the change may have handed a route to a mount the analysis cannot read: it moved one of
    the ``(file, handler, method, path)`` routes that served it, or newly names the handler's module.
    """
    for file, handler, method, path in handlers:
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
        if any(route.may_be(handler, method, path) for route in declared()):
            return True
    return False
