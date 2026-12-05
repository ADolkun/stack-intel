"""Identifier words that occur as code, per file, for resolving symbol mentions in docs.

A name a doc puts in a code span passes the symbol check when some tracked code
file really uses it. "Really" is the point: Python is read with ``ast``, so a
name that survives only in a comment or docstring (the drift the check exists
to catch, such as a removed helper still described in a docstring) does not
count, while names inside ordinary string constants do (settings keys, dotted
import paths). Other code files have no parser here and contribute every
identifier-shaped word.

Dotted texts (``HeartbeatConfig.pg_max_retry_seconds``) are kept as wholes,
every contiguous window of two to ``MAX_DOTTED_PARTS`` parts of each attribute
chain, so a dotted mention can match as written instead of part by part.

The other side of a dotted mention is what a Python module binds at top
level: each file's ``CodeWords.top``, joined across files (star imports
followed) by ``module_bindings`` so ``module.Name`` reaches them, and
``package_bindings_from_bytes`` for a package's ``__init__.py`` alone.

Functions are pure over ``(rel, text)`` or ``(rel, bytes)``: no git, no
filesystem, so the runtime can cache each file's words by its stamp.
"""

from __future__ import annotations

import ast
import bisect
import builtins
import io
import os
import posixpath
import re
import tokenize
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import NamedTuple

from stack_intel.code_paths import PARSE_ERRORS
from stack_intel.doc_rules import STAGE
from stack_intel.problems import Problem, diagnostic

# More threads stopped helping at 4 on a 14-core Mac.
PARALLEL_WORKERS = min(8, os.process_cpu_count() or 1)

