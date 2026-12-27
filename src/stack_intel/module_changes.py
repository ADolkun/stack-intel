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

With ``apart_from_tests`` set, a test's own file (``conftest.py``, or one under a ``test`` or ``tests``
directory) does none of these unless a file outside those imports it, directly or through them, by a name
written out in full: a test runs in its own process. A file that only has a test's name (``ab_test.py``) counts, since the app may run it.

An import inside a function counts as one at module level would: a change or
hand-on through the name it binds, anywhere in that function's body, is one
whether or not the function is ever called.

Each file is indexed once per host load, the first time a query needs a word it
spells: the changes it makes and the uses it hands on, by dotted name, its
from-imports and star imports, and its module lookups. All of that follows from
the file's text, name and package flag (``module_uses``), so its tree is read
for it once: the host keeps it with the module across loads and, where it has a
store, across processes. Only files whose code words spell ``NAME``, an alias of
it or a part of the module's dotted name are indexed, since each of those uses
spells one. Not seen: a module looked up under a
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
from itertools import islice
from typing import Protocol

from stack_intel import py_escapes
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
    """A Python file of the host: ``name`` its module name, ``key`` unique per file, ``spelled`` the words
    of its code, None when the host could not read or parse it.
    """

    @property
    def name(self) -> str: ...
    @property
    def key(self) -> str: ...
    @property
    def rel(self) -> str: ...
    @property
    def spelled(self) -> frozenset[str] | None: ...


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

    def file_uses(self, file: F) -> ModuleUses | None:
        """``module_uses`` of ``file``, None when it cannot be read."""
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
class Use:
    """A use of the name ``root``, through ``attrs``: ``bases`` are the dotted names ``root`` may stand for,
    ``line`` the first that spells the name with those attributes, else the first that spells the name.
    """

    root: str
    attrs: tuple[str, ...]
    bases: tuple[str, ...]
    line: int | None


@dataclass(frozen=True)
class ModuleUses:
    """What one module does to others: the uses that change a value in place and those that hand one on,
    ``(source, name, local)`` of each from-import, the sources of its star imports with the names it binds
    itself, and ``(name, attribute, changes, line)`` of each module it looks up by name (``_Lookup``).
    """

    changes: tuple[Use, ...]
    escapes: tuple[Use, ...]
    from_imports: tuple[tuple[str, str, str], ...]
    star_imports: tuple[str, ...]
    bound: frozenset[str]
    lookups: tuple[tuple[str | None, str | None, bool, int], ...]


@dataclass(frozen=True)
class _Hit[F: ModuleFile]:
    """A ``Use`` in ``file``."""

    file: F
    root: str
    attrs: tuple[str, ...]
    line: int | None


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


