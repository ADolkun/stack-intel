"""What a change did to code and to command definitions, read from the files it
touched: the definitions each changed source file had at the base and has now,
the route paths its text no longer holds, and the scripts, make targets and mise
tasks its definition files no longer define.

Definitions come from the extractors the symbol index uses (``ast`` for Python,
the TypeScript helper for TypeScript), so a name here is one the index would
list. A file that cannot be read or parsed is left out with a limitation, never
guessed at. Nothing here decides a status: ``doc_impact`` weighs these facts
against the head report.
"""

from __future__ import annotations

import ast
import hashlib
import io
import os
import posixpath
import re
import stat
import tempfile
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

from stack_intel import git_history, git_ignores, route_judgement
from stack_intel.code_paths import (
    PY_SUFFIXES,
    TS_SUFFIXES,
    FileStamp,
    SourceFile,
    bytes_digest,
    is_test_path,
    is_under,
    parse_python,
    read_file_bytes,
    split_source_lines,
    under_skip_dir,
)
from stack_intel.definition_files import Unreadable, is_definition_file, toml_from_bytes
from stack_intel.git_history import FileChange
from stack_intel.route_judgement import other_apps

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from stack_intel.config import BackendConfig, Config
    from stack_intel.ts_facts import FactsCache

    # Builds the backend of a copy of the checkout at a root, from the files it may read.
    BuildAt = Callable[[Path, AbstractSet[str]], Any]

# A quoted string that starts like a URL path: a route decorator's argument or an include prefix.
_PATH_LITERAL_RE = re.compile(r"""["'`](/[^"'`\s]*)["'`]""")
_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch", "head", "options", "trace"})
_ROUTE_DECORATORS = _HTTP_METHODS | {"route", "api_route", "websocket"}
_PREFIX_CALLS = frozenset({"include_router", "APIRouter"})


@dataclass(frozen=True)
class Definition:
    """A definition outside any function body. ``header``: the lines of its
    declaration (decorators and signature, or a whole assignment), not its body.
    ``paths``: the URL paths its header names. ``indexed``: the symbol index lists
    definitions of its file, so a doc's name for it is resolved against them.
    ``decorators``: the source of its decorators; ``routes``: the ``(method or None,
    path)`` its route decorators declare. Two readings of a declaration to compare: ``method_free``,
    the signature and each decorator, a route's without its HTTP method, and ``route_free``, the same
    without the route decorators. They differ in length by the number of route decorators. ``own_header``:
    ``header`` without the first member's decorators, where those were in it; ``header`` picks the docs to
    open and ``own`` what counts as changed.
    """

    name: str
    container: str | None
    kind: str
    file: str
    line: int
    header: range
    scope: str = "module"
    paths: tuple[str, ...] = ()
    indexed: bool = True
    decorators: str = ""
    routes: tuple[tuple[str | None, str], ...] = ()
    method_free: tuple[str, ...] = ()
    route_free: tuple[str, ...] = ()
    own_header: range | None = None

    @property
    def own(self) -> range:
        return self.header if self.own_header is None else self.own_header

    @property
    def key(self) -> tuple[str | None, str]:
        return self.container, self.name

    @property
    def qualified(self) -> str:
        return f"{self.container}.{self.name}" if self.container else self.name


@dataclass(frozen=True)
class RemovedCommand:
    """A script, make target or mise task a definition file defined at the base and no longer does
    (``runner``: ``script`` for package.json, ``make`` or ``mise``), or what a cargo, go, just or task
    command may run differently after the change (``cargo``, ``go``, ``go main``, ``go module``,
    ``just``, ``just removed``, ``just unread``, ``task``, ``task removed``, ``task unread``: see
    ``touched_commands``). ``directory``: where the file is.
    """

    runner: str
    name: str
    file: str

    @property
    def directory(self) -> str:
        return posixpath.dirname(self.file)


@dataclass
class CodeDelta:
    """``base`` and ``head``: the definitions each parsed changed file had and has now,
    by its current path. ``removed``: base definitions that no changed file defines now. ``fragments``: route path
    strings (from non-test files) the base text held more of than the work tree.
    ``commands``: the removed command definitions. ``limitations``: what could not be read.
    """

    base: dict[str, tuple[Definition, ...]] = field(default_factory=dict)
    head: dict[str, tuple[Definition, ...]] = field(default_factory=dict)
    removed: list[Definition] = field(default_factory=list)
    fragments: dict[str, str] = field(default_factory=dict)
    rewired: bool = False
    commands: list[RemovedCommand] = field(default_factory=list)
    limitations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def names(self) -> set[str]:
        """The bare names a doc may use for what was removed or defined by a changed file."""
        return {d.name for d in self.removed} | {d.name for defs in self.head.values() for d in defs}


def path_literals(text: str) -> Counter[str]:
    return Counter(_PATH_LITERAL_RE.findall(text))


def _string_argument(call: ast.Call, keyword: str | None = None) -> str | None:
    value = call.args[0] if call.args and keyword is None else None
    for item in call.keywords:
        if item.arg == (keyword or "path"):
            value = item.value
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None


