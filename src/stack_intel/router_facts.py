"""Per-module router facts kept by content, in memory and in the fact store, so
a build re-parses and re-analyzes only the modules whose bytes it has not met.

Some facts of a module depend on nothing but its name, its package flag and its
bytes (under one interpreter and one version of this package, which the
store's key holds): its import summary (``ModuleSummary``: what the import
walk and the prefilter read), its router analysis
(``router_bases.ModuleAnalysis``) and, once a build asks what other modules
change, the words of its code and what it does to other modules
(``module_changes.ModuleUses``). They are stored under the reader's name,
the module's name and flag, and the SHA-256 of the bytes, without a path; a
load attaches its own (``CachedModule``). Everything that depends on another
module, the config, the lock, the library capture or the Python version file
is computed again by every build.

An analysis holds AST nodes. Each is written as its path of fields and indexes
from the module's root and read back by following that path in the module's
own tree, so no node identity crosses processes. Summaries and analyses go
through one codec, the words and uses through ``fact_store.Fact``; both check
every value against its declared type when it is written and when it is read,
and a node against its declared class. A row that does not decode, and a value
that carries a problem (a problem names its file) or a node outside its
module's tree, are a miss and never stored.

``ModuleCache`` is one builder's modules by content. A module whose summary
it holds is not parsed when it is loaded but on the first read of its tree.
The tree then held is one for every load of the same bytes, parsed under a
lock: the graph keys nodes by ``id()``, so a module that had two trees would
lose them. If such a parse fails, the builder builds again without this cache
(``failures``).

Trees are most of what a build holds, so a module parsed to be summarized has
its words taken from that tree and then drops it, unless its summary says the
build will analyze it. A reader that keeps no node (``borrow_tree``) gets a
tree of its own where none is held, so that nothing holds it afterwards.
"""

from __future__ import annotations

import ast
import collections.abc
import dataclasses
import functools
import json
import threading
import types
import typing
import warnings
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal, cast

from stack_intel import fact_store, router_bases
from stack_intel.backend_model import ModuleRouterFacts, PyModule
from stack_intel.code_paths import FileStamp, SourceFile, parse_python
from stack_intel.code_words import python_tree_words
from stack_intel.module_changes import ModuleUses
from stack_intel.problems import Problem, diagnostic
from stack_intel.py_sources import (
    AttributeRead,
    ImportRun,
    ModuleScope,
    may_import_lazily,
    resolve_relative,
)
from stack_intel.router_bases import FunctionScope, ModuleAnalysis, PrefilterFacts

SUMMARY = "router_facts.module_summary"
ANALYSIS = "router_facts.module_analysis"
WORDS = "router_facts.module_words"
USES = "router_facts.module_uses"

# Names the parse of a module met before, so that it does not warn about the source a second time. Registered
# once: `warnings.catch_warnings` is not safe beside the server's threads.
_AGAIN = "<parsed again>"
warnings.filterwarnings("ignore", category=SyntaxWarning, module=_AGAIN)


@dataclasses.dataclass(frozen=True)
class ModuleSummary:
    """What the prefilter and the import walk read of a module, so a module the
    graph never evaluates is never parsed: ``body`` is the number of top-level
    statements; the import runs are kept for both values of ``lazy_modules``,
    which the Python version file decides at each build.
    """

    prefilter: PrefilterFacts
    body: int
    runs_lazy: tuple[ImportRun, ...]
    runs_eager: tuple[ImportRun, ...]
    may_import_lazily: bool
    attribute_reads: tuple[AttributeRead, ...]
    exports: tuple[str, ...] | None

    def import_runs(self, *, lazy_modules: bool) -> tuple[ImportRun, ...]:
        return self.runs_lazy if lazy_modules else self.runs_eager


def summarize(mod: PyModule, scope: ModuleScope, nodes: Iterable[ast.AST] | None = None) -> ModuleSummary:
    return ModuleSummary(
        prefilter=router_bases.prefilter_facts(mod, nodes),
        body=len(mod.tree.body),
        runs_lazy=tuple(scope.import_targets(lazy_modules=True)),
        runs_eager=tuple(scope.import_targets(lazy_modules=False)),
        may_import_lazily=may_import_lazily(mod),
        attribute_reads=tuple(scope.attribute_reads()),
        exports=scope.exports(),
    )


