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

- a Python file of the repository cannot be read or does not parse (``an
  unreadable or unparsable Python file (path) may change it``);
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
  ``handed on by another module (path:line)``), or looks modules up by name
  while spelling a part of its name (``sys.modules``, ``importlib.import_module``,
  ``__import__``: ``looked up by name by another module (path:line)``).

A module name two files share is not read at all (``N files share the module
name (paths)``).

Only files whose code words (``SymbolIndex`` keeps them per file) spell
``NAME``, an alias of it or a part of the module's dotted name are parsed for
this, since each of those uses spells one. A computed attribute name
A module reached through a name no file spells is not seen.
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
        self._changed_elsewhere: dict[tuple[str, str], str | None] = {}
        self._escaped_elsewhere: dict[tuple[str, str], bool] = {}
        self._unreadable: str | None = None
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
        self._unreadable = next(
            (_unreadable(f.source.rel) for files in by_name.values() for f in files if f.words is None), None
        )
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
        self._unreadable = self._unreadable or _unreadable(rel)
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

    def _spelling(self, words: AbstractSet[str]) -> Iterator[tuple[_File, ModuleScope]]:
        """The files that parse and whose code words hold one of ``words``, with their scopes, those of a
        module name two files share included."""
        for file in (*self._files.values(), *(f for group in self._shared.values() for f in group)):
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
            self._changed_elsewhere[key] = self._unreadable or self._changed_by_other(module, name)
        return self._changed_elsewhere[key]

    def _changed_by_other(self, module: str, name: str) -> str | None:
        own = self._files.get(module)
        locals_ = (
            self.scope(module).mutations().aliases.get(name, (name,)) if self.module(module) is not None else (name,)
        )
        pairs = {pair for local in locals_ for pair in self._aliases(module, local)}
        objects = self._object_aliases(module)
        targets = {f"{m}.{n}" for m, n in pairs} | {f"{o}.{local}" for o in objects for local in locals_}
        words = {n for _, n in pairs} | {part for o in objects for part in o.split(".")}
        for file, scope in self._spelling(words):
            if file is own:
                continue
            reason = self._changes(file, scope, targets, objects) or self._hands_on(file, scope, objects)
            if reason is not None:
                return reason
        return None

    def escaped_elsewhere(self, module: str, name: str) -> bool:
        """Whether another module uses ``module.name`` anywhere but where its
        value is only read: through ``from module import name`` (under any
        name, also re-exported), ``import module`` or a star import."""
        key = (module, name)
        cached = self._escaped_elsewhere.get(key)
        if cached is None:
            aliases = self._aliases(module, name)
            targets = {f"{m}.{n}" for m, n in aliases}
            words = {n for _, n in aliases} | {part for m, _ in aliases for part in m.split(".")}
            cached = any(self._uses(scope, targets) for _, scope in self._spelling(words))
            self._escaped_elsewhere[key] = cached
        return cached

    def _aliases(self, module: str, name: str) -> set[tuple[str, str]]:
        """``(module, name)`` and every ``(importing module, local name)`` bound to it by a from-import or a
        star import, directly or through others, in any file, those of a shared module name included."""
        found = {(module, name)}
        todo = [(module, name)]
        while todo:
            source, imported = todo.pop()
            for file, scope in self._spelling({imported, source.rpartition(".")[2]}):
                more = [
                    local
                    for local, bindings in scope.bindings.items()
                    if any(
                        b.kind == "from_import" and b.imported_from == source and b.imported_name == imported
                        for b in bindings
                    )
                ]
                if imported not in scope.bindings and any(s.imported_from == source for s in scope.star_imports):
                    more.append(imported)
                for local in more:
                    if (file.name, local) not in found:
                        found.add((file.name, local))
                        todo.append((file.name, local))
        return found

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

    def _changes(
        self, file: _File, scope: ModuleScope, targets: AbstractSet[str], objects: AbstractSet[str]
    ) -> str | None:
        """Where the file changes a name in ``targets`` in place, or rebinds or sets an attribute it does not
        name on a module in ``objects`` or a package above one (``setattr(m, attr, v)``)."""
        for root, attrs in scope.mutation_receivers():
            for dotted in self._bases(scope, root, attrs):
                if any(dotted == t or dotted.startswith(t + ".") for t in targets) or any(
                    dotted == o or o.startswith(dotted + ".") for o in objects
                ):
                    return f"changed in place by another module ({self._place(file, scope, root, attrs)})"
        return None

    def _uses(self, scope: ModuleScope, targets: AbstractSet[str]) -> bool:
        return any(
            dotted == t or dotted.startswith(t + ".") or t.startswith(dotted + ".")
            for root, attrs in scope.escapes().refs
            for dotted in self._bases(scope, root, attrs)
            for t in targets
        )

    def _hands_on(self, file: _File, scope: ModuleScope, objects: AbstractSet[str]) -> str | None:
        """Where the file reaches a module in ``objects`` other than by reading its attributes: hands it
        (or a package above it) on, or looks modules up by name and spells a part of one's name."""
        words = file.words
        assert words is not None
        looks_up = words.has_dotted("sys.modules") or not words.words.isdisjoint(_MODULE_LOOKUPS)
        if looks_up and any(not words.words.isdisjoint(o.split(".")) for o in objects):
            line = min(
                (
                    node.lineno
                    for node in ast.walk(scope.module.tree)
                    if (isinstance(node, ast.Name) and node.id in _MODULE_LOOKUPS)
                    or (isinstance(node, ast.Attribute) and node.attr in ("modules", *_MODULE_LOOKUPS))
                ),
                default=None,
            )
            return f"looked up by name by another module ({_where(file, line)})"
        for root, attrs in scope.escapes().refs:
            for dotted in self._bases(scope, root, attrs):
                if any(dotted == o or o.startswith(dotted + ".") for o in objects):
                    return f"handed on by another module ({self._place(file, scope, root, attrs)})"
        return None

    @staticmethod
    def _place(file: _File, scope: ModuleScope, root: str, attrs: tuple[str, ...]) -> str:
        """``path:line`` of the first use of ``root`` whose attribute chain is ``attrs``, else of its first
        use (``setattr(m, "NAME", v)`` spells no chain)."""
        tree = scope.module.tree
        parents = {id(child): parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        lines, uses = [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == root:
                uses.append(node.lineno)
                chain: list[str] = []
                inner: ast.AST = node
                parent = parents.get(id(inner))
                while isinstance(parent, ast.Attribute) and parent.value is inner and len(chain) < len(attrs):
                    chain.append(parent.attr)
                    inner, parent = parent, parents.get(id(parent))
                if tuple(chain) == attrs:
                    lines.append(node.lineno)
        return _where(file, min(lines or uses, default=None))

    def text(self, module: str, node: ast.AST, limit: int = 200) -> str:
        return module_text(self.module(module), node, limit)


def _where(file: _File, line: int | None) -> str:
    return file.source.rel if line is None else f"{file.source.rel}:{line}"


def _unreadable(rel: str) -> str:
    return f"an unreadable or unparsable Python file ({rel}) may change it"