def _decorator_routes(node: ast.AST) -> tuple[tuple[str | None, str], ...]:
    out = []
    for decorator in getattr(node, "decorator_list", ()):
        if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute):
            name = decorator.func.attr
            path = _string_argument(decorator)
            # "" is a prefixed router's own root; any other literal without a "/" is no path (`mock.patch("a.b")`).
            if name in _ROUTE_DECORATORS and path is not None and (not path or path.startswith("/")):
                out.append((name.upper() if name in _HTTP_METHODS else None, path))
    return tuple(out)


def _without_routes(
    lines: Sequence[str], node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, end: int
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``Definition.method_free`` and ``route_free``. A route decorator may name its path by ``""`` or by a
    constant; a literal that is no path (``mock.patch("a.b")``) makes it none.
    """
    method_free = ["\n".join(lines[node.lineno - 1 : end])]
    route_free = list(method_free)
    for decorator in node.decorator_list:
        compared = decorator
        func = decorator.func if isinstance(decorator, ast.Call) else None
        path = _string_argument(decorator) if isinstance(decorator, ast.Call) else None
        if (
            isinstance(decorator, ast.Call)
            and isinstance(func, ast.Attribute)
            and func.attr in _ROUTE_DECORATORS
            and (not path or path.startswith("/"))
        ):
            if func.attr != "websocket":
                compared = ast.Call(
                    ast.Attribute(func.value, "route", ast.Load()),
                    decorator.args,
                    [keyword for keyword in decorator.keywords if keyword.arg != "methods"],
                )
        else:
            route_free.append(ast.dump(decorator))
        method_free.append(ast.dump(compared))
    return tuple(method_free), tuple(route_free)


def _call_route(call: ast.Call) -> str | None:
    """The URL path a call declares: ``add_api_route``'s, or a router prefix (``APIRouter(prefix=...)``,
    ``include_router(..., prefix=...)``).
    """
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
    path = (
        _string_argument(call, "prefix")
        if name in _PREFIX_CALLS
        else _string_argument(call)
        if name == "add_api_route"
        else None
    )
    return path if path is not None and path.startswith("/") else None


_WIRING_CALLS = frozenset(
    {
        "APIRouter",
        "add_api_route",
        "add_api_websocket_route",
        "add_route",
        "add_websocket_route",
        "include_router",
        "mount",
    }
)


def _wiring(node: ast.AST) -> str | None:
    """What can take routes away without a route path leaving the source: a router being made, a router, route
    or app being mounted, and a URL path assigned to a name, which a route or prefix may be declared by
    (``@app.get(ME)``).
    """
    if isinstance(node, ast.Call):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        return ast.dump(node) if name in _WIRING_CALLS else None
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Constant):
        value = node.value.value
        if isinstance(value, str) and value.startswith("/") and not any(c.isspace() for c in value):
            return value
    return None


def _decode_python(data: bytes) -> str | None:
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        return data.decode(encoding)
    except SyntaxError, UnicodeError, LookupError:
        return None


@dataclass(frozen=True)
class PythonFile:
    """What a Python source holds for a delta: its module- and class-level definitions (None when it
    does not parse) and the URL paths it declares as routes and router prefixes.
    """

    definitions: list[Definition] | None
    routes: Counter[str]
    wiring: Counter[str] = field(default_factory=Counter)


def _last_of_declaration(
    lines: Sequence[str], node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, body: int
) -> int:
    """The last line of ``node``'s declaration, its body starting on line ``body``: a comment between
    them says nothing of the declaration.
    """
    parts = [*node.bases, *node.keywords] if isinstance(node, ast.ClassDef) else [node.args, node.returns]
    nodes = (child for part in parts if part is not None for child in ast.walk(part))
    # A line of a multi-line default may start with `#` too.
    written = max([node.lineno, *(getattr(child, "end_lineno", None) or 0 for child in nodes)])
    last = max(written, body - 1)
    while last > written and (text := lines[last - 1].strip())[:1] in ("#", "") and not text.startswith("# type:"):
        last -= 1
    return last


def python_file(rel: str, data: bytes) -> PythonFile:
    """One parse and one walk of the source serve both its definitions and its route paths."""
    from stack_intel.py_index import index_python_module

    text = _decode_python(data)
    if text is None:
        return PythonFile(None, Counter())
    try:
        tree = parse_python(text, rel)
    except SyntaxError, ValueError, RecursionError:
        return PythonFile(None, Counter())
    nodes: dict[tuple[int, int], ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = {}
    routes: Counter[str] = Counter()
    wiring: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            path = _call_route(node)
            if path is not None:
                routes[path] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nodes[(node.lineno, node.col_offset)] = node
            routes.update(path for _, path in _decorator_routes(node))
        wired = _wiring(node)
        if wired is not None:
            wiring[wired] += 1
    lines = split_source_lines(text)
    out = []
    for symbol in index_python_module(tree, text):
        if symbol.scope == "local":
            continue
        node = nodes.get(symbol.node)
        if node is not None:
            start = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
            first = node.body[0]
            end = _last_of_declaration(lines, node, first.lineno)
            begins = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
            own = range(start, _last_of_declaration(lines, node, begins) + 1)
        else:
            start, end = symbol.line, symbol.end_line or symbol.line
            own = None
        header = range(start, end + 1)
        paths = tuple(dict.fromkeys(path_literals("\n".join(lines[start - 1 : end]))))
        decorators = "\n".join(lines[start - 1 : node.lineno - 1]) if node is not None else ""
        found = _decorator_routes(node) if node is not None else ()
        method_free, route_free = (
            _without_routes(lines, node, (own or header).stop - 1) if node is not None else ((), ())
        )
        out.append(
            Definition(
                symbol.name,
                symbol.container,
                symbol.kind,
                rel,
                symbol.line,
                header,
                symbol.scope,
                paths,
                decorators=decorators,
                routes=found,
                method_free=method_free,
                route_free=route_free,
                own_header=own,
            )
        )
    return PythonFile(out, routes, wiring)


def typescript_definitions(
    cache: FactsCache, repo_root: Path, head: Sequence[str], base: Mapping[str, bytes]
) -> tuple[dict[str, list[Definition]], dict[str, list[Definition]], list[str]]:
    """``(head, base, unread)``: the definitions of the work-tree files ``head`` and
    of the base contents ``base`` (by path), and the paths the helper could not
    read, in one helper run. Raises what ``FactsCache.facts_for`` raises.
    """
    with tempfile.TemporaryDirectory(prefix="stack-intel-base-") as scratch:
        sources: list[SourceFile] = []
        for path in head:
            file = repo_root / path
            sources.append(SourceFile(file, f"head:{path}", FileStamp.from_stat(file.stat())))
        root = Path(scratch).resolve()
        unwritten: list[str] = []
        for index, (path, data) in enumerate(base.items()):
            file = write_inside(root, f"{index}/{posixpath.basename(path)}", data)
            if file is None:
                unwritten.append(path)
                continue
            sources.append(SourceFile(file, f"base:{path}", FileStamp.from_stat(file.stat())))
        facts = cache.facts_for(sources) if sources else {}
    heads: dict[str, list[Definition]] = {}
    bases: dict[str, list[Definition]] = {}
    unread: list[str] = unwritten
    for source in sources:
        side, _, path = source.rel.partition(":")
        found = facts[source.rel]
        if found.status != "ok":
            unread.append(path)
            continue
        defs = [
            Definition(
                decl.name,
                decl.container,
                decl.kind,
                path,
                decl.line,
                range(decl.line, decl.line + decl.signature.count("\n") + 1),
                decl.scope,
            )
            for decl in found.decls
            if decl.scope != "local"
        ]
        (heads if side == "head" else bases)[path] = defs
    return heads, bases, unread


def _language(change: FileChange, config: Config) -> str | None:
    """``python`` for any Python file; ``typescript`` for a script under ``frontend.root``,
    the only place the TypeScript helper reads.
    """
    for path in change.paths:
        if path.endswith(PY_SUFFIXES):
            return "python"
        if config.frontend is not None and path.endswith(TS_SUFFIXES) and is_under(path, config.frontend.root):
            return "typescript"
    return None


def limit(kind: str, message: str, file: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "file": file, "message": message}


class BaseBlobs:
    """What each changed path held at ``base``, read once: ``base`` is a commit, or the index, which
    nothing writes while a delta is built, so the bytes cannot change. None for an added path and for one git cannot
    read.
    """

    def __init__(self, repo_root: Path, base: str) -> None:
        self._repo_root = repo_root
        self._base = base
        self._blobs: dict[str, bytes | None] = {}

    def of(self, change: FileChange) -> bytes | None:
        if change.status == "A":
            return None
        return self.at(change.old_path or change.path)

    def is_link(self, path: str) -> bool:
        return git_history.is_link(self._repo_root, self._base, path)

    def read(self, paths: Iterable[str]) -> None:
        """Reads ``paths`` through one git process. What it does not answer, ``at`` reads on its own."""
        self._blobs.update(git_history.batch_blobs(self._repo_root, self._base, list(dict.fromkeys(paths))))

    def at(self, path: str) -> bytes | None:
        if path not in self._blobs:
            self._blobs[path] = git_history.show(self._repo_root, self._base, path)
        return self._blobs[path]


@dataclass(frozen=True)
class _Contents:
    change: FileChange
    before: bytes | None
    after: bytes | None


def _read_contents(
    repo_root: Path, blobs: BaseBlobs, changes: Iterable[FileChange], limitations: list[dict[str, Any]]
) -> list[_Contents]:
    out = []
    for change in changes:
        before = blobs.of(change)
        after = None
        if change.status != "D":
            try:
                after = read_file_bytes(repo_root / change.path)
            except OSError as exc:
                limitations.append(
                    limit("definitions_not_read", f"{change.path} could not be read ({exc})", change.path)
                )
                continue
        out.append(_Contents(change, before, after))
    return out


def code_delta(
    repo_root: Path,
    config: Config,
    changes: Sequence[FileChange],
    base: str,
    facts_cache: Callable[[], FactsCache],
) -> CodeDelta:
    """The delta of the changed Python files, the changed TypeScript files under
    ``frontend.root`` and the changed command definition files. ``facts_cache``
    is called only when a TypeScript file changed.
    """
    delta = CodeDelta()
    blobs = BaseBlobs(repo_root, base)
    python = _PythonFiles()
    source = [c for c in changes if _language(c, config) is not None]
    blobs.read(_read_at_base(changes, config))
    for contents in _read_contents(repo_root, blobs, source, delta.limitations):
        if _language(contents.change, config) == "python":
            _compare_python(delta, python, contents)
    typescript = [c for c in source if _language(c, config) == "typescript"]
    if typescript:
        _compare_typescript(delta, repo_root, blobs, typescript, facts_cache)
    _settle_removed(delta, source)
    root = None if config.backend is None else posixpath.normpath(config.backend.root)
    delta.fragments, delta.rewired = _removed_fragments(repo_root, blobs, python, source, root)
    delta.commands = removed_commands(repo_root, blobs, changes, delta.limitations)
    delta.commands += touched_commands(repo_root, blobs, changes, delta.limitations)
    return delta


def _read_at_base(changes: Iterable[FileChange], config: Config) -> list[str]:
    """The paths ``code_delta`` may read at the base: of each changed file it compares, and the manifests above an
    added or deleted Rust file.
    """
    from stack_intel.cargo_manifest import is_cargo_file
    from stack_intel.just_recipes import is_just_file
    from stack_intel.task_tasks import is_task_file

    paths: list[str] = []
    for change in changes:
        if change.status != "M" and change.path.endswith(".rs"):
            for path in change.paths:
                above = PurePosixPath(path).parents
                paths += [(directory / "Cargo.toml").as_posix() for directory in above]
        if change.status != "A" and (
            _language(change, config) is not None
            or (change.status == "M" and change.path.endswith(".go"))
            or is_cargo_file(change.path)
            or is_just_file(change.path)
            or is_task_file(change.path)
            or is_definition_file(change.path)
        ):
            paths.append(change.old_path or change.path)
    return paths


class _PythonFiles:
    """Each changed Python file's base and work-tree contents read once, for both its definitions and its
    route paths: a large module costs one parse a side.
    """

    def __init__(self) -> None:
        self._read: dict[tuple[str, bytes], PythonFile] = {}

    def of(self, rel: str, data: bytes) -> PythonFile:
        key = (rel, data)
        if key not in self._read:
            self._read[key] = python_file(rel, data)
        return self._read[key]


def _compare_python(delta: CodeDelta, python: _PythonFiles, contents: _Contents) -> None:
    change = contents.change
    base_rel = change.old_path or change.path
    old = python.of(base_rel, contents.before).definitions if contents.before is not None else []
    new = python.of(change.path, contents.after).definitions if contents.after is not None else []
    if old is None or new is None:
        message = f"{change.path} does not parse, so its definitions were not compared"
        delta.limitations.append(limit("definitions_not_read", message, change.path))
        return
    delta.base[change.path] = tuple(replace(d, indexed=python_indexed(d.file)) for d in old)
    if contents.after is not None:
        delta.head[change.path] = tuple(replace(d, indexed=python_indexed(d.file)) for d in new)


def python_indexed(rel: str) -> bool:
    """Whether the symbol index reads a tracked Python file: it walks every one, ``[backend]`` or not,
    except under ``UNWALKED_DIRS`` (``iter_source_files``).
    """
    return not under_skip_dir(rel)


def _compare_typescript(
    delta: CodeDelta,
    repo_root: Path,
    blobs: BaseBlobs,
    changes: Sequence[FileChange],
    facts_cache: Callable[[], FactsCache],
) -> None:
    from stack_intel.ts_bridge import HelperError, ToolchainUnavailable

    contents = _read_contents(repo_root, blobs, changes, delta.limitations)
    head = [c.change.path for c in contents if c.after is not None]
    before = {c.change.path: c.before for c in contents if c.before is not None}
    try:
        heads, bases, unread = typescript_definitions(facts_cache(), repo_root, head, before)
    except (HelperError, ToolchainUnavailable) as exc:
        message = f"TypeScript definitions of {len(contents)} changed file(s) were not compared: {exc}"
        delta.limitations.append(limit("frontend_unavailable", message))
        return
    for path in unread:
        delta.limitations.append(limit("definitions_not_read", f"{path} could not be parsed", path))
    for item in contents:
        path = item.change.path
        if path in unread:
            continue
        delta.base[path] = tuple(bases.get(path, ()))
        if path in heads:
            delta.head[path] = tuple(heads[path])


def _settle_removed(delta: CodeDelta, changes: Iterable[FileChange]) -> None:
    """A base definition is removed when its file defines nothing of that name and
    container now and no other changed file does (a move is not a removal).
    """
    now_anywhere = {d.key for defs in delta.head.values() for d in defs}
    for change in changes:
        old = delta.base.get(change.path)
        if old is None:
            continue
        here = {d.key for d in delta.head.get(change.path, ())}
        delta.removed.extend(d for d in old if d.key not in here and d.key not in now_anywhere)


def _under_root(path: str, root: str | None) -> bool:
    return root is not None and (root == "." or is_under(path, root))


def _is_app_python(path: str) -> bool:
    return path.endswith(PY_SUFFIXES) and not is_test_path(path)


def _removed_fragments(
    repo_root: Path, blobs: BaseBlobs, python: _PythonFiles, changes: Iterable[FileChange], backend: str | None
) -> tuple[dict[str, str], bool]:
    """The route path literals the change removed, each with a file it left, and whether it removed wiring
    from a file under ``backend``, the backend's root. Each side of a rename counts by its own path, so what
    moves out of the root, into a test or to a name that is not Python is removed.
    """
    before: Counter[str] = Counter()
    after: Counter[str] = Counter()
    wired: Counter[str] = Counter()
    kept: Counter[str] = Counter()
    first: dict[str, str] = {}
    for change in changes:
        was = change.old_path or change.path
        if _is_app_python(was) and (old := blobs.of(change)) is not None:
            held = python.of(was, old)
            found = held.routes
            before += found
            if _under_root(was, backend):
                wired += held.wiring
            for fragment in found:
                first.setdefault(fragment, was)
        if change.status != "D" and _is_app_python(change.path):
            try:
                now = python.of(change.path, read_file_bytes(repo_root / change.path))
            except OSError:
                continue
            after += now.routes
            if _under_root(change.path, backend):
                kept += now.wiring
    return {fragment: first[fragment] for fragment in (before - after)}, bool(wired - kept)


def _definition_names(name: str, data: bytes) -> tuple[frozenset[tuple[str, str]], bool] | Unreadable | None:
    """``(names, complete)`` a command definition file defines, each name with its runner (``script``,
    ``make`` or ``mise``); ``Unreadable`` for one this reads and cannot parse; None for any other file.
    ``complete`` is False when the file may define more than the reader sees.
    """
    from stack_intel.make_targets import MAKEFILE_NAMES, make_targets_from_bytes
    from stack_intel.mise_tasks import config_file, mise_file_from_bytes
    from stack_intel.package_manifest import package_scripts_from_bytes

    def of(runner: str, names: Iterable[str]) -> frozenset[tuple[str, str]]:
        return frozenset((runner, n) for n in names)

    base = posixpath.basename(name)
    if base == "package.json":
        scripts = package_scripts_from_bytes(name, data)
        return scripts if isinstance(scripts, Unreadable) else (of("script", scripts), True)
    if base in MAKEFILE_NAMES:
        targets = make_targets_from_bytes(data)
        return of("make", targets.targets), targets.opaque is None
    if config_file(name) is not None:
        mise = mise_file_from_bytes(name, data)
        return mise if isinstance(mise, Unreadable) else (of("mise", mise.tasks), mise.opaque is None)
    return None


# A target file by its place: `src/bin/x.rs`, `src/bin/x/main.rs`, `examples/x.rs`, `examples/x/main.rs`.
_CARGO_TARGET_RE = re.compile(r"(?:.*/)?(?:src/bin|examples)/(?P<name>[^/]+?)(?:\.rs|/.*\.rs)")
_GO_PACKAGE_RE = re.compile(rb"^package\s+(\w+)", re.MULTILINE)


def touches_cargo_or_go(path: str) -> bool:
    """A file whose change can change what a cargo or go command runs."""
    from stack_intel.cargo_manifest import is_cargo_file
    from stack_intel.go_modules import is_go_file

    return is_cargo_file(path) or is_go_file(path) or path.endswith((".rs", ".go"))


def _toml(rel: str, data: bytes | None) -> dict[str, Any]:
    parsed = toml_from_bytes(rel, data) if data is not None else None
    return parsed if isinstance(parsed, dict) else {}


def _declarations(rel: str, data: bytes | None) -> dict[tuple[str, str], Any]:
    """What a ``Cargo.toml`` or ``.cargo`` config declares, keyed by (kind, name): each target with its
    ``path``, the package's name, each alias with its expansion, and the workspace's ``members``,
    ``exclude`` and ``default-members`` patterns.
    """
    table = _toml(rel, data)
    out: dict[tuple[str, str], Any] = {}
    if posixpath.basename(rel) != "Cargo.toml":
        aliases = table.get("alias")
        for name, words in (aliases if isinstance(aliases, dict) else {}).items():
            out["alias", name] = words
        return out
    package = table.get("package")
    if isinstance(package, dict) and isinstance(package.get("name"), str):
        out["package", package["name"]] = None
    for kind in ("bin", "example"):
        entries = table.get(kind)
        for entry in entries if isinstance(entries, list) else ():
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                out[kind, entry["name"]] = entry.get("path")
    workspace = table.get("workspace")
    for key in ("members", "exclude", "default-members"):
        patterns = workspace.get(key) if isinstance(workspace, dict) else None
        for pattern in patterns if isinstance(patterns, list) else ():
            if isinstance(pattern, str):
                out["member", pattern] = None
    return out


class _CargoTouched:
    """The cargo names a change touches, read from both sides of each changed file."""

    def __init__(self, repo_root: Path, blobs: BaseBlobs) -> None:
        self.repo_root = repo_root
        self.blobs = blobs
        self.names: dict[str, str] = {}

    def add(self, name: str, path: str) -> None:
        self.names.setdefault(name, path)

    def manifest(self, rel: str, before: bytes | None, after: bytes | None) -> None:
        old, new = _declarations(rel, before), _declarations(rel, after)
        for kind, name in {key for key in old.keys() | new.keys() if old.get(key, ...) != new.get(key, ...)}:
            if kind == "member":
                for package in self._packages_at(posixpath.dirname(rel), name):
                    self.add(package, rel)
            else:
                self.add(name, rel)

    def target_file(self, rel: str) -> None:
        """An added or deleted ``.rs`` file: the target its place makes, the package's own bin for
        ``src/main.rs``, and any target a manifest above it declares at its path.
        """
        if (found := _CARGO_TARGET_RE.fullmatch(rel)) is not None:
            self.add(found["name"], rel)
        directory = posixpath.dirname(rel)
        while True:
            manifest = posixpath.join(directory, "Cargo.toml")
            declared = {**_declarations(manifest, self.blobs.at(manifest)), **self._now(manifest)}
            if declared:
                for (kind, name), path in declared.items():
                    at = posixpath.normpath(posixpath.join(directory, path)) if isinstance(path, str) else None
                    if (kind in ("bin", "example") and at == rel) or (
                        kind == "package" and rel == posixpath.join(directory, "src/main.rs")
                    ):
                        self.add(name, rel)
                return
            if not directory:
                return
            directory = posixpath.dirname(directory)

    def aliases(self) -> None:
        """Every alias whose expansion names a touched target or package."""
        if not self.names:
            return
        code, out = git_history.git_bytes(
            self.repo_root,
            "ls-files",
            "-z",
            "--cached",
            "--others",
            *git_ignores.listing_rules(self.repo_root),
            "--",
            ":(glob)**/.cargo/config",
            ":(glob)**/.cargo/config.toml",
        )
        if code != 0:
            return
        for item in out.split(b"\0"):
            rel = item.decode("utf-8", "surrogateescape")
            if not rel:
                continue
            for (_, alias), words in _declarations(rel, _read_or_none(self.repo_root / rel)).items():
                split = words.split() if isinstance(words, str) else words if isinstance(words, list) else []
                named = {part for word in split if isinstance(word, str) for part in word.split("=")}
                if named & self.names.keys():
                    self.add(alias, rel)

    def _now(self, rel: str) -> dict[tuple[str, str], Any]:
        return _declarations(rel, _read_or_none(self.repo_root / rel))

    def _packages_at(self, root: str, pattern: str) -> set[str]:
        """The package names of the member directories ``pattern`` matches, in the work tree or at the base."""
        names: set[str] = set()
        literal = not any(ch in pattern for ch in "*?[")
        directories = (
            [posixpath.normpath(posixpath.join(root, pattern))]
            if literal
            else [
                posixpath.relpath(str(path.parent), self.repo_root)
                for path in (self.repo_root / root).glob(f"{pattern}/Cargo.toml")
            ]
        )
        for directory in directories:
            manifest = posixpath.join(directory, "Cargo.toml")
            for kind, name in {**_declarations(manifest, self.blobs.at(manifest)), **self._now(manifest)}:
                if kind == "package":
                    names.add(name)
        return names


def touched_commands(
    repo_root: Path, blobs: BaseBlobs, changes: Iterable[FileChange], limitations: list[dict[str, Any]]
) -> list[RemovedCommand]:
    """What a cargo or go command may run differently after the change, as ``RemovedCommand`` rows:
    ``cargo`` with each package, target or alias name whose declaration changed (a target added,
    removed, renamed or moved to another ``path``, a package renamed, a ``members``, ``exclude`` or
    ``default-members`` entry, an alias, and an alias whose expansion names one of those), or that a
    target file added or deleted makes; ``go`` with the directory of an added or deleted ``.go`` file,
    or of one whose package clause changes to or from ``main`` (``go main``); and ``go module`` with
    the directory of a changed ``go.mod`` or ``go.work``; ``just`` and ``task`` with each recipe, alias,
    module, task or include name whose declaration a justfile, ``.just`` file or Taskfile added or
    changed, ``just removed`` and ``task removed`` with each it removed, and ``just unread`` and
    ``task unread`` with each name of a file the reader cannot read after the change. Nothing is
    proven: a doc mention that names one is listed as changed.
    """
    from stack_intel.cargo_manifest import is_cargo_file
    from stack_intel.go_modules import is_go_file
    from stack_intel.just_recipes import is_just_file
    from stack_intel.task_tasks import is_task_file

    cargo = _CargoTouched(repo_root, blobs)
    out: dict[tuple[str, str], str] = {}
    for change in changes:
        old_path = change.old_path or change.path
        gone = (old_path,) if change.status in ("D", "R") else ()
        added = (change.path,) if change.status in ("A", "R") else ()
        for path in dict.fromkeys(change.paths):
            if is_go_file(path):
                out.setdefault(("go module", posixpath.dirname(path)), path)
            elif path.endswith(".go"):
                if path in gone or path in added:
                    out.setdefault(("go", posixpath.dirname(path)), path)
                elif (now := _read_changed(repo_root, path, limitations)) is not None and _go_main(
                    blobs.of(change)
                ) != _go_main(now):
                    out.setdefault(("go main", posixpath.dirname(path)), path)
            elif is_cargo_file(path):
                before = blobs.of(change) if path == old_path and change.status != "A" else None
                if path in gone:
                    cargo.manifest(path, before, None)
                elif (now := _read_changed(repo_root, path, limitations)) is not None:
                    cargo.manifest(path, before, now)
            elif path.endswith(".rs") and (path in gone or path in added):
                cargo.target_file(path)
            elif is_just_file(path) or is_task_file(path):
                runner = "just" if is_just_file(path) else "task"
                before = blobs.of(change) if path == old_path and change.status != "A" else None
                after = None if path in gone else _read_or_none(repo_root / path)
                if after is None and path not in gone:
                    found = dict.fromkeys(_runner_declarations(path, before) or {}, "unread")
                else:
                    found = _changed_declarations(path, before, after)
                for name, how in found.items():
                    out.setdefault((runner if how == "changed" else f"{runner} {how}", name), path)
    cargo.aliases()
    out.update({("cargo", name): path for name, path in cargo.names.items()})
    return [RemovedCommand(runner, name, path) for (runner, name), path in sorted(out.items())]


def _changed_declarations(rel: str, before: bytes | None, after: bytes | None) -> dict[str, str]:
    """The names whose declaration differs between two versions of a justfile or Taskfile, each with
    ``removed``, ``changed``, or ``unread`` when the reader cannot read the version after it.
    """
    old, new = _runner_declarations(rel, before), _runner_declarations(rel, after)
    if new is None:
        return dict.fromkeys(old or {}, "unread")
    if old is None:
        return dict.fromkeys(new, "changed")
    return {
        name: "removed" if name not in new else "changed"
        for name in old.keys() | new.keys()
        if old.get(name) != new.get(name)
    }


def _runner_declarations(rel: str, data: bytes | None) -> dict[str, object] | None:
    """The names a justfile or Taskfile declares, {} for no file, None for one the reader cannot read."""
    from stack_intel.just_recipes import is_just_file, just_file_from_bytes
    from stack_intel.task_tasks import task_file_from_bytes

    if data is None:
        return {}
    if is_just_file(rel):
        just = just_file_from_bytes(rel, data)
        if isinstance(just, Unreadable) or just.opaque is not None:
            return None
        declared: dict[str, object] = {r.name: (r.parameters, r.private, r.systems) for r in just.recipes}
        declared.update({a.name: a.target for a in just.aliases})
        declared.update({m.name or "": (m.path, m.optional) for m in just.modules})
        return declared
    task = task_file_from_bytes(rel, data)
    if isinstance(task, Unreadable) or task.opaque is not None:
        return None
    declared = {t.name: (t.aliases, t.internal) for t in task.tasks}
    declared.update({alias: t.name for t in task.tasks for alias in t.aliases})
    declared.update({i.namespace: (i.taskfile, i.flatten, i.internal, i.aliases, i.excludes) for i in task.includes})
    return declared


def _go_main(data: bytes | None) -> bool:
    found = _GO_PACKAGE_RE.search(data) if data is not None else None
    return found is not None and found[1] == b"main"


def _read_or_none(path: Path) -> bytes | None:
    try:
        return read_file_bytes(path)
    except OSError:
        return None


def _read_changed(repo_root: Path, path: str, limitations: list[dict[str, Any]]) -> bytes | None:
    """The work tree's ``path``; None, with a limitation, when it cannot be read."""
    try:
        return read_file_bytes(repo_root / path)
    except OSError as exc:
        limitations.append(limit("definitions_not_read", f"{path} could not be read ({exc})", path))
        return None