# Code files whose identifiers count. Lockfiles are left out: they list package
# names, not code, and would make almost any word resolve.
CODE_SUFFIXES: tuple[str, ...] = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".cjs",
    ".mjs",
    ".sql",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".sh",
    ".proto",
    ".css",
    ".ini",
    ".cfg",
)
CODE_FILE_NAMES = frozenset({".env.example"})
CODE_FILE_PREFIXES: tuple[str, ...] = ("Dockerfile",)
LOCKFILE_NAMES = frozenset(
    {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock"}
)

BUILTIN_WORDS: frozenset[str] = frozenset(dir(builtins))

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DOTTED_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
# A bad or unknown coding cookie raises SyntaxError from detect_encoding,
# LookupError for an unknown codec, UnicodeDecodeError for rejected bytes.
_DECODE_ERRORS: tuple[type[Exception], ...] = (SyntaxError, LookupError, UnicodeDecodeError)
# Node fields that hold identifiers: Name.id, Attribute.attr, arg.arg,
# keyword.arg, alias.name/asname, ImportFrom.module, the name of a def, class,
# except handler, match capture or type parameter, Global/Nonlocal.names, and
# MatchMapping.rest / MatchClass.kwd_attrs.
_IDENTIFIER_FIELDS: tuple[str, ...] = ("id", "attr", "arg", "name", "asname", "module", "names", "rest", "kwd_attrs")
_DOCSTRING_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


# Every window is stored, so without a cap a chain of n parts takes cubic
# memory; qualified names are far shorter.
MAX_DOTTED_PARTS = 10


@dataclass(frozen=True)
class CodeWords:
    """``words``: single identifiers. ``dotted``: dotted texts of two or more
    parts. ``top``: what a Python file binds at top level; None for a file
    that is not Python or does not parse, and for a union of files.
    ``unknowable_write``: ``file:line`` of the first attribute write whose name
    the analysis cannot read (``unknowable_write_line``); for a union, the
    first file's."""

    words: frozenset[str]
    dotted: frozenset[str]
    top: TopLevel | None = None
    unknowable_write: str | None = None

    def has_dotted(self, name: str) -> bool:
        """Whether a dotted text is used as written. One of more than
        ``MAX_DOTTED_PARTS`` parts is stored only as windows, so it counts when
        each of its windows of that length is stored; one window absent means
        the whole chain is in no file."""
        parts = name.split(".")
        if len(parts) <= MAX_DOTTED_PARTS:
            return name in self.dotted
        return all(
            ".".join(parts[start : start + MAX_DOTTED_PARTS]) in self.dotted
            for start in range(len(parts) - MAX_DOTTED_PARTS + 1)
        )


EMPTY = CodeWords(frozenset(), frozenset())


def is_code_file(rel: str) -> bool:
    """Whether a repo-relative path's identifiers feed the word table."""
    name = posixpath.basename(rel)
    if name in LOCKFILE_NAMES:
        return False
    return name in CODE_FILE_NAMES or name.startswith(CODE_FILE_PREFIXES) or name.endswith(CODE_SUFFIXES)


def is_python_file(rel: str) -> bool:
    return rel.endswith(".py")


def _windows(parts: Sequence[str]) -> Iterable[str]:
    """Every contiguous run of two to ``MAX_DOTTED_PARTS`` parts, joined by dots."""
    for start in range(len(parts) - 1):
        for end in range(start + 2, min(start + MAX_DOTTED_PARTS, len(parts)) + 1):
            yield ".".join(parts[start:end])


def _add_text(text: str, words: set[str], dotted: set[str]) -> None:
    words.update(_WORD_RE.findall(text))
    for match in _DOTTED_RE.findall(text):
        dotted.update(_windows(match.split(".")))


def plain_words(text: str) -> CodeWords:
    """Every identifier-shaped word and dotted text, for files without a parser here."""
    words: set[str] = set()
    dotted: set[str] = set()
    _add_text(text, words, dotted)
    return CodeWords(frozenset(words), frozenset(dotted))


def _chain(node: ast.Attribute) -> list[str]:
    """``a.b.c`` → ``["a", "b", "c"]``; a chain on a call or subscript stops
    there (``f().b.c`` → ``["b", "c"]``)."""
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    parts.reverse()
    return parts


def _add_identifier(value: str, words: set[str], dotted: set[str]) -> None:
    # Import names (`a.b.c`) and ImportFrom.module arrive dotted.
    parts = value.split(".")
    words.update(part for part in parts if part)
    if len(parts) > 1:
        dotted.update(_windows(parts))


# Per node class: (its identifier fields, its fields that hold child nodes).
_NODE_FIELDS: dict[type, tuple[tuple[str, ...], tuple[str, ...]]] = {}


def _node_fields(cls: type) -> tuple[tuple[str, ...], tuple[str, ...]]:
    fields = _NODE_FIELDS.get(cls)
    if fields is None:
        names: tuple[str, ...] = getattr(cls, "_fields", ())
        fields = (tuple(n for n in _IDENTIFIER_FIELDS if n in names), names)
        _NODE_FIELDS[cls] = fields
    return fields


def python_tree_words(tree: ast.AST) -> CodeWords:
    """Identifiers of a parsed Python module (see the module docstring).

    One walk over the tree, parents before children, so a docstring and an
    inner link of an attribute chain are known before they are reached; the
    load/store context nodes, which name nothing, are not visited. This is
    the docs check's cold-run hot spot (every tracked Python file)."""
    words: set[str] = set()
    dotted: set[str] = set()
    docstrings: set[int] = set()
    # Inner links of an attribute chain are covered by the outermost one.
    inner_attrs: set[int] = set()
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        identifier_fields, child_fields = _node_fields(type(node))
        for name in identifier_fields:
            value = getattr(node, name, None)
            if isinstance(value, str):
                _add_identifier(value, words, dotted)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        _add_identifier(item, words, dotted)
        if isinstance(node, ast.Attribute):
            inner_attrs.add(id(node.value))
            if id(node) not in inner_attrs:
                parts = _chain(node)
                if len(parts) > 1:
                    dotted.update(_windows(parts))
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name != "*":
                    dotted.update(_windows([*node.module.split("."), alias.name]))
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, str) and id(node) not in docstrings:
                _add_text(node.value, words, dotted)
        elif isinstance(node, _DOCSTRING_OWNERS) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
        for name in child_fields:
            value = getattr(node, name, None)
            if isinstance(value, ast.AST):
                if not isinstance(value, ast.expr_context):
                    stack.append(value)
            elif isinstance(value, list):
                stack.extend(item for item in value if isinstance(item, ast.AST))
    return CodeWords(frozenset(words), frozenset(dotted))


