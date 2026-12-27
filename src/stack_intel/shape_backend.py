"""``[backend]`` detection: the FastAPI app ``init`` can prove, and the ``route_prefixes`` of ``[docs]`` it gives.

From file facts it proposes readings of the config: every module-level name holding an app (a ``FastAPI(...)``
call, or a call of the function that builds one), each with the import roots its repository's imports
support. The analyzer that will read the config confirms each: a reading is accepted when the backend build
resolves its app to a ``FastAPI`` with no ``unresolved_app``, and, without ``package``, when no include of a
router from a top-level directory without ``__init__.py`` is unresolved (that app would be written as proven
with part of its routes missing).

A reading with no routes, or whose own modules import above its package, is not accepted either.

The table is proven only when all of these hold, else it is left out with the accepted readings as
candidates and the reason:

- exactly one app is accepted, and every non-test ``FastAPI(...)`` call in the repository built it or an
  app it serves (a factory nothing binds, a second service, a mock server leave it out);
- nothing mounts it into another application;
- it is not under examples, samples, demos, docs, benchmarks, vendored code, scripts, tools, tests or a
  submodule;
- every non-test route, include and mount registration is on something it serves, or on an ``APIRouter``
  an include the analysis could not resolve may serve;
- a run reference (``app_runs``) names exactly its module and app from its import root, or from the ``src``
  of a project the environment it runs in installs, and every other server command, ``uvicorn.run`` or
  unparsable run source is shown to run it too;
- no route the docs in scope name fails under it (``route not found``, ``route method differs``, ``route not
  specific``, ``route not mounted``). Docs whose route mentions all pass without failing (``prefix``,
  ``framework``, ``frontend``, ``skipped``, ``not_checked``) count as docs that name no route, which no
  route can contradict.

With a frontend, its calls decide where those do not (`_answering`).
"""

from __future__ import annotations

import ast
import functools
import posixpath
import re
import sys
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from stack_intel import app_mentions, code_paths, config_text, router_bases
from stack_intel.app_runs import NOT_RUN_DIRS, RunRef, only_against, readme_refs, run_refs
from stack_intel.backend_model import (
    BackendModel,
    IncludeCall,
    ModuleRouterFacts,
    MountCall,
    OpenInclude,
    PyModule,
    RouteReg,
)
from stack_intel.config import BackendConfig, Config, ConfigFile
from stack_intel.file_reads import read_regular_file
from stack_intel.init_text import Item, docs_url
from stack_intel.installed_project import importable_elsewhere
from stack_intel.problems import declared_python_version
from stack_intel.py_sources import NAMESPACE_REASON, resolve_relative
from stack_intel.router_graph import build_backend_model
from stack_intel.toolchain_pins import PinError, locked_versions, normalized_name

if TYPE_CHECKING:
    from stack_intel.repo_shape import Row, Survey

LABEL = "backend"
PREFIXES_LABEL = "route prefixes"
# Fewer matched calls than this could be a coincidence of common paths.
_ANSWERED_FLOOR = 5
_CTOR_WORDS = (b"FastAPI", b"APIRouter")
_REGISTERS = re.compile(
    rb"@\s*[\w.]+\.(?:get|post|put|patch|delete|head|options|trace|api_route|websocket|route)\s*\("
    rb"|\.(?:add_api_route|add_api_websocket_route|include_router|mount|add_route|add_websocket_route)\s*\("
)
_LOCK_AFTER = "Without one, the analysis does not know which FastAPI version decides how routers are included."
_NAMESPACE_INCLUDE = re.compile(r"([\w.]+): " + re.escape(NAMESPACE_REASON))
_CALL = re.compile(rb"\bFastAPI\s*\(")
_ABOVE_PACKAGE = "relative import above the package"
# An app here is an example, a script or a tool, not the repository's backend.
_AUXILIARY_DIRS = NOT_RUN_DIRS | {"scripts", "script", "tools", "tool"}


@dataclass(frozen=True)
class _Facts:
    """What one Python file says: its tree, and the absolute modules its imports name."""

    tree: ast.Module
    text: str
    imports: frozenset[str]
    relative: tuple[ast.ImportFrom, ...]


@dataclass(frozen=True)
class _Candidate:
    """A module-level name that may hold the app: ``attribute`` in the file ``rel``."""

    rel: str
    attribute: str


@dataclass(frozen=True)
class _Reading:
    config: BackendConfig
    model: BackendModel | None
    file: str
    why_not: str | None = None  # why the build does not prove it
    namespace_dirs: tuple[str, ...] = ()  # S2: directories without __init__.py whose routers it includes
    lock_note: Item | None = None  # why ``lock`` is left out

    @property
    def accepted(self) -> bool:
        return self.model is not None and self.why_not is None and not self.namespace_dirs


class _Files:
    """The git-visible Python files of the survey, each parsed at most once."""

    def __init__(self, survey: Survey) -> None:
        self.root = survey.root
        self.all = survey.files.files
        self.python = sorted(rel for rel in self.all if rel.endswith(".py") and not code_paths.is_test_path(rel))
        self._facts: dict[str, _Facts | None] = {}

    def facts(self, rel: str) -> _Facts | None:
        if rel not in self._facts:
            self._facts[rel] = self._read(rel)
        return self._facts[rel]

    def _read(self, rel: str) -> _Facts | None:
        text, problem = code_paths.read_python_source(self.root / rel, rel)
        if text is None or problem is not None:
            return None
        try:
            tree = code_paths.parse_python(text, rel)
        except code_paths.PARSE_ERRORS:
            return None
        imports: set[str] = set()
        relative: list[ast.ImportFrom] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    relative.append(node)
                elif node.module:
                    imports.add(node.module)
                    imports.update(f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*")
        return _Facts(tree, text, frozenset(imports), tuple(relative))

    @functools.cache  # noqa: B019 - one survey's files, dropped with it
    def attribute_writes(self) -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
        """Across the repository: every attribute name assigned or deleted through an object
        (``X.attr = ...``), and every ``setattr``/``delattr`` as (target, name). The target is its plain
        name, or ``*`` when it may be a module: not a plain name, or a name an import binds in its file.
        The name is the literal, or ``*`` when it is not one. A computed name written through an alias of a
        class (``inst = Paths``, a parameter, ``type.__setattr__``) is not traced to the class: a known miss,
        recorded with the other residuals in the plan, kept so a ``setattr`` on an instance does not count.
        """
        written: set[str] = set()
        writes: set[tuple[str, str]] = set()
        for rel in self.python:
            facts = self.facts(rel)
            if facts is None:
                continue
            imported = {
                (alias.asname or alias.name).partition(".")[0]
                for node in ast.walk(facts.tree)
                if isinstance(node, (ast.Import, ast.ImportFrom))
                for alias in node.names
            }
            for node in ast.walk(facts.tree):
                if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    written.add(node.attr)
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in ("setattr", "delattr")
                    and len(node.args) >= 2
                ):
                    target, name = node.args[0], node.args[1]
                    plain = isinstance(target, ast.Name) and target.id not in imported
                    value = name.value if isinstance(name, ast.Constant) else None
                    writes.add(
                        (
                            target.id if plain and isinstance(target, ast.Name) else "*",
                            value if isinstance(value, str) else "*",
                        )
                    )
        return frozenset(written), frozenset(writes)

    def module(self, rel: str) -> PyModule | None:
        facts = self.facts(rel)
        if facts is None:
            return None
        path = self.root / rel
        try:
            stamp = code_paths.FileStamp.from_stat(path.stat())
        except OSError:
            return None
        name = rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        return PyModule(name, path, rel, stamp, facts.tree, facts.text, rel.endswith("/__init__.py"))

    def has_module(self, base: str, dotted: str) -> bool:
        path = posixpath.join(base, *dotted.split("."))
        return f"{path}.py" in self.all or f"{path}/__init__.py" in self.all


def _enclosing_functions(tree: ast.Module, line: int) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    }