@dataclass(frozen=True)
class _ModuleObject[F: ModuleFile]:
    """What a question about any name of one module shares, made when ``indexed`` files were in the index:
    the module object's dotted ``names``, their parts (``words``) and last parts (``lasts``), those of them
    with something below that is changed (``changed_under``), the ``changes`` and hand-ons (``handed``) of
    the module or a package above it, both in ``_order``, and the ``lookups`` that may reach it.
    """

    indexed: int
    names: AbstractSet[str]
    words: AbstractSet[str]
    lasts: AbstractSet[str]
    changed_under: Sequence[str]
    changes: Sequence[_Hit[F]]
    handed: Sequence[_Hit[F]]
    lookups: Sequence[_Lookup[F]]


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
        self.apart_from_tests = False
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
        self._objects: dict[str, _ModuleObject[F]] = {}

    def changed_elsewhere(self, module: str, name: str) -> str | None:
        """Why another module may change ``module.name`` in place or rebind it (see the module docstring);
        None when none does.
        """
        key = (module, name, self.apart_from_tests)
        if key not in self._changed:
            self._changed[key] = self._changed_by_other(module, name)
        return self._changed[key]

    def _changed_by_other(self, module: str, name: str) -> str | None:
        host = self._host
        own = host.own_file(module)
        scope = host.module_scope(module)
        locals_ = scope.mutations().aliases.get(name, (name,)) if scope is not None else (name,)
        pairs = {pair for local in locals_ for pair in self._aliases(module, local)}
        names = {n for _, n in pairs} | set(locals_)
        self._index_spelling(names)
        target = self._module_object(module)
        targets = {f"{m}.{n}" for m, n in pairs} | {f"{o}.{local}" for o in target.changed_under for local in locals_}
        counts = self._counts

        def counted(hit: _Hit[F]) -> bool:
            return hit.file is not own and counts(hit.file)

        changed = [hit for t in targets for hit in self._changes_under.get(t, ())]
        changed += [hit for hit in self._globals_hits if _spells(hit.file, names)]
        changed += islice(filter(counted, target.changes), 1)
        if hit := min(filter(counted, changed), key=_order, default=None):
            return f"changed in place by another module ({_where(hit.file, hit.line)})"
        if hit := next(filter(counted, target.handed), None):
            return f"handed on by another module ({_where(hit.file, hit.line)})"
        looked_up = [
            site
            for site in target.lookups
            if site.file is not own
            and counts(site.file)
            and site.reaches(host.readings(site.named or ""), target.names)
            and (
                _spells(site.file, names) or _spells(site.file, target.words)
                if site.attr is None or site.attr in target.lasts
                else site.changes and site.attr in names
            )
        ]
        if looked_up:
            site = min(looked_up, key=lambda s: (s.file.rel, s.line))
            return f"looked up by name by another module ({_where(site.file, site.line)})"
        opaque = [rel for name in names for rel in host.opaque_spellers(name)]
        return unreadable_reason(min(opaque)) if opaque else None

    def _module_object(self, module: str) -> _ModuleObject[F]:
        """``_ModuleObject`` of ``module``, kept until more files are indexed: a module that every file
        imports has a name in each, and each of its own names is asked about.
        """
        held = self._objects.get(module)
        if held is not None and held.indexed == len(self._indexed):
            return held
        # Counted before the names are gathered: a file indexed while gathering them may add one.
        indexed = len(self._indexed)
        names = self._object_aliases(module)
        words = {part for o in names for part in o.split(".")}
        self._index_spelling(words)
        ancestors = {p for o in names for p in _prefixes(o)}
        changes = [hit for p in ancestors for hit in self._changes_exact.get(p, ())]
        changes += [hit for p in ancestors for hit in self._changes_under.get(f"{p}.__dict__", ())]
        handed = [hit for p in ancestors for hit in self._escapes_exact.get(p, ())]
        handed += [hit for p in ancestors for hit in self._escapes_under.get(f"{p}.__dict__", ())]
        lookups = {id(site): site for site in self._computed_lookups}
        for p in ancestors:
            lookups.update((id(site), site) for site in self._lookups_by_reading.get(p, ()))
        held = self._objects[module] = _ModuleObject(
            indexed,
            names,
            words,
            lasts={o.rpartition(".")[2] for o in names},
            changed_under=[o for o in names if o in self._changes_under],
            changes=sorted(changes, key=_order),
            handed=sorted(handed, key=_order),
            lookups=tuple(lookups.values()),
        )
        return held

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import.
        """
        key = (module, name, self.apart_from_tests)
        cached = self._escaped.get(key)
        if cached is None:
            aliases = self._aliases(module, name)
            targets = {f"{m}.{n}" for m, n in aliases}
            self._index_spelling({n for _, n in aliases} | {part for m, _ in aliases for part in m.split(".")})
            names = {n for _, n in aliases}
            cached = (
                any(self._counts(h.file) for t in targets for h in self._escapes_under.get(t, ()))
                or any(
                    self._counts(h.file)
                    for t in targets
                    for p in _prefixes(t)
                    if p != t
                    for h in self._escapes_exact.get(p, ())
                )
                or any(self._counts(site.file) for name in names for site in self._lookups_by_attr.get(name, ()))
            )
            self._escaped[key] = cached
        return cached

    def _counts(self, file: F) -> bool:
        """Whether what ``file`` does to a module counts."""
        return not (self.apart_from_tests and _is_tests_own(file.rel)) or self._imported_by_app(file)

    def _imported_by_app(self, file: F) -> bool:
        """Whether a file that is not a test's own imports ``file``, directly or through ones that are."""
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
                    found = found or not _is_tests_own(other.rel)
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
        uses = self._host.file_uses(file)
        if uses is None:
            return
        for found, exact, under in (
            (uses.changes, self._changes_exact, self._changes_under),
            (uses.escapes, self._escapes_exact, self._escapes_under),
        ):
            for use in found:
                hit = _Hit(file, use.root, use.attrs, use.line)
                if "__globals__" in use.attrs:
                    self._globals_hits.append(hit)
                for base in use.bases:
                    for dotted in self._host.readings(".".join((base, *use.attrs))):
                        exact.setdefault(dotted, []).append(hit)
                        for prefix in _prefixes(dotted):
                            under.setdefault(prefix, []).append(hit)
        for source, imported, local in uses.from_imports:
            self._from_imports.setdefault((source, imported), []).append((file, local))
        for source in uses.star_imports:
            self._star_imports.setdefault(source, []).append((file, uses.bound))
        for named, attr, changes, line in uses.lookups:
            site = _Lookup(file, named, attr, changes, line)
            if site.attr is not None:
                self._lookups_by_attr.setdefault(site.attr, []).append(site)
            if site.named is None:
                self._computed_lookups.append(site)
            else:
                for reading in self._host.readings(site.named):
                    self._lookups_by_reading.setdefault(reading, []).append(site)


