"""Every Python module of the repository by name, as ``py_values.ValueSources``.

A monorepo has many import roots (a ``src/`` per package, loose scripts), so a
module is named as ``SymbolIndex`` names it: by its path from the first
directory up the tree without an ``__init__.py``. One module table over the
whole repository resolves an import from one root into another, which a
``py_sources.PySources`` per root could not. A name two files share is a module
the analysis does not read, with that as the reason.

Modules are parsed on first use and kept by file stamp, and for a stamp inside
git's racy window by the digest of the bytes parsed. ``changed_elsewhere`` and
``escaped_elsewhere`` read only the files whose code words (``SymbolIndex``
keeps them per file) spell the name, since a module that changes, rebinds or
aliases ``m.NAME`` spells ``NAME``, and one that hands on the module ``m``
itself spells a part of its name. They see what ``PySources`` sees, and miss
what it misses (``setattr(m, name, v)`` with a computed name).
"""

from __future__ import annotations

import ast
import time
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stack_intel import code_paths
from stack_intel.backend_model import PyModule
from stack_intel.code_paths import FileStamp, SourceFile
from stack_intel.code_words import CodeWords, oversized
from stack_intel.problems import Problem, diagnostic
from stack_intel.py_sources import (
    ModuleScope,
    changes_target,
    import_aliases,
    module_text,
    resolve_relative,
    uses_any,
)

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
    the files read since the last load.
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
        self._changed_elsewhere: dict[tuple[str, str], bool] = {}
        self._escaped_elsewhere: dict[tuple[str, str], bool] = {}
        self.problems: list[Problem] = []

    def load(self) -> RepoModules:
        problems: list[Problem] = []
        by_name: dict[str, list[_File]] = {}
        for found in self.index.python_words(problems):
            if found.module is not None:
                file = _File(found.module, found.source, found.source.path.name == "__init__.py", found.words)
                by_name.setdefault(found.module, []).append(file)
        self._files = {name: files[0] for name, files in by_name.items() if len(files) == 1}
        self._shared = {name: tuple(files) for name, files in by_name.items() if len(files) > 1}
        known: set[str] = set()
        for name in by_name:
            parts = name.split(".")
            known.update(".".join(parts[:k]) for k in range(1, len(parts) + 1))
        self._known = frozenset(known)
        self._tops = frozenset(name.partition(".")[0] for name in by_name)
        keys = {file.key for files in by_name.values() for file in files}
        self._parsed = {key: parsed for key, parsed in self._parsed.items() if key in keys}
        self._scopes = {key: held for key, held in self._scopes.items() if key in keys}
        self._loaded = {}
        self._unread = {}
        self._changed_elsewhere = {}
        self._escaped_elsewhere = {}
        self.problems = problems
        return self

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

    def _spelling(self, words: AbstractSet[str], *, shared: bool) -> Iterator[tuple[_File, ModuleScope]]:
        """The files that parse and whose code words hold one of ``words``, with their scopes; with
        ``shared``, also those of a module name two files share."""
        files = (
            [*self._files.values(), *(f for group in self._shared.values() for f in group)]
            if shared
            else self._files.values()
        )
        for file in files:
            if file.words is None or file.words.words.isdisjoint(words):
                continue
            module = self._read(file)
            if module is not None:
                yield file, self._scope(file, module)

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
                return f"a module name {len(shared)} files share ({rels}), so which one is imported is not known"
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

    def changed_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module changes ``module.name`` in place or rebinds it, through
        ``from module import name`` or ``import module`` (``name.append(...)``,
        ``module.name[k] = v``, ``module.name = v``, ...)."""
        key = (module, name)
        cached = self._changed_elsewhere.get(key)
        if cached is not None:
            return cached
        own = self._files.get(module)
        names = (
            self.scope(module).mutations().aliases.get(name, (name,)) if self.module(module) is not None else (name,)
        )
        found = any(
            changes_target(scope, f"{module}.{alias}")
            for alias in names
            for file, scope in self._spelling({alias}, shared=True)
            if file is not own
        )
        self._changed_elsewhere[key] = found
        return found

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import."""
        key = (module, name)
        cached = self._escaped_elsewhere.get(key)
        if cached is None:
            aliases = import_aliases(module, name, self.scope, self._importers)
            targets = {f"{m}.{n}" for m, n in aliases}
            words = {n for _, n in aliases} | {part for m, _ in aliases for part in m.split(".")}
            cached = any(uses_any(scope, targets) for _, scope in self._spelling(words, shared=True))
            self._escaped_elsewhere[key] = cached
        return cached

    def _importers(self, name: str) -> Iterator[str]:
        return (file.name for file, _ in self._spelling({name}, shared=False))

    def text(self, module: str, node: ast.AST, limit: int = 200) -> str:
        return module_text(self.module(module), node, limit)