def python_tree_facts(rel: str, text: str, tree: ast.Module) -> CodeWords:
    """``python_tree_words`` plus what the module binds at top level and its
    first unknowable attribute write: everything ``python_words`` returns for
    source that parses, from a tree another reader already built of ``text``."""
    words = python_tree_words(tree)
    used = _WRITE_NAMES & words.words
    line = unknowable_write_line(tree, text, {_HINT_OF.get(name, name) for name in used}) if used else None
    return CodeWords(words.words, words.dotted, top_level(tree), None if line is None else f"{rel}:{line}")


# Where in a file an unknowable write may be: only the statements and expressions spanning one of
# these words are walked. `str.find` keeps the scan cheap; a match in a comment or string costs a walk.
_HINT_WORDS = ("setattr", "__dict__", "vars", "locals", "globals", "__bases__", "__class__")
_NAMESPACE_CALLS = frozenset({"vars", "locals", "globals"})
# Each is an identifier wherever code uses it, so only the hint words of a module's own words are searched for.
_HINT_OF = {"__setattr__": "setattr"}
_WRITE_NAMES = frozenset({*_HINT_WORDS, *_HINT_OF})
_NAMESPACE_WRITES = frozenset({"update", "setdefault", "__setitem__"})
_SWAPPED_ATTRIBUTES = frozenset({"__bases__", "__class__", "__dict__"})


def _is_namespace(node: ast.expr) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "__dict__"
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _NAMESPACE_CALLS


def _is_setattr(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "setattr") or (
        isinstance(node, ast.Attribute) and node.attr == "__setattr__"
    )


def _setattr_name(call: ast.Call) -> ast.expr | None:
    """The argument naming the attribute: second for ``setattr(obj, name, v)``
    and ``object.__setattr__(obj, name, v)``, first for ``obj.__setattr__(name, v)``."""
    func = call.func
    bound = isinstance(func, ast.Attribute) and not (
        isinstance(func.value, ast.Name) and func.value.id in ("object", "type")
    )
    at = 0 if bound else 1
    if any(isinstance(arg, ast.Starred) for arg in call.args[: at + 1]) or len(call.args) <= at:
        return None
    return call.args[at]


def _is_hint(text: str, at: int, word: str) -> bool:
    end = at + len(word)
    before = text[at - 1] if at else " "
    if word == "setattr" and text[max(0, at - 2) : at] == "__":
        return True
    if word in ("setattr", *_NAMESPACE_CALLS) and (before.isalnum() or before in "._"):
        return False
    if word in _NAMESPACE_CALLS:
        return text[end : end + 40].lstrip().startswith("(")
    if word == "__class__":
        after = text[end : end + 40].lstrip()
        return after.startswith("=") and not after.startswith("==")
    return True


def _hint_lines(text: str, words: Iterable[str]) -> list[int]:
    found: list[int] = []
    for word in words:
        at = text.find(word)
        while at != -1:
            if _is_hint(text, at, word):
                found.append(at)
            at = text.find(word, at + len(word))
    lines: list[int] = []
    line, previous = 1, 0
    for at in sorted(found):
        line += text.count("\n", previous, at)
        previous = at
        lines.append(line)
    return lines


def unknowable_write_line(tree: ast.Module, text: str, hints: Iterable[str] = _HINT_WORDS) -> int | None:
    """The first line that may set an attribute whose name no reader of the
    source can know: a ``setattr`` or ``__setattr__`` whose name is not a
    string literal (or that is passed around rather than called), a write
    into a ``__dict__`` or a ``vars()``/``locals()``/``globals()`` namespace
    (item assignment, ``update``, ``setdefault``), or an assignment to
    ``__bases__``, ``__class__`` or ``__dict__``. Only the places in ``text``
    holding one of the ``hints`` words are looked at."""
    if not (lines_hinted := _hint_lines(text, hints)):
        return None
    # A parent is visited before its children, so a `setattr` not in `called` when reached is passed around.
    called: set[int] = set()
    lines: list[int] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        start = getattr(node, "lineno", None)
        if start is not None:
            at = bisect.bisect_left(lines_hinted, start)
            if at == len(lines_hinted) or lines_hinted[at] > (getattr(node, "end_lineno", None) or start):
                continue
        if isinstance(node, ast.Call):
            func = node.func
            if _is_setattr(func):
                called.add(id(func))
                name = _setattr_name(node)
                if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                    lines.append(node.lineno)
            elif isinstance(func, ast.Attribute) and func.attr in _NAMESPACE_WRITES and _is_namespace(func.value):
                lines.append(node.lineno)
        elif isinstance(node, ast.Subscript):
            if isinstance(node.ctx, ast.Store) and _is_namespace(node.value):
                lines.append(node.lineno)
        elif isinstance(node, (ast.Name, ast.Attribute)) and _is_setattr(node) and id(node) not in called:
            lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in _SWAPPED_ATTRIBUTES:
            lines.append(node.lineno)
        stack.extend(ast.iter_child_nodes(node))
    return min(lines, default=None)