def _unparsed(where: str, found: Unreadable, path: str) -> dict[str, Any]:
    return limit("definitions_not_read", f"{where} could not be parsed ({found.error})", path)


def removed_commands(
    repo_root: Path, blobs: BaseBlobs, changes: Iterable[FileChange], limitations: list[dict[str, Any]]
) -> list[RemovedCommand]:
    """The commands each changed definition file defined at the base and defines no more.
    A file that may define more than the reader sees (an include, a pattern rule)
    proves nothing missing, so it removes nothing.
    """
    out: list[RemovedCommand] = []
    for change in changes:
        if not is_definition_file(change.path):
            continue
        old_path = change.old_path or change.path
        old = blobs.of(change)
        before = None if old is None else _definition_names(old_path, old)
        if isinstance(before, Unreadable) and blobs.is_link(old_path):
            before = None
        after = None
        if change.status != "D":
            # A file with nothing to lose at the base is read only to say that it cannot be parsed.
            unread: list[dict[str, Any]] = []
            data = _read_changed(repo_root, change.path, unread)
            if data is None:
                if before is not None:
                    limitations.extend(unread)
                continue
            after = _definition_names(change.path, data)
        if isinstance(after, Unreadable):
            limitations.append(_unparsed(change.path, after, change.path))
            continue
        if isinstance(before, Unreadable):
            limitations.append(_unparsed(f"{old_path} at the base", before, change.path))
            continue
        if before is None or (change.status != "D" and (after is None or not after[1])):
            continue
        now: frozenset[tuple[str, str]] = frozenset() if after is None else after[0]
        out.extend(RemovedCommand(runner, name, change.path) for runner, name in sorted(before[0] - now))
    return out


