"""``[backend]`` detection: the FastAPI app ``init`` can prove, and the ``route_prefixes`` of ``[docs]`` it gives.

From file facts it proposes readings of the config: every module-level name holding an app (a ``FastAPI(...)``
call, or a call of the function that builds one), each with the import roots its repository's imports
support. The analyzer that will read the config confirms each: a reading is accepted when the backend build
resolves its app to a ``FastAPI`` with no ``unresolved_app``, and, without ``package``, when no include of a
router from a top-level directory without ``__init__.py`` is unresolved (that app would be written as proven
with part of its routes missing).

The table is proven only when exactly one app is accepted and every non-test ``FastAPI(...)`` call in the
repository built that app or an app it mounts. Anything else, a factory nothing binds at module level, a
second service, a mock server, an examples directory, leaves ``[backend]`` out with the accepted readings as
candidates and every other call listed.
"""

from __future__ import annotations

import ast
import posixpath
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from stack_intel import code_paths, router_bases
from stack_intel.backend_model import BackendModel, PyModule
from stack_intel.config import BackendConfig, Config
from stack_intel.problems import declared_python_version
from stack_intel.py_sources import NAMESPACE_REASON, resolve_relative
from stack_intel.router_graph import build_backend_model
from stack_intel.toolchain_pins import PinError, lock_packages, locked_versions, normalized_name

if TYPE_CHECKING:
    from stack_intel.repo_shape import Row, Survey

LABEL = "backend"
PREFIXES_LABEL = "route prefixes"
_CTOR_WORD = "FastAPI"
_CAPTURE_HINT = (
    'a factory or an app a library builds needs the captured route table: source = "capture" with a '
    "[backend.capture] table (docs/configuration.md), which init does not write"
)
_NAMESPACE_INCLUDE = re.compile(r"([\w.]+): " + re.escape(NAMESPACE_REASON))
_CALL = re.compile(rb"\bFastAPI\s*\(")
_STDLIB_NAMES = frozenset(map(normalized_name, (*sys.stdlib_module_names, *sys.builtin_module_names)))
_OWN_SOURCES = frozenset({"editable", "virtual"})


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


# ── Sites and candidates ─────────────────────────────────────────────────


def _enclosing_functions(tree: ast.Module, line: int) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.lineno <= line <= (node.end_lineno or node.lineno)
    }


def _sites(files: _Files) -> tuple[list[tuple[str, int]], list[_Candidate], set[str], list[str]]:
    """Every non-test ``FastAPI(...)`` call (file, line); the module-level names bound to one; the names of
    the functions that build one; the files that mention ``FastAPI`` but cannot be read as Python."""
    sites: list[tuple[str, int]] = []
    candidates: list[_Candidate] = []
    factories: set[str] = set()
    unreadable: list[str] = []
    for rel in files.python:
        try:
            text = (files.root / rel).read_bytes()
        except OSError:
            continue
        if _CTOR_WORD.encode() not in text:
            continue
        mod = files.module(rel)
        if mod is None:
            if _CALL.search(text):
                unreadable.append(rel)
            continue
        facts = router_bases.analyze(mod).facts
        for ctor in facts.ctors:
            if ctor.kind != "FastAPI":
                continue
            sites.append((rel, ctor.node.lineno))
            verdict = facts.module_end.get(ctor.binding) if ctor.binding else None
            if verdict is not None and verdict[0] in ("router", "router_rebound") and verdict[1] is ctor.node:
                candidates.append(_Candidate(rel, ctor.binding or ""))
            else:
                factories.update(_enclosing_functions(mod.tree, ctor.node.lineno))
    return sites, candidates, factories, unreadable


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


# ── Import roots ─────────────────────────────────────────────────────────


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


def _installed(files: _Files, directory: str) -> frozenset[str]:
    """The top-level names an import may get from elsewhere than the repository: the standard library and
    the packages the nearest ``uv.lock`` installs from an index (its own projects are the repository's)."""
    names = set(_STDLIB_NAMES)
    for rel in _nearest(files, directory, "uv.lock"):
        try:
            packages = lock_packages((files.root / rel).read_bytes(), rel)
        except OSError, PinError:
            continue
        names.update(
            name
            for name, entries in packages.items()
            if not any(isinstance(e.get("source"), dict) and e["source"].keys() & _OWN_SOURCES for e in entries)
        )
        break
    return frozenset(names)


