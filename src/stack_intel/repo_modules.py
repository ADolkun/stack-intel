"""Every Python module of the repository by name, as ``py_values.ValueSources``.

A monorepo has many import roots (a ``src/`` per package, loose scripts), so a
module is named as ``SymbolIndex`` names it: by its path from the first
directory up the tree without an ``__init__.py``. One module table over the
whole repository resolves an import from one root into another, which a
``py_sources.PySources`` per root could not. A name two files share is a module
the analysis does not read, with that as the reason.

Modules are parsed on first use and kept by file stamp, and for a stamp inside
git's racy window by the digest of the bytes parsed.

``changed_elsewhere`` and ``escaped_elsewhere`` are ``module_changes.ChangesElsewhere``
over every file of the repository. A file the index could not read or parse is
a change to a name its plain text spells, or to any name when it cannot be read
at all; one with a syntax error or one that does not decode is left out: the
decoder applies Python's own rules (PEP 263, no null bytes), so Python cannot
import it either. A module under the index's name is also seen under its full
dotted name below namespace directories (``acme.billing.consts`` for the module
the index names ``billing.consts``). Only files whose code words (``SymbolIndex``
keeps them per file) spell a word a query needs are read.

A module name two files share is not read at all (``N files share the module
name (paths)``).
"""

from __future__ import annotations

import ast
import heapq
import time
from collections.abc import Callable, Generator, Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stack_intel import code_paths
from stack_intel.backend_model import PyModule
from stack_intel.code_paths import FileStamp, SourceFile
from stack_intel.code_words import OVERSIZED, CodeWords, oversized, plain_words
from stack_intel.file_reads import read_regular_file
from stack_intel.module_changes import ChangesElsewhere, ImportCycles, ModuleUses, WordIndex, import_edges
from stack_intel.problems import Problem, diagnostic
from stack_intel.py_sources import ModuleScope, module_text, resolve_relative

if TYPE_CHECKING:
    from stack_intel.symbol_resolve import SymbolIndex

STAGE = "load repository modules"


@dataclass(frozen=True)
class _File:
    name: str
    source: SourceFile
    is_package: bool
    words: CodeWords | None  # None: the index could not read or parse it

    @property
    def key(self) -> str:
        return code_paths.cache_key(self.source.path)

    @property
    def rel(self) -> str:
        return self.source.rel

    @property
    def spelled(self) -> frozenset[str] | None:
        return self.words.words if self.words is not None else None