def _is_tests_own(rel: str) -> bool:
    *directories, name = rel.split("/")
    return name == "conftest.py" or "test" in directories or "tests" in directories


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


def module_uses(scope: ModuleScope) -> ModuleUses:
    """``ModuleUses`` of the module of ``scope``. A use of a name that stands for no other module's, and
    changes no ``__globals__``, reaches nothing and is left out.
    """
    tree = scope.module.tree
    # Dictionaries, so that each use is there once, in the order found.
    changes = dict.fromkeys(
        (root, attrs, tuple(import_bases(scope, root))) for root, attrs in scope.mutation_receivers()
    )
    escapes = dict.fromkeys((root, attrs, tuple(import_bases(scope, root))) for root, attrs in scope.escapes().refs)
    context = py_escapes.tree_context(tree)
    nodes = list(ast.walk(tree))
    for use in _local_import_uses(scope, nodes, context):
        if use.changes:
            changes[use.root, use.attrs, use.bases] = None
        if use.escapes:
            escapes[use.root, use.attrs, use.bases] = None
    kept = [[use for use in found if use[2] or "__globals__" in use[1]] for found in (changes, escapes)]
    lines = _first_lines(nodes, context.parents, {root for found in kept for root, _, _ in found})
    changed, handed = (
        tuple(Use(root, attrs, bases, lines.get((root, attrs), lines.get((root, ())))) for root, attrs, bases in found)
        for found in kept
    )
    stars = tuple(star.imported_from for star in scope.star_imports if star.imported_from)
    return ModuleUses(
        changes=changed,
        escapes=handed,
        from_imports=tuple(
            (b.imported_from, b.imported_name, local)
            for local, bindings in scope.bindings.items()
            for b in bindings
            if b.kind == "from_import" and b.imported_from and b.imported_name
        ),
        star_imports=stars,
        bound=frozenset(scope.bindings) if stars else frozenset(),
        lookups=tuple(_module_lookups(tree, nodes, context)),
    )


