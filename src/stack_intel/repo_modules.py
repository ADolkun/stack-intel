"""Every Python module of the repository by name, as ``py_values.ValueSources``.

A monorepo has many import roots (a ``src/`` per package, loose scripts), so a
module is named as ``SymbolIndex`` names it: by its path from the first
directory up the tree without an ``__init__.py``. One module table over the
whole repository resolves an import from one root into another, which a
``py_sources.PySources`` per root could not. A name two files share is a module
the analysis does not read, with that as the reason.

Modules are parsed on first use and kept by file stamp, and for a stamp inside
git's racy window by the digest of the bytes parsed.

``changed_elsewhere(m, NAME)`` gives a reason, so the value is ``Unknown``, when:

- another file changes ``NAME`` in place or rebinds it through an import of it
  (``changed in place by another module (path:line)``): ``m.NAME = v``,
  ``m.NAME.append(...)``, ``NAME[k] = v``, ``setattr(m, "NAME", v)``, also through
  an ``__init__`` re-export, a star import, a module re-exported under another
  name (``from .impl import consts as c``, then ``pkg.c.NAME = v``), a module name
  two files share, or a namespace package's full dotted name
  (``acme.billing.consts`` for the module the index names ``billing.consts``);
  or rebinds the module, or sets an attribute it does not name on the module
  or a package above it (``setattr(m, attr, v)``, ``delattr(pkg, attr)``);
- another file hands the module object or a package above it on, namespace
  directories included (``f(m)``, ``vars(m)``, ``import acme; f(acme)``:
  ``handed on by another module (path:line)``);
- another file looks a module up by name (``importlib.import_module(n)``, any method or loop over ``sys.modules``,
  ``__import__(n)``, ``sys.modules[n]``), under a computed name or one that
  names the module or a package above it, and changes an attribute named
  ``NAME`` or an alias of it in place, or hands the module on while spelling
  ``NAME``, an alias or a part of the module's name (``looked up by name by
  another module (path:line)``); a lookup that hands such an attribute on
  makes a container's value unknown (``escaped_elsewhere``);
- a Python file the index could not read or, being oversized, parse, and whose
  plain text spells ``NAME`` or an alias of it, or that cannot be read at all
  (``an unreadable or unparsable Python file (path) may change it``). A file
  with a syntax error or one that does not decode is left out: the decoder
  applies Python's own rules (PEP 263, no null bytes), so Python cannot import
  it either.

A module name two files share is not read at all (``N files share the module
name (paths)``).

Each file is indexed once per load, the first time a query needs a word it
spells: the changes it makes and the uses it hands on, by dotted name, its
from-imports and star imports, and its module lookups. Only files whose code
words (``SymbolIndex`` keeps them per file) spell ``NAME``, an alias of it or a
part of the module's dotted name are read, since each of those uses spells one.
Not seen: a module looked up under a computed name whose attribute is also
computed (``setattr(import_module(n), attr, v)`` in a file spelling none of
those words), and a module reached through a name no file spells.
"""

from __future__ import annotations

import ast
import heapq
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stack_intel import code_paths, py_escapes
from stack_intel.backend_model import PyModule
from stack_intel.code_paths import FileStamp, SourceFile
from stack_intel.code_words import OVERSIZED, CodeWords, oversized, plain_words
from stack_intel.file_reads import read_regular_file
from stack_intel.problems import Problem, diagnostic
from stack_intel.py_index import Import, module_imports
from stack_intel.py_sources import (
    MUTATING_METHODS,
    ModuleScope,
    import_bases,
    module_text,
    resolve_relative,
)

if TYPE_CHECKING:
    from stack_intel.symbol_resolve import SymbolIndex

STAGE = "load repository modules"
# Words of code that reaches a module by its name as a string.
_MODULE_LOOKUPS = frozenset({"import_module", "__import__"})


@dataclass(frozen=True)
class _File:
    name: str
    source: SourceFile
    is_package: bool
    words: CodeWords | None  # None: the index could not read or parse it

    @property
    def key(self) -> str:
        return code_paths.cache_key(self.source.path)


@dataclass(frozen=True)
class _Hit:
    """A use in ``file`` of the module-level name ``root``, through ``attrs``."""

    file: _File
    scope: ModuleScope
    root: str
    attrs: tuple[str, ...]