@dataclass(frozen=True)
class _Registration:
    """A route, include or mount registered at ``rel``:``line`` on a receiver: the ``APIRouter(``/``FastAPI(``
    call that built it (``ctor``: file, line, kind, module-level name), the module attribute it was imported as
    (``imported``: module, name), the parameter of a function (``param``: qualname, name), or none of these
    when the analysis cannot tell what it is (a library-built app).
    """

    rel: str
    line: int
    ctor: tuple[str, int, str, str | None] | None
    imported: tuple[str, str] | None
    param: tuple[str, str] | None


@dataclass(frozen=True)
class _Sites:
    """``apps``: every non-test ``FastAPI(...)`` call (file, line); ``registrations``: every non-test route,
    include and mount registration; ``candidates``: the module-level names bound to an app; ``factories``:
    the names of the functions that build one; ``unreadable``: the files that call ``FastAPI(`` but cannot be
    read as Python.
    """

    apps: list[tuple[str, int]]
    registrations: list[_Registration]
    candidates: list[_Candidate]
    factories: set[str]
    unreadable: list[str]


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, ast.ListComp, ast.SetComp, ast.DictComp)


def _scope_nodes(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """The nodes of one scope: ``nodes`` and what they hold, not the bodies of nested functions, classes or
    comprehensions (each nested definition itself is yielded, since it binds its name here).
    """
    stack = list(nodes)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (*_SCOPES, ast.GeneratorExp)):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    yield child
                    stack.extend(child.decorator_list)
                continue
            stack.append(child)


def _binds(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.Name):
        return node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names)
    if isinstance(node, ast.ExceptHandler):
        return node.name == name
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return name in node.names
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name == name
    return False


def _only_binding(scope: Iterable[ast.AST], name: str) -> ast.AST | None:
    """The one node of ``scope`` that binds ``name``, when exactly one does."""
    found = [node for node in scope if _binds(node, name)]
    return found[0] if len(found) == 1 else None