def _first_lines(
    nodes: Iterable[ast.AST], parents: dict[int, ast.AST], roots: AbstractSet[str]
) -> dict[tuple[str, tuple[str, ...]], int]:
    """The first line spelling each name in ``roots`` with each run of attributes read on it; with none,
    the first line spelling the name.
    """
    lines: dict[tuple[str, tuple[str, ...]], int] = {}
    for node in nodes:
        if isinstance(node, ast.Name) and node.id in roots:
            attrs = _attribute_chain(node, parents)
            for k in range(len(attrs) + 1):
                key = node.id, attrs[:k]
                lines[key] = min(node.lineno, lines.get(key, node.lineno))
    return lines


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


def _local_import_uses(
    scope: ModuleScope, nodes: Iterable[ast.AST], context: py_escapes.Context
) -> Iterator[_LocalUse]:
    """Uses of names an import inside a function binds, anywhere in that function's body, nested
    functions included: an over-approximation of what they reach, since a later rebinding is not
    followed. Module-level code is ``ModuleScope``'s. ``nodes`` are the module's.
    """
    parents = context.parents
    bound: dict[ast.FunctionDef | ast.AsyncFunctionDef, dict[str, set[str]]] = {}
    for node in nodes:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        imported = _imported_names(scope, node)
        outer = parents.get(id(node))
        while outer is not None:
            if isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = bound.setdefault(outer, {})
                for local, dotted in imported:
                    names.setdefault(local, set()).add(dotted)
            outer = parents.get(id(outer))
    for fn, names in bound.items():
        for stmt in fn.body:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names:
                    changes = _changes_in_place(node, parents)
                    escapes = not context.reads_only(node)
                    if changes or escapes:
                        attrs = _attribute_chain(node, parents)
                        yield _LocalUse(node.id, tuple(sorted(names[node.id])), attrs, changes, escapes)


def _imported_names(scope: ModuleScope, node: ast.Import | ast.ImportFrom) -> list[tuple[str, str]]:
    """``(local name, what it stands for)`` of each name an import statement binds."""
    if isinstance(node, ast.Import):
        return [
            (local, alias.name if alias.asname else local)
            for alias in node.names
            for local in [alias.asname or alias.name.partition(".")[0]]
        ]
    source = scope.resolve_import(node.level or 0, node.module)
    if source is None:
        return []
    return [(alias.asname or alias.name, f"{source}.{alias.name}") for alias in node.names]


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


def _where(file: ModuleFile, line: int | None) -> str:
    return file.rel if line is None else f"{file.rel}:{line}"


def _prefixes(dotted: str) -> Iterator[str]:
    """``a``, ``a.b``, ``a.b.c`` for ``a.b.c``."""
    parts = dotted.split(".")
    for k in range(1, len(parts) + 1):
        yield ".".join(parts[:k])


def _order[F: ModuleFile](hit: _Hit[F]) -> tuple[str, str, tuple[str, ...]]:
    """The hit a reason names is the least in this order."""
    return hit.file.rel, hit.root, hit.attrs


def _spells(file: ModuleFile, words: AbstractSet[str]) -> bool:
    return file.spelled is not None and not file.spelled.isdisjoint(words)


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


def _module_lookups(
    tree: ast.Module, nodes: Iterable[ast.AST], context: py_escapes.Context
) -> Iterator[tuple[str | None, str | None, bool, int]]:
    """``(name, attr, changes, line)`` of each module looked up by name and used beyond reading an
    attribute: ``name`` when it is a literal; ``attr`` the first attribute taken of it, None when the
    module itself is handed on; ``changes`` whether that attribute is set, deleted or changed in place.
    """
    parents = context.parents
    imports = module_imports(tree)
    for node in nodes:
        if not isinstance(node, (ast.Call, ast.Subscript)) or not _is_lookup(node, imports):
            continue
        loop = parents.get(id(node))
        iterated = isinstance(loop, (ast.For, ast.AsyncFor, ast.comprehension)) and loop.iter is node
        if not iterated and context.reads_only(node):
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