def python_words(rel: str, text: str, *, stage: str = STAGE) -> tuple[CodeWords, list[Problem]]:
    """Words of Python source. A file that does not parse yields a
    ``parse_failed`` diagnostic and falls back to ``plain_words``, which also
    reads comments and docstrings, so the result may be too lenient for that
    file; the diagnostic marks the check incomplete."""
    try:
        tree = ast.parse(text, filename=rel)
    except PARSE_ERRORS as exc:
        return plain_words(text), [diagnostic("parse_failed", stage=stage, step="parse file", file=rel, exc=exc)]
    return python_tree_facts(rel, text, tree), []


def code_words(rel: str, text: str, *, stage: str = STAGE) -> tuple[CodeWords, list[Problem]]:
    """Words of one code file: ``ast`` for Python, plain words otherwise."""
    if is_python_file(rel):
        return python_words(rel, text, stage=stage)
    return plain_words(text), []


def code_words_from_bytes(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[CodeWords, list[Problem]]:
    """``code_words`` on raw bytes. Python is decoded the way the interpreter
    does (PEP 263, BOM) and a failure is a ``decode_failed`` diagnostic. Other
    files are read as UTF-8 with undecodable bytes replaced: identifier words
    are ASCII, so a stray byte cannot hide one."""
    if not is_python_file(rel):
        return plain_words(data.decode("utf-8", "replace")), []
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        text = data.decode(encoding)
    except _DECODE_ERRORS as exc:
        return EMPTY, [diagnostic("decode_failed", stage=stage, step="decode file", file=rel, exc=exc)]
    return python_words(rel, text, stage=stage)


def _bound_targets(target: ast.expr) -> Iterable[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _bound_targets(element.value if isinstance(element, ast.Starred) else element)


@dataclass(frozen=True)
class TopLevel:
    """What a Python module binds at top level (``top_level``). ``names``:
    imports (``import a.b`` binds ``a``, an ``as`` name replaces the
    original), defs, classes, assignments and the names a literal ``__all__``
    lists. ``all``: those ``__all__`` names, None without an ``__all__``.
    ``all_dynamic``: ``__all__`` is also built some way that is not a literal
    list, so what a star import of the module takes is unknown. ``stars``: the
    ``(level, module)`` of each star import, which ``module_bindings``
    follows. ``getattr``: a module ``__getattr__`` may serve any other name."""

    names: frozenset[str] = frozenset()
    all: frozenset[str] | None = None
    all_dynamic: bool = False
    stars: tuple[tuple[int, str], ...] = ()
    getattr: bool = False


@dataclass
class _Scan:
    names: set[str] = field(default_factory=set)
    all: set[str] | None = None
    all_dynamic: bool = False
    stars: list[tuple[int, str]] = field(default_factory=list)
    getattr: bool = False

    def add_all(self, value: ast.expr | None) -> None:
        if self.all is None:
            self.all = set()
        if not isinstance(value, (ast.List, ast.Tuple)):
            self.all_dynamic = True
            return
        for element in value.elts:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                self.all.add(element.value)
            else:
                self.all_dynamic = True


def _is_all(target: ast.expr) -> bool:
    return isinstance(target, ast.Name) and target.id == "__all__"


def _scan(body: Sequence[ast.stmt], scan: _Scan) -> None:
    names = scan.names
    pending = list(reversed(body))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_is_all(target) for target in targets) and node.value is not None:
                scan.add_all(node.value)
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name != "*")
            if any(alias.name == "*" for alias in node.names):
                scan.stars.append((node.level, node.module or ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            scan.getattr = scan.getattr or node.name == "__getattr__"
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_bound_targets(target))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            names.update(_bound_targets(node.target))
        elif isinstance(node, ast.Expr) and isinstance(call := node.value, ast.Call):
            # `__all__.append(...)`, `__all__.extend(...)`
            if isinstance(call.func, ast.Attribute) and _is_all(call.func.value):
                scan.all_dynamic = True
        elif isinstance(node, ast.If):
            pending.extend(reversed([*node.body, *node.orelse]))
        elif isinstance(node, (ast.Try, ast.TryStar)):
            inner = [*node.body, *(stmt for handler in node.handlers for stmt in handler.body)]
            pending.extend(reversed([*inner, *node.orelse, *node.finalbody]))


def top_level(tree: ast.Module) -> TopLevel:
    """``TopLevel`` of a parsed module, also under a top-level ``if``
    (``TYPE_CHECKING``) or ``try``."""
    scan = _Scan()
    _scan(tree.body, scan)
    names = scan.names | (scan.all or set())
    return TopLevel(
        frozenset(names),
        None if scan.all is None else frozenset(scan.all),
        scan.all_dynamic,
        tuple(scan.stars),
        scan.getattr,
    )


def package_bindings_from_bytes(rel: str, data: bytes, *, stage: str = STAGE) -> tuple[frozenset[str], list[Problem]]:
    """``TopLevel.names`` of a package's ``__init__.py``; star imports are not
    followed. A file that cannot be decoded or parsed binds nothing, with a
    diagnostic."""
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        text = data.decode(encoding)
    except _DECODE_ERRORS as exc:
        return frozenset(), [diagnostic("decode_failed", stage=stage, step="decode file", file=rel, exc=exc)]
    try:
        tree = ast.parse(text, filename=rel)
    except PARSE_ERRORS as exc:
        return frozenset(), [diagnostic("parse_failed", stage=stage, step="parse file", file=rel, exc=exc)]
    return top_level(tree).names, []


class BoundModule(NamedTuple):
    """A Python module's file, the names it binds at top level with its star
    imports followed, and whether it may bind names those do not show
    (``open``): a module ``__getattr__``, or a star import of a module that
    is not tracked, is ambiguous or builds its ``__all__`` at run time."""

    file: str
    names: frozenset[str]
    open: bool


ModuleBindings = Mapping[tuple[str, ...], tuple[BoundModule, ...]]
"""Every trailing run of a Python module's dotted path (``errors``,
``pkg.errors``, ``src.pkg.errors`` for ``src/pkg/errors.py``) → the modules
it ends."""
NO_MODULES: ModuleBindings = MappingProxyType({})


def _module_key(file: str) -> tuple[str, ...]:
    parts = posixpath.splitext(file)[0].split("/")
    return tuple(parts[:-1] if parts[-1] == "__init__" else parts)


IMPORT_ROOTS: tuple[str, ...] = ("", "src")


def _star_targets(tops: Mapping[str, TopLevel], roots: Sequence[str]) -> dict[str, list[str | None]]:
    """Each file's star-import targets in order, None for one that is not a
    single tracked module. A relative import resolves from the file's
    package; an absolute one only from an import root (``roots``), so a
    tracked ``lib/enum.py`` does not stand in for the standard library's
    ``enum``."""
    exact: dict[tuple[str, ...], str] = {}
    # A package's `__init__.py` first: the import system picks the package
    # over a same-named `.py` beside it.
    for file in sorted(tops, key=lambda f: (not f.endswith("/__init__.py"), f)):
        exact.setdefault(_module_key(file), file)
    root_parts = [tuple(root.strip("/").split("/")) if root.strip("/") else () for root in dict.fromkeys(roots)]
    out: dict[str, list[str | None]] = {}
    for file, top in tops.items():
        targets: list[str | None] = []
        for level, module in top.stars:
            wanted = tuple(module.split(".")) if module else ()
            if level == 0:
                found = {exact[key] for root in root_parts if (key := (*root, *wanted)) in exact}
                targets.append(found.pop() if len(found) == 1 else None)
                continue
            package = posixpath.dirname(file).split("/") if posixpath.dirname(file) else []
            if level - 1 > len(package):
                targets.append(None)
                continue
            targets.append(exact.get((*package[: len(package) - (level - 1)], *wanted)))
        out[file] = targets
    return out


def _components(nodes: Sequence[str], edges: Mapping[str, Sequence[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components, each after every component it
    reaches; iterative, so a long import chain does not exhaust the stack."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    for root in nodes:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, position = work.pop()
            if position == 0:
                index[node] = low[node] = len(index)
                stack.append(node)
                on_stack.add(node)
            successors = edges[node]
            if position < len(successors):
                work.append((node, position + 1))
                successor = successors[position]
                if successor not in index:
                    work.append((successor, 0))
                elif successor in on_stack:
                    low[node] = min(low[node], index[successor])
                continue
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                out.append(component)
    return out


def _resolved(tops: Mapping[str, TopLevel], roots: Sequence[str]) -> dict[str, tuple[frozenset[str], bool]]:
    """Each file's names with its star imports followed, and whether it is
    open (``BoundModule.open``). Modules that star-import each other share
    what they export, settled by iterating to a fixed point; the work is
    linear in modules and imports otherwise."""
    targets = _star_targets(tops, roots)
    files = sorted(tops)
    edges = {file: sorted({t for t in targets[file] if t is not None}) for file in files}
    done: dict[str, tuple[frozenset[str], bool]] = {}

    def exports(target: str, names: frozenset[str]) -> frozenset[str]:
        source = tops[target]
        if source.all is not None:
            return source.all
        return frozenset(n for n in names if not n.startswith("_"))

    for component in _components(files, edges):
        names = {file: set(tops[file].names) for file in component}
        is_open = {
            file: tops[file].getattr
            or None in targets[file]
            or any(t is not None and tops[t].all_dynamic for t in targets[file])
            for file in component
        }
        changed = True
        while changed:
            changed = False
            for file in component:
                for target in edges[file]:
                    if target in done:
                        target_names, target_open = done[target]
                    else:
                        target_names, target_open = frozenset(names[target]), is_open[target]
                    added = exports(target, target_names) - names[file]
                    if added or (target_open and not is_open[file]):
                        names[file] |= added
                        is_open[file] = is_open[file] or target_open
                        changed = True
        for file in component:
            done[file] = (frozenset(names[file]), is_open[file])
    return done


def module_bindings(tops: Mapping[str, TopLevel], roots: Sequence[str] = IMPORT_ROOTS) -> ModuleBindings:
    """``ModuleBindings`` from each tracked Python file's ``TopLevel``; a
    package's ``__init__.py`` stands for its directory. ``roots``: the
    directories an absolute import resolves from."""
    resolved = _resolved(tops, roots)
    index: dict[tuple[str, ...], list[BoundModule]] = {}
    for file in sorted(tops):
        names, is_open = resolved[file]
        key = _module_key(file)
        for start in range(len(key)):
            index.setdefault(key[start:], []).append(BoundModule(file, names, is_open))
    return MappingProxyType({key: tuple(value) for key, value in index.items()})


def bound_by_module(parts: Sequence[str], modules: ModuleBindings) -> str | None:
    """The first file of a module whose dotted path ends with ``parts[:-1]``
    and that binds ``parts[-1]`` at top level: ``pkg.errors.AuthState`` is
    bound by ``pkg/errors.py`` when it imports ``AuthState``, wherever that
    class is defined."""
    return next((m.file for m in modules.get(tuple(parts[:-1]), ()) if parts[-1] in m.names), None)


def open_module(parts: Sequence[str], modules: ModuleBindings) -> str | None:
    """The first file of a module whose dotted path ends with ``parts[:-1]``
    and that may bind names it does not show (``BoundModule.open``)."""
    return next((m.file for m in modules.get(tuple(parts[:-1]), ()) if m.open), None)