def _local_to(tree: ast.Module, line: int, name: str) -> bool:
    """Whether ``name`` at ``line`` may be a parameter or a local of a function around it."""
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if not fn.lineno <= line <= (fn.end_lineno or fn.lineno):
            continue
        params = fn.args
        names = {a.arg for a in (*params.posonlyargs, *params.args, *params.kwonlyargs)}
        names |= {a.arg for a in (params.vararg, params.kwarg) if a is not None}
        body = fn.body if isinstance(fn.body, list) else [fn.body]
        if name in names or any(_binds(node, name) for node in _scope_nodes(body)):
            return True
    # A comprehension's targets are its own locals: `[add(p) for p in paths]` shadows a module-level `p`.
    for comp in ast.walk(tree):
        if not isinstance(comp, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        if comp.lineno <= line <= (comp.end_lineno or comp.lineno) and any(
            _binds(node, name) for generator in comp.generators for node in ast.walk(generator.target)
        ):
            return True
    return False


_DYNAMIC_SCOPE_CALLS = frozenset({"globals", "vars", "locals", "exec", "eval"})


def _dynamic_module(tree: ast.Module) -> bool:
    """Whether a module may bind names the analysis cannot list: a star import, or a call that writes a
    namespace (``globals()``, ``exec``). A ``setattr`` is `_Files.attribute_writes`'s.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _DYNAMIC_SCOPE_CALLS:
            return True
    return False


def _module_constant(files: _Files, rel: str, name: str, *, follow: bool = True) -> tuple[str, ast.AST] | None:
    """The statement that binds ``name`` in ``rel``'s module scope, when it is the only binding there (and,
    for a ``from ... import``, the only binding of the imported name in its module).
    """
    facts = files.facts(rel)
    written, writes = files.attribute_writes()
    # Written from outside (`paths.ORDERS = ...`, or a setattr on what may be a module), it has no one value.
    rewritten = name in written or any(n == name or (n == "*" and t == "*") for t, n in writes)
    if facts is None or _dynamic_module(facts.tree) or rewritten:
        return None
    node = _only_binding(_scope_nodes(facts.tree.body), name)
    # A module-level ``for``, ``with`` or walrus target binds through a Name inside its statement.
    if isinstance(node, ast.Name):
        statement = next(
            (s for s in facts.tree.body if any(n is node for n in ast.walk(s))),
            None,
        )
        return (rel, statement) if isinstance(statement, ast.Assign) and len(statement.targets) == 1 else None
    if isinstance(node, ast.ClassDef):
        return rel, node
    if isinstance(node, ast.ImportFrom) and follow:
        alias = next(a for a in node.names if (a.asname or a.name) == name)
        source = _imported_from(files, rel, node)
        return _module_constant(files, source, alias.name, follow=False) if source is not None else None
    return None


_ENUM_BASES = frozenset({"Enum", "StrEnum", "IntEnum", "Flag", "IntFlag", "ReprEnum"})


def _class_def(files: _Files, rel: str, name: str) -> tuple[str, ast.ClassDef] | None:
    """The class ``name`` is in ``rel``'s module scope, defined there or imported from a module of the
    repository, when it is bound once.
    """
    facts = files.facts(rel)
    node = _only_binding(_scope_nodes(facts.tree.body), name) if facts is not None else None
    if isinstance(node, ast.ClassDef):
        return rel, node
    if isinstance(node, ast.ImportFrom) and (source := _imported_from(files, rel, node)) is not None:
        alias = next(a for a in node.names if (a.asname or a.name) == name)
        return _class_def(files, source, alias.name) if source != rel else None
    return None


def _is_enum(files: _Files, rel: str, cls: ast.ClassDef, depth: int = 0) -> bool:
    """Whether ``cls`` derives from one of the standard library's enum classes, whose members nothing
    rebinds.
    """
    facts = files.facts(rel)
    enum_names = {
        alias.asname or alias.name
        for node in (facts.tree.body if facts is not None else ())
        if isinstance(node, ast.ImportFrom) and node.module == "enum" and not node.level
        for alias in node.names
        if alias.name in _ENUM_BASES
    }
    for base in cls.bases:
        if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name) and base.value.id == "enum":
            if base.attr in _ENUM_BASES:
                return True
        elif isinstance(base, ast.Name):
            if base.id in enum_names:
                return True
            found = _class_def(files, rel, base.id) if depth < 5 else None
            if found is not None and _is_enum(files, *found, depth + 1):
                return True
    return False


def _string_value(files: _Files, rel: str, expr: ast.expr, line: int | None = None) -> str | None:
    """The string a path argument holds when it is a literal, or a name or class attribute that holds one
    whatever runs: a module constant bound once, not shadowed at ``line`` by a parameter or local.
    """
    if isinstance(expr, ast.Constant):
        return expr.value if isinstance(expr.value, str) else None
    facts = files.facts(rel)
    if facts is None:
        return None
    if isinstance(expr, ast.Name):
        if line is not None and _local_to(facts.tree, line, expr.id):
            return None
        found = _module_constant(files, rel, expr.id)
        if found is not None and isinstance(found[1], ast.Assign):
            return _string_value(files, found[0], found[1].value)
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        if line is not None and _local_to(facts.tree, line, expr.value.id):
            return None
        found = _module_constant(files, rel, expr.value.id)
        if found is None or not isinstance(found[1], ast.ClassDef):
            return None
        cls_rel, cls = found[0], found[1]
        written, writes = files.attribute_writes()
        # An enum's members cannot be reassigned; any other class attribute may be written from anywhere.
        changed = not _is_enum(files, cls_rel, cls) and (
            expr.attr in written or any(n == expr.attr or (n == "*" and t in (cls.name, "*")) for t, n in writes)
        )
        statement = _only_binding(_scope_nodes(cls.body), expr.attr)
        if changed or not isinstance(statement, ast.Name):
            return None
        assign = next((s for s in cls.body if any(n is statement for n in ast.walk(s))), None)
        if isinstance(assign, ast.Assign) and len(assign.targets) == 1:
            return _string_value(files, cls_rel, assign.value)
    return None


def _registrations(files: _Files, rel: str, facts: ModuleRouterFacts) -> Iterator[_Registration]:
    ctors = {id(ctor.node): (rel, ctor.node.lineno, ctor.kind, ctor.binding) for ctor in facts.ctors}
    for event in facts.events:
        if isinstance(event, RouteReg):
            receiver, path = event.base, event.path
        elif isinstance(event, IncludeCall):
            receiver, path = event.parent, None
        elif isinstance(event, MountCall):
            receiver, path = event.parent, event.path
        else:
            continue
        text = _string_value(files, rel, path, event.call.lineno) if isinstance(path, ast.expr) else None
        if text is not None and text[:1] not in ("", "/"):
            continue  # not an HTTP path: a session's mount("https://", ...), a Slack app's options(action_id)
        ctor = ctors.get(id(receiver[1])) if receiver[0] in ("router", "router_rebound") else None
        imported = (receiver[1], receiver[2]) if receiver[0] == "import" else None
        param = (receiver[1], receiver[2]) if receiver[0] == "param" else None
        yield _Registration(rel, event.call.lineno, ctor, imported, param)


def _sites(files: _Files) -> _Sites:
    found = _Sites([], [], [], set(), [])
    for rel in files.python:
        try:
            text = read_regular_file(files.root / rel, files.root)
        except OSError:
            continue
        if not any(word in text for word in _CTOR_WORDS) and not _REGISTERS.search(text):
            continue
        mod = files.module(rel)
        if mod is None:
            if _CALL.search(text):
                found.unreadable.append(rel)
            continue
        facts = router_bases.analyze(mod).facts
        found.registrations.extend(_registrations(files, rel, facts))
        for ctor in facts.ctors:
            if ctor.kind != "FastAPI":
                continue
            found.apps.append((rel, ctor.node.lineno))
            verdict = facts.module_end.get(ctor.binding) if ctor.binding else None
            if verdict is not None and verdict[0] in ("router", "router_rebound") and verdict[1] is ctor.node:
                found.candidates.append(_Candidate(rel, ctor.binding or ""))
            else:
                found.factories.update(_enclosing_functions(mod.tree, ctor.node.lineno))
    return found


def _module_file(files: _Files, dotted: str) -> str | None:
    """The one repository file the absolute module ``dotted`` can be, if there is exactly one."""
    path = dotted.replace(".", "/")
    ends = (f"{path}.py", f"{path}/__init__.py")
    found = [rel for rel in files.all if rel in ends or rel.endswith(tuple(f"/{end}" for end in ends))]
    return found[0] if len(found) == 1 else None


def _imported_from(files: _Files, rel: str, node: ast.ImportFrom) -> str | None:
    if not node.level:
        return _module_file(files, node.module or "")
    base = posixpath.dirname(rel)
    for _ in range(node.level - 1):
        base = posixpath.dirname(base)
    path = posixpath.join(base, *(node.module or "").split(".")) if node.module else base
    for candidate in (f"{path}.py", f"{path}/__init__.py"):
        if candidate in files.all:
            return candidate
    return None


def _bound_router(files: _Files, rel: str, name: str) -> set[tuple[str, str]]:
    """The routers (file, module-level name) that ``name`` in ``rel``'s module scope holds: its own binding,
    or the name it imports.
    """
    found = {(rel, name)}
    facts = files.facts(rel)
    for node in facts.tree.body if facts is not None else ():
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (alias.asname or alias.name) == name and (source := _imported_from(files, rel, node)) is not None:
                    found.add((source, alias.name))
    return found


def _include_reaches(files: _Files, include: OpenInclude) -> set[tuple[str, str]]:
    """The routers (file, module-level name) the unresolved include at ``include`` can be shown to include:
    a name of its own module scope, or, for ``x.attr``, a router a class binds to ``attr``.
    """
    facts = files.facts(include.file)
    nodes = ast.walk(facts.tree) if facts is not None else iter(())
    call = next(
        (
            node
            for node in nodes
            if isinstance(node, ast.Call)
            and node.lineno == include.line
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
        ),
        None,
    )
    child = router_bases.call_argument(call, 0, "router") if call is not None else None
    if isinstance(child, ast.Name):
        return _bound_router(files, include.file, child.id)
    if not isinstance(child, ast.Attribute):
        return set()
    reached: set[tuple[str, str]] = set()
    for rel in files.python:
        facts = files.facts(rel)
        if facts is None or child.attr not in facts.text:
            continue
        for cls in ast.walk(facts.tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            for stmt in cls.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and isinstance(stmt.value, ast.Name)
                    and any(isinstance(t, ast.Name) and t.id == child.attr for t in stmt.targets)
                ):
                    reached |= _bound_router(files, rel, stmt.value.id)
    return reached


def _stray(files: _Files, registrations: Sequence[_Registration], model: BackendModel) -> list[tuple[str, int]]:
    """The registrations ``model``'s app does not serve. One on an ``APIRouter`` is let pass when an include
    of a served router that the analysis could not resolve can be shown to include it (its own module names
    it, or a class binds it to the attribute the include reads): the analysis reports that router's routes
    unmounted, and the docs check makes a mention of them with the include's prefix ``not_checked``. A
    mention without the prefix is ``not_checked`` too, unless a live route holds its root: then a bare or
    wildcard mention that starts a live route passes as ``prefix``, and one with a method stays ``route not
    mounted``. The docs check reads any router mounted nowhere the same way when an unresolved include
    exists, which is the recall cost its changelog entry names.
    """
    served = {node.id for node in model.routers if node.served}
    # A served router or app by the name it is bound to and the file that binds it.
    served_files = {(node.id.rpartition(":")[2], node.file) for node in model.routers if node.served}
    ctors = _covered(model)
    sites = {(route.registered_file, route.registered_line) for route in model.routes}
    sites |= {(site.file, site.line) for site in model.registered if site.router in served}
    # A served router handed to a package function the analysis does not run with it: that function's
    # registrations on that parameter are the served router's.
    handed = {(h.file, h.qualname, h.param) for h in model.handed if h.router in served}
    reachable: set[tuple[str, str]] = set()
    for include in model.open_includes:
        if include.router in served:
            reachable |= _include_reaches(files, include)
    stray = []
    for reg in registrations:
        if (reg.rel, reg.line) in sites or (reg.ctor is not None and reg.ctor[:2] in ctors):
            continue
        if reg.param is not None and (reg.rel, *reg.param) in handed:
            continue
        if reg.imported is not None and (reg.imported[1], _module_file(files, reg.imported[0])) in served_files:
            continue
        router = None
        if reg.ctor is not None and reg.ctor[2] == "APIRouter" and reg.ctor[3] is not None:
            router = (reg.ctor[0], reg.ctor[3])
        elif reg.imported is not None and (source := _module_file(files, reg.imported[0])) is not None:
            router = (source, reg.imported[1])
        if router is not None and router in reachable:
            continue
        stray.append((reg.rel, reg.line))
    return sorted(set(stray))


def _factory_callers(files: _Files, factories: set[str]) -> Iterator[_Candidate]:
    """Module-level names bound to a call of one of ``factories`` (``app = create_app()``)."""
    if not factories:
        return
    pattern = re.compile(r"\b(?:" + "|".join(sorted(map(re.escape, factories))) + r")\s*\(")
    for rel in files.python:
        facts = files.facts(rel)
        if facts is None or not pattern.search(facts.text):
            continue
        for stmt in facts.tree.body:
            target, value = None, None
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target, value = stmt.targets[0], stmt.value
            elif isinstance(stmt, ast.AnnAssign):
                target, value = stmt.target, stmt.value
            if not isinstance(target, ast.Name) or not isinstance(value, ast.Call):
                continue
            func = value.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name in factories:
                yield _Candidate(rel, target.id)


def _parent(directory: str) -> str:
    return posixpath.dirname(directory)


def _upward(directory: str) -> Iterator[str]:
    """``directory`` and each directory above it, the repository root ("") last."""
    while True:
        yield directory
        if not directory:
            return
        directory = _parent(directory)


def _module_name(rel: str, root: str) -> str:
    under = rel[len(root) + 1 :] if root else rel
    return under.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _layouts(files: _Files, rel: str) -> tuple[list[tuple[str, str | None]], str | None]:
    """The ``(root, package)`` readings for an app in ``rel``, or none and why (section 5, step 2). An import
    of a name the standard library or the lock also provides says nothing about the import root.
    """
    directory = _parent(rel)
    top = directory.split("/")[0] if directory else ""
    installed = importable_elsewhere(files.root, files.all, directory)
    names: set[str] = set()
    for other in files.python:
        if not top or other.startswith(f"{top}/"):
            facts = files.facts(other)
            if facts is not None:
                names |= facts.imports
    names = {name for name in names if normalized_name(name.split(".")[0]) not in installed}
    supported = [root for root in _upward(directory) if any(files.has_module(root, name) for name in names)]
    layouts: list[tuple[str, str | None]] = [
        (root, None) if root == directory else (root, rel[len(root) + 1 if root else 0 :].split("/", maxsplit=1)[0])
        for root in supported
    ]
    siblings = [other for other in files.python if _parent(other) == directory]
    relative = any((facts := files.facts(other)) is not None and facts.relative for other in siblings)
    if f"{directory}/__init__.py" not in files.all and not relative:
        return layouts or [(directory, None)], None
    if not directory:
        return layouts, None if layouts else f"{rel} uses a relative import at the repository root"
    package_dir = directory
    while _parent(package_dir) and f"{_parent(package_dir)}/__init__.py" in files.all:
        package_dir = _parent(package_dir)
    root = _parent(package_dir)
    for other in files.python:
        if not other.startswith(f"{package_dir}/"):
            continue
        facts = files.facts(other)
        module = _module_name(other, root)
        is_package = other.endswith("/__init__.py")
        for node in facts.relative if facts is not None else ():
            if resolve_relative(module, is_package=is_package, level=node.level, target=node.module) is None:
                return layouts, f"{other}:{node.lineno}: a relative import climbs above the package {package_dir}/"
    package = (root, posixpath.basename(package_dir))
    return [*layouts, package] if package not in layouts else layouts, None


def _nearest(files: _Files, root: str, name: str) -> Iterator[str]:
    for directory in _upward(root):
        rel = posixpath.join(directory, name) if directory else name
        if rel in files.all:
            yield rel


def _capture_note() -> Item:
    return Item(
        "The analysis cannot read an app a factory or a library builds. To check its routes, "
        'set source = "capture" with a [backend.capture] table by hand.',
        after=f"See {docs_url('configuration.md#backendcapture')}",
    )


def _lock(files: _Files, root: str) -> tuple[str | None, Item | None]:
    """The nearest ``uv.lock`` at or above ``root`` when it locks one ``fastapi``; else None, and why."""
    rel = next(_nearest(files, root, "uv.lock"), None)
    if rel is None:
        return None, Item(f"No uv.lock at or above {root or '.'}/, so the config sets no lock.", after=_LOCK_AFTER)
    try:
        locked_versions(files.root / rel, ("fastapi",), files.root)
    except PinError:
        return None, Item(f"{rel} does not lock one fastapi version, so the config sets no lock.", after=_LOCK_AFTER)
    return rel, None


def _python_version_file(files: _Files, root: str) -> tuple[str, tuple[int, int]] | None:
    for rel in _nearest(files, root, ".python-version"):
        version = declared_python_version(files.root / rel, files.root)
        if version is not None:
            return rel, version
    return None


@dataclass(frozen=True)
class AppProblem:
    message: str
    no_routes: bool  # the app is a FastAPI app; only its routes are missing


def app_problem(model: BackendModel, app: str) -> AppProblem | None:
    """Why ``model`` shows no FastAPI app ``app`` with routes, or None when it does."""
    if (unresolved := next((p for p in model.diagnostics if p.kind == "unresolved_app"), None)) is not None:
        return AppProblem(unresolved.message, no_routes=False)
    node = next((n for n in model.routers if n.id == model.app_id), None)
    if node is None or node.kind != "FastAPI":
        return AppProblem(f"{app} is not a FastAPI app", no_routes=False)
    if not model.routes:
        return AppProblem("the analysis finds no route in it", no_routes=True)
    return None


def _namespace_dirs(model: BackendModel, root: str) -> tuple[str, ...]:
    found = set()
    for problem in (*model.diagnostics, *model.limitations):
        if problem.kind == "unresolved_include":
            for dotted in _NAMESPACE_INCLUDE.findall(problem.message):
                top = dotted.split(".")[0]
                found.add(f"{posixpath.join(root, top) if root else top}/")
    return tuple(sorted(found))


def _prove(files: _Files, config: BackendConfig, root: str, file: str) -> _Reading:
    try:
        model = build_backend_model(
            files.root / root,
            config.package,
            config.app,
            files.root,
            lock=config.lock,
            python_version_file=config.python_version_file,
            visible=files.all,
        )
    except Exception as exc:  # noqa: BLE001 - one reading's failure must not stop the detection
        return _Reading(config, None, file, f"the backend build failed ({type(exc).__name__}: {exc})")
    problem = app_problem(model, config.app)
    if problem is not None and not problem.no_routes:
        return _Reading(config, model, file, problem.message)
    if any(p.kind == "unresolved_include" and _ABOVE_PACKAGE in p.message for p in model.limitations):
        return _Reading(config, model, file, f"its modules import above the package ({_ABOVE_PACKAGE})")
    namespace = _namespace_dirs(model, root) if config.package is None else ()
    if problem is not None and not namespace:
        return _Reading(config, model, file, problem.message)
    return _Reading(config, model, file, namespace_dirs=namespace)


def _covered(model: BackendModel) -> set[tuple[str, int]]:
    """The ``FastAPI(...)``/``APIRouter(...)`` calls that built the app or a router or app it serves."""
    return {node.built_at for node in model.routers if node.served and node.built_at is not None}


def _app_site(reading: _Reading) -> tuple[str, int] | None:
    model = reading.model
    node = next((n for n in model.routers if n.id == model.app_id), None) if model is not None else None
    return node.built_at if node is not None else None


def _place_backend(config: Config, backend: BackendConfig) -> Config:
    return replace(config, backend=backend)


def _place_prefixes(config: Config, prefixes: tuple[str, ...]) -> Config:
    if config.docs is None:
        return config
    return replace(config, docs=replace(config.docs, route_prefixes=prefixes))


def describe(config: Config) -> str | None:
    backend = config.backend
    if backend is None:
        return None
    text = backend.app if backend.root == "." else f"{backend.app} in {backend.root}/"
    return f"{text} · routes from the captured route table" if backend.source == "capture" else text


def describe_prefixes(config: Config) -> str | None:
    if config.docs is None:
        return None
    return ", ".join(config.docs.route_prefixes) or None


def _sites_text(sites: Iterable[tuple[str, int]]) -> str:
    return ", ".join(f"{rel}:{line}" for rel, line in sorted(sites))


def _readings(
    files: _Files, candidates: Sequence[_Candidate]
) -> tuple[list[_Reading], list[str], tuple[str, Item] | None]:
    """Each candidate's readings, built; notes on candidates with none; the reason, and the ``uvx -p`` note,
    when a backend's ``.python-version`` names a Python newer than the one init runs on.
    """
    readings: dict[BackendConfig, _Reading] = {}
    notes: list[str] = []
    for candidate in candidates:
        layouts, why = _layouts(files, candidate.rel)
        if why is not None:
            notes.append(why)
        for root, package in layouts:
            version = _python_version_file(files, root)
            if version is not None and version[1] > sys.version_info[:2]:
                wanted = ".".join(map(str, version[1]))
                running = ".".join(map(str, sys.version_info[:2]))
                reason = f"{version[0]} names Python {wanted}, newer than the Python init runs on ({running})"
                advice = Item(
                    f"To detect the backend, run init with Python {wanted}:",
                    block=(f"uvx -p {wanted} stack-intel@latest init",),
                )
                return [], notes, (reason, advice)
            lock, lock_note = _lock(files, root)
            config = BackendConfig(
                root=root or ".",
                package=package,
                app=f"{_module_name(candidate.rel, root)}:{candidate.attribute}",
                lock=lock,
                python_version_file=version[0] if version is not None else None,
            )
            if config not in readings:
                readings[config] = replace(_prove(files, config, root, candidate.rel), lock_note=lock_note)
    return sorted(readings.values(), key=lambda r: (r.config.root, r.config.app)), notes, None


def _outermost(accepted: Sequence[_Reading]) -> list[_Reading]:
    """The accepted readings no other accepted app mounts."""
    covered = [(_app_site(r), _covered(r.model)) for r in accepted if r.model is not None]
    return [
        reading
        for reading in accepted
        if not any(site != _app_site(reading) and _app_site(reading) in cover for site, cover in covered)
    ]


def _mounted_into(files: _Files, attribute: str) -> str | None:
    """``file:line`` of a ``.mount(path, X)`` or ``Mount(path, app=X)`` call whose app is named ``attribute``:
    the app is served inside another application, which the analysis of this one does not see.
    """
    for rel in files.python:
        facts = files.facts(rel)
        if facts is None or "ount(" not in facts.text:
            continue
        for node in ast.walk(facts.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name not in ("mount", "Mount"):
                continue
            arg = router_bases.call_argument(node, 1, "app")
            named = arg.id if isinstance(arg, ast.Name) else arg.attr if isinstance(arg, ast.Attribute) else None
            if named == attribute:
                return f"{rel}:{node.lineno}"
    return None


def _at_or_above(directory: str, root: str) -> bool:
    return not directory or root == directory or root.startswith(f"{directory}/")


def _root_dir(config: BackendConfig) -> str:
    return "" if config.root == "." else config.root


def _runs(ref: RunRef, reading: _Reading, refs: Sequence[RunRef]) -> bool:
    """Whether ``ref`` names exactly this reading's module and app, resolved where it runs: from its
    directory, or from the ``src`` of a project its environment installs.
    """
    root = _root_dir(reading.config)
    module, _, attribute = reading.config.app.partition(":")
    if not ref.evidence or ref.attribute != attribute or (ref.anchor is None and ref.installed is None):
        return False
    if ref.kind == "fastapi-default":
        return any(
            other.kind == "project" and other.anchor == ref.anchor and _runs(other, reading, refs) for other in refs
        )
    if ref.path:
        return ref.spec == reading.file and _at_or_above(_parent(ref.file), root)
    if ref.spec != module:
        return False
    if ref.kind == "code":
        return not root or ref.file.startswith(f"{root}/")
    if ref.kind in ("project", "script"):
        return root in (ref.anchor, ref.installed)
    return ref.kind == "command" and root in (ref.anchor, ref.installed) and _at_or_above(_parent(ref.file), root)


def _names(ref: RunRef, reading: _Reading) -> bool:
    """Whether ``ref`` names this reading's app, wherever it runs from: its module or file, or for ``fastapi
    run`` with no path, the entrypoint or file it serves.
    """
    attribute = reading.config.app.partition(":")[2]
    if ref.kind == "fastapi-default":
        return ref.serves in (reading.config.app, f"{reading.file}:{attribute}")
    module = reading.config.app.partition(":")[0]
    return ref.attribute == attribute and (ref.spec == reading.file if ref.path else ref.spec == module)


def _only_file(files: _Files, ref: RunRef) -> str | None:
    """The one repository file ``ref``'s spec can name from any directory, if there is exactly one."""
    if ref.path:
        found = [rel for rel in files.all if rel == ref.spec or rel.endswith(f"/{ref.spec}")]
    else:
        path = ref.spec.replace(".", "/")
        ends = (f"{path}.py", f"{path}/__init__.py")
        found = [rel for rel in files.all if rel in ends or rel.endswith(tuple(f"/{end}" for end in ends))]
    return found[0] if len(found) == 1 else None