def write_inside(root: Path, rel: str, data: bytes) -> Path | None:
    """Write ``data`` to a new file at ``root/rel``, never outside ``root`` (a resolved directory) and
    never through a symlink; None, writing nothing, when ``rel`` is not a ``safe_path``, a directory on
    the way is a symlink or not a directory, or the file exists.
    """
    if not git_history.safe_path(rel):
        return None
    *parents, name = rel.split("/")
    directory = root
    try:
        for part in parents:
            directory = directory / part
            with suppress(FileExistsError):
                directory.mkdir()
            if not stat.S_ISDIR(directory.lstat().st_mode):
                return None
        file = directory / name
        if not file.resolve().is_relative_to(root):
            return None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        descriptor = os.open(file, flags, 0o644)
    except OSError:
        return None
    with os.fdopen(descriptor, "wb") as out:
        out.write(data)
    return file


class BaseBuildError(Exception):
    """The analysis of the base copy failed; its cause is what it raised."""


class BaseRoutes(NamedTuple):
    """``routes``, and ``others`` of a second FastAPI app, as ``(method, path, file, handler)``; ``gaps`` as
    ``route_judgement.gap_identity`` names them.
    """

    routes: tuple[tuple[str, str, str, str], ...]
    gaps: frozenset[tuple[object, ...]]
    others: tuple[tuple[str, str, str, str], ...] = ()

    @property
    def served(self) -> tuple[tuple[str, str, str, str], ...]:
        return (*self.routes, *self.others)