@dataclass(frozen=True)
class _Lookup:
    """A module looked up by name (``import_module(n)``, ``sys.modules[n]``): ``named`` is the name when
    it is a literal. With ``attr`` None the module is handed on; else its attribute ``attr`` is changed
    in place (``changes``) or handed on."""

    file: _File
    named: str | None
    attr: str | None
    changes: bool
    line: int

    def reaches(self, readings: Iterable[str], objects: AbstractSet[str]) -> bool:
        """Whether the looked-up module may be one in ``objects`` (or a package above one, when
        ``attr`` is None or the next part of the name)."""
        if self.named is None:
            return True
        for named in readings:
            if named in objects:
                return True
            for o in objects:
                if o.startswith(named + "."):
                    if self.attr is None or o[len(named) + 1 :].split(".")[0] == self.attr:
                        return True
        return False


class _WordIndex[T]:
    """The items whose words hold a word, in the order given. Each word not asked for before costs one pass
    over the items, until those passes have cost as much as indexing every word of every item, which is then
    done once: a query asks for a few words, or for a few per binding, so the total stays linear either way."""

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


@dataclass(frozen=True)
class Speller:
    """A Python file whose code spells a word: ``module`` when ``RepoModules.module`` reads it by that name,
    else ``unread`` says why it is not read."""

    rel: str
    module: str | None
    unread: str | None = None


@dataclass(frozen=True)
class _Parsed:
    stamp: FileStamp
    content_hash: str | None  # the digest of the bytes parsed, when the stamp was racy then
    module: PyModule