def _can_only_run(ref: RunRef, reading: _Reading, files: _Files) -> bool:
    """Whether ``ref`` is the server command of an image, a compose service or a README that gets this reading's
    file and names its module, which no other file of the repository can be.
    """
    return (
        ref.kind == "command"
        and ref.evidence
        and ref.may_hold(reading.file)
        and _names(ref, reading)
        and _only_file(files, ref) == reading.file
    )


def _contradicts(ref: RunRef, reading: _Reading, refs: Sequence[RunRef], files: _Files) -> bool:
    """Whether ``ref`` may run something other than this reading. Only a reference that runs it, a console
    script (a function to call, not an app to serve), ``uvicorn.run(app)`` in the app's own file, and a
    reference whose directory cannot be told but whose spec names its app and can name no other module of the
    repository do not.
    """
    _module, _, attribute = reading.config.app.partition(":")
    if ref.kind == "script" or _runs(ref, reading, refs) or _can_only_run(ref, reading, files):
        return False
    if ref.kind == "object":
        # An object a test builds and serves (a live-server fixture's stub) is not another app.
        return (ref.file, ref.attribute) != (reading.file, attribute) and not code_paths.is_test_path(ref.file)
    if ref.kind == "code" and ref.attribute == attribute and ref.anchor is not None:
        # Run as a script, its own directory is first on sys.path: uvicorn.run("app:app") in app.py.
        here = posixpath.join(ref.anchor, *ref.spec.split("."))
        if reading.file in (f"{here}.py", f"{here}/__init__.py"):
            return False
    # uvicorn.run("module:attribute") imports from sys.path, wherever it runs from, as does a command from an
    # unknown directory.
    if (ref.anchor is None or ref.kind == "code") and ref.spec and ref.attribute == attribute:
        return _only_file(files, ref) != reading.file
    return True