@dataclass(frozen=True)
class Speller:
    """A Python file whose code spells a word: ``module`` when ``RepoModules.module`` reads it by that name,
    else ``unread`` says why it is not read.
    """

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
        self._opaque: list[tuple[str, frozenset[str] | None]] = []
        self._loose: tuple[_File, ...] = ()
        self._edges: dict[str, tuple[PyModule, frozenset[str]]] = {}
        self._reset_index()
        self.problems: list[Problem] = []
        self.stamps: tuple[tuple[str, FileStamp], ...] | None = None

    def _reset_index(self) -> None:
        self._all: tuple[_File, ...] = (*self._files.values(), *(f for group in self._shared.values() for f in group))
        self._module_words = WordIndex([(f.words.words, f) for f in self._all if f.words is not None])
        self._loose_words = WordIndex([(f.words.words, f) for f in self._loose if f.words is not None])
        self._opaque_words = WordIndex([(s, (i, rel)) for i, (rel, s) in enumerate(self._opaque) if s is not None])
        self._unreadable = [(i, rel) for i, (rel, spelled) in enumerate(self._opaque) if spelled is None]
        self._elsewhere = ChangesElsewhere(self)
        self._cycles = ImportCycles(self._import_edges)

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
                loose.append(_File("", found.source, is_package=False, words=found.words))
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
        self._edges = {key: held for key, held in self._edges.items() if key in keys}
        self._loaded = {}
        self._unread = {}
        self._reset_index()
        self.problems = problems
        return self

    def spellers(self, words: AbstractSet[str]) -> dict[str, list[Speller]]:
        """The files whose code spells each of ``words``. A file the index could not read or parse is listed
        for a word its plain text spells (or for every word, when it cannot be read at all); so is a file under
        a module name two files share, and one whose path is no module name.
        """
        for index in (self._module_words, self._loose_words, self._opaque_words):
            index.find(words)
        out: dict[str, list[Speller]] = {}
        for word in words:
            found = [
                Speller(f.source.rel, f.name, self.unseen_reason(f.name) if f.name in self._shared else None)
                for f in self.word_spellers(word)
            ]
            found += [Speller(f.source.rel, None, "its path is no module name") for f in self._loose_words.get(word)]
            found += [
                Speller(rel, None, f"{rel} cannot be read or does not parse") for rel in self.opaque_spellers(word)
            ]
            out[word] = found
        return out

    def source(self, name: str) -> SourceFile | None:
        """The file of module ``name``, when one file defines it."""
        file = self._files.get(name)
        return file.source if file is not None else None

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
        scope = ModuleScope(
            module,
            lambda level, target: resolve_relative(file.name, is_package=file.is_package, level=level, target=target),
        )
        self._scopes[file.key] = (module, scope)
        return scope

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
        return resolve_relative(
            module, is_package=file.is_package if file is not None else False, level=level, target=target
        )

    def scope(self, name: str) -> ModuleScope:
        file = self._files[name]
        module = self._read(file)
        if module is None:
            raise KeyError(name)
        return self._scope(file, module)

    def changed_elsewhere(self, module: str, name: str) -> str | None:
        """Why another module may change ``module.name`` in place or rebind it (``module_changes``);
        None when none does.
        """
        return self._elsewhere.changed_elsewhere(module, name)

    @contextmanager
    def apart_from_tests(self, apart: bool) -> Generator[None]:  # noqa: FBT001 -- the one thing it is told
        """Within it, with ``apart``, what a test does to a module does not count (``module_changes``)."""
        self._elsewhere.apart_from_tests = apart
        try:
            yield
        finally:
            self._elsewhere.apart_from_tests = False

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import.
        """
        return self._elsewhere.escaped_elsewhere(module, name)

    def import_cycle(self, reader: str, module: str) -> bool:
        """Whether ``reader`` and ``module`` import each other, directly or through other modules, by any
        import statement (``module_changes.import_edges``). A module is parsed when the walk first needs its
        imports; a cycle through a module name two files share, or a file that cannot be read, is not seen.
        """
        return self._cycles.same(reader, module)

    def _import_edges(self, module: str) -> list[str]:
        file = self._files.get(module)
        parsed = self._read(file) if file is not None else None
        if file is None or parsed is None:
            return []
        held = self._edges.get(file.key)
        if held is None or held[0] is not parsed:
            held = self._edges[file.key] = (parsed, import_edges(self._scope(file, parsed), module))
        return [name for target in held[1] for name in self.readings(target) if name in self._files]

    def own_file(self, module: str) -> _File | None:
        return self._files.get(module)

    def module_scope(self, module: str) -> ModuleScope | None:
        return self.scope(module) if self.module(module) is not None else None

    def file_scope(self, file: _File) -> ModuleScope | None:
        module = self._read(file)
        return self._scope(file, module) if module is not None else None

    def file_uses(self, file: _File) -> ModuleUses | None:
        scope = self.file_scope(file)
        return scope.uses() if scope is not None else None

    def word_spellers(self, word: str) -> list[_File]:
        return self._module_words.get(word)

    def full_names(self, module: str) -> Iterator[str]:
        """``module`` prefixed by each run of the directories above its import root that ends at the root
        (``acme.billing.consts`` for ``src/acme/billing/consts.py``, which the index names ``billing.consts``).
        """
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

    def opaque_spellers(self, word: str) -> list[str]:
        """The files the index could not read or parse whose plain text spells ``word``, and those that
        cannot be read at all, in load order.
        """
        return [rel for _, rel in heapq.merge(self._opaque_words.get(word), self._unreadable)]

    def readings(self, dotted: str) -> Iterator[str]:
        """``dotted``, and each tail of it that starts at a top-level module of the repository after
        leading parts that are none: ``acme.billing.consts`` is also ``billing.consts`` when ``acme/``
        has no ``__init__.py``, as the index names modules from the first such directory down.
        """
        yield dotted
        parts = dotted.split(".")
        for k in range(1, len(parts)):
            if ".".join(parts[:k]) not in self._known and parts[k] in self._tops:
                yield ".".join(parts[k:])

    def text(self, module: str, node: ast.AST, limit: int = 200) -> str:
        return module_text(self.module(module), node, limit)


def _plain_words(source: SourceFile) -> tuple[str, frozenset[str] | None]:
    """A file the index could not parse for a reason Python may not share (unreadable here, undecodable,
    oversized), with the words of its text; None when it cannot be read.
    """
    try:
        data = read_regular_file(source.path)
    except OSError:
        return source.rel, None
    return source.rel, plain_words(data.decode("utf-8", errors="replace")).words