def _layouts(files: _Files, rel: str) -> tuple[list[tuple[str, str | None]], str | None]:
    """The ``(root, package)`` readings for an app in ``rel``, or none and why (section 5, step 2). An import
    of a name the standard library or the lock also provides says nothing about the import root."""
    directory = _parent(rel)
    top = directory.split("/")[0] if directory else ""
    installed = _installed(files, directory)
    names: set[str] = set()
    for other in files.python:
        if not top or other.startswith(f"{top}/"):
            facts = files.facts(other)
            if facts is not None:
                names |= facts.imports
    names = {name for name in names if normalized_name(name.split(".")[0]) not in installed}
    supported = [root for root in _upward(directory) if any(files.has_module(root, name) for name in names)]
    if supported:
        return [
            (root, None) if root == directory else (root, rel[len(root) + 1 if root else 0 :].split("/")[0])
            for root in supported
        ], None
    siblings = [other for other in files.python if _parent(other) == directory]
    relative = any((facts := files.facts(other)) is not None and facts.relative for other in siblings)
    if f"{directory}/__init__.py" not in files.all and not relative:
        return [(directory, None)], None
    if not directory:
        return [], f"{rel} uses a relative import at the repository root"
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
            if resolve_relative(module, is_package, node.level, node.module) is None:
                return [], f"{other}:{node.lineno}: a relative import climbs above the package {package_dir}/"
    return [(root, posixpath.basename(package_dir))], None


def _nearest(files: _Files, root: str, name: str) -> Iterator[str]:
    for directory in _upward(root):
        rel = posixpath.join(directory, name) if directory else name
        if rel in files.all:
            yield rel


def _lock(files: _Files, root: str) -> str | None:
    for rel in _nearest(files, root, "uv.lock"):
        try:
            locked_versions(files.root / rel, ("fastapi",), files.root)
        except PinError:
            continue
        return rel
    return None


def _python_version_file(files: _Files, root: str) -> tuple[str, tuple[int, int]] | None:
    for rel in _nearest(files, root, ".python-version"):
        version = declared_python_version(files.root / rel, files.root)
        if version is not None:
            return rel, version
    return None


# ── Proof ────────────────────────────────────────────────────────────────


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
    unresolved = next((p for p in model.diagnostics if p.kind == "unresolved_app"), None)
    if unresolved is not None:
        return _Reading(config, model, file, unresolved.message)
    app = next((node for node in model.routers if node.id == model.app_id), None)
    if app is None or app.kind != "FastAPI":
        return _Reading(config, model, file, f"{config.app} is not a FastAPI app")
    namespace = _namespace_dirs(model, root) if config.package is None else ()
    return _Reading(config, model, file, namespace_dirs=namespace)


def _covered(model: BackendModel) -> set[tuple[str, int]]:
    """The ``FastAPI(...)``/``APIRouter(...)`` calls that built the app or a router or app it serves."""
    return {node.built_at for node in model.routers if node.served and node.built_at is not None}


def _app_site(reading: _Reading) -> tuple[str, int] | None:
    model = reading.model
    node = next((n for n in model.routers if n.id == model.app_id), None) if model is not None else None
    return node.built_at if node is not None else None


# ── The rows ─────────────────────────────────────────────────────────────


def _place_backend(config: Config, backend: BackendConfig) -> Config:
    return replace(config, backend=backend)


def _place_prefixes(config: Config, prefixes: tuple[str, ...]) -> Config:
    if config.docs is None:
        return config
    return replace(config, docs=replace(config.docs, route_prefixes=prefixes))


def _sites_text(sites: Iterable[tuple[str, int]]) -> str:
    return ", ".join(f"{rel}:{line}" for rel, line in sorted(sites))


def _readings(files: _Files, candidates: Sequence[_Candidate]) -> tuple[list[_Reading], list[str], str | None]:
    """Each candidate's readings, built; notes on candidates with none; the ``uvx -p`` advice when a
    backend's ``.python-version`` names a Python newer than this one."""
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
                advice = f"{version[0]} names Python {wanted}, newer than this one ({running}); "
                return [], notes, f"{advice}run: uvx -p {wanted} stack-intel@latest init"
            config = BackendConfig(
                root=root or ".",
                package=package,
                app=f"{_module_name(candidate.rel, root)}:{candidate.attribute}",
                lock=_lock(files, root),
                python_version_file=version[0] if version is not None else None,
            )
            if config not in readings:
                readings[config] = _prove(files, config, root, candidate.rel)
    return sorted(readings.values(), key=lambda r: (r.config.root, r.config.app)), notes, None