def _not_the_backend(survey: Survey, rel: str) -> str | None:
    """Why an app in ``rel`` is not taken for the repository's backend: it is an example, a script, a tool,
    a test or another repository's code.
    """
    if code_paths.is_test_path(rel):
        return "a test file"
    if any(rel.startswith(f"{path}/") for path in survey.files.submodules):
        return "in a submodule"
    for part in rel.split("/")[:-1]:
        if part.lower() in _AUXILIARY_DIRS:
            return f"under {part}/"
    return None


def _doc_disagreement(survey: Survey, config: BackendConfig, prefixes: tuple[str, ...]) -> str | None:
    """Why the docs in scope disagree with ``config``: a route they name that it does not serve. None when
    they name no route or none fails; a mention that only names the start of its routes (``/api/*``) agrees.
    """
    places = _missed_mentions(survey, config, prefixes)
    if isinstance(places, str):
        return places
    if not places:
        return None
    missing = [f"{text} ({', '.join(places[text])})" for text in sorted(places)]
    shown = ", ".join(missing[:5]) + (f" and {len(missing) - 5} more" if len(missing) > 5 else "")
    return f"the docs name routes it does not serve: {shown}"


def _missed_mentions(survey: Survey, config: BackendConfig, prefixes: tuple[str, ...]) -> dict[str, list[str]] | str:
    """The route mentions of the docs that fail under ``config``, each with its places; or why none was judged."""
    from stack_intel import doc_check
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.repo_shape import Proven, empty_config

    docs = next((r.finding.value for r in survey.rows if r.label == "docs" and isinstance(r.finding, Proven)), None)
    if docs is None:
        return {}
    with tempfile.TemporaryDirectory(prefix="stack-intel-init-") as scratch:
        path = Path(scratch) / "config.toml"
        docs = replace(docs, route_prefixes=prefixes)
        path.write_text(config_text.render(replace(empty_config(path), backend=config, docs=docs)), encoding="utf-8")
        checked = doc_check.evaluate(AnalysisRuntime(survey.root, ConfigFile.locate(survey.root, path), []))
    if isinstance(checked, doc_check.CannotRun):
        return "the docs check did not run with it"
    result = checked.result
    if not result.complete:
        return "the docs check is incomplete with it"
    places: dict[str, list[str]] = {}
    for found in result.findings:
        if found.kind == "route":
            places.setdefault(found.text, []).append(f"{found.file}:{found.line}")
    return places


