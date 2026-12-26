"""Which other files may change or rebind a module-level name out of the module's sight.

``ChangesElsewhere`` answers ``changed_elsewhere`` and ``escaped_elsewhere`` of
``py_values.ValueSources`` for a set of modules a ``ModuleHost`` gives:
``repo_modules.RepoModules`` (every module of the repository) and
``py_sources.PySources`` (one backend package). Python can rebind a name from
another module in ways the module's own text never shows, so the value is
``Unknown`` whenever one of them may.

``changed_elsewhere(m, NAME)`` gives a reason when:

- another file changes ``NAME`` in place or rebinds it through an import of it
  (``changed in place by another module (path:line)``): ``m.NAME = v``,
  ``m.NAME.append(...)``, ``NAME[k] = v``, ``setattr(m, "NAME", v)``, also through
  an ``__init__`` re-export, a star import, a module re-exported under another
  name (``from .impl import consts as c``, then ``pkg.c.NAME = v``), a module name
  two files share, or a namespace package's full dotted name
  (``acme.billing.consts`` for the module the index names ``billing.consts``);
  or rebinds the module, or sets an attribute it does not name on the module
  or a package above it (``setattr(m, attr, v)``, ``delattr(pkg, attr)``), or
  changes its ``__dict__`` (``m.__dict__[k] = v``, ``m.__dict__.update(...)``);
  or, in a file spelling ``NAME``, changes a function's ``__globals__``;
- another file hands the module object, a package above it or its ``__dict__``
  on, namespace directories included (``f(m)``, ``vars(m)``, ``import acme; f(acme)``:
  ``handed on by another module (path:line)``);
- another file looks a module up by name (``importlib.import_module(n)``, any method or loop over ``sys.modules``,
  ``__import__(n)``, ``sys.modules[n]``), under a computed name or one that
  names the module or a package above it, and changes an attribute named
  ``NAME`` or an alias of it in place, or hands the module on while spelling
  ``NAME``, an alias or a part of the module's name (``looked up by name by
  another module (path:line)``); a lookup that hands such an attribute on
  makes a container's value unknown (``escaped_elsewhere``);
- a Python file the host could not read or, being oversized, parse, and whose
  plain text spells ``NAME`` or an alias of it, or that cannot be read at all
  (``an unreadable or unparsable Python file (path) may change it``).

A test file (``code_paths.is_test_path``) does none of these unless a file that is no test imports it,
directly or through test files, or the value asked for is a test file's own or one it reads: a test runs
in its own process.

An import inside a function counts as one at module level would: a change or
hand-on through the name it binds, anywhere in that function's body, is one
whether or not the function is ever called.

Each file is indexed once per host load, the first time a query needs a word it
spells: the changes it makes and the uses it hands on, by dotted name, its
from-imports and star imports, and its module lookups. Only files whose code
words spell ``NAME``, an alias of it or a part of the module's dotted name are
read, since each of those uses spells one. Not seen: a module looked up under a
computed name whose attribute is also computed (``setattr(import_module(n), attr, v)``
in a file spelling none of those words), and a module reached through a name no
file spells, and ``exec`` or ``eval`` of code that rebinds it.

``import_edges`` and ``ImportCycles`` give the import cycles the value
evaluator holds a twice-bound name to (``ValueSources.import_cycle``).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Protocol, cast

from stack_intel import py_escapes
from stack_intel.ast_nodes import FunctionNode, body_nodes
from stack_intel.code_paths import is_test_path
from stack_intel.code_words import CodeWords
from stack_intel.py_index import Import, module_imports
from stack_intel.py_sources import (
    MUTATING_METHODS,
    ModuleScope,
    import_bases,
    resolve_relative,
    static_names,
)

# Words of code that reaches a module by its name as a string.
_MODULE_LOOKUPS = frozenset({"import_module", "__import__"})


class ModuleFile(Protocol):
    """A Python file of the host: ``name`` its module name, ``key`` unique per file, ``words`` None when
    the host could not read or parse it.
    """

    @property
    def name(self) -> str: ...
    @property
    def key(self) -> str: ...
    @property
    def rel(self) -> str: ...
    @property
    def words(self) -> CodeWords | None: ...


class ModuleHost[F: ModuleFile](Protocol):
    """The modules ``ChangesElsewhere`` reads."""

    def own_file(self, module: str) -> F | None:
        """The one file of module ``module``, if one file defines it."""
        ...

    def module_scope(self, module: str) -> ModuleScope | None:
        """The scope of module ``module``, None when it is not read."""
        ...

    def file_scope(self, file: F) -> ModuleScope | None:
        """The scope of ``file``, None when it cannot be read."""
        ...

    def word_spellers(self, word: str) -> list[F]:
        """The files whose code words hold ``word``, in a fixed order."""
        ...

    def readings(self, dotted: str) -> Iterator[str]:
        """``dotted`` and each other module name it may stand for."""
        ...

    def full_names(self, module: str) -> Iterator[str]:
        """Other names Python may import ``module`` under, as the same module object."""
        ...

    def opaque_spellers(self, word: str) -> list[str]:
        """Paths of the files the host could not read or parse that may spell ``word``."""
        ...


@dataclass(frozen=True)
class _Hit[F: ModuleFile]:
    """A use in ``file`` of the module-level name ``root``, through ``attrs``."""

    file: F
    scope: ModuleScope
    root: str
    attrs: tuple[str, ...]


@dataclass(frozen=True)
class _Lookup[F: ModuleFile]:
    """A module looked up by name (``import_module(n)``, ``sys.modules[n]``): ``named`` is the name when
    it is a literal. With ``attr`` None the module is handed on; else its attribute ``attr`` is changed
    in place (``changes``) or handed on.
    """

    file: F
    named: str | None
    attr: str | None
    changes: bool
    line: int

    def reaches(self, readings: Iterable[str], objects: AbstractSet[str]) -> bool:
        """Whether the looked-up module may be one in ``objects`` (or a package above one, when
        ``attr`` is None or the next part of the name).
        """
        if self.named is None:
            return True
        for named in readings:
            if named in objects:
                return True
            for o in objects:
                if o.startswith(named + ".") and (self.attr is None or o[len(named) + 1 :].split(".")[0] == self.attr):
                    return True
        return False


class WordIndex[T]:
    """The items whose words hold a word, in the order given. Each word not asked for before costs one pass
    over the items, until those passes have cost as much as indexing every word of every item, which is then
    done once: a query asks for a few words, or for a few per binding, so the total stays linear either way.
    """

    def __init__(self, items: Sequence[tuple[frozenset[str], T]]) -> None:
        self._items = items
        self._by_word: dict[str, list[T]] = {}
        self.complete = False
        self._scanned = 0
        self._size = sum(len(words) for words, _ in items)

    def get(self, word: str) -> list[T]:
        self.find((word,))
        return self._by_word.get(word, [])

    def find(self, words: Iterable[str]) -> None:
        if self.complete:
            return
        missing = frozenset(word for word in words if word not in self._by_word)
        if not missing:
            return
        if self._scanned >= self._size:
            by_word: dict[str, list[T]] = {}
            for spelled, item in self._items:
                for word in spelled:
                    by_word.setdefault(word, []).append(item)
            self._by_word, self.complete = by_word, True
            return
        self._scanned += len(self._items)
        for word in missing:
            self._by_word[word] = []
        for spelled, item in self._items:
            for word in missing & spelled:
                self._by_word[word].append(item)


class ChangesElsewhere[F: ModuleFile]:
    """What other files do to a host's modules, indexed as queries need it. Build a new one per host load."""

    def __init__(self, host: ModuleHost[F]) -> None:
        self._host = host
        self._changed: dict[tuple[str, str, bool], str | None] = {}
        self._escaped: dict[tuple[str, str, bool], bool] = {}
        self._imported: dict[str, bool] = {}
        self._edges: dict[str, frozenset[str]] = {}
        self._indexed: set[str] = set()
        self._indexed_words: set[str] = set()
        self._changes_exact: dict[str, list[_Hit[F]]] = {}
        self._changes_under: dict[str, list[_Hit[F]]] = {}
        self._escapes_exact: dict[str, list[_Hit[F]]] = {}
        self._escapes_under: dict[str, list[_Hit[F]]] = {}
        self._from_imports: dict[tuple[str, str], list[tuple[F, str]]] = {}
        self._star_imports: dict[str, list[tuple[F, frozenset[str]]]] = {}
        self._lookups_by_reading: dict[str, list[_Lookup[F]]] = {}
        self._lookups_by_attr: dict[str, list[_Lookup[F]]] = {}
        self._computed_lookups: list[_Lookup[F]] = []
        self._globals_hits: list[_Hit[F]] = []

    def changed_elsewhere(self, module: str, name: str, reader: str = "") -> str | None:
        """Why another module may change ``module.name`` in place or rebind it (see the module docstring);
        None when none does. ``reader`` is the module whose value is being read.
        """
        key = (module, name, self._in_tests(module, reader))
        if key not in self._changed:
            self._changed[key] = self._changed_by_other(*key)
        return self._changed[key]

    def _changed_by_other(self, module: str, name: str, in_tests: bool) -> str | None:  # noqa: FBT001 -- a cache key part
        host = self._host
        own = host.own_file(module)
        scope = host.module_scope(module)
        locals_ = scope.mutations().aliases.get(name, (name,)) if scope is not None else (name,)
        pairs = {pair for local in locals_ for pair in self._aliases(module, local)}
        objects = self._object_aliases(module)
        names = {n for _, n in pairs} | set(locals_)
        targets = {f"{m}.{n}" for m, n in pairs} | {f"{o}.{local}" for o in objects for local in locals_}
        words = names | {part for o in objects for part in o.split(".")}
        self._index_spelling(words)
        ancestors = {p for o in objects for p in _prefixes(o)}
        counts = self._counted(in_tests)
        changed = [hit for t in targets for hit in self._changes_under.get(t, ())]
        changed += [hit for p in ancestors for hit in self._changes_exact.get(p, ())]
        changed += [hit for p in ancestors for hit in self._changes_under.get(f"{p}.__dict__", ())]
        changed += [hit for hit in self._globals_hits if _spells(hit.file, names)]
        if hit := _first(h for h in changed if h.file is not own and counts(h.file)):
            return f"changed in place by another module ({_place(hit)})"
        handed = [hit for p in ancestors for hit in self._escapes_exact.get(p, ())]
        handed += [hit for p in ancestors for hit in self._escapes_under.get(f"{p}.__dict__", ())]
        if hit := _first(h for h in handed if h.file is not own and counts(h.file)):
            return f"handed on by another module ({_place(hit)})"
        candidates = {id(site): site for site in self._computed_lookups}
        for p in ancestors:
            candidates.update((id(site), site) for site in self._lookups_by_reading.get(p, ()))
        looked_up = [
            site
            for site in candidates.values()
            if site.file is not own
            and counts(site.file)
            and site.reaches(host.readings(site.named or ""), objects)
            and (
                _spells(site.file, words)
                if site.attr is None or site.attr in {o.rpartition(".")[2] for o in objects}
                else site.changes and site.attr in names
            )
        ]
        if looked_up:
            site = min(looked_up, key=lambda s: (s.file.rel, s.line))
            return f"looked up by name by another module ({_where(site.file, site.line)})"
        opaque = [rel for name in names for rel in host.opaque_spellers(name)]
        return unreadable_reason(min(opaque)) if opaque else None

    def escaped_elsewhere(self, module: str, name: str, reader: str = "") -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import.
        """
        key = (module, name, self._in_tests(module, reader))
        cached = self._escaped.get(key)
        if cached is None:
            aliases = self._aliases(module, name)
            targets = {f"{m}.{n}" for m, n in aliases}
            counts = self._counted(key[2])
            self._index_spelling({n for _, n in aliases} | {part for m, _ in aliases for part in m.split(".")})
            names = {n for _, n in aliases}
            cached = (
                any(counts(h.file) for t in targets for h in self._escapes_under.get(t, ()))
                or any(
                    counts(h.file)
                    for t in targets
                    for p in _prefixes(t)
                    if p != t
                    for h in self._escapes_exact.get(p, ())
                )
                or any(counts(site.file) for name in names for site in self._lookups_by_attr.get(name, ()))
            )
            self._escaped[key] = cached
        return cached

    def _in_tests(self, module: str, reader: str) -> bool:
        """Whether the value of a test file, or one a test file reads, is asked for."""
        files = (self._host.own_file(module), self._host.own_file(reader))
        return any(file is not None and is_test_path(file.rel) for file in files)

    def _counted(self, in_tests: bool) -> Callable[[F], bool]:  # noqa: FBT001 -- a cache key part
        """Whether what a file does to a module counts. A test runs in its own process, so outside the tests
        a test file changes nothing, unless the app imports it.
        """
        return lambda file: in_tests or not is_test_path(file.rel) or self._imported_by_app(file)

    def _imported_by_app(self, file: F) -> bool:
        """Whether a file that is no test imports ``file``, directly or through test files."""
        if file.key not in self._imported:
            seen = {file.key}
            todo = [file]
            found = False
            while todo and not found:
                target = todo.pop()
                if not target.name:
                    continue
                names = {target.name, *self._host.full_names(target.name)}
                for other in self._host.word_spellers(target.name.rpartition(".")[2]):
                    if other.key in seen or not self._imports(other, names):
                        continue
                    seen.add(other.key)
                    todo.append(other)
                    found = found or not is_test_path(other.rel)
            self._imported[file.key] = found
        return self._imported[file.key]

    def _imports(self, file: F, names: AbstractSet[str]) -> bool:
        if file.key not in self._edges:
            scope = self._host.file_scope(file)
            self._edges[file.key] = import_edges(scope, file.name) if scope is not None else frozenset()
        return any(reading in names for edge in self._edges[file.key] for reading in self._host.readings(edge))

    def _aliases(self, module: str, name: str) -> set[tuple[str, str]]:
        """``(module, name)`` and every ``(importing module, local name)`` bound to it by a from-import or a
        star import, directly or through others, in any file, those of a shared module name included.
        """
        found = {(module, name)}
        todo = [(module, name)]
        while todo:
            source, imported = todo.pop()
            self._index_spelling({imported, source.rpartition(".")[2]})
            more = list(self._from_imports.get((source, imported), ()))
            more += [(file, imported) for file, bound in self._star_imports.get(source, ()) if imported not in bound]
            for file, local in more:
                if (file.name, local) not in found:
                    found.add((file.name, local))
                    todo.append((file.name, local))
        return found

    def _object_aliases(self, module: str) -> set[str]:
        """``module``, its other full names (``ModuleHost.full_names``), and every dotted name a
        from-import binds the module object to (``from .impl import consts as c`` in ``pkg`` gives ``pkg.c``).
        """
        found = {module, *self._host.full_names(module)}
        parent, _, last = module.rpartition(".")
        if parent:
            found.update(f"{m}.{n}" for m, n in self._aliases(parent, last))
        return found

    def _index_spelling(self, words: AbstractSet[str]) -> None:
        """Index every file whose code words hold one of ``words``, once per load. A word is visited once per
        load too: a common word (a package name, the registry class) is asked for once per binding, and its
        spellers are every file.
        """
        for word in words - self._indexed_words:
            self._indexed_words.add(word)
            for file in self._host.word_spellers(word):
                if file.key not in self._indexed:
                    self._index(file)

    def _index(self, file: F) -> None:
        self._indexed.add(file.key)
        scope = self._host.file_scope(file)
        if scope is None:
            return
        changes = [(root, attrs, import_bases(scope, root)) for root, attrs in scope.mutation_receivers()]
        escapes = [(root, attrs, import_bases(scope, root)) for root, attrs in scope.escapes().refs]
        for use in _local_import_uses(scope):
            (changes if use.changes else escapes).append((use.root, use.attrs, list(use.bases)))
            if use.changes and use.escapes:
                escapes.append((use.root, use.attrs, list(use.bases)))
        for found, exact, under in (
            (changes, self._changes_exact, self._changes_under),
            (escapes, self._escapes_exact, self._escapes_under),
        ):
            for root, attrs, bases in found:
                hit = _Hit(file, scope, root, attrs)
                if "__globals__" in attrs:
                    self._globals_hits.append(hit)
                for base in bases:
                    for dotted in self._host.readings(".".join((base, *attrs))):
                        exact.setdefault(dotted, []).append(hit)
                        for prefix in _prefixes(dotted):
                            under.setdefault(prefix, []).append(hit)
        for local, bindings in scope.bindings.items():
            for b in bindings:
                if b.kind == "from_import" and b.imported_from and b.imported_name:
                    self._from_imports.setdefault((b.imported_from, b.imported_name), []).append((file, local))
        bound = frozenset(scope.bindings)
        for star in scope.star_imports:
            if star.imported_from:
                self._star_imports.setdefault(star.imported_from, []).append((file, bound))
        for found in _module_lookups(scope.module.tree):
            site = _Lookup(file, *found)
            if site.attr is not None:
                self._lookups_by_attr.setdefault(site.attr, []).append(site)
            if site.named is None:
                self._computed_lookups.append(site)
            else:
                for reading in self._host.readings(site.named):
                    self._lookups_by_reading.setdefault(reading, []).append(site)


class ImportCycles:
    """Which modules import each other, directly or through others (Tarjan's algorithm). A module's import
    edges are asked for when the walk first reaches it, and what the walk has learnt is kept, so the
    queries of one load visit each module once in all.
    """

    def __init__(self, edges: Callable[[str], Iterable[str]]) -> None:
        self._edges = edges
        self._index: dict[str, int] = {}
        self._low: dict[str, int] = {}
        self._component: dict[str, int] = {}
        self._stack: list[str] = []
        self._on_stack: set[str] = set()

    def same(self, a: str, b: str) -> bool:
        """Whether ``a`` and ``b`` are two modules of one import cycle."""
        return a != b and self._of(a) == self._of(b)

    def _of(self, module: str) -> int:
        if module not in self._index:
            self._visit(module)
        return self._component[module]

    def _visit(self, root: str) -> None:
        index, low, stack, on_stack = self._index, self._low, self._stack, self._on_stack
        work: list[tuple[str, Iterator[str]]] = []

        def enter(node: str) -> None:
            index[node] = low[node] = len(index)
            stack.append(node)
            on_stack.add(node)
            work.append((node, iter(sorted(set(self._edges(node)) - {node}))))

        enter(root)
        while work:
            node, successors = work[-1]
            nxt = next(successors, None)
            if nxt is not None:
                if nxt not in index:
                    enter(nxt)
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if low[node] == index[node]:
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    self._component[member] = index[node]
                    if member == node:
                        break
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])


def import_edges(scope: ModuleScope, module: str) -> frozenset[str]:
    """Every module an import statement anywhere in ``module`` may import, a function body or a lazy
    import included, with the packages above it; also ``importlib.import_module`` and ``__import__`` of a
    literal name. An ``if TYPE_CHECKING:`` body never runs, so it is left out, and so is a package above
    a from-import's source that is also above ``module``: Python ran it before ``module`` started.
    """
    tree = scope.module.tree
    above = frozenset(_prefixes(module))
    static = static_names(tree, nested=True)
    imports = module_imports(tree)
    found: set[str] = set()
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.If):
            truth = static.truth(node.test)
            todo.append(node.test)
            if truth is not False:
                todo.extend(node.body)
            if truth is not True:
                todo.extend(node.orelse)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.update(_prefixes(alias.name))
        elif isinstance(node, ast.ImportFrom):
            source = scope.resolve_import(node.level or 0, node.module)
            if source is not None:
                found.update(p for p in _prefixes(source) if p == source or p not in above)
                found.update(f"{source}.{alias.name}" for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Call) and (named := _imported_by_call(node, imports)) is not None:
            found.update(_prefixes(named))
        todo.extend(ast.iter_child_nodes(node))
    return frozenset(found)


def _imported_by_call(node: ast.Call, imports: Mapping[str, Import]) -> str | None:
    """The module ``importlib.import_module("a.b")`` (``(".b", "a")`` too) or ``__import__("a.b")`` imports."""
    dotted = _dotted(node.func, imports)
    if dotted is None or dotted.rpartition(".")[2] not in _MODULE_LOOKUPS or not node.args:
        return None
    literals = [a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None for a in node.args[:2]]
    named = literals[0]
    if named is None:
        return None
    if not named.startswith("."):
        return named or None
    if dotted.endswith("__import__") or len(literals) < 2 or literals[1] is None:
        return None
    rest = named.lstrip(".")
    return resolve_relative(literals[1], is_package=True, level=len(named) - len(rest), target=rest or None)


@dataclass(frozen=True)
class _LocalUse:
    """A use of a name a function binds by an import: the dotted names it may stand for, the attributes
    read on it, and whether the use changes what it reaches in place or hands it on.
    """

    root: str
    bases: tuple[str, ...]
    attrs: tuple[str, ...]
    changes: bool
    escapes: bool


def _local_import_uses(scope: ModuleScope) -> Iterator[_LocalUse]:
    """Uses of names an import inside a function binds, anywhere in that function's body, nested
    functions included: an over-approximation of what they reach, since a later rebinding is not
    followed. Module-level code is ``ModuleScope``'s.
    """
    tree = scope.module.tree
    parents: dict[int, ast.AST] | None = None
    for fn in ast.walk(tree):
        if not isinstance(fn, FunctionNode) or isinstance(fn, ast.Lambda):
            continue
        bound: dict[str, set[str]] = {}
        for stmt in body_nodes(fn):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        local = alias.asname or alias.name.partition(".")[0]
                        bound.setdefault(local, set()).add(alias.name if alias.asname else local)
                elif isinstance(node, ast.ImportFrom):
                    source = scope.resolve_import(node.level or 0, node.module)
                    if source is not None:
                        for alias in node.names:
                            bound.setdefault(alias.asname or alias.name, set()).add(f"{source}.{alias.name}")
        if not bound:
            continue
        if parents is None:
            parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for stmt in body_nodes(fn):
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in bound:
                    changes = _changes_in_place(node, parents)
                    escapes = not py_escapes.reads_only(node, parents)
                    if changes or escapes:
                        attrs = _attribute_chain(node, parents)
                        yield _LocalUse(node.id, tuple(sorted(bound[node.id])), attrs, changes, escapes)


def _attribute_chain(name: ast.Name, parents: dict[int, ast.AST]) -> tuple[str, ...]:
    attrs: list[str] = []
    node: ast.AST = name
    parent = parents.get(id(node))
    while isinstance(parent, ast.Attribute) and parent.value is node:
        attrs.append(parent.attr)
        node, parent = parent, parents.get(id(parent))
    return tuple(attrs)


def unreadable_reason(rel: str) -> str:
    return f"an unreadable or unparsable Python file ({rel}) may change it"


def _place(hit: _Hit[ModuleFile]) -> str:
    """``path:line`` of the first use of the hit's root whose attribute chain is its attributes, else of
    its first use (``setattr(m, "NAME", v)`` spells no chain).
    """
    tree = hit.scope.module.tree
    parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    lines, uses = cast("list[int]", []), cast("list[int]", [])
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == hit.root:
            uses.append(node.lineno)
            chain: list[str] = []
            inner: ast.AST = node
            parent = parents.get(id(inner))
            while isinstance(parent, ast.Attribute) and parent.value is inner and len(chain) < len(hit.attrs):
                chain.append(parent.attr)
                inner, parent = parent, parents.get(id(parent))
            if tuple(chain) == hit.attrs:
                lines.append(node.lineno)
    return _where(hit.file, min(lines or uses, default=None))


def _where(file: ModuleFile, line: int | None) -> str:
    return file.rel if line is None else f"{file.rel}:{line}"


def _prefixes(dotted: str) -> Iterator[str]:
    """``a``, ``a.b``, ``a.b.c`` for ``a.b.c``."""
    parts = dotted.split(".")
    for k in range(1, len(parts) + 1):
        yield ".".join(parts[:k])


def _first[F: ModuleFile](hits: Iterable[_Hit[F]]) -> _Hit[F] | None:
    return min(hits, key=lambda h: (h.file.rel, h.root, h.attrs), default=None)


def _spells(file: ModuleFile, words: AbstractSet[str]) -> bool:
    return file.words is not None and not file.words.words.isdisjoint(words)


def _dotted(node: ast.expr, imports: Mapping[str, Import]) -> str | None:
    """What a name or attribute chain stands for through the module's imports (``imp`` after
    ``from importlib import import_module as imp`` is ``importlib.import_module``); an unbound name
    stands for itself.
    """
    attrs: list[str] = []
    while isinstance(node, ast.Attribute):
        attrs.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    found = imports.get(node.id)
    if found is None or found.level:
        base = node.id
    elif found.attr is None:
        base = found.module or node.id
    else:
        base = f"{found.module}.{found.attr}"
    return ".".join((base, *reversed(attrs)))


def _is_lookup(node: ast.Call | ast.Subscript, imports: Mapping[str, Import]) -> bool:
    """``import_module(n)``, ``__import__(n)``, ``sys.modules[n]`` or any method call on ``sys.modules``
    (``.get(n)``, ``.setdefault(n)``, ``.values()``), under any name the module's imports give them.
    """
    if isinstance(node, ast.Subscript):
        return _dotted(node.value, imports) == "sys.modules"
    dotted = _dotted(node.func, imports)
    if dotted is None:
        return False
    return dotted.rpartition(".")[2] in _MODULE_LOOKUPS or dotted.rpartition(".")[0] == "sys.modules"


def _module_lookups(tree: ast.Module) -> Iterator[tuple[str | None, str | None, bool, int]]:
    """``(name, attr, changes, line)`` of each module looked up by name and used beyond reading an
    attribute: ``name`` when it is a literal; ``attr`` the first attribute taken of it, None when the
    module itself is handed on; ``changes`` whether that attribute is set, deleted or changed in place.
    """
    parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    imports = module_imports(tree)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Call, ast.Subscript)) or not _is_lookup(node, imports):
            continue
        loop = parents.get(id(node))
        iterated = isinstance(loop, (ast.For, ast.AsyncFor, ast.comprehension)) and loop.iter is node
        if not iterated and py_escapes.reads_only(node, parents):
            continue
        key = node.slice if isinstance(node, ast.Subscript) else (node.args[0] if node.args else None)
        named = key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None
        parent = parents.get(id(node))
        if isinstance(parent, ast.Attribute) and parent.value is node:
            yield named, parent.attr, _changes_in_place(parent, parents), node.lineno
        else:
            yield named, None, False, node.lineno


def _changes_in_place(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    """Whether ``node``, or what it holds reached through attributes and items, is set, deleted or
    changed by a mutating method.
    """
    current: ast.AST = node
    while True:
        if isinstance(current, (ast.Attribute, ast.Subscript)) and isinstance(current.ctx, (ast.Store, ast.Del)):
            return True
        parent = parents.get(id(current))
        if isinstance(parent, ast.Attribute) and parent.value is current:
            if parent.attr in MUTATING_METHODS and isinstance(parents.get(id(parent)), ast.Call):
                return True
            current = parent
        elif isinstance(parent, ast.Subscript) and parent.value is current:
            current = parent
        else:
            return False