def extractor(reader: str, name: str, *, is_package: bool) -> str:
    return f"{reader} {name} {int(is_package)}"


_Key = tuple[str, bool, str]


class ModuleRecord:
    """One module's text under its name and package flag, and what is derived
    from those alone. It holds no path and no stamp: every load of the same
    bytes shares it, wherever the file is.
    """

    def __init__(
        self, cache: ModuleCache, key: _Key, text: str, tree: ast.Module | None, summary: ModuleSummary | None
    ) -> None:
        self.name, self.is_package, self.digest = key
        self.text = text
        self._cache = cache
        self._tree = tree
        self._lock = threading.RLock()
        self._scope: ModuleScope | None = None
        self._summary = summary
        self._summarized = summary is not None
        self.analysis: ModuleAnalysis | None = None
        self.words: frozenset[str] | None = None
        self.uses: ModuleUses | None = None
        # The error that left this module without a summary.
        self.problem: Problem | None = None

    @property
    def parsed(self) -> bool:
        return self._tree is not None

    @property
    def tree(self) -> ast.Module:
        tree = self._tree
        if tree is not None:
            return tree
        with self._lock:
            if self._tree is None:
                self._tree = self._parse()
            return self._tree

    def borrow(self) -> ast.Module:
        """The tree held, else one the caller alone holds: for a reader that keeps none of its nodes."""
        tree = self._tree
        return tree if tree is not None else self._parse()

    def _parse(self) -> ast.Module:
        try:
            tree = parse_python(self.text, _AGAIN)
        except Exception:
            self._cache.failures += 1
            raise
        self._cache.stats.parsed_lazily += 1
        return tree

    def scope(self) -> ModuleScope:
        scope = self._scope
        if scope is not None:
            return scope
        with self._lock:
            if self._scope is None:
                name, is_package = self.name, self.is_package
                self._scope = ModuleScope(
                    self,
                    lambda level, target: resolve_relative(name, is_package=is_package, level=level, target=target),
                )
            return self._scope

    def release(self) -> None:
        """Drops the tree; the next read parses the text again."""
        with self._lock:
            self._tree = None
            self._scope = None

    def summary(self, mod: CachedModule, nodes: Iterable[ast.AST] | None = None) -> ModuleSummary | None:
        """The stored summary, else one worked out on the first call and stored.
        One that cannot be worked out is None: its readers then ask the module.
        """
        if self._summarized:
            return self._summary
        with self._lock:
            if self._summarized:
                return self._summary
            try:
                summary = summarize(mod, self.scope(), nodes)
            except Exception as exc:  # noqa: BLE001 - the readers compute it without the summary
                summary = None
                self.problem = diagnostic(
                    "analysis_failed", stage=router_bases.STAGE, step="analyze module", file=mod.rel, exc=exc
                )
            self._summary = summary
            self._summarized = True
        if summary is not None:
            self._cache.save_summary(self, summary)
        return summary


class CachedModule(PyModule):
    """A ``PyModule`` at one path whose text and tree are its record's, the tree
    parsed on its first read.
    """

    record: ModuleRecord

    def __init__(self, record: ModuleRecord, path: Path, rel: str, stamp: FileStamp) -> None:
        for name, value in (
            ("name", record.name),
            ("path", path),
            ("rel", rel),
            ("stamp", stamp),
            ("text", record.text),
            ("is_package", record.is_package),
            ("record", record),
        ):
            object.__setattr__(self, name, value)

    def __getattr__(self, name: str) -> ast.Module:
        if name != "tree":
            raise AttributeError(name)
        tree = self.record.tree
        object.__setattr__(self, "tree", tree)
        return tree

    __eq__ = object.__eq__
    __hash__ = object.__hash__