# The fact store's name for a `BaseRoutes`, kept under `_base_key`.
_BASE_ROUTES = "doc_impact_facts.base_routes"


def _base_key(backend: BackendConfig, contents: Mapping[str, bytes]) -> str:
    """A digest of all the build of a base reads: the ``[backend]`` table and each file written out for it."""
    digest = hashlib.sha256(usedforsecurity=False)
    digest.update(repr(backend).encode("utf-8", "surrogateescape"))
    for path in sorted(contents):
        digest.update(f"\0{path}\0{bytes_digest(contents[path])}".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _stored_base_routes(value: object) -> BaseRoutes | None:
    """``value`` when it has the shape of a stored `BaseRoutes`, else None."""
    if not isinstance(value, dict):
        return None
    routes, gaps, others = value.get("routes"), value.get("gaps"), value.get("others")
    if not isinstance(routes, list) or not isinstance(gaps, list) or not isinstance(others, list):
        return None
    rows = [*routes, *others]
    if not all(isinstance(row, list) and len(row) == 4 and all(isinstance(v, str) for v in row) for row in rows):
        return None
    if not all(
        isinstance(gap, list) and len(gap) == 4 and all(v is None or isinstance(v, str) for v in gap) for gap in gaps
    ):
        return None
    return BaseRoutes(
        tuple((m, p, f, h) for m, p, f, h in routes),
        frozenset(tuple(gap) for gap in gaps),
        tuple((m, p, f, h) for m, p, f, h in others),
    )


def base_routes(
    repo_root: Path, backend: BackendConfig, base: str, build_at: BuildAt | None = None
) -> BaseRoutes | None:
    """Every route the app mounted at ``base``, and what hid others from the analysis: the backend package, its
    lock, Python version file and library capture are written from the base to a scratch directory
    and analyzed as the work tree is, by ``build_at`` when given (the work tree's builder), else with
    the fact store of ``repo_root``. None when the base cannot be read, ``GitError`` where git failed; an
    analysis that fails raises.

    A result without a diagnostic (one may be a failure that clears) is kept in that store under what
    was read from the base, so every later comparison with the same base takes it from there.
    """
    from stack_intel import fact_store, router_graph

    package_dir = posixpath.normpath(backend.source_dir)
    listed = git_history.tree_files(repo_root, base, [package_dir])
    if listed is None:
        raise git_history.GitError("git could not list the backend at the base")
    if not listed:
        return None
    if backend.package is None:
        # The whole import root: the analysis reads only its Python files, and the root may be the repository's.
        listed = [path for path in listed if path.endswith(PY_SUFFIXES)]
    capture = backend.capture.file if backend.capture is not None else None
    extras = [posixpath.normpath(path) for path in (backend.lock, backend.python_version_file, capture) if path]
    contents = git_history.blob_contents(repo_root, base, [*listed, *extras])
    # Without this a failed read passes for an app with no routes.
    if not contents.keys() >= set(listed):
        raise git_history.GitError("git could not read the backend at the base")
    store = fact_store.shared(repo_root)
    key = _base_key(backend, contents)
    if (stored := _stored_base_routes(store.get(_BASE_ROUTES, key))) is not None:
        return stored
    with tempfile.TemporaryDirectory(prefix="stack-intel-base-") as scratch:
        root = Path(scratch).resolve()
        if any(write_inside(root, path, data) is None for path, data in contents.items()):
            return None
        try:
            if build_at is not None:
                model = build_at(root, set(contents))
            else:
                model = router_graph.build_backend_model(
                    root / backend.root,
                    backend.package,
                    backend.app,
                    root,
                    lock=backend.lock,
                    library=capture,
                    visible=set(contents),
                    python_version_file=backend.python_version_file,
                    store=store,
                )
        except Exception as exc:
            raise BaseBuildError from exc
        gaps = frozenset(
            route_judgement.gap_identity(root, problem.as_limitation())
            for problem in (*model.diagnostics, *model.limitations)
        )
    apps = other_apps((node.id, node.kind, node.served) for node in model.routers)
    found = BaseRoutes(
        tuple((route.method, route.path, route.file, route.handler) for route in model.routes),
        gaps,
        tuple((r.method, r.path, r.file, r.handler) for r in model.unmounted_routes if r.chain[0] in apps),
    )
    if not model.diagnostics:
        rows = {"routes": [list(row) for row in found.routes], "others": [list(row) for row in found.others]}
        store.put(_BASE_ROUTES, key, {**rows, "gaps": [list(g) for g in gaps]})
    return found
