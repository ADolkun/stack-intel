"""``[backend]`` detection: the FastAPI app ``init`` can prove, and the ``route_prefixes`` of ``[docs]`` it gives.

From file facts it proposes readings of the config: every module-level name holding an app (a ``FastAPI(...)``
call, or a call of the function that builds one), each with the import roots its repository's imports
support. The analyzer that will read the config confirms each: a reading is accepted when the backend build
resolves its app to a ``FastAPI`` with no ``unresolved_app``, and, without ``package``, when no include of a
router from a top-level directory without ``__init__.py`` is unresolved (that app would be written as proven
with part of its routes missing).

A reading with no routes, or whose own modules import above its package, is not accepted either.

The table is proven only when exactly one app is accepted, every non-test ``FastAPI(...)`` call in the
repository built that app or an app it serves, nothing mounts the app into another application, and a file
outside examples, docs, benchmarks, vendored code and submodules runs it by name (a ``uvicorn``,
``gunicorn``, ``hypercorn``, ``granian`` or ``fastapi run`` command, ``uvicorn.run``, or the
``[tool.fastapi] entrypoint`` of a ``pyproject.toml``). Anything else, a
factory nothing binds at module level, a second service, a mock server, an app nothing runs, leaves
``[backend]`` out with the accepted readings as candidates and every other call listed.
"""

from __future__ import annotations