def borrow_tree(mod: PyModule) -> ast.Module:
    """``mod``'s tree for a reader that keeps none of its nodes: see ``ModuleRecord.borrow``."""
    return mod.record.borrow() if isinstance(mod, CachedModule) else mod.tree


@dataclasses.dataclass
class Stats:
    shared: int = 0
    summaries_loaded: int = 0
    analyses_loaded: int = 0
    analyzed: int = 0
    parsed_lazily: int = 0


def summary_problems(modules: Iterable[PyModule]) -> list[Problem]:
    """What kept a module of ``modules`` from being summarized."""
    return [mod.record.problem for mod in modules if isinstance(mod, CachedModule) and mod.record.problem is not None]


class ModuleCache:
    """A builder's module records by (name, package flag, digest of the bytes),
    with their stored facts read from and written to ``store``. Cleared with
    the builder. ``failures`` counts parses that failed after the module was
    loaded without one.
    """

    def __init__(self, store: fact_store.FactStore) -> None:
        self.store = store
        self._by_key: dict[_Key, ModuleRecord] = {}
        self._lock = threading.Lock()
        self.failures = 0
        self.stats = Stats()

    def usable(self) -> bool:
        return self.store.state != "off"

    def module(self, file: SourceFile, name: str, *, is_package: bool, text: str, digest: str) -> PyModule:
        key = (name, is_package, digest)
        record = self._by_key.get(key)
        if record is None:
            summary = self._load_summary(key)
            tree = None
            if summary is None:
                tree = parse_python(text, file.rel)
            else:
                self.stats.summaries_loaded += 1
            with self._lock:
                record = self._by_key.setdefault(key, ModuleRecord(self, key, text, tree, summary))
            if tree is not None:
                self._read_loaded(CachedModule(record, file.path, file.rel, file.stamp))
        else:
            self.stats.shared += 1
        return CachedModule(record, file.path, file.rel, file.stamp)

    def _read_loaded(self, mod: CachedModule) -> None:
        """Takes what a build reads of every module from the tree the module loaded with, then drops the tree
        of one the build will not analyze. ``mod`` is an instance of its own, so the one returned holds none.
        One walk gives the words and the nodes the summary looks through: two would cost a build that never
        asks for words a third more time.
        """
        record = mod.record
        nodes: list[ast.AST] = []
        words = python_tree_words(mod.tree, nodes).words
        summary = record.summary(mod, nodes)
        if summary is None:
            return
        record.words = self._kept(record, WORDS, frozenset[str], lambda: words)
        if not summary.prefilter.direct:
            record.release()

    def scope(self, mod: PyModule) -> ModuleScope | None:
        return mod.record.scope() if isinstance(mod, CachedModule) else None

    def words(self, mod: PyModule) -> frozenset[str] | None:
        if not isinstance(mod, CachedModule):
            return None
        record = mod.record
        if record.words is None:
            record.words = self._kept(record, WORDS, frozenset[str], lambda: python_tree_words(record.borrow()).words)
        return record.words

    def uses(self, mod: PyModule) -> ModuleUses | None:
        if not isinstance(mod, CachedModule):
            return None
        record = mod.record
        if record.uses is None:
            record.uses = self._kept(record, USES, ModuleUses, lambda: record.scope().uses())
        return record.uses

    def _kept[T](self, record: ModuleRecord, reader: str, tp: type[T], read: Callable[[], T]) -> T:
        """The fact of ``record`` in the store, else ``read`` from its tree and stored. A tree parsed only
        for this is dropped.
        """
        fact = fact_store.Fact(extractor(reader, record.name, is_package=record.is_package), tp)
        found = fact.load(self.store, record.digest)
        if found is None:
            parsed = record.parsed
            found = read()
            if not parsed:
                record.release()
            fact.save(self.store, record.digest, found)
        return found

    def retain(self, modules: Iterable[PyModule]) -> None:
        keep = {
            (mod.record.name, mod.record.is_package, mod.record.digest)
            for mod in modules
            if isinstance(mod, CachedModule)
        }
        with self._lock:
            self._by_key = {key: record for key, record in self._by_key.items() if key in keep}

    def summary(self, mod: PyModule) -> ModuleSummary | None:
        return mod.record.summary(mod) if isinstance(mod, CachedModule) else None

    def analysis(self, mod: CachedModule) -> ModuleAnalysis:
        """The module's router analysis: kept in memory by content, else read from
        the store, else computed and stored. One with problems names the module's
        file, so it is neither kept nor stored.
        """
        record = mod.record
        if record.analysis is not None:
            return record.analysis
        found = self._load_analysis(record)
        if found is None:
            self.stats.analyzed += 1
            found = router_bases.analyze(mod)
            if found.facts.problems:
                return found
            self._save_analysis(record, found)
        else:
            self.stats.analyses_loaded += 1
        with self._lock:
            if record.analysis is None:
                record.analysis = found
            return record.analysis

    def _load_summary(self, key: _Key) -> ModuleSummary | None:
        name, is_package, digest = key
        data = self.store.get(extractor(SUMMARY, name, is_package=is_package), digest)
        if data is None:
            return None
        try:
            return cast("ModuleSummary", _decode(ModuleSummary, data, _Nodes(None)))
        except _DECODE_ERRORS:
            return None

    def save_summary(self, record: ModuleRecord, summary: ModuleSummary) -> None:
        if not self.usable():
            return
        try:
            data = _encode(ModuleSummary, summary, _Nodes(None))
        except _ENCODE_ERRORS:
            return
        self.store.put(extractor(SUMMARY, record.name, is_package=record.is_package), record.digest, data)

    def _load_analysis(self, record: ModuleRecord) -> ModuleAnalysis | None:
        data = self.store.get(extractor(ANALYSIS, record.name, is_package=record.is_package), record.digest)
        if data is None:
            return None
        try:
            tree = record.tree
        except Exception:  # noqa: BLE001 - counted in `failures`: the builder builds again without the cache
            return None
        try:
            facts, escape_args, scopes = cast("_ANALYSIS", _decode(_ANALYSIS, data, _Nodes(tree)))
        except _DECODE_ERRORS:
            return None
        names, functions = router_bases.module_defs(tree)
        return ModuleAnalysis(facts, escape_args, names, functions, scopes)

    def _save_analysis(self, record: ModuleRecord, analysis: ModuleAnalysis) -> None:
        if not self.usable():
            return
        try:
            data = _encode(_ANALYSIS, (analysis.facts, analysis.escape_args, analysis.scopes), _Nodes(record.tree))
        except _ENCODE_ERRORS:
            return
        self.store.put(extractor(ANALYSIS, record.name, is_package=record.is_package), record.digest, data)