def _outermost(accepted: Sequence[_Reading]) -> list[_Reading]:
    """The accepted readings no other accepted app mounts."""
    covered = [(_app_site(r), _covered(r.model)) for r in accepted if r.model is not None]
    return [
        reading
        for reading in accepted
        if not any(site != _app_site(reading) and _app_site(reading) in cover for site, cover in covered)
    ]


def _route_prefix(model: BackendModel) -> str | None:
    """The longest whole-segment prefix every live route shares, when there are two routes or more."""
    paths = {route.path for route in model.routes}
    if len(paths) < 2:
        return None
    split = [path.split("/")[1:] for path in paths]
    shared: list[str] = []
    for parts in zip(*split, strict=False):
        if len(set(parts)) != 1 or not parts[0] or "{" in parts[0] or "<" in parts[0]:
            break
        shared.append(parts[0])
    if not shared or all(len(parts) == len(shared) for parts in split):
        return None
    return "/" + "/".join(shared)


def _backend_finding(survey: Survey) -> tuple[Row[BackendConfig], _Reading | None]:
    # repo_shape lists this detector, so its row types are imported when the detector runs.
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    files = _Files(survey)
    sites, candidates, factories, unreadable = _sites(files)
    if not sites and not unreadable:
        return Row(LABEL, Absent(), _place_backend), None
    candidates = list(dict.fromkeys([*candidates, *_factory_callers(files, factories)]))
    readings, notes, newer = _readings(files, candidates)
    if newer is not None:
        return Row(LABEL, LeftOut(newer), _place_backend, notes=tuple(notes)), None
    for rel in unreadable:
        notes.append(f"{rel} calls FastAPI( but cannot be read as Python")
    for reading in readings:
        if reading.why_not is not None:
            notes.append(f"{reading.config.app} under {reading.config.root}: {reading.why_not}")
    top = _outermost([r for r in readings if r.accepted])
    blocked = [r for r in readings if r.namespace_dirs and r.why_not is None]
    shown = [*top, *blocked]
    others = set(sites) - set().union(*(_covered(r.model) for r in shown if r.model is not None))
    if others:
        where = "at" if not shown else f"outside {'these apps' if len(shown) > 1 else 'this app'}:"
        notes.append(f"FastAPI( {where} {_sites_text(others)}")
    if blocked:
        dirs = sorted({d for r in blocked for d in r.namespace_dirs})
        reason = "; ".join(f"add __init__.py to {d}, then run init again" for d in dirs)
    elif not top:
        reason = f"no app the analysis resolves: {_CAPTURE_HINT}"
    elif len(top) > 1:
        reason = f"{len(top)} apps or import roots fit; pick one"
    elif others:
        reason = "a FastAPI( call that is not this app or an app it mounts"
    elif unreadable:
        reason = "a file that calls FastAPI( cannot be read as Python"
    else:
        reason = None
    if reason is not None:
        return Row(LABEL, LeftOut(reason, tuple(r.config for r in shown)), _place_backend, notes=tuple(notes)), None
    proven = top[0]
    config = proven.config
    routes = len(proven.model.routes) if proven.model is not None else 0
    layout = f"package {config.package}" if config.package else "no package"
    detail = f"{config.app} in {config.root} ({proven.file}, {layout}) · {routes} route{'' if routes == 1 else 's'}"
    proven_notes: list[str] = []
    if config.lock is None:
        proven_notes.append(
            f"no uv.lock at or above {config.root} locks fastapi; the include model is unknown without lock"
        )
    return Row(LABEL, Proven(config), _place_backend, detail, tuple(proven_notes)), proven


def detect_backend(survey: Survey) -> Iterable[Row[Any]]:
    """``[backend]``, and with it proven and ``[docs]`` proven, the ``route_prefixes`` its routes share."""
    from stack_intel.repo_shape import Proven, Row

    row, proven = _backend_finding(survey)
    yield row
    docs = next((r for r in survey.rows if r.label == "docs" and isinstance(r.finding, Proven)), None)
    if proven is None or proven.model is None or docs is None:
        return
    prefix = _route_prefix(proven.model)
    if prefix is not None:
        yield Row(PREFIXES_LABEL, Proven((prefix,)), _place_prefixes, f"{prefix} (every route starts with it)")


__all__ = ["LABEL", "PREFIXES_LABEL", "detect_backend"]