import ast
import posixpath
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from stack_intel import code_paths, router_bases
from stack_intel.backend_model import BackendModel, PyModule
from stack_intel.config import BackendConfig, Config
from stack_intel.doc_rules import is_markdown
from stack_intel.file_reads import read_regular_file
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
_ABOVE_PACKAGE = "relative import above the package"
# Where a command naming the app is an example, not how the repository runs it.
_NOT_RUN_DIRS = frozenset({"examples", "example", "docs", "doc", "benchmarks", "benchmark", "vendor", "third_party"})
_RUN_FILE_NAMES = frozenset({"procfile", "makefile", "justfile", "taskfile", "dockerfile", "containerfile"})
_RUN_SUFFIXES = (".py", ".sh", ".bash", ".toml", ".yml", ".yaml", ".json", ".ini", ".cfg", ".conf", ".mk", ".env")
_SERVER = re.compile(r"\b(?:uvicorn|gunicorn|hypercorn|granian|daphne)\b")
_APP_SPEC = re.compile(r"(?<![\w./-])([A-Za-z_][\w.]*):([A-Za-z_]\w*)\b(?!\()")
_FASTAPI_CLI = re.compile(r"\bfastapi\W+(?:run|dev)\b(?P<rest>.*)")
_CLI_PATH = re.compile(r"(?<![\w./-])([\w./-]+\.py)\b")
_CLI_APP = re.compile(r"--app[ =]+([A-Za-z_]\w*)")
_UVICORN_RUN = re.compile(r"\buvicorn\.run\(\s*(?:app\s*=\s*)?(?:([A-Za-z_]\w*)\s*[,)]|[\"']([\w.]+):(\w+)[\"'])")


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
    lock_note: str | None = None  # why ``lock`` is left out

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
            text = read_regular_file(files.root / rel, files.root)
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
            packages = lock_packages(read_regular_file(files.root / rel, files.root), rel)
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
    layouts: list[tuple[str, str | None]] = [
        (root, None) if root == directory else (root, rel[len(root) + 1 if root else 0 :].split("/")[0])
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
            if resolve_relative(module, is_package, node.level, node.module) is None:
                return layouts, f"{other}:{node.lineno}: a relative import climbs above the package {package_dir}/"
    package = (root, posixpath.basename(package_dir))
    return [*layouts, package] if package not in layouts else layouts, None


def _nearest(files: _Files, root: str, name: str) -> Iterator[str]:
    for directory in _upward(root):
        rel = posixpath.join(directory, name) if directory else name
        if rel in files.all:
            yield rel


def _lock(files: _Files, root: str) -> tuple[str | None, str | None]:
    """The nearest ``uv.lock`` at or above ``root`` when it locks one ``fastapi``; else None, and why."""
    rel = next(_nearest(files, root, "uv.lock"), None)
    if rel is None:
        return None, f"no uv.lock at or above {root or '.'}; the include model is unknown without lock"
    try:
        locked_versions(files.root / rel, ("fastapi",), files.root)
    except PinError:
        return None, f"{rel} does not lock one fastapi version; lock left out, so the include model is unknown"
    return rel, None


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
    if any(p.kind == "unresolved_include" and _ABOVE_PACKAGE in p.message for p in model.limitations):
        return _Reading(config, model, file, f"its modules import above the package ({_ABOVE_PACKAGE})")
    namespace = _namespace_dirs(model, root) if config.package is None else ()
    if not model.routes and not namespace:
        return _Reading(config, model, file, "the analysis finds no route in it")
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


# ── What runs the app ────────────────────────────────────────────────────


def _mounted_into(files: _Files, attribute: str) -> str | None:
    """``file:line`` of a ``.mount(path, X)`` or ``Mount(path, app=X)`` call whose app is named ``attribute``:
    the app is served inside another application, which the analysis of this one does not see."""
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


def _run_files(survey: Survey) -> Iterator[str]:
    """The git-visible files that may say how the repository runs its app."""
    submodules = tuple(f"{path}/" for path in survey.files.submodules)
    for rel in sorted(survey.files.files):
        parts = rel.split("/")
        if any(part.lower() in _NOT_RUN_DIRS for part in parts[:-1]) or rel.startswith(submodules):
            continue
        if code_paths.is_test_path(rel) or is_markdown(rel):
            continue
        name = parts[-1].lower()
        if name.split(".")[0] in _RUN_FILE_NAMES or name.endswith(_RUN_SUFFIXES) or "compose" in name:
            yield rel


def _module_stem(rel: str) -> str:
    return rel.removesuffix(".py").removesuffix("/__init__")


def _names_file(files: _Files, spec: str, file: str, where: str) -> bool:
    """Whether ``spec``, a dotted module (``app.main``) or a path (``app/main.py``) written in ``where``,
    is the module of ``file``: its path ends with ``spec``'s, and no other module under ``where``'s
    directory does."""
    tail = spec.removesuffix(".py").removeprefix("./") if spec.endswith(".py") else spec.replace(".", "/")
    matches = [rel for rel in files.python if (stem := _module_stem(rel)) == tail or stem.endswith(f"/{tail}")]
    if file not in matches:
        return False
    if len(matches) == 1:
        return True
    base = _parent(where)
    return bool(base) and file.startswith(f"{base}/") and sum(m.startswith(f"{base}/") for m in matches) == 1


def _fastapi_entrypoint(text: str, files: _Files, file: str, attribute: str, where: str) -> bool:
    """Whether a ``pyproject.toml``'s ``[tool.fastapi] entrypoint``, which ``fastapi run`` serves, names it."""
    try:
        tool = tomllib.loads(text).get("tool")
    except tomllib.TOMLDecodeError:
        return False
    fastapi = tool.get("fastapi") if isinstance(tool, dict) else None
    entry = fastapi.get("entrypoint") if isinstance(fastapi, dict) else None
    if not isinstance(entry, str):
        return False
    spec, _, attr = entry.partition(":")
    return attr == attribute and _names_file(files, spec, file, where)


def _run_evidence(survey: Survey, files: _Files, file: str, attribute: str) -> str | None:
    """``file:line`` of a command or ``uvicorn.run`` that runs ``attribute`` of the module in ``file``."""
    for rel in _run_files(survey):
        try:
            text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", "replace")
        except OSError:
            continue
        if attribute not in text and "fastapi" not in text:
            continue
        if posixpath.basename(rel) == "pyproject.toml" and _fastapi_entrypoint(text, files, file, attribute, rel):
            return f"{rel} [tool.fastapi] entrypoint"
        for number, line in enumerate(text.splitlines(), 1):
            found = False
            if _SERVER.search(line):
                found = any(
                    attr == attribute and _names_file(files, spec, file, rel) for spec, attr in _APP_SPEC.findall(line)
                )
            if not found and (cli := _FASTAPI_CLI.search(line)):
                named = _CLI_APP.search(cli["rest"])
                if (named[1] if named else "app") == attribute:
                    found = any(_names_file(files, path, file, rel) for path in _CLI_PATH.findall(cli["rest"]))
            if not found and rel.endswith(".py") and (run := _UVICORN_RUN.search(line)):
                found = (run[1] == attribute and rel == file) or (
                    run[3] == attribute and _names_file(files, run[2], file, rel)
                )
            if found:
                return f"{rel}:{number}"
    return None


# ── Route prefixes ───────────────────────────────────────────────────────


def _applied_prefix(model: BackendModel) -> str | None:
    """The longest whole-segment prefix that the includes and router prefixes on the way to every live route
    give it, when the analysis knows each; None when a route is reached through a mount or the app itself."""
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


# ── The rows ─────────────────────────────────────────────────────────────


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
    attribute = top[0].config.app.partition(":")[2] if len(top) == 1 else ""
    mounted = _mounted_into(files, attribute) if attribute else None
    evidence = _run_evidence(survey, files, top[0].file, attribute) if attribute and not mounted else None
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
    elif mounted is not None:
        reason = f"{mounted} mounts it into another application: {_CAPTURE_HINT}"
    elif evidence is None:
        reason = (
            f"nothing in the repository runs {top[0].config.app} by name (a uvicorn, gunicorn or fastapi run "
            "command, or uvicorn.run, outside examples, docs, benchmarks and vendored code)"
        )
    else:
        reason = None
    if reason is not None:
        return Row(LABEL, LeftOut(reason, tuple(r.config for r in shown)), _place_backend, notes=tuple(notes)), None
    proven = top[0]
    config = proven.config
    routes = len(proven.model.routes) if proven.model is not None else 0
    layout = f"package {config.package}" if config.package else "no package"
    detail = (
        f"{config.app} in {config.root} ({proven.file}, {layout}) · {routes} route{'' if routes == 1 else 's'}"
        f" · run by {evidence}"
    )
    proven_notes = (proven.lock_note,) if proven.lock_note is not None else ()
    return Row(LABEL, Proven(config), _place_backend, detail, proven_notes), proven


def detect_backend(survey: Survey) -> Iterable[Row[Any]]:
    """``[backend]``, and with it proven and ``[docs]`` proven, the ``route_prefixes`` the analysis applies to
    every route."""
    from stack_intel.repo_shape import LeftOut, Proven, Row

    row, proven = _backend_finding(survey)
    yield row
    docs = next((r for r in survey.rows if r.label == "docs" and isinstance(r.finding, Proven)), None)
    if proven is None or proven.model is None or docs is None:
        return
    prefix = _applied_prefix(proven.model)
    if prefix is None:
        return
    if (route := _catch_all(proven.model, prefix)) is not None:
        reason = (
            f'route_prefixes = ["{prefix}"] would let {route} match any path a doc names; '
            "add it to [docs] by hand if that is right"
        )
        yield Row(PREFIXES_LABEL, LeftOut(reason), _place_prefixes)
        return
    yield Row(PREFIXES_LABEL, Proven((prefix,)), _place_prefixes, f"{prefix} (every route is included under it)")


__all__ = ["LABEL", "PREFIXES_LABEL", "detect_backend"]