def _applied_prefix(model: BackendModel) -> str | None:
    """The longest whole-segment prefix that the includes and router prefixes on the way to every live route
    give it, when the analysis knows each; None when a route is reached through a mount or the app itself.
    """
    nodes = {node.id: node for node in model.routers}
    edges: dict[tuple[str, str], list[str | object]] = {}
    for edge in model.edges:
        edges.setdefault((edge.parent, edge.child), []).append(edge.prefix)
    applied: list[str] = []
    for route in model.routes:
        prefix = ""
        for parent, child in zip(route.chain, route.chain[1:], strict=False):
            found = edges.get((parent, child), [])
            node = nodes.get(child)
            if len(found) != 1 or not isinstance(found[0], str) or node is None or not isinstance(node.prefix, str):
                return None
            prefix += found[0] + node.prefix
        if not prefix or not route.path.startswith(prefix):
            return None
        applied.append(prefix)
    if not applied:
        return None
    split = [prefix.split("/")[1:] for prefix in applied]
    shared: list[str] = []
    for parts in zip(*split, strict=False):
        if len(set(parts)) != 1 or not parts[0]:
            break
        shared.append(parts[0])
    return "/" + "/".join(shared) if shared else None


def _catch_all(model: BackendModel, prefix: str) -> str | None:
    """A route that, with ``prefix`` taken off, starts with a path parameter and so would match any path."""
    for route in model.routes:
        rest = route.path[len(prefix) :].lstrip("/")
        if rest.startswith("{"):
            return route.path
    return None


def _unproven(
    survey: Survey, files: _Files, reading: _Reading, refs: Sequence[RunRef], *, stray: bool
) -> tuple[str, tuple[str, ...]] | None:
    """Why the one accepted reading is still not proven, and the row lines that explain it; None when every
    check holds.
    """
    if (where := _not_the_backend(survey, reading.file)) is not None:
        return f"{reading.file} is {where}, which init does not take for the repository's backend", ()
    if stray:
        return "a route, include or mount registered on something this app does not serve", ()
    module = reading.config.app.partition(":")[0]
    if not any(_runs(ref, reading, refs) or _can_only_run(ref, reading, files) for ref in refs):
        root = reading.config.root
        through = next(
            (
                f"{ref.where} runs it, but not from {root}/: {ref.not_installed}"
                if ref.not_installed
                else f"{ref.where} runs it, but init cannot tell it runs from {root}/: {ref.unplaced}"
                for ref in refs
                if ref.evidence and (ref.not_installed or ref.unplaced) and _names(ref, reading)
            ),
            None,
        )
        looks_for = (
            "init looks for a uvicorn, gunicorn or fastapi run command (Dockerfile, Procfile, compose file, "
            "Makefile, justfile, package.json), uvicorn.run in the code, or a pyproject.toml entry or poe, "
            "pdm or hatch task, from the root or through the installed project."
        )
        return f"nothing in the repository runs {reading.config.app} from {root}/", (
            looks_for,
            *((through,) if through else ()),
        )
    # A server command or uvicorn.run that does not demonstrably run this app may run another one, seen or
    # not (a subclass of FastAPI, a library-built app, a Starlette app wrapping this one).
    for ref in refs:
        if _contradicts(ref, reading, refs, files):
            if ref.kind == "unreadable":
                return (
                    f"{ref.where} names a server but cannot be parsed, so what it runs is not shown to be this app",
                    (),
                )
            runs = ref.spec or "an app"
            if ref.kind == "object":
                runs = f"{ref.attribute} of {ref.file}"
            elif ref.spec and not ref.path:
                runs = f"{ref.spec}:{ref.attribute}"
            unknown = ref.anchor is None and bool(ref.spec or ref.unplaced)
            place = " from a directory init cannot tell" if unknown else ""
            if place and ref.unplaced:
                place += f" ({ref.unplaced})"
            if ref.not_installed and ref.spec == module:
                place += f" (not through an installed project: {ref.not_installed})"
            return f"{ref.where} runs {runs}{place}, which is not shown to be this app", ()
    disagreement = _docs_against(survey, reading)
    return (disagreement, ()) if disagreement is not None else None


def _docs_against(survey: Survey, reading: _Reading) -> str | None:
    return _doc_disagreement(survey, reading.config, _doc_prefixes(reading))


def _doc_prefixes(reading: _Reading) -> tuple[str, ...]:
    model = reading.model
    prefix = _applied_prefix(model) if model is not None else None
    usable = prefix is not None and model is not None and _catch_all(model, prefix) is None
    return (prefix,) if usable and prefix else ()


_ROUTE_DECORATOR = re.compile(
    r"""@(\w+)(?:\.\w+)*\.(get|post|put|patch|delete|head|options|route|api_route|websocket)\(\s*["']((?:/[^"'\n]*)?)["']"""
)
_ROUTER_PREFIX = re.compile(
    r"""^[ \t]*(\w+)[ \t]*(?::[^=\n]+)?=[ \t]*(?:\w+\.)*APIRouter\((?:[^()]|\([^()]*\))*?\bprefix\s*=\s*["']([^"'\n]*)["']""",
    re.MULTILINE,
)


def _route_shape(path: str) -> str:
    return re.sub(r"\{[^}]*\}|<[^>]*>", "{}", path).rstrip("/")


def _imported_near(files: _Files, rel: str, node: ast.ImportFrom) -> str | None:
    """``_imported_from``, but of the files an absolute import can name, the one nearest above ``rel``."""
    if not node.level and node.module:
        path = node.module.replace(".", "/")
        for base in _upward(posixpath.dirname(rel)):
            for end in (f"{path}.py", f"{path}/__init__.py"):
                if (candidate := posixpath.join(base, end)) in files.all:
                    return candidate
    return _imported_from(files, rel, node)


def _followed(files: _Files, routers: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """``routers``, and what each name stands for where its file imports it in turn."""
    todo = list(routers)
    while todo:
        rel, name = todo.pop()
        facts = files.facts(rel)
        for node in facts.tree.body if facts is not None else ():
            if not isinstance(node, ast.ImportFrom):
                continue
            for alias in node.names:
                if (alias.asname or alias.name) != name or (source := _imported_near(files, rel, node)) is None:
                    continue
                if (source, alias.name) not in routers:
                    routers.add((source, alias.name))
                    todo.append((source, alias.name))
    return routers


def _routers_named(
    files: _Files, rel: str, imports: Sequence[ast.Import | ast.ImportFrom], child: ast.expr
) -> set[tuple[str, str]]:
    """The routers (file, name) that ``child``, a name or a module's attribute, can stand for in ``rel``,
    given every import in it, a factory's own among them.
    """
    parts: list[str] = []
    while isinstance(child, ast.Attribute):
        parts.append(child.attr)
        child = child.value
    if not isinstance(child, ast.Name):
        return set()
    *module, name = (child.id, *reversed(parts))
    found = set() if module else {(rel, name)}
    for node in imports:
        for alias in node.names:
            source, bound = None, name
            if isinstance(node, ast.Import):
                if module and (alias.asname or alias.name) == ".".join(module):
                    source = _imported_near(files, rel, ast.ImportFrom(module=alias.name, names=[], level=0))
            elif (alias.asname or alias.name) == (module[0] if module else name):
                if module:
                    dotted = ".".join(filter(None, (node.module, alias.name, *module[1:])))
                    source = _imported_near(files, rel, ast.ImportFrom(module=dotted, names=[], level=node.level))
                else:
                    source, bound = _imported_near(files, rel, node), alias.name
            if source:
                found.add((source, bound))
    return _followed(files, found)


def _include_prefixes(files: _Files) -> dict[tuple[str, str], set[str]]:
    """The literal prefixes ``include_router`` calls give each router, by the (file, name) that may bind it."""
    found: dict[tuple[str, str], set[str]] = {}
    for rel in files.python:
        facts = files.facts(rel)
        if facts is None or "include_router" not in facts.text:
            continue
        nodes = list(ast.walk(facts.tree))
        imports = [node for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom))]
        for node in nodes:
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "include_router"):
                continue
            prefix = router_bases.call_argument(node, 1, "prefix")
            child = router_bases.call_argument(node, 0, "router")
            if isinstance(prefix, ast.Constant) and isinstance(prefix.value, str) and child is not None:
                for router in _routers_named(files, rel, imports, child):
                    found.setdefault(router, set()).add(prefix.value)
    return found