class RepoModules:
    """The repository's Python modules, read through a ``SymbolIndex``.

    ``load()`` takes the index's current listing and may run again after files
    change; a module whose file kept its stamp (and, for a racy one, its bytes)
    is not parsed again. ``problems`` holds the index's problems and those of
    the files read since the last load. ``stamps`` is every Python file of the
    load with its stamp, for a caller to key what it built on them; None when a
    stamp is inside git's racy window, which a stamp cannot vouch for.
    """

    def __init__(self, index: SymbolIndex, *, clock: Callable[[], int] = time.time_ns) -> None:
        self.index = index
        self._clock = clock
        self._files: dict[str, _File] = {}
        self._shared: dict[str, tuple[_File, ...]] = {}
        self._known: frozenset[str] = frozenset()
        self._tops: frozenset[str] = frozenset()
        self._parsed: dict[str, _Parsed] = {}
        self._loaded: dict[str, PyModule | None] = {}
        self._unread: dict[str, str] = {}
        self._scopes: dict[str, tuple[PyModule, ModuleScope]] = {}
        self._changed_elsewhere: dict[tuple[str, str], str | None] = {}
        self._escaped_elsewhere: dict[tuple[str, str], bool] = {}
        self._opaque: list[tuple[str, frozenset[str] | None]] = []
        self._loose: tuple[_File, ...] = ()
        self._reset_index()
        self.problems: list[Problem] = []
        self.stamps: tuple[tuple[str, FileStamp], ...] | None = None

    def _reset_index(self) -> None:
        self._all: tuple[_File, ...] = (*self._files.values(), *(f for group in self._shared.values() for f in group))
        self._module_words = _WordIndex([(f.words.words, f) for f in self._all if f.words is not None])
        self._loose_words = _WordIndex([(f.words.words, f) for f in self._loose if f.words is not None])
        self._opaque_words = _WordIndex([(s, (i, rel)) for i, (rel, s) in enumerate(self._opaque) if s is not None])
        self._unreadable = [(i, rel) for i, (rel, spelled) in enumerate(self._opaque) if spelled is None]
        self._indexed: set[str] = set()
        self._indexed_words: set[str] = set()
        self._changes_exact: dict[str, list[_Hit]] = {}
        self._changes_under: dict[str, list[_Hit]] = {}
        self._escapes_exact: dict[str, list[_Hit]] = {}
        self._escapes_under: dict[str, list[_Hit]] = {}
        self._from_imports: dict[tuple[str, str], list[tuple[_File, str]]] = {}
        self._star_imports: dict[str, list[tuple[_File, frozenset[str]]]] = {}
        self._lookups_by_reading: dict[str, list[_Lookup]] = {}
        self._lookups_by_attr: dict[str, list[_Lookup]] = {}
        self._computed_lookups: list[_Lookup] = []

    def load(self) -> RepoModules:
        problems: list[Problem] = []
        by_name: dict[str, list[_File]] = {}
        opaque: list[SourceFile] = []
        loose: list[_File] = []
        stamps: list[tuple[str, FileStamp]] = []
        now = self._clock()
        racy = False
        for found in self.index.python_words(problems):
            stamps.append((found.source.rel, found.source.stamp))
            racy = racy or code_paths.is_racy(found.source.stamp, now)
            problem = found.problem
            if found.words is None and (problem is None or problem.kind == OVERSIZED or problem.step == "read file"):
                opaque.append(found.source)
            if found.module is not None:
                file = _File(found.module, found.source, found.source.path.name == "__init__.py", found.words)
                by_name.setdefault(found.module, []).append(file)
            elif found.words is not None:
                loose.append(_File("", found.source, False, found.words))
        self._files = {name: files[0] for name, files in by_name.items() if len(files) == 1}
        self._shared = {name: tuple(files) for name, files in by_name.items() if len(files) > 1}
        known: set[str] = set()
        for name in by_name:
            parts = name.split(".")
            known.update(".".join(parts[:k]) for k in range(1, len(parts) + 1))
        self._known = frozenset(known)
        self._opaque = [_plain_words(source) for source in opaque]
        self._loose = tuple(loose)
        self.stamps = None if racy else tuple(sorted(stamps))
        self._tops = frozenset(name.partition(".")[0] for name in by_name)
        keys = {file.key for files in by_name.values() for file in files}
        self._parsed = {key: parsed for key, parsed in self._parsed.items() if key in keys}
        self._scopes = {key: held for key, held in self._scopes.items() if key in keys}
        self._loaded = {}
        self._unread = {}
        self._changed_elsewhere = {}
        self._escaped_elsewhere = {}
        self._reset_index()
        self.problems = problems
        return self

    def spellers(self, words: AbstractSet[str]) -> dict[str, list[Speller]]:
        """The files whose code spells each of ``words``. A file the index could not read or parse is listed
        for a word its plain text spells (or for every word, when it cannot be read at all); so is a file under
        a module name two files share, and one whose path is no module name."""
        for index in (self._module_words, self._loose_words, self._opaque_words):
            index.find(words)
        out: dict[str, list[Speller]] = {}
        for word in words:
            found = [
                Speller(f.source.rel, f.name, self.unseen_reason(f.name) if f.name in self._shared else None)
                for f in self._spellers(word)
            ]
            found += [Speller(f.source.rel, None, "its path is no module name") for f in self._loose_words.get(word)]
            found += [
                Speller(rel, None, f"{rel} cannot be read or does not parse") for rel in self._opaque_spellers(word)
            ]
            out[word] = found
        return out

    def source(self, name: str) -> SourceFile | None:
        """The file of module ``name``, when one file defines it."""
        file = self._files.get(name)
        return file.source if file is not None else None

    # ── Reading ──────────────────────────────────────────────────────────

    def _read(self, file: _File) -> PyModule | None:
        key = file.key
        if key in self._loaded:
            return self._loaded[key]
        if file.words is None:
            self._unread[key] = f"{file.source.rel} cannot be read or does not parse"
            module = None
        else:
            module = self._parse(file)
        self._loaded[key] = module
        return module

    def _parse(self, file: _File) -> PyModule | None:
        source, key = file.source, file.key
        held = self._parsed.get(key)
        if held is not None and held.module.name == file.name and held.stamp == source.stamp:
            try:
                if held.content_hash is None or code_paths.content_digest(source.path) == held.content_hash:
                    return held.module
            except OSError:
                pass
        racy = code_paths.is_racy(source.stamp, self._clock())
        text, digest, problem = code_paths.read_python_source_with_digest(source.path, source.rel, stage=STAGE)
        if problem is not None or text is None:
            self._fail(key, source.rel, problem)
            return None
        try:
            tree = code_paths.parse_python(text, source.rel)
        except code_paths.SourceTooLarge:
            self._fail(key, source.rel, oversized(source.rel, STAGE))
            return None
        except code_paths.PARSE_ERRORS as exc:
            self._fail(
                key, source.rel, diagnostic("parse_failed", stage=STAGE, step="parse file", file=source.rel, exc=exc)
            )
            return None
        module = PyModule(
            name=file.name,
            path=source.path,
            rel=source.rel,
            stamp=source.stamp,
            tree=tree,
            text=text,
            is_package=file.is_package,
        )
        self._parsed[key] = _Parsed(source.stamp, digest if racy else None, module)
        return module

    def _fail(self, key: str, rel: str, problem: Problem | None) -> None:
        self._parsed.pop(key, None)
        self._unread[key] = f"{rel} cannot be read or does not parse"
        if problem is not None:
            self.problems.append(problem)

    def _scope(self, file: _File, module: PyModule) -> ModuleScope:
        held = self._scopes.get(file.key)
        if held is not None and held[0] is module:
            return held[1]
        scope = ModuleScope(module, lambda level, target: resolve_relative(file.name, file.is_package, level, target))
        self._scopes[file.key] = (module, scope)
        return scope

    # ── ValueSources ─────────────────────────────────────────────────────

    def module(self, name: str) -> PyModule | None:
        file = self._files.get(name)
        return self._read(file) if file is not None else None

    def has_module(self, name: str) -> bool:
        """True for a module of the repository, or a package that holds one."""
        return name in self._known

    def in_package(self, dotted: str) -> bool:
        """True when the first part of ``dotted`` is a top-level module or package of the repository."""
        return dotted.partition(".")[0] in self._tops

    def unseen_reason(self, dotted: str) -> str | None:
        """Why the module ``dotted``, or the innermost module it is in, is not read, if it is not."""
        parts = dotted.split(".")
        for depth in range(len(parts), 0, -1):
            prefix = ".".join(parts[:depth])
            shared = self._shared.get(prefix)
            if shared is not None:
                rels = ", ".join(sorted(f.source.rel for f in shared))
                return f"{len(shared)} files share the module name ({rels})"
            file = self._files.get(prefix)
            if file is not None:
                return self._unread.get(file.key)
        return None

    def resolve_import(self, module: str, level: int, target: str | None) -> str | None:
        """Absolute module that ``from <level dots><target> import ...`` in ``module`` reads."""
        file = self._files.get(module)
        return resolve_relative(module, file.is_package if file is not None else False, level, target)

    def scope(self, name: str) -> ModuleScope:
        file = self._files[name]
        module = self._read(file)
        if module is None:
            raise KeyError(name)
        return self._scope(file, module)

    def changed_elsewhere(self, module: str, name: str) -> str | None:
        """Why another module may change ``module.name`` in place or rebind it (see the module docstring);
        None when none does."""
        key = (module, name)
        if key not in self._changed_elsewhere:
            self._changed_elsewhere[key] = self._changed_by_other(module, name)
        return self._changed_elsewhere[key]

    def _changed_by_other(self, module: str, name: str) -> str | None:
        own = self._files.get(module)
        locals_ = (
            self.scope(module).mutations().aliases.get(name, (name,)) if self.module(module) is not None else (name,)
        )
        pairs = {pair for local in locals_ for pair in self._aliases(module, local)}
        objects = self._object_aliases(module)
        names = {n for _, n in pairs} | set(locals_)
        targets = {f"{m}.{n}" for m, n in pairs} | {f"{o}.{local}" for o in objects for local in locals_}
        words = names | {part for o in objects for part in o.split(".")}
        self._index_spelling(words)
        ancestors = {p for o in objects for p in _prefixes(o)}
        changed = [hit for t in targets for hit in self._changes_under.get(t, ())]
        changed += [hit for p in ancestors for hit in self._changes_exact.get(p, ())]
        if hit := _first(h for h in changed if h.file is not own):
            return f"changed in place by another module ({self._place(hit)})"
        handed = [hit for p in ancestors for hit in self._escapes_exact.get(p, ())]
        if hit := _first(h for h in handed if h.file is not own):
            return f"handed on by another module ({self._place(hit)})"
        candidates = {id(site): site for site in self._computed_lookups}
        for p in ancestors:
            candidates.update((id(site), site) for site in self._lookups_by_reading.get(p, ()))
        looked_up = [
            site
            for site in candidates.values()
            if site.file is not own
            and site.reaches(self._readings(site.named or ""), objects)
            and (
                _spells(site.file, words)
                if site.attr is None or site.attr in {o.rpartition(".")[2] for o in objects}
                else site.changes and site.attr in names
            )
        ]
        if looked_up:
            site = min(looked_up, key=lambda s: (s.file.source.rel, s.line))
            return f"looked up by name by another module ({_where(site.file, site.line)})"
        opaque = [rel for name in names for rel in self._opaque_spellers(name)]
        return _unreadable(min(opaque)) if opaque else None

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import."""
        key = (module, name)
        cached = self._escaped_elsewhere.get(key)
        if cached is None:
            aliases = self._aliases(module, name)
            targets = {f"{m}.{n}" for m, n in aliases}
            self._index_spelling({n for _, n in aliases} | {part for m, _ in aliases for part in m.split(".")})
            names = {n for _, n in aliases}
            cached = (
                any(self._escapes_under.get(t) for t in targets)
                or any(self._escapes_exact.get(p) for t in targets for p in _prefixes(t) if p != t)
                or any(name in self._lookups_by_attr for name in names)
            )
            self._escaped_elsewhere[key] = cached
        return cached

    def _aliases(self, module: str, name: str) -> set[tuple[str, str]]:
        """``(module, name)`` and every ``(importing module, local name)`` bound to it by a from-import or a
        star import, directly or through others, in any file, those of a shared module name included."""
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

    # ── Per-load index of what each file does to other modules ───────────

    def _spellers(self, word: str) -> list[_File]:
        return self._module_words.get(word)

    def _opaque_spellers(self, word: str) -> list[str]:
        """The files the index could not read or parse whose plain text spells ``word``, and those that
        cannot be read at all, in load order."""
        return [rel for _, rel in heapq.merge(self._opaque_words.get(word), self._unreadable)]

    def _index_spelling(self, words: AbstractSet[str]) -> None:
        """Index every file whose code words hold one of ``words``, once per load. A word is visited once per
        load too: a common word (a package name, the registry class) is asked for once per binding, and its
        spellers are every file."""
        for word in words - self._indexed_words:
            self._indexed_words.add(word)
            for file in self._spellers(word):
                if file.key not in self._indexed:
                    self._index(file)

    def _index(self, file: _File) -> None:
        self._indexed.add(file.key)
        module = self._read(file)
        if module is None:
            return
        scope = self._scope(file, module)
        for root, attrs in scope.mutation_receivers():
            hit = _Hit(file, scope, root, attrs)
            for dotted in self._bases(scope, root, attrs):
                self._changes_exact.setdefault(dotted, []).append(hit)
                for prefix in _prefixes(dotted):
                    self._changes_under.setdefault(prefix, []).append(hit)
        for root, attrs in scope.escapes().refs:
            hit = _Hit(file, scope, root, attrs)
            for dotted in self._bases(scope, root, attrs):
                self._escapes_exact.setdefault(dotted, []).append(hit)
                for prefix in _prefixes(dotted):
                    self._escapes_under.setdefault(prefix, []).append(hit)
        for local, bindings in scope.bindings.items():
            for b in bindings:
                if b.kind == "from_import" and b.imported_from and b.imported_name:
                    self._from_imports.setdefault((b.imported_from, b.imported_name), []).append((file, local))
        bound = frozenset(scope.bindings)
        for star in scope.star_imports:
            if star.imported_from:
                self._star_imports.setdefault(star.imported_from, []).append((file, bound))
        for found in _module_lookups(module.tree):
            site = _Lookup(file, *found)
            if site.attr is not None:
                self._lookups_by_attr.setdefault(site.attr, []).append(site)
            if site.named is None:
                self._computed_lookups.append(site)
            else:
                for reading in self._readings(site.named):
                    self._lookups_by_reading.setdefault(reading, []).append(site)

    def _object_aliases(self, module: str) -> set[str]:
        """``module``, its full names when it sits under namespace directories (``acme.billing.consts`` for
        ``src/acme/billing/consts.py``, which the index names ``billing.consts``), and every dotted name a
        from-import binds the module object to (``from .impl import consts as c`` in ``pkg`` gives ``pkg.c``)."""
        found = {module, *self._full_names(module)}
        parent, _, last = module.rpartition(".")
        if parent:
            found.update(f"{m}.{n}" for m, n in self._aliases(parent, last))
        return found

    def _full_names(self, module: str) -> Iterator[str]:
        """``module`` prefixed by each run of the directories above its import root that ends at the root."""
        file = self._files.get(module)
        if file is None:
            return
        parts = module.split(".")
        dirs = file.source.rel.split("/")[:-1]
        leading = dirs[: len(dirs) - (len(parts) - (0 if file.is_package else 1))]
        for k in range(len(leading) - 1, -1, -1):
            if not leading[k].isidentifier():
                return
            yield ".".join((*leading[k:], *parts))

    def _readings(self, dotted: str) -> Iterator[str]:
        """``dotted``, and each tail of it that starts at a top-level module of the repository after
        leading parts that are none: ``acme.billing.consts`` is also ``billing.consts`` when ``acme/``
        has no ``__init__.py``, as the index names modules from the first such directory down."""
        yield dotted
        parts = dotted.split(".")
        for k in range(1, len(parts)):
            if ".".join(parts[:k]) not in self._known and parts[k] in self._tops:
                yield ".".join(parts[k:])

    def _bases(self, scope: ModuleScope, root: str, attrs: tuple[str, ...]) -> Iterator[str]:
        for base in import_bases(scope, root):
            yield from self._readings(".".join((base, *attrs)))

    @staticmethod
    def _place(hit: _Hit) -> str:
        """``path:line`` of the first use of the hit's root whose attribute chain is its attributes, else of
        its first use (``setattr(m, "NAME", v)`` spells no chain)."""
        tree = hit.scope.module.tree
        parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        lines, uses = [], []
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

    def text(self, module: str, node: ast.AST, limit: int = 200) -> str:
        return module_text(self.module(module), node, limit)


def _where(file: _File, line: int | None) -> str:
    return file.source.rel if line is None else f"{file.source.rel}:{line}"


def _unreadable(rel: str) -> str:
    return f"an unreadable or unparsable Python file ({rel}) may change it"


def _prefixes(dotted: str) -> Iterator[str]:
    """``a``, ``a.b``, ``a.b.c`` for ``a.b.c``."""
    parts = dotted.split(".")
    for k in range(1, len(parts) + 1):
        yield ".".join(parts[:k])


def _first(hits: Iterable[_Hit]) -> _Hit | None:
    return min(hits, key=lambda h: (h.file.source.rel, h.root, h.attrs), default=None)


def _spells(file: _File, words: AbstractSet[str]) -> bool:
    return file.words is not None and not file.words.words.isdisjoint(words)


def _dotted(node: ast.expr, imports: Mapping[str, Import]) -> str | None:
    """What a name or attribute chain stands for through the module's imports (``imp`` after
    ``from importlib import import_module as imp`` is ``importlib.import_module``); an unbound name
    stands for itself."""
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
    (``.get(n)``, ``.setdefault(n)``, ``.values()``), under any name the module's imports give them."""
    if isinstance(node, ast.Subscript):
        return _dotted(node.value, imports) == "sys.modules"
    dotted = _dotted(node.func, imports)
    if dotted is None:
        return False
    return dotted.rpartition(".")[2] in _MODULE_LOOKUPS or dotted.rpartition(".")[0] == "sys.modules"


def _module_lookups(tree: ast.Module) -> Iterator[tuple[str | None, str | None, bool, int]]:
    """``(name, attr, changes, line)`` of each module looked up by name and used beyond reading an
    attribute: ``name`` when it is a literal; ``attr`` the first attribute taken of it, None when the
    module itself is handed on; ``changes`` whether that attribute is set, deleted or changed in place."""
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


def _changes_in_place(node: ast.Attribute, parents: dict[int, ast.AST]) -> bool:
    """Whether ``node``, or what it holds reached through attributes and items, is set, deleted or
    changed by a mutating method."""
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


def _plain_words(source: SourceFile) -> tuple[str, frozenset[str] | None]:
    """A file the index could not parse for a reason Python may not share (unreadable here, undecodable,
    oversized), with the words of its text; None when it cannot be read."""
    try:
        data = read_regular_file(source.path)
    except OSError:
        return source.rel, None
    return source.rel, plain_words(data.decode("utf-8", errors="replace")).words