class Unstorable(Exception):
    """A value with no stored form: a problem, or a node not in its module's tree."""


_ENCODE_ERRORS: tuple[type[Exception], ...] = (Unstorable, *fact_store.DECODE_ERRORS)
_DECODE_ERRORS: tuple[type[Exception], ...] = (*fact_store.DECODE_ERRORS, AttributeError)

_ANALYSIS = tuple[ModuleRouterFacts, dict[int, ast.expr], dict[str, FunctionScope]]


class _Nodes:
    """One module's tree, and the path of each of its nodes from the root. With
    no tree, for a value that holds no node, every node is out of place.
    """

    def __init__(self, tree: ast.Module | None) -> None:
        self.tree = tree
        self._paths: dict[int, tuple[str | int, ...]] | None = None

    def path(self, node: ast.AST) -> list[str | int]:
        if self.tree is None:
            raise Unstorable(f"a {type(node).__name__} in a value without a tree")
        if self._paths is None:
            self._paths = _node_paths(self.tree)
        path = self._paths.get(id(node))
        if path is None or self.node(path) is not node:
            raise Unstorable(f"a {type(node).__name__} outside the module's tree")
        return list(path)

    def node(self, path: Iterable[object]) -> ast.AST:
        if self.tree is None:
            raise ValueError("a node path in a value without a tree")
        at: object = self.tree
        for step in path:
            if type(step) is str and isinstance(at, ast.AST) and step in at._fields:
                at = getattr(at, step)
            elif type(step) is int and type(at) is list and 0 <= step < len(at):
                at = at[step]
            else:
                raise ValueError("a node path that leaves the tree")
        if not isinstance(at, ast.AST):
            raise ValueError("a node path that does not end at a node")  # noqa: TRY004 -- a bad stored value
        return at