def _declared_elsewhere(files: _Files, model: BackendModel) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The routes, ``(verb, path)``, that decorators outside ``model``'s route files declare: what another app,
    an old copy or code the analysis cannot read serves. First as written, with the router's prefix where the
    same file gives one; second under each prefix an include gives that router. A path of parameters alone
    says nothing.
    """
    own = {route.file for route in (*model.routes, *model.unmounted_routes)}
    included = _include_prefixes(files)
    declared: set[tuple[str, str]] = set()
    prefixed: set[tuple[str, str]] = set()
    for rel in files.python:
        if rel in own:
            continue
        text, _problem = code_paths.read_python_source(files.root / rel, rel)
        prefixes = dict(_ROUTER_PREFIX.findall(text or ""))
        for name, verb, path in _ROUTE_DECORATOR.findall(text or ""):
            written = prefixes.get(name, "") + path
            for under, found in [("", declared), *((prefix, prefixed) for prefix in included.get((rel, name), ()))]:
                shape = _route_shape(under + written)
                if shape.replace("{}", "").strip("/"):
                    found.add((verb, shape))
    return declared, prefixed


def _also_declared(method: str, path: str, declared: set[tuple[str, str]]) -> bool:
    """Whether one of ``declared`` can be the route ``method path``: the path ends with the one written, since a
    router's prefix is not in its decorator. ``method``: "" for any.
    """
    method, path = method.lower().replace("ws", "websocket"), _route_shape(path)
    return any(
        path.endswith(written) and (method in ("", "any", verb) or verb in ("route", "api_route"))
        for verb, written in declared
    )


def _caveat(survey: Survey, files: _Files, chosen: _Reading, apps: Sequence[_Reading]) -> tuple[str, ...]:
    """What else could be the backend: the other apps, and what server commands run that is not shown to be
    ``chosen``, so a wrong pick shows.
    """
    said = []
    if rivals := [f"{r.config.app} in {r.config.root}/" for r in apps if r is not chosen]:
        said.append(f"Other FastAPI apps here: {', '.join(rivals)}")
    refs = _run_refs(survey)
    others: dict[str, str] = {}
    for ref in refs:
        if ref.kind not in ("command", "fastapi-default", "code", "project", "unreadable") or not ref.evidence:
            continue
        # A name alone does not tie a command to the pick: two folders may hold a main:app.
        only = _names(ref, chosen) and _only_file(files, ref) == chosen.file
        if only or _runs(ref, chosen, refs) or _can_only_run(ref, chosen, files):
            continue
        target = f"{ref.spec}:{ref.attribute}" if ref.attribute and not ref.path else ref.spec or "an app"
        others.setdefault(target, ref.where)
    if others:
        said.append("The repository also runs " + ", ".join(f"{t} ({where})" for t, where in others.items()))
    return tuple(said)


def _run_refs(survey: Survey) -> list[RunRef]:
    tracked = survey.files
    return run_refs(
        survey.root, tracked.files, tracked.submodules, tracked.uninitialized_submodules, frozenset(tracked.symlinks)
    )


def _docs_name_others(survey: Survey, reading: _Reading, declared: set[tuple[str, str]]) -> bool:
    """Whether the docs name a route ``reading`` lacks that other code declares: a sign it is the wrong app."""
    missed = _missed_mentions(survey, reading.config, _doc_prefixes(reading))
    return not isinstance(missed, str) and any(
        _also_declared(method, path, declared) for method, _, path in (text.rpartition(" ") for text in missed)
    )


def _readme_refs(survey: Survey) -> list[RunRef]:
    return readme_refs(survey.root, survey.files.files, survey.files.submodules)


def _starting(files: _Files, reading: _Reading, refs: Sequence[RunRef]) -> list[RunRef]:
    return [ref for ref in refs if _runs(ref, reading, refs) or _can_only_run(ref, reading, files)]


def _started(
    survey: Survey,
    files: _Files,
    apps: Sequence[_Reading],
    others: set[tuple[str, int]],
    registrations: Sequence[_Registration],
) -> tuple[_Reading, str] | None:
    """Of several apps, the one the repository starts, with where: by a server command, else by a README naming
    the only module of its name. Examples and demos are it only where every app is one, and only what speaks
    for them is passed over. None where anything else speaks for another app, or the frontend's calls favour one.
    """
    real = [r for r in apps if _not_the_backend(survey, r.file) is None] or list(apps)
    refs = _run_refs(survey)
    started = [(r, ref) for r in real for ref in _starting(files, r, refs)]
    readme = _readme_refs(survey)
    by_readme = not started
    if by_readme:
        started = [(r, ref) for r in real for ref in readme if _can_only_run(ref, r, files)]
    if len({id(r) for r, _ in started}) != 1:
        return None
    chosen, by = started[0]
    model = chosen.model
    attribute = chosen.config.app.partition(":")[2]
    if model is None or _mounted_into(files, attribute) is not None:
        return None
    rivals = [r for r in apps if r is not chosen]
    theirs = {rel for rel, _ in others} | {r.file for r in rivals}
    theirs.update(rel for r in rivals if r.model is not None for rel, _ in _covered(r.model))
    if any(rel not in theirs for rel, _ in _stray(files, registrations, model)):
        return None
    aside = {rel for rel in theirs if _not_the_backend(survey, rel) is not None}
    # A README alone does not choose over an app too bare to be a candidate.
    if by_readme and any(_not_the_backend(survey, rel) is None and rel != chosen.file for rel, _ in others):
        return None
    # A README also says what it is built with: `uvicorn` alone starts nothing.
    shown = [ref for ref in readme if ref.spec or ref.kind == "fastapi-default"]
    for ref in (*refs, *shown):
        if (
            # Not _not_the_backend: scripts/ is where the script that starts the backend lives.
            (ref.file.startswith(".github/") or not only_against(ref.file))
            and (only := _only_file(files, ref)) not in aside
            and not (only == chosen.file and ref.attribute == attribute)
            and _contradicts(ref, chosen, refs, files)
        ):
            return None
    if _calls_favour_another(survey, chosen, real):
        return None
    declared, prefixed = _declared_elsewhere(files, model)
    return None if _docs_name_others(survey, chosen, declared | prefixed) else (chosen, by.where)


def _calls_favour_another(survey: Survey, chosen: _Reading, apps: Sequence[_Reading]) -> bool:
    # shape_frontend imports this module.
    from stack_intel.shape_frontend import answered_calls

    models = [r.model for r in (chosen, *(r for r in apps if r is not chosen)) if r.model is not None]
    counted = answered_calls(survey, models)
    return counted is not None and max(counted[0]) > counted[0][0]


def _answering(
    survey: Survey, files: _Files, readings: Sequence[_Reading], *, alone: bool
) -> tuple[_Reading, str] | None:
    """The reading that answers most of the frontend's calls while no other answers a tenth as many, with the
    numbers; None where no reading stands out. ``[backend]`` exists to be matched against those calls. The calls
    alone would pick a mock or an old copy where the real app cannot be read, so the pick must also be named by
    a server command (with none in the repository, be its only app), and neither its routes nor the docs'
    may be declared by other code.
    """
    # shape_frontend imports this module.
    from stack_intel.shape_frontend import answered_calls

    built = [
        (reading, reading.model)
        for reading in readings
        if reading.model is not None and _not_the_backend(survey, reading.file) is None
    ]
    if not built or (counted := answered_calls(survey, [model for _, model in built])) is None:
        return None
    answered, calls = counted
    best = max(range(len(answered)), key=answered.__getitem__)
    most, rest = answered[best], answered[:best] + answered[best + 1 :]
    if most < _ANSWERED_FLOOR or 2 * most <= calls or any(10 * other > most for other in rest):
        return None
    chosen = built[best][0]
    commands = [ref for ref in _run_refs(survey) if ref.kind in ("command", "fastapi-default") and ref.evidence]
    if not (any(_names(ref, chosen) for ref in commands) if commands else alone):
        return None
    model = built[best][1]
    declared, prefixed = _declared_elsewhere(files, model)
    # Not the include prefixes: a gateway's /api/users ends with the /users a service behind it includes.
    copies = sum(_also_declared(route.method, route.path, declared) for route in model.routes)
    if copies > 1 and 10 * copies > len(model.routes):
        return None
    if _docs_name_others(survey, chosen, declared | prefixed):
        return None
    said = f"answers {most} of {calls} frontend calls"
    if rest:
        said += f", the others at most {max(rest)}" if any(rest) else ", the others none"
    return chosen, said


def _backend_finding(survey: Survey) -> tuple[Row[BackendConfig], _Reading | None]:
    # repo_shape lists this detector, so its row types are imported when the detector runs.
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    files = _Files(survey)
    found = _sites(files)
    sites, unreadable = found.apps, found.unreadable
    if not sites and not unreadable:
        return Row(LABEL, Absent(), _place_backend), None
    candidates = list(dict.fromkeys([*found.candidates, *_factory_callers(files, found.factories)]))
    readings, why_none, newer = _readings(files, candidates)
    notes = tuple(Item(why) for why in why_none)
    if newer is not None:
        reason, advice = newer
        return Row(LABEL, LeftOut(reason), _place_backend, notes=(*notes, advice)), None
    lines: list[str] = []
    lines.extend(f"{rel} creates a FastAPI app but cannot be read as Python" for rel in unreadable)
    lines.extend(
        f"{reading.config.app} under {reading.config.root}: {reading.why_not}"
        for reading in readings
        if reading.why_not is not None
    )
    top = _outermost([r for r in readings if r.accepted])
    blocked = [r for r in readings if r.namespace_dirs and r.why_not is None]
    shown = [*top, *blocked]
    covered = set().union(*(_covered(r.model) for r in shown if r.model is not None))
    others = set(sites) - covered
    if others:
        if not shown:
            lead = "FastAPI apps are created" if len(others) > 1 else "A FastAPI app is created"
        else:
            lead = "Other FastAPI apps are created" if len(others) > 1 else "Another FastAPI app is created"
        lines.append(f"{lead} at {_sites_text(others)}")
    single = top[0] if len(top) == 1 and not others and not unreadable and not blocked else None
    stray = _stray(files, found.registrations, single.model) if single is not None and single.model is not None else []
    if stray:
        shown_stray = _sites_text(stray[:10]) + (f" and {len(stray) - 10} more" if len(stray) > 10 else "")
        lines.append(f"Routes are registered outside this app at {shown_stray}")
    attribute = single.config.app.partition(":")[2] if single is not None else ""
    refs: list[RunRef] = []
    if blocked:
        dirs = sorted({d for r in blocked for d in r.namespace_dirs})
        reason = "; ".join(f"add __init__.py to {d}, then run init again" for d in dirs)
    elif not top:
        reason = "no FastAPI app the analysis can read"
        notes = (*notes, _capture_note())
    elif len(top) > 1:
        reason = f"{len(top)} FastAPI apps or import roots fit, and nothing shows which is the backend"
    elif others:
        reason = "another FastAPI app is created outside this app and the apps it mounts"
    elif unreadable:
        reason = "a file that creates a FastAPI app cannot be read as Python"
    elif (mounted := _mounted_into(files, attribute)) is not None:
        reason = f"{mounted} mounts it into another application, which the analysis cannot read"
        notes = (*notes, _capture_note())
    else:
        refs = _run_refs(survey)
        unproven = _unproven(survey, files, top[0], refs, stray=bool(stray))
        reason = unproven[0] if unproven is not None else None
        if unproven is not None:
            lines.extend(unproven[1])
    chosen = started = None
    if reason is not None:
        kept = survey.existing is not None and survey.existing.backend is not None
        alone = len(top) == 1 and not others and not unreadable
        several = len(top) > 1 or bool(others)
        if not (kept or blocked):
            chosen = _answering(survey, files, top, alone=alone)
            if chosen is None and several and top and not unreadable:
                started = _started(survey, files, top, others, found.registrations)
        if chosen is None and started is None:
            apps = {r.file for r in top} | {rel for rel, _ in others}
            if len(apps) > 1:
                lines.extend(app_mentions.named_at(survey.root, survey.files.files, apps))
            left_out = LeftOut(reason, tuple(r.config for r in shown))
            return Row(LABEL, left_out, _place_backend, notes=notes, lines=tuple(lines)), None
    by_choice = chosen or started
    proven = by_choice[0] if by_choice is not None else top[0]
    config = proven.config
    routes = len(proven.model.routes) if proven.model is not None else 0
    layout = f"package {config.package}" if config.package else "no package"
    proven_notes = (proven.lock_note,) if proven.lock_note is not None else ()
    described = f"{proven.file}, {layout} · {routes} route{'' if routes == 1 else 's'}"
    if by_choice is not None:
        said = chosen[1] if chosen is not None else f"run by {by_choice[1]}"
        sites_note = next((line for line in lines if " created at " in line), None)
        caveat = (*_caveat(survey, files, proven, top), *((sites_note,) if sites_note is not None else ()))
        by_calls = "the frontend's calls"
        row = Row(
            LABEL,
            Proven(config),
            _place_backend,
            (f"{described} · {said}",),
            proven_notes,
            lines=caveat,
            source=said,
            comment=(f"Chosen by {by_calls if chosen else by_choice[1]}.", *caveat) if caveat else (),
        )
        return row, proven
    running = sorted(
        _starting(files, proven, refs) or _starting(files, proven, _readme_refs(survey)),
        key=lambda ref: (ref.file, ref.lines[:1], ref.where),
    )
    evidence = list(dict.fromkeys(ref.where for ref in running))
    detail = (f"{described} · run by {', '.join(evidence)}",)
    source = f"run by {evidence[0]}"
    return Row(LABEL, Proven(config), _place_backend, detail, proven_notes, source=source), proven


def _lock_holds(survey: Survey, lock: str) -> bool:
    """Whether the kept ``lock`` locks one ``fastapi`` version, which is what the lock note is about."""
    try:
        locked_versions(survey.root / lock, ("fastapi",), survey.root)
    except PinError:
        return False
    return True


def detect_backend(survey: Survey) -> Iterable[Row[Any]]:
    """``[backend]``, and with it proven and ``[docs]`` proven, the ``route_prefixes`` the analysis applies to
    every route.
    """
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    row, proven = _backend_finding(survey)
    kept = survey.existing.backend if survey.existing is not None else None
    if kept is not None:
        # The kept [backend] names the app, so a left-out reading and its notes are moot. A lock note stays
        # unless the kept table sets a lock that holds; one that does not is the note, worded for a set lock.
        if isinstance(row.finding, LeftOut):
            row = replace(row, finding=Absent(), notes=(), lines=())
        elif kept.lock is not None:
            held = _lock_holds(survey, kept.lock)
            notes = () if held else (Item(f"{kept.lock} does not lock one fastapi version.", after=_LOCK_AFTER),)
            row = replace(row, notes=notes)
    yield row
    docs = next((r for r in survey.rows if r.label == "docs" and isinstance(r.finding, Proven)), None)
    if proven is None or proven.model is None or docs is None:
        return
    prefix = _applied_prefix(proven.model)
    if prefix is None:
        return
    if (route := _catch_all(proven.model, prefix)) is not None:
        reason = f"{route} would match any path a doc names under {prefix}"
        lines = (f'Add route_prefixes = ["{prefix}"] to [docs] by hand if that is right.',)
        yield Row(PREFIXES_LABEL, LeftOut(reason), _place_prefixes, lines=lines)
        return
    yield Row(PREFIXES_LABEL, Proven((prefix,)), _place_prefixes, ("every route is included under it",))


__all__ = ["LABEL", "PREFIXES_LABEL", "describe", "describe_prefixes", "detect_backend"]