def _node_paths(tree: ast.Module) -> dict[int, tuple[str | int, ...]]:
    out: dict[int, tuple[str | int, ...]] = {}
    todo: list[tuple[ast.AST, tuple[str | int, ...]]] = [(tree, ())]
    while todo:
        node, path = todo.pop()
        out.setdefault(id(node), path)
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                todo.append((value, (*path, field)))
            elif isinstance(value, list):
                todo.extend((item, (*path, field, k)) for k, item in enumerate(value) if isinstance(item, ast.AST))
    return out


_Encode = Callable[[object, _Nodes], object]
_Decode = Callable[[object, _Nodes], object]


def _encode(tp: object, value: object, nodes: _Nodes) -> object:
    return _codec(tp)[0](value, nodes)


def _decode(tp: object, data: object, nodes: _Nodes) -> object:
    return _codec(tp)[1](data, nodes)


def _exact(kind: type) -> tuple[_Encode, _Decode]:
    def check(value: object, _nodes: _Nodes) -> object:
        if type(value) is not kind:
            raise TypeError(f"expected {kind.__name__}, got {type(value).__name__}")
        return value

    return check, check


def _node_codec(classes: tuple[type[ast.AST], ...]) -> tuple[_Encode, _Decode]:
    def encode(value: object, nodes: _Nodes) -> object:
        if not isinstance(value, classes):
            raise TypeError(f"expected a node, got {type(value).__name__}")
        return nodes.path(value)

    def decode(data: object, nodes: _Nodes) -> object:
        if type(data) is not list:
            raise TypeError("expected a node path")
        node = nodes.node(data)
        if not isinstance(node, classes):
            raise TypeError(f"a node path that ends at a {type(node).__name__}")
        return node

    return encode, decode


def _items(data: object) -> list[object]:
    if type(data) is not list:
        raise TypeError(f"expected a list, got {type(data).__name__}")
    return data


def _encode_problem(_value: object, _nodes: _Nodes) -> object:
    raise Unstorable("a problem names its file")


def _decode_problem(_data: object, _nodes: _Nodes) -> object:
    raise ValueError("a stored problem")


@functools.cache
def _codec(tp: object) -> tuple[_Encode, _Decode]:  # noqa: C901, PLR0911 -- one branch per type the codec has a form for
    """The encoder and decoder of a ``tp``, each checking every value it meets
    against the type declared for it. Raises ``TypeError`` for a type without one.
    """
    if isinstance(tp, type) and issubclass(tp, ast.AST):
        return _node_codec((tp,))
    if tp is None or tp is type(None):
        return _exact(type(None))
    if tp in (str, int, bool):
        return _exact(tp)
    if tp is Problem:
        return _encode_problem, _decode_problem
    if isinstance(tp, typing.TypeAliasType):
        # Looked up at use, so an alias that refers to itself is built once.
        return (
            lambda value, nodes: _codec(tp.__value__)[0](value, nodes),  # noqa: PLW0108 -- inlining recurses on such an alias
            lambda data, nodes: _codec(tp.__value__)[1](data, nodes),  # noqa: PLW0108 -- inlining recurses on such an alias
        )
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Literal:
        allowed = frozenset(args)

        def literal(value: object, _nodes: _Nodes) -> object:
            if type(value) is not str or value not in allowed:
                raise ValueError(f"{value!r} is not one of {sorted(allowed)}")
            return value

        return literal, literal
    if origin in (typing.Union, types.UnionType):
        if all(isinstance(arg, type) and issubclass(arg, ast.AST) for arg in args):
            return _node_codec(args)
        return _union([_codec(arg) for arg in args])
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        item_encode, item_decode = _codec(args[0])

        def encode_items(value: object, nodes: _Nodes) -> object:
            if type(value) is not tuple:
                raise TypeError(f"expected a tuple, got {type(value).__name__}")
            return [item_encode(item, nodes) for item in value]

        return encode_items, lambda data, nodes: tuple(item_decode(item, nodes) for item in _items(data))
    if origin is tuple:
        parts = [_codec(arg) for arg in args]

        def encode_fixed(value: object, nodes: _Nodes) -> object:
            if type(value) is not tuple or len(value) != len(parts):
                raise TypeError(f"expected a tuple of {len(parts)}")
            return [encode(item, nodes) for (encode, _), item in zip(parts, value, strict=True)]

        def decode_fixed(data: object, nodes: _Nodes) -> object:
            items = _items(data)
            if len(items) != len(parts):
                raise ValueError(f"expected {len(parts)} items, got {len(items)}")
            return tuple(decode(item, nodes) for (_, decode), item in zip(parts, items, strict=True))

        return encode_fixed, decode_fixed
    if origin is frozenset:
        item_encode, item_decode = _codec(args[0])

        def encode_set(value: object, nodes: _Nodes) -> object:
            if type(value) is not frozenset:
                raise TypeError(f"expected a frozenset, got {type(value).__name__}")
            # Sorted, so that equal sets are equal rows.
            return sorted((item_encode(item, nodes) for item in value), key=json.dumps)

        return encode_set, lambda data, nodes: frozenset(item_decode(item, nodes) for item in _items(data))
    if origin in (dict, collections.abc.Mapping):
        (key_encode, key_decode), (value_encode, value_decode) = _codec(args[0]), _codec(args[1])

        def encode_dict(value: object, nodes: _Nodes) -> object:
            if type(value) is not dict:
                raise TypeError(f"expected a dict, got {type(value).__name__}")
            return [[key_encode(k, nodes), value_encode(v, nodes)] for k, v in value.items()]

        def decode_dict(data: object, nodes: _Nodes) -> object:
            out = {}
            for pair in _items(data):
                if type(pair) is not list or len(pair) != 2:
                    raise ValueError("expected a [key, value] pair")
                out[key_decode(pair[0], nodes)] = value_decode(pair[1], nodes)
            return out

        return encode_dict, decode_dict
    if dataclasses.is_dataclass(tp) and isinstance(tp, type):
        return _dataclass(tp)
    raise TypeError(f"{tp!r} has no stored form")


def _union(options: list[tuple[_Encode, _Decode]]) -> tuple[_Encode, _Decode]:
    """A value is stored as ``[k, form]``, ``k`` the first option whose encoder takes it."""

    def encode(value: object, nodes: _Nodes) -> object:
        for k, (option, _) in enumerate(options):
            try:
                return [k, option(value, nodes)]
            except _ENCODE_ERRORS:
                continue
        raise TypeError(f"no option of the union takes a {type(value).__name__}")

    def decode(data: object, nodes: _Nodes) -> object:
        items = _items(data)
        if len(items) != 2 or type(items[0]) is not int or not 0 <= items[0] < len(options):
            raise ValueError("expected [option, value]")
        return options[items[0]][1](items[1], nodes)

    return encode, decode


def _dataclass(tp: type) -> tuple[_Encode, _Decode]:
    if hasattr(tp, "__post_init__") or not all(field.init for field in dataclasses.fields(tp)):
        raise TypeError(f"{tp.__name__} is not rebuilt from its fields alone")
    hints = typing.get_type_hints(tp)
    fields = [(field.name, *_codec(hints[field.name])) for field in dataclasses.fields(tp)]

    def encode(value: object, nodes: _Nodes) -> object:
        if type(value) is not tp:
            raise TypeError(f"expected {tp.__name__}, got {type(value).__name__}")
        return [field_encode(getattr(value, name), nodes) for name, field_encode, _ in fields]

    def decode(data: object, nodes: _Nodes) -> object:
        items = _items(data)
        if len(items) != len(fields):
            raise ValueError(f"{tp.__name__}: expected {len(fields)} fields, got {len(items)}")
        return tp(*[field_decode(item, nodes) for (_, _, field_decode), item in zip(fields, items, strict=True)])

    return encode, decode
