"""Analysis runtime for the MCP server: cache ownership, freshness and failures.

Owns every analysis cache: the backend model, the DI and routes results, the
frontend routes scan, the per-file TypeScript facts cache, the symbol index, the
registries answer and the docs check's per-file Markdown and code-word caches. Each cache is keyed by a
fingerprint of exactly the files it reads, so results refresh themselves after
any edit (racy-clean stamps are never trusted). Nothing here formats a response:
the tools in `server` read results from an `AnalysisRuntime` and hand them to
`presenters`.

The consumer's config is read again on every call and joins every fingerprint
by its content digest, so a config edit changes the next answer without a
restart. Every walk is limited to the git-visible files (`repo_files`), listed
once per call and shared by the fingerprints and the analyzers, so both agree
on which files exist and ignored build output is never read.

The analyzers are injected (`Analyzers`), so tests run the runtime against
fakes; `Analyzers.real()` binds this package's own modules.
"""

from __future__ import annotations

import contextvars
import dataclasses
import hashlib
import json
import posixpath
import re
import stat
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from stack_intel import (
    code_paths,
    doc_rules,
    fact_store,
    git_history,
    library_view,
    loaded_code,
    nav,
    problems,
    provision,
    repo_files,
    route_strings,
    timings,
    ts_bridge,
)
from stack_intel import include_model as include_models
from stack_intel.cargo_manifest import CargoProject
from stack_intel.code_paths import GIT_CREATIONFLAGS as _GIT_CREATIONFLAGS
from stack_intel.code_paths import GIT_ERRORS as _GIT_ERRORS
from stack_intel.code_paths import FileStamp, SourceFile, git_environment
from stack_intel.config import (
    AgentsConfig,
    BackendConfig,
    Config,
    ConfigError,
    ConfigFile,
    FrontendConfig,
    NotConfigured,
    PagesConfig,
)
from stack_intel.file_reads import RefusedFile, read_regular_file
from stack_intel.go_modules import GoProject
from stack_intel.repo_files import ProbeLog, RepoFiles, RepoFilesError, one_listing
from stack_intel.route_judgement import other_apps
from stack_intel.ts_bridge import Toolchain, ToolchainProblem, ToolchainUnavailable

if TYPE_CHECKING:
    from typing import TypedDict, Unpack

    from stack_intel.agent_files import AgentReport
    from stack_intel.app_routes import CapturedApp
    from stack_intel.backend_model import BackendModel
    from stack_intel.doc_refs import DocIndex, Loaded
    from stack_intel.doc_report import DocReport
    from stack_intel.doc_resolvers import Draft
    from stack_intel.doc_rules import DocRefsConfig
    from stack_intel.jsx_usage import JsxUsage
    from stack_intel.protocol_match import ClassRec
    from stack_intel.queries import ProtocolFound
    from stack_intel.registries import Answer
    from stack_intel.route_map import FrontendScan, FrontendUnavailable
    from stack_intel.router_graph import BackendBuilder
    from stack_intel.symbol_resolve import SymbolIndex, SymbolLayout, SymbolResult
    from stack_intel.ts_facts import FactsCache

    class _JsxOptions(TypedDict, closed=True):
        facts: FactsCache
        repo_root: Path
        frontend_root: str
        include_self_close: bool
        include_tests: bool
        problems: list[problems.Problem]
        visible: AbstractSet[str]


PACKAGE_DIR = loaded_code.PACKAGE_DIR

# The requirements file a repository pins this package in. It holds nothing
# else, so any change to it after the server started is a bump: the client
# should restart the server.
REQUIREMENTS_REL = ".stack-intel/requirements.txt"
LOCK_NAME = "uv.lock"

ANALYZERS = ("di_map", "route_map")
# The symbol index's problems for a Python file it did not parse: `symbol_refs` reads such a file's words.
_NOT_PARSED = frozenset({"parse_failed", "oversized_code_file"})
# The config tables each analyzer reads; without them it is `not_configured`.
ANALYZER_TABLES: Mapping[str, tuple[str, ...]] = {"di_map": ("backend",), "route_map": ("backend", "frontend")}

# Analyzer steps, named in `AnalysisFailed` messages so a failure says which step broke.
STEP_READ_CONFIG = "read config"
STEP_LIST_REPO_FILES = "list repository files"
STEP_WALK_BACKEND = "walk backend sources"
STEP_BUILD_GRAPH = "build router graph"
STEP_RESOLVE_DEPS = "resolve dependencies"
STEP_WALK_FRONTEND = "walk frontend sources"
STEP_FACTS_HELPER = "run typescript helper (facts mode)"
STEP_ROUTES_HELPER = "run typescript helper (routes mode)"
STEP_MATCH_ROUTES = "match routes"
STEP_SEARCH_ROUTE_STRINGS = "search route strings"
STEP_RESOLVE_SYMBOL = "resolve symbol"
STEP_MATCH_PROTOCOLS = "match protocols"
STEP_RESOLVE_REGISTRIES = "resolve registries"
STEP_NAVIGATE = "ask the navigation engine"
STEP_READ_DOC_CONFIG = "read docs config"
STEP_INDEX_DOC_SYMBOLS = "index symbols"
STEP_RESOLVE_DOC_REFS = "resolve doc references"
STEP_CHECK_AGENT_FILES = "check agent files"

# Resolving a caller-supplied root: OSError (a symlink loop, a permission
# error) or ValueError (an embedded NUL byte).
_RESOLVE_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError)

# Codes for `FrontendProblem.code` that the toolchain probe does not produce.
HELPER_FAILED = "helper_failed"
FRONTEND_NOT_FOUND = "frontend_not_found"
HELPER_FAILED_FIX = ts_bridge.HELPER_FIX
# Helper modes (`ts_bridge.HelperMode`): facts serves JSX usage and frontend
# symbols, routes serves route matching.
FACTS_MODE = "facts"
ROUTES_MODE = "routes"


class AnalysisFailed(RuntimeError):
    """An analyzer raised; the message names the analyzer, the step, the repo root
    and the missing path when there is one.
    """

    def __init__(self, analyzer: str, step: str, message: str, missing: str | None = None) -> None:
        super().__init__(message)
        self.analyzer = analyzer
        self.step = step
        self.message = message
        self.missing = missing

    @classmethod
    def from_exception(cls, analyzer: str, step: str, exc: BaseException, repo_root: Path) -> AnalysisFailed:
        detail = exc.detail if isinstance(exc, ts_bridge.HelperError) else str(exc)
        missing = None
        filename = getattr(exc, "filename", None)
        if isinstance(exc, FileNotFoundError) and filename:
            missing = code_paths.rel_posix(Path(str(filename)), repo_root)
        return cls.build(analyzer, step, f"{type(exc).__name__}: {detail}", repo_root, missing)

    @classmethod
    def build(cls, analyzer: str, step: str, detail: str, repo_root: Path, missing: str | None) -> AnalysisFailed:
        message = f"{analyzer} failed at step '{step}': {detail}\n  repo root: {repo_root}"
        if missing:
            message = f"{message}\n  missing: {missing}"
        return cls(analyzer, step, message, missing)


class NotAnalysed(RuntimeError):
    """The backend's routes come from the captured route table (``[backend] source = "capture"``),
    so there is no backend model to read dependencies or definitions from.
    """

    def __init__(self, config: str) -> None:
        super().__init__(
            f'DI is not analysed for a captured app ({config} sets [backend] source = "capture"); '
            "route tools use the captured table"
        )


class InvalidRoot(ValueError):
    """A JSX root that is not a directory inside the repository."""

    def __init__(self, root: str, message: str) -> None:
        super().__init__(message)
        self.root = root


@dataclass(frozen=True)
class FrontendProblem:
    """Why the frontend could not be analyzed, as a `frontend_unavailable` error
    reports it. ``code`` is a toolchain probe code (`ts_bridge.ProblemCode`),
    `HELPER_FAILED`, `FRONTEND_NOT_FOUND` or `ts_bridge.NO_CLIENTS`.
    """

    code: str
    message: str  # names the missing path or the failed operation
    missing: str | None
    fix: str

    @classmethod
    def from_toolchain(cls, problem: ToolchainProblem) -> FrontendProblem:
        return cls(problem.code, problem.message, problem.missing, problem.fix)

    @classmethod
    def from_helper_error(cls, exc: ts_bridge.HelperError) -> FrontendProblem:
        return cls.from_toolchain(exc.problem())

    def fields(self) -> dict[str, Any]:
        """The `frontend_unavailable` error body fields (``message`` included)."""
        return {"message": self.message, "missing": self.missing, "fix": self.fix, "problem": self.code}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "missing": self.missing, "fix": self.fix}

    def as_diagnostic_fields(self) -> dict[str, Any]:
        """The ``message``, ``missing`` and ``fix`` keys a `frontend_unavailable` diagnostic carries."""
        return {"message": self.message, "missing": self.missing, "fix": self.fix}


class FrontendFailed(RuntimeError):
    """A frontend analysis could not run; ``problem`` says why and how to fix it."""

    def __init__(self, analyzer: str, problem: FrontendProblem) -> None:
        super().__init__(f"{analyzer}: {problem.message}")
        self.analyzer = analyzer
        self.problem = problem


class HelperFailed(FrontendFailed):
    """The TypeScript helper crashed while the toolchain probe reports it usable."""


class FrontendNotFound(FrontendFailed):
    """The checkout has no configured frontend root, so a frontend analysis has nothing to read."""


# Exceptions that already say what failed, so `_step` lets them through unwrapped.
_PASSTHROUGH: tuple[type[Exception], ...] = (
    AnalysisFailed,
    ToolchainUnavailable,
    InvalidRoot,
    FrontendFailed,
    NotConfigured,
)


class _BackendBuilds:
    """``build_backend_model`` that keeps one ``BackendBuilder`` per repo root and
    backend config, so a rebuild re-parses and re-analyzes only the modules whose
    files changed, with the fact store of the repo root, so another process does
    too. No previous sources (the first build, or after a reset) or a changed
    backend config starts afresh.
    """

    def __init__(self) -> None:
        self._builders: dict[tuple[Path, BackendConfig], BackendBuilder] = {}

    def __call__(
        self, repo_root: Path, backend: BackendConfig, previous_sources: object, visible: AbstractSet[str]
    ) -> BackendModel | CapturedApp:
        if backend.source == "capture":
            from stack_intel import app_routes

            return app_routes.load(repo_root, backend, app_routes.WorkTree(repo_root, visible))
        key = (repo_root, backend)
        builder = self._builders.get(key)
        if builder is None or previous_sources is None or builder.sources is not previous_sources:
            builder = _backend_builder(repo_root, backend)
            self._builders.clear()
            self._builders[key] = builder
        return builder.build(visible)

    def build_at(self, repo_root: Path, backend: BackendConfig, root: Path, visible: AbstractSet[str]) -> BackendModel:
        """The backend of the copy of ``repo_root`` written at ``root`` (``BackendBuilder.build_at``)."""
        builder = self._builders.get((repo_root, backend)) or _backend_builder(repo_root, backend)
        return builder.build_at(root / backend.root, root, visible)

    def clear(self) -> None:
        self._builders.clear()


def _backend_builder(repo_root: Path, backend: BackendConfig) -> BackendBuilder:
    from stack_intel import router_graph

    return router_graph.BackendBuilder(
        repo_root / backend.root,
        backend.package,
        backend.app,
        repo_root,
        lock=backend.lock,
        library=backend.capture.file if backend.capture is not None else None,
        python_version_file=backend.python_version_file,
        store=fact_store.shared(repo_root),
    )


def _real_build_di(model: BackendModel) -> dict[str, Any]:
    from stack_intel import di_map

    return dict(di_map.build_di(model))


def _real_scan_frontend(
    repo_root: Path, frontend: FrontendConfig, toolchain: Toolchain, files: list[SourceFile]
) -> FrontendScan | FrontendUnavailable:
    from stack_intel import route_map

    return route_map.scan_frontend(repo_root, frontend, toolchain, files)


def _real_build_routes(model: BackendModel | CapturedApp, scan: FrontendScan | FrontendUnavailable) -> dict[str, Any]:
    from stack_intel import route_map

    return dict(route_map.build_routes(model, scan))


def _real_facts_cache(repo_root: Path, toolchain: Callable[[], Toolchain], clock: Callable[[], int]) -> FactsCache:
    from stack_intel import ts_facts

    return ts_facts.FactsCache(repo_root, toolchain, clock=clock, store=fact_store.shared(repo_root))


def _real_find_jsx_usage(component: str, root: Path, **kwargs: Unpack[_JsxOptions]) -> list[JsxUsage]:
    from stack_intel import jsx_usage

    try:
        return jsx_usage.find_jsx_usage(component, root, **kwargs)
    except jsx_usage.JsxRootError as exc:
        raise InvalidRoot(str(root), str(exc)) from exc


def _real_symbol_index(
    repo_root: Path, facts: FactsCache, layout: SymbolLayout, clock: Callable[[], int]
) -> SymbolIndex:
    from stack_intel import symbol_resolve

    return symbol_resolve.SymbolIndex(repo_root, facts, layout, clock=clock, store=fact_store.shared(repo_root))


def _real_list_repo_files(repo_root: Path) -> RepoFiles:
    return repo_files.list_repo_files(repo_root)


def _real_doc_index(repo_root: Path, clock: Callable[[], int]) -> DocIndex:
    from stack_intel import doc_refs

    return doc_refs.DocIndex(repo_root, clock=clock, store=fact_store.shared(repo_root))


def _real_page_provider(
    repo_root: Path, config: Config, toolchain: Callable[[], Toolchain], clock: Callable[[], int]
) -> doc_rules.PageProvider:
    from stack_intel import pages

    return pages.page_provider(repo_root, config, toolchain, clock, store=fact_store.shared(repo_root))


@dataclass(frozen=True)
class Analyzers:
    """The analyzer entry points the runtime calls.

    - ``build_backend_model(repo_root, backend, previous_sources, visible) ->
      BackendModel``; the real one is stateful (see ``_BackendBuilds``), and
      also builds a copy of the checkout on the same builder (``build_at``)
    - ``build_di(model) -> DiResult``
    - ``scan_frontend(repo_root, frontend, toolchain, files) -> FrontendScan | FrontendUnavailable``
    - ``build_routes(model, scan) -> RoutesResult``
    - ``make_facts_cache(repo_root, toolchain_fn, clock) -> FactsCache``
    - ``find_jsx_usage(component, root, *, facts, repo_root, frontend_root,
      include_self_close, include_tests, problems, visible) -> list[JsxUsage]``
    - ``make_symbol_index(repo_root, facts, layout, clock) -> SymbolIndex``
    - ``list_repo_files(repo_root) -> RepoFiles``; raises ``RepoFilesError``
    - ``make_doc_index(repo_root, clock) -> DocIndex``
    - ``make_pages(repo_root, config, toolchain_fn, clock) -> PageProvider``: the frontend's pages for the docs
    """

    build_backend_model: Callable[[Path, BackendConfig, Any, AbstractSet[str]], Any] = field(
        default_factory=_BackendBuilds
    )
    build_di: Callable[[Any], dict[str, Any]] = _real_build_di
    scan_frontend: Callable[[Path, FrontendConfig, Toolchain, list[SourceFile]], Any] = _real_scan_frontend
    build_routes: Callable[[Any, Any], dict[str, Any]] = _real_build_routes
    make_facts_cache: Callable[[Path, Callable[[], Toolchain], Callable[[], int]], Any] = _real_facts_cache
    find_jsx_usage: Callable[..., list[JsxUsage]] = _real_find_jsx_usage
    make_symbol_index: Callable[[Path, Any, SymbolLayout, Callable[[], int]], Any] = _real_symbol_index
    list_repo_files: Callable[[Path], RepoFiles] = _real_list_repo_files
    make_doc_index: Callable[[Path, Callable[[], int]], Any] = _real_doc_index
    make_pages: Callable[[Path, Config, Callable[[], Toolchain], Callable[[], int]], doc_rules.PageProvider] = (
        _real_page_provider
    )

    @classmethod
    def real(cls) -> Analyzers:
        return cls()


def watched_files(package_dir: Path = PACKAGE_DIR) -> list[Path]:
    """Every module file of the package, resolved: the ones loaded are compared
    with the bytes they were compiled from (`loaded_code.IMPORTED`).
    """
    return sorted({path.resolve() for path in package_dir.rglob("*.py")})


# What a pin file says about the pinned version; None when it cannot say (unreadable), which is no change.
type PinDigest = Callable[[Path], str | None]


def watched_pins(repo_root: Path, config_path: Path, prefix: Path = Path(sys.prefix)) -> dict[Path, PinDigest]:
    """The files a change of what starts the server shows in, each with what of it counts: the repository's
    ``.stack-intel/requirements.txt`` (all of it); the config's ``[agents] launcher`` (``launch_fingerprint``:
    ``init`` moves it in the MCP entry at the same time); and, when the server runs from a virtual
    environment (``prefix``) that sits in a project's directory (a uv project's ``.venv``), that project's
    ``uv.lock``, of which only the ``stack-intel`` entry counts (``lock_fingerprint``). ``uv run --project``
    syncs that environment on start, so the bump is on disk before the code in the environment changes. A new
    release behind ``init``'s ``@latest`` launcher shows in no file: the next start runs it.
    """
    pins: dict[Path, PinDigest] = {
        repo_root / REQUIREMENTS_REL: file_fingerprint,
        config_path: launch_fingerprint,
    }
    project = prefix.parent
    if prefix != Path(sys.base_prefix) and (project / "pyproject.toml").is_file():
        pins[project / LOCK_NAME] = lock_fingerprint
    return pins


def file_fingerprint(path: Path) -> str:
    """Digest of the whole file; a missing one has a digest of its own, so the file appearing or
    disappearing is a change.
    """
    return source_digest(path) or "missing"


def launch_fingerprint(config_path: Path) -> str | None:
    """Digest of the config's ``[agents] launcher`` value alone, so an edit of any other key is no change.
    ``init`` moves it with the MCP entry: from a launcher that named a release, or to another ``-p``. None when
    the file cannot be read or parsed.
    """
    try:
        data = tomllib.loads(read_regular_file(config_path).decode("utf-8-sig"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError:
        return None
    agents = data.get("agents")
    value = agents.get("launcher") if isinstance(agents, dict) else None
    return loaded_code.digest(json.dumps(value, default=str).encode())


def _distribution_hashes(package: Mapping[str, Any]) -> list[str]:
    wheels = package.get("wheels")
    files = [package.get("sdist"), *(wheels if isinstance(wheels, list) else [])]
    return sorted(str(file["hash"]) for file in files if isinstance(file, dict) and "hash" in file)


def lock_fingerprint(path: Path) -> str | None:
    """Digest of what ``uv.lock`` pins for ``stack-intel``: each entry's
    version, source and the hashes of its distributions, and nothing a newer
    uv may rewrite without a new build (urls, sizes, upload times). A lock
    without the package has a digest of its own, so the package appearing or
    disappearing is a change. None when the file cannot be read or parsed: the
    lock of a project that only depends on stack-intel changes for unrelated
    reasons, and a file that cannot be read is no evidence of a bump.
    """
    try:
        packages = tomllib.loads(read_regular_file(path).decode("utf-8")).get("package", [])
        entries = sorted(
            json.dumps(
                {
                    "version": package.get("version"),
                    "source": package.get("source"),
                    "hashes": _distribution_hashes(package),
                },
                sort_keys=True,
                default=str,
            )
            for package in packages
            if isinstance(package, dict) and re.sub(r"[-_.]+", "-", str(package.get("name"))).lower() == "stack-intel"
        )
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError, TypeError:
        return None
    return loaded_code.digest("\n".join(entries).encode())


def stat_signature(paths: Sequence[Path]) -> tuple[FileStamp | None, ...]:
    """Each file's stamp, None when it cannot be stat'ed. The stamp carries
    ctime, so a rewrite whose mtime was set back still changes it.
    """
    sig: list[FileStamp | None] = []
    for path in paths:
        try:
            st = path.stat()
        except OSError:
            sig.append(None)
        else:
            sig.append(FileStamp.from_stat(st))
    return tuple(sig)


def content_digest(paths: Iterable[Path]) -> str:
    h = hashlib.sha256()
    for path in paths:
        h.update(str(path).encode())
        try:
            h.update(read_regular_file(path))
        except OSError:
            h.update(b"\0missing")
    return h.hexdigest()


def source_digest(path: Path) -> str | None:
    """Hex SHA-256 of a file's bytes, None when it cannot be read. The import
    recorder stores the same digest of the bytes it compiled.
    """
    try:
        return loaded_code.digest(read_regular_file(path))
    except OSError:
        return None


@dataclass(frozen=True)
class CodeState:
    """How the server's loaded code compares with its files on disk.

    ``changed`` files differ from the code that was loaded, or are a pin file
    that changed since the server started. ``unconfirmed`` files were loaded
    without a record of their bytes and modified so close to that load that the
    bytes cannot be told apart from the ones on disk now.
    """

    changed: tuple[Path, ...] = ()
    unconfirmed: tuple[Path, ...] = ()

    @property
    def stale(self) -> bool | None:
        """True on a confirmed change, None when only unconfirmed files remain."""
        if self.changed:
            return True
        return None if self.unconfirmed else False


def _loaded_module_files() -> set[Path]:
    """The resolved files of every module in ``sys.modules``."""
    found: set[Path] = set()
    for module in list(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if not filename:
            continue
        try:
            found.add(Path(filename).resolve())
        except _RESOLVE_ERRORS:
            continue
    return found


class CodeWatch:
    """Compares the server's own sources on disk with the code it loaded, and
    its pin files with their content when the watch started.

    The modules are imported once, so after an edit or a pin bump the server
    keeps running the old code. ``imported`` maps each module file to the
    digest of the bytes it was compiled from, recorded as it imports (analyzers
    import lazily, so the mapping grows); that digest is exact. A file without
    one is compared with its content when the watch started. When ``imported``
    is given, a file that has no record and no module in ``sys.modules`` has not
    been loaded yet, so nothing old runs from it; without ``imported`` every
    file counts as loaded. ``pins`` (the files that hold the consumer's pinned
    version, each with its ``PinDigest``) are never loaded as code: their digest at start
    is the reference, exactly. A digest that is None, now or at start, is not a change.

    Replies are rendered on the MCP SDK's worker threads, so ``state`` holds a
    lock of its own (the runtime's lock is not held while rendering).
    """

    RACY_WINDOW_NS = code_paths.RACY_WINDOW_NS

    def __init__(
        self,
        files: Sequence[Path],
        *,
        pins: Mapping[Path, PinDigest] | None = None,
        clock: Callable[[], int] = time.time_ns,
        loaded_at_ns: int | None = None,
        imported: Mapping[Path, str] | None = None,
    ) -> None:
        self.modules = tuple(files)
        self._pin_digests = dict(pins or {})
        self.pins = tuple(self._pin_digests)
        self.files = [*self.modules, *self.pins]
        self._clock = clock
        self._imported = imported
        self._lock = threading.Lock()
        self._started = {
            **{path: source_digest(path) for path in self.modules},
            **{path: digest(path) for path, digest in self._pin_digests.items()},
        }
        sig = stat_signature(self.files)
        self._remember_stat(sig, clock())
        # A module loaded without a record was read before the digest above:
        # when it was modified within the racy window of that load, the bytes
        # loaded may differ from the ones hashed, and nothing can tell which.
        self._racy_at_load = frozenset(
            path
            for path, stamp in zip(self.modules, sig[: len(self.modules)], strict=True)
            if loaded_at_ns is not None and stamp is not None and stamp.changed_ns >= loaded_at_ns - self.RACY_WINDOW_NS
        )
        self._state: CodeState | None = None
        # The import record the cached state was computed from: a reload
        # replaces a digest without changing how many there are.
        self._imported_seen: dict[Path, str] | None = None

    def _remember_stat(self, sig: tuple[FileStamp | None, ...], now: int) -> None:
        self._stat = sig
        newest = max((s.changed_ns for s in sig if s), default=0)
        # Git's racy-clean rule: a file modified this close to the snapshot can
        # change again within the same timestamp tick, so its stat proves nothing
        # until a check after the window confirms the content.
        self._racy_until = newest + self.RACY_WINDOW_NS if newest >= now - self.RACY_WINDOW_NS else 0

    def _reference(self, path: Path, loaded: set[Path] | None) -> tuple[str | None, bool] | None:
        """(digest of the loaded bytes, exact), or None when the file is not loaded."""
        if self._imported is not None:
            recorded = self._imported.get(path)
            if recorded is not None:
                return recorded, True
            if loaded is not None and path not in loaded:
                return None
        return self._started[path], False

    def _compare(self) -> CodeState:
        changed: list[Path] = []
        unconfirmed: list[Path] = []
        loaded = _loaded_module_files() if self._imported is not None else None
        for path in self.modules:
            reference = self._reference(path, loaded)
            if reference is None:
                continue
            digest, exact = reference
            if source_digest(path) != digest:
                changed.append(path)
            elif not exact and path in self._racy_at_load:
                unconfirmed.append(path)
        changed.extend(path for path in self.pins if self._pin_changed(path))
        return CodeState(tuple(changed), tuple(unconfirmed))

    def _pin_changed(self, path: Path) -> bool:
        now, before = self._pin_digests[path](path), self._started[path]
        return now is not None and before is not None and now != before

    def state(self) -> CodeState:
        """The comparison, recomputed when a stat changes, a module imports, or
        while a stat is too recent to trust. A touched file whose content
        matches is remembered, so later calls compare stat only.
        """
        with self._lock:
            sig = stat_signature(self.files)
            imported = None if self._imported is None else dict(self._imported)
            now = self._clock()
            if (
                self._state is not None
                and sig == self._stat
                and imported == self._imported_seen
                and not self._racy_until
            ):
                return self._state
            state = self._compare()
            if sig != self._stat:
                self._remember_stat(sig, now)
            elif self._racy_until and now > self._racy_until:
                self._racy_until = 0
            self._state, self._imported_seen = state, imported
            return state

    def stale(self) -> bool | None:
        """`CodeState.stale` for the current files."""
        return self.state().stale


@dataclass(frozen=True)
class JsxResult:
    usages: list[JsxUsage]
    problems: list[problems.Problem]  # from the walk and the helper


@dataclass(frozen=True)
class DocReportResult:
    """`AnalysisRuntime.get_doc_report`: the report and, from the same run,
    what it lacks on the frontend side (``frontend_problems``): a
    `frontend_unavailable` diagnostic when frontend definitions were not
    indexed, and the TypeScript facts' own diagnostics. They are not part of
    the report, because the check never depends on them; a lookup whose
    answer needs frontend definition locations adds them to its own analysis.
    """

    report: DocReport
    frontend_problems: list[problems.Problem]


@dataclass(frozen=True)
class RefreshResult:
    # None for an analyzer that was not rebuilt (`not_configured` names the tables it lacked).
    dependency_function_count: int | None
    di_route_count: int | None
    routes_summary: dict[str, Any] | None
    complete: bool | None  # None when nothing was rebuilt
    diagnostics: list[dict[str, Any]]
    limitations: list[dict[str, Any]]
    # Why routes have no frontend; its counts are then meaningless.
    frontend_problem: FrontendProblem | None = None
    # Why DI or routes were not rebuilt: the missing tables, and the config's display path.
    not_configured: NotConfigured | None = None

    @property
    def analysis(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "diagnostics": self.diagnostics,
            "analysis_limitations": self.limitations,
        }


@dataclass(frozen=True)
class StatusSnapshot:
    repo_root: str
    tool_dir: str
    git_sha: str | None
    # True / False, or None while an analyzer has not run on the current sources.
    complete: bool | None
    # True on a confirmed change, None when `code_unconfirmed` lists files whose
    # loaded bytes cannot be compared with the disk.
    code_stale: bool | None
    python: str
    executable: str
    # None when the config cannot be read, so the floor is unknown.
    runtime_compatible: bool | None
    python_running: str
    python_required: str | None
    diagnostics: list[dict[str, Any]]
    limitations: list[dict[str, Any]]
    analyzers: dict[str, dict[str, Any]]
    cache: dict[str, Any]
    toolchain: dict[str, Any]
    counts: dict[str, Any] | None
    counts_error: dict[str, Any] | None = None
    counts_errors: dict[str, dict[str, Any]] = field(default_factory=dict)
    code_unconfirmed: list[dict[str, str]] = field(default_factory=list)
    # The FastAPI version the configured lock pins and the include_router model
    # the backend analysis applies for it (include_model.app_block's fields).
    fastapi: dict[str, Any] = field(default_factory=dict)
    # ``{"path": <config file>, "error": <why it cannot be used> | None}``.
    config: dict[str, Any] = field(default_factory=dict)
    # The library capture (``library_view``): None without ``[backend.capture]``.
    library_capture: dict[str, Any] | None = None
    # ``{"file", "error"}`` when the configured Python version file exists but
    # cannot be read, so the floor fell back to the tool's own.
    python_version_file: dict[str, str] | None = None
    # The navigation engine (``navigation_status``).
    navigation: dict[str, Any] = field(default_factory=dict)
    # The repository's Cargo and Go manifests and toolchain pins (``repo_status``); None without either.
    repo: dict[str, Any] | None = None

    @property
    def analysis(self) -> dict[str, Any]:
        return {"complete": self.complete, "diagnostics": self.diagnostics, "analysis_limitations": self.limitations}


@dataclass(frozen=True)
class _Fingerprint:
    digest: str
    racy: bool
    files: tuple[SourceFile, ...] = ()
    present: bool = True  # False when the walked root does not exist
    # The files whose stamps were too recent to trust, and their content
    # digest when the fingerprint was taken: once the window has passed, equal
    # content confirms a cache built from them (git's racy-clean check).
    racy_paths: tuple[Path, ...] = ()
    racy_digest: str | None = None
    # The walk could not list or stat something, so `files` may lack files.
    walk_failed: bool = False
    walk: SourceWalk | None = None


def settled(built: _Fingerprint, current: _Fingerprint) -> bool:
    """True when a cache built under ``built`` still describes the sources
    ``current`` was taken from: equal stamps, and for files that were racy at
    build time, a window that has passed and unchanged content.
    """
    if built.digest != current.digest:
        return False
    if not built.racy:
        return True
    if current.racy:
        return False
    return content_digest(built.racy_paths) == built.racy_digest


def _unchanged(built: _Fingerprint, current: _Fingerprint) -> bool:
    """Equal stamps, and for files racy at build time, equal content. Unlike
    `settled`, a racy window that has not passed yet does not force a rebuild:
    the search is cheap to confirm by content and has no later stage to protect.
    """
    if built.digest != current.digest:
        return False
    return not built.racy or content_digest(built.racy_paths) == built.racy_digest


@dataclass(frozen=True)
class _NamedRoutes:
    """A routes result split by `route_strings.name_orphans`, and what it was built from."""

    source: dict[str, Any]
    config_digest: str
    searched: tuple[str, ...]
    stamps: tuple[_Fingerprint, ...]  # the searched files, then any other file the search read
    extra: tuple[str, ...]
    result: dict[str, Any]


def _file_digest(path: Path) -> str | None:
    try:
        return code_paths.bytes_digest(code_paths.read_file_bytes(path))
    except OSError:
        return None


def _extra_state(repo_root: Path, rel: str) -> str:
    """What the backend model gets when it reads ``rel``, one of the files
    beside its sources: the digest of the bytes, or why there are none. Read
    as the model reads it (``read_regular_file`` with the repository as the
    root), so a file it refuses (a symlink out of the repository, a FIFO, one
    too large) is not the file's content, and not an absent file either.
    """
    try:
        return "content " + code_paths.bytes_digest(read_regular_file(repo_root / rel, repo_root))
    except FileNotFoundError:
        return "absent"
    except RefusedFile as exc:
        return f"refused {type(exc).__name__}: {exc}"
    except OSError as exc:
        return f"unreadable {type(exc).__name__} {exc.errno}"


def _path_stamp(path: Path) -> FileStamp | None:
    try:
        return FileStamp.from_stat(path.stat())
    except OSError:
        return None


@dataclass
class _ScanConfigs:
    """The config reads a scan's options came from (`route_map.ConfigReads`).
    They are only known once the helper has run, so they are checked against
    what the helper got, not against stamps taken before the scan.
    """

    reads: Any
    # The stamps of the read files when their content last matched, once
    # they are past the racy window: equal stamps then confirm without a read.
    confirmed: str | None = None

    def confirm(self, now: int) -> bool:
        for path, kind, exists in self.reads.probes:
            if (path.is_file() if kind == "file" else path.is_dir()) != exists:
                return False
        stamps = [(path, _path_stamp(path)) for path, _ in self.reads.files]
        digest = hashlib.sha256(usedforsecurity=False)
        digest.update("\n".join(f"{path}\0{stamp}" for path, stamp in stamps).encode("utf-8", "surrogateescape"))
        key = digest.hexdigest()
        if key == self.confirmed:
            return True
        # Stamps first, then content: an edit after the stamps changes them.
        if any(_file_digest(path) != sha256 for path, sha256 in self.reads.files):
            return False
        if not any(stamp is not None and code_paths.is_racy(stamp, now) for _, stamp in stamps):
            self.confirmed = key
        return True


@dataclass(frozen=True)
class _ReportInputs:
    """What a doc report was built from, apart from the file listing, the
    docs settings and the probes, which `_KeptReport.holds` compares itself.

    ``stamps`` covers every git-visible file and the files the backend and
    frontend analyses read beside their sources; ``racy`` says one of them
    changed too recently for its stamp to prove anything. ``git`` is what the history questions depend on
    (`_git_state`), None when git did not answer.
    """

    config_digest: str
    stamps: str
    racy: bool
    git: tuple[str, str] | None
    toolchain: tuple[str, ...]


def _git_state(repo_root: Path) -> tuple[str, str] | None:
    """``HEAD`` with whether the clone is shallow, and the remotes: a report
    asks git which paths and names the history holds and which hosts are the
    repository's own.
    """
    head = git_history.run_git(repo_root, "rev-parse", "--is-shallow-repository", "HEAD")
    remotes = git_history.git(repo_root, "config", "--get-regexp", r"^remote\..*\.url$")
    if head is None or remotes[0] is None:
        return None
    return head, remotes[1]


@dataclass(frozen=True)
class _KeptReport:
    """A full doc report and what it was built from. It is returned again
    only while all of that is unchanged (`holds`); a report that lacks
    something (a diagnostic, an unavailable frontend) is not kept, so the
    next call tries again.
    """

    result: DocReportResult
    inputs: _ReportInputs
    files: RepoFiles
    probes: ProbeLog
    # The paths the report read that git does not list, with the stamp each had (None: no regular file).
    unlisted: Mapping[str, FileStamp | None]

    @classmethod
    def of(
        cls,
        result: DocReportResult,
        inputs: _ReportInputs,
        files: RepoFiles,
        probes: ProbeLog,
        read: Mapping[str, FileStamp | None],
        now: int,
    ) -> _KeptReport | None:
        """``inputs`` were taken before the report was built, so a change
        made while it was built shows the next time they are taken.
        """
        from stack_intel import pages

        report = result.report
        lacking = result.frontend_problems or not report.complete
        unread = any(p.kind == pages.PAGES_UNAVAILABLE for p in report.problems)
        unlisted = {rel: stamp for rel, stamp in read.items() if rel not in files.files}
        racy = inputs.racy or any(stamp is not None and code_paths.is_racy(stamp, now) for stamp in unlisted.values())
        if lacking or unread or racy or inputs.git is None:
            return None
        return cls(result, inputs, dataclasses.replace(files, probes=None), probes, unlisted)

    def holds(self, inputs: _ReportInputs, files: RepoFiles, doc_config: DocRefsConfig, index: DocIndex) -> bool:
        try:
            return (
                inputs == self.inputs
                and files == self.files
                and doc_config == self.result.report.config
                and all(index.stamp_of(rel) == stamp for rel, stamp in self.unlisted.items())
                and self.probes.still_hold(files)
            )
        except RepoFilesError, OSError, ValueError:
            return False


# What the docs check reads from DI when the config has no backend: nothing.
_NO_DI: Mapping[str, list[Any]] = {"routes": [], "unmounted_routes": [], "diagnostics": [], "analysis_limitations": []}
# The fact store's name for those four lists of a DI result, kept under `RouteInputs`' digest.
DOC_DI_ROWS = "analysis_runtime.doc_di_rows"


def _backend_extras(backend: BackendConfig) -> list[str]:
    """The files beside the package's sources that the backend model reads.
    The lock decides the include_router model (include_model.py), the version
    file whether the backend may be analyzed at all, the library capture which
    routes and dependencies installed code adds.
    """
    extras = [posixpath.join(backend.root, "pyproject.toml")]
    extras += [rel for rel in (backend.python_version_file, backend.lock) if rel]
    if backend.capture is not None:
        extras.append(backend.capture.file)
        if backend.source == "capture":
            from stack_intel import app_routes

            # The captured table is fresh only for the interpreter version its pyvenv.cfg records.
            extras += app_routes.pyvenv_candidates(backend.capture.python)
    return list(dict.fromkeys(_normalize_rel(rel) for rel in extras))


def route_inputs_digest(repo_root: Path, backend: BackendConfig, files: Iterable[SourceFile]) -> str | None:
    """A digest of everything the backend model is built from, by content:
    the ``[backend]`` table and, with its path, every source file of the
    package (``files``: the git-visible ones, tracked or not) and every file
    of `_backend_extras` as the model reads it (`_extra_state`). A new router
    file, a rename or an edit changes it. None when a source cannot be read:
    then nothing is known to describe the result.
    """
    digest = hashlib.sha256(usedforsecurity=False)
    digest.update(repr(backend).encode("utf-8", "surrogateescape"))
    for file in files:
        content = _file_digest(file.path)
        if content is None:
            return None
        digest.update(f"\0{file.rel}\0{content}".encode("utf-8", "surrogateescape"))
    for rel in _backend_extras(backend):
        digest.update(f"\0\0{rel}\0{_extra_state(repo_root, rel)}".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


@dataclass(frozen=True)
class SourceWalk:
    """The git-visible source files under a root, the stamp of each file read
    beside them (None when it cannot be stat'ed: it counts as absent, so its
    appearance later changes the stamps), and what the walk could not list or
    stat, by message.
    """

    files: tuple[SourceFile, ...]
    extras: tuple[tuple[str, FileStamp | None], ...]
    problems: tuple[str, ...]

    def stamps(self) -> str:
        """A digest that changes with any file's or extra's stamp, and with the
        walk's problems: when one clears, the files it hid count.
        """
        digest = hashlib.sha256(usedforsecurity=False)
        digest.update(code_paths.fingerprint(self.files).encode())
        digest.update("\n".join(f"{rel}\0{stamp}" for rel, stamp in self.extras).encode("utf-8", "surrogateescape"))
        digest.update(repr(sorted(self.problems)).encode("utf-8", "surrogateescape"))
        return digest.hexdigest()

    def racy_paths(self, repo_root: Path, now: int) -> tuple[Path, ...]:
        return tuple(
            [file.path for file in self.files if code_paths.is_racy(file.stamp, now)]
            + [repo_root / rel for rel, stamp in self.extras if stamp is not None and code_paths.is_racy(stamp, now)]
        )


def _stamp(path: Path) -> FileStamp | None:
    try:
        return FileStamp.from_stat(path.stat())
    except OSError:
        return None


def walk_sources(
    repo_root: Path,
    root: Path,
    suffixes: tuple[str, ...],
    extras: Iterable[str],
    stage: str,
    visible: AbstractSet[str],
    generated_parent: Path | None = None,
    *,
    dot_directories: bool = True,
) -> SourceWalk:
    walk_problems: list[problems.Problem] = []
    files = code_paths.iter_source_files(
        root,
        suffixes,
        repo_root,
        walk_problems,
        stage=stage,
        generated_parent=generated_parent,
        visible=visible,
        dot_directories=dot_directories,
    )
    return SourceWalk(
        tuple(files),
        tuple((rel, _stamp(repo_root / rel)) for rel in dict.fromkeys(_normalize_rel(rel) for rel in extras)),
        tuple(problem.message for problem in walk_problems),
    )


def backend_walk(repo_root: Path, backend: BackendConfig, visible: AbstractSet[str]) -> SourceWalk:
    """The walk of the backend package and of every file its model reads beside it."""
    extras = _backend_extras(backend)
    if backend.source == "capture":
        from stack_intel import app_routes

        # The table's digest reads every Python file under the root, not only the package.
        extras += app_routes.fingerprint_files(repo_root, backend, visible)
    package = repo_root / backend.source_dir
    return walk_sources(repo_root, package, code_paths.PY_SUFFIXES, extras, "fingerprint backend sources", visible)


@dataclass(frozen=True)
class RouteInputs:
    """What the docs check's route rows are stored under, taken before a build
    and compared after it: ``route_inputs_digest`` of a backend walk's files
    (None when the walk failed or a source cannot be read), the walk's stamps,
    and each file whose stamp was too recent to trust, with the digest of its
    bytes. Those files age, so they take no part in equality. Equal digests alone do not
    show the build read those bytes: a file edited and put back while the model
    was built has the same content and another stamp.
    """

    digest: str | None
    stamps: str
    racy: tuple[tuple[str, str | None], ...] = field(compare=False)

    @classmethod
    def of(cls, repo_root: Path, backend: BackendConfig, walk: SourceWalk, now: int) -> RouteInputs:
        digest = None if walk.problems else route_inputs_digest(repo_root, backend, walk.files)
        racy = tuple((str(path), _file_digest(path)) for path in walk.racy_paths(repo_root, now))
        return cls(digest, walk.stamps(), racy)


def route_inputs(repo_root: Path, backend: BackendConfig, visible: AbstractSet[str], now: int) -> RouteInputs:
    return RouteInputs.of(repo_root, backend, backend_walk(repo_root, backend, visible), now)


def doc_di_rows(repo_root: Path, di: Mapping[str, Any]) -> tuple[Mapping[str, list[Any]], bool]:
    """The four lists of ``di`` the docs check reads, as JSON gives them back, and
    whether they may be stored: they have no diagnostic (one may be a failure that
    clears) and do not name this checkout's absolute path. An unmounted route of a
    second FastAPI app is marked ``other_app``.
    """
    rows: dict[str, list[Any]] = {name: di[name] for name in _NO_DI}
    apps = other_apps((node["id"], node["kind"], node["mounted"]) for node in di["routers"])
    rows["unmounted_routes"] = [
        {**row, "other_app": True} if row["chain"][0] in apps else row for row in rows["unmounted_routes"]
    ]
    try:
        text = json.dumps(rows, allow_nan=False)
    except TypeError, ValueError:
        return rows, False
    rows = json.loads(text)
    if rows["diagnostics"] or any(json.dumps(str(root))[1:-1] in text for root in {repo_root, repo_root.resolve()}):
        return rows, False
    return rows, True


def _doc_di_rows(value: object) -> Mapping[str, list[Any]] | None:
    """``value`` when it has the shape of the stored DI rows, else None."""
    if not isinstance(value, dict) or set(value) != set(_NO_DI):
        return None
    if not all(isinstance(rows, list) and all(isinstance(row, dict) for row in rows) for rows in value.values()):
        return None
    return cast("Mapping[str, list[Any]]", value)


@dataclass(frozen=True)
class _LoadedConfig:
    config: Config
    digest: str


def _dedupe(rows: Iterable[Mapping[str, object]]) -> list[dict[str, Any]]:
    seen: set[tuple[tuple[str, str], ...]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = tuple(sorted((k, repr(v)) for k, v in row.items()))
        if key not in seen:
            seen.add(key)
            out.append(dict(row))
    return out


def _as_problem(row: Mapping[str, Any]) -> problems.Problem:
    """An analyzer's JSON problem row (``Problem.as_dict``) as a `problems.Problem`."""
    return problems.Problem(
        kind=str(row.get("kind")),
        category=row.get("category"),
        stage=str(row.get("stage") or ""),
        step=row.get("step"),
        file=row.get("file"),
        line=row.get("line"),
        message=str(row.get("message") or ""),
        exception=row.get("exception"),
        likely_cause=row.get("likely_cause"),
        missing=row.get("missing"),
        fix=row.get("fix"),
        problem=row.get("problem"),
    )


def _normalize_rel(rel: str) -> str:
    """``rel`` without ``./`` steps, so ``./pyproject.toml`` (a backend root of
    ``.``) is the path git and the walks name.
    """
    return posixpath.normpath(rel)


def toolchain_status(
    toolchain: Toolchain,
    repo_root: Path,
    facts_stats: Mapping[str, object] | None,
    helper_failures: Mapping[str, FrontendProblem] | None = None,
) -> dict[str, Any]:
    """The `status` toolchain block. A usable toolchain whose last helper
    run in some mode crashed is ``helper_failed``, not ``ok``: the probe alone
    cannot see it. ``helper_failures`` maps each helper mode whose last run
    crashed to its problem; ``problem`` is the first of them by mode name.
    """
    ts_dir = code_paths.rel_posix(toolchain.typescript_dir, repo_root) if toolchain.typescript_dir else None
    failures = dict(sorted((helper_failures or {}).items()))
    problem: FrontendProblem | None = None
    if not toolchain.available:
        problem = FrontendProblem.from_toolchain(ts_bridge.incomplete_toolchain_problem(toolchain))
        state = "unavailable"
    elif failures:
        state, problem = "helper_failed", next(iter(failures.values()))
    else:
        state = "ok"
    return {
        "state": state,
        "runtime": {
            "kind": toolchain.runtime_kind,
            "path": toolchain.runtime,
            "version": toolchain.runtime_version,
            "source": toolchain.runtime_source,
        },
        "typescript": {
            "dir": ts_dir,
            "version": toolchain.typescript_version,
            "source": toolchain.typescript_source,
            "lockfile_version": toolchain.lockfile_typescript_version,
            "installer": toolchain.install.installer if toolchain.install is not None else None,
        },
        "problem": None if problem is None else problem.as_dict(),
        "helper_failures": {mode: failure.as_dict() for mode, failure in failures.items()},
        "warnings": list(toolchain.warnings),
        "facts_cache": dict(facts_stats) if facts_stats is not None else None,
    }


def toolchain_not_configured() -> dict[str, Any]:
    """The `status` toolchain block without ``[frontend]``: nothing needs the toolchain, so it is never probed."""
    return {
        "state": "not_configured",
        "runtime": {"kind": None, "path": None, "version": None, "source": None},
        "typescript": {"dir": None, "version": None, "source": None, "lockfile_version": None, "installer": None},
        "problem": None,
        "helper_failures": {},
        "warnings": [],
        "facts_cache": None,
    }


def routes_frontend_problem(
    diag: Mapping[str, Any], toolchain: Toolchain, *, frontend_present: bool
) -> FrontendProblem:
    """The cause behind a routes result's `frontend_unavailable` diagnostic.

    The routes scan reports a missing frontend root, an unusable toolchain and
    a crashed helper with the same diagnostic kind, so the cause comes from what
    the runtime knew when it started the scan, checked in the scan's own order:
    an explicit ``problem`` code on the diagnostic, then a missing frontend
    root, then the toolchain probe. With a frontend and a usable toolchain,
    only a helper failure remains.
    """
    fix = str(diag.get("fix") or ts_bridge.FRONTEND_TS_FIX)
    message = problems.strip_fix(
        str(diag.get("message") or f"route_map: frontend_unavailable without a message: {diag!r}"), fix
    )
    missing = diag.get("missing")
    if diag.get("problem"):
        return FrontendProblem(str(diag["problem"]), message, missing, fix)
    if not frontend_present:
        return FrontendProblem(FRONTEND_NOT_FOUND, message, missing, fix)
    if not toolchain.available:
        return FrontendProblem.from_toolchain(ts_bridge.incomplete_toolchain_problem(toolchain))
    return FrontendProblem(HELPER_FAILED, message, missing, fix)


class AnalysisRuntime:
    """Cached backend, DI, routes, JSX and symbol analysis for one repo checkout.

    The MCP SDK runs sync tools on worker threads, so two calls can run at
    once; the lock serializes every cache read and build.
    """

    def __init__(
        self,
        repo_root: Path,
        config_file: ConfigFile,
        code_files: Sequence[Path],
        *,
        tool_dir: Path = PACKAGE_DIR,
        pin_files: Mapping[Path, PinDigest] | None = None,
        clock: Callable[[], int] = time.time_ns,
        find_toolchain: Callable[..., Toolchain] = provision.find_toolchain,
        analyzers: Analyzers | None = None,
        version_info: tuple[int, int] | None = None,
        code_loaded_at_ns: int | None = None,
        code_imported: Mapping[Path, str] | None = None,
        store: fact_store.FactStore | None = None,
    ) -> None:
        """``store``: where the docs check's DI rows are kept between
        processes. By default the shared one for the package's own analyzers
        and none for injected ones, whose results the store's code digest
        does not describe.
        """
        self.repo_root = repo_root
        self.config_file = config_file
        self.tool_dir = tool_dir
        self._given_store = store if store is not None or analyzers is None else fact_store.NO_STORE
        self.analyzers = analyzers or Analyzers.real()
        self._clock = clock
        self._find_toolchain = find_toolchain
        self._lock = threading.RLock()
        # The facts cache probes the toolchain from worker threads (symbol
        # search runs its TypeScript side beside the Python index) while the
        # calling thread holds `_lock` and waits for them, so the probe has its
        # own lock and never waits on `_lock`.
        self._toolchain_lock = threading.Lock()

        self._config: _LoadedConfig | None = None

        self._toolchain: Toolchain | None = None
        self._toolchain_identity: tuple[object, ...] | None = None
        self._facts: FactsCache | None = None
        self._symbols: SymbolIndex | None = None
        self._symbols_layout: SymbolLayout | None = None
        # The repository's modules for the registries, read through the symbol index they were made for,
        # and the last registries answer with the config entries and file stamps it was built from.
        self._repo_modules: Any = None
        self._registries: tuple[tuple[object, ...], Answer] | None = None

        self._model: BackendModel | CapturedApp | None = None
        self._model_key: _Fingerprint | None = None
        self._di: dict[str, Any] | None = None
        self._di_model: BackendModel | CapturedApp | None = None
        # The backend digest DI was built from: a racy rebuild replaces the model
        # object without changing the sources DI describes.
        self._di_digest: str | None = None
        # The DI result the docs check last read, and its rows as JSON gives them back.
        self._doc_di_from: tuple[dict[str, Any], Mapping[str, list[Any]]] | None = None
        self._routes: dict[str, Any] | None = None
        # The cached routes result with its string-named routes split off; its
        # own stamps cover the text files the search reads, which the routes
        # fingerprints do not (`.json`, `.yml`, `.env`, files outside the roots).
        self._named: _NamedRoutes | None = None
        self._unread: tuple[dict[str, Any], tuple[str, ...], _Fingerprint, dict[str, Any]] | None = None
        self._routes_key: tuple[object, ...] | None = None
        # The (backend, frontend) fingerprints the cached routes were built under.
        self._routes_built: tuple[_Fingerprint, _Fingerprint] | None = None
        # The routes helper is the slow half of a routes build, so its scan has
        # its own key: a backend-only edit rematches against the cached scan.
        self._scan: FrontendScan | FrontendUnavailable | None = None
        self._scan_key: tuple[object, ...] | None = None
        self._scan_built: _Fingerprint | None = None
        # The config reads of the cached scan; None when the helper recorded
        # none, and then only the tsconfig in the frontend fingerprint counts.
        self._scan_configs: _ScanConfigs | None = None
        # Why the cached routes result has no frontend, when it has none.
        self._routes_frontend: FrontendProblem | None = None
        # The last helper crash per helper mode (`ts_bridge.HelperMode`), until
        # a run in that mode succeeds; status reports them because the
        # toolchain probe never runs the helper. The modes serve different
        # tools, so a success in one says nothing about the other.
        self._helper_failures: dict[str, FrontendProblem] = {}
        # The docs check's per-file Markdown facts and code words; created on first use.
        self._doc_index: DocIndex | None = None
        self._kept_report: _KeptReport | None = None
        # The frontend page provider, made for the frontend root and pages table it was built from.
        self._pages: Any = None
        self._pages_key: tuple[str, PagesConfig] | None = None

        self.last_errors: dict[str, str] = {}
        self.failed_steps: dict[str, str | None] = {}
        self.last_success_at: dict[str, float] = {}
        self.last_runtime_ms: dict[str, int] = {}
        # not_run | complete | incomplete | failed; absent means not_run.
        self.last_state: dict[str, str] = {}

        running = tuple(sys.version_info[:2]) if version_info is None else tuple(version_info[:2])
        self.python_running: tuple[int, ...] = running

        self.code_watch = CodeWatch(
            code_files, pins=pin_files, clock=clock, loaded_at_ns=code_loaded_at_ns, imported=code_imported
        )

    def config(self, analyzer: str = "config") -> Config:
        """The config as the file holds it now. Its bytes are read on every
        call (a small file) and parsed again only when their digest changes, so
        an edit reaches the next answer and a racy stamp can never hide one.
        Raises `AnalysisFailed` (step ``read config``) naming ``analyzer``.
        """
        with self._lock, self._step(analyzer, STEP_READ_CONFIG):
            try:
                data = self.config_file.read_bytes()
                digest = loaded_code.digest(data)
                if self._config is None or self._config.digest != digest:
                    self._config = _LoadedConfig(self.config_file.parse(data), digest)
            except ConfigError as exc:
                missing = self.config_file.display if isinstance(exc.__cause__, FileNotFoundError) else None
                raise AnalysisFailed.build(analyzer, STEP_READ_CONFIG, str(exc), self.repo_root, missing) from exc
            return self._config.config

    @property
    def _store(self) -> fact_store.FactStore:
        return self._given_store if self._given_store is not None else fact_store.shared(self.repo_root)

    def _read_last(self, config: Config) -> bool:
        """Whether ``config`` is what `config()` holds now. It keeps the parsed config while the bytes are
        unchanged, so a result built after ``config`` was read used it, not a newer one read meanwhile.
        """
        return self._config is not None and self._config.config is config

    def _config_digest(self) -> str:
        """The digest of the config `config()` last read; call `config()` first."""
        assert self._config is not None
        return self._config.digest

    def code_state(self) -> CodeState:
        return self.code_watch.state()

    def code_unconfirmed(self, state: CodeState) -> list[dict[str, str]]:
        """``state``'s unconfirmed files as ``{"file", "reason"}``, the file repo-relative."""
        window_s = CodeWatch.RACY_WINDOW_NS / 1_000_000_000
        reason = (
            f"modified within {window_s:g} s of the server loading it, "
            "so the bytes it loaded cannot be compared with the file on disk"
        )
        return [{"file": code_paths.rel_posix(path, self.repo_root), "reason": reason} for path in state.unconfirmed]

    def min_python(self) -> tuple[int, int]:
        """The backend's Python floor from its configured version file, read on
        every call: a bump applies to the next answer.
        """
        return self._read_min_python()[0]

    def _read_min_python(self) -> tuple[tuple[int, int], str | None]:
        backend = self.config().backend
        version_file = backend.python_version_file if backend is not None else None
        return problems.read_min_python(self.repo_root / version_file if version_file else None, self.repo_root)

    def runtime_compatible(self) -> bool:
        """Whether this interpreter parses everything the backend may contain;
        analysis is refused up front instead of returning results that miss files.
        """
        return problems.runtime_is_compatible(self.min_python(), self.python_running)

    def runtime_versions(self) -> tuple[str, str]:
        """(running, required) as ``major.minor`` strings for messaging."""
        return "{}.{}".format(*self.python_running[:2]), "{}.{}".format(*self.min_python())

    def git_sha(self) -> str | None:
        try:
            out = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(self.repo_root),
                env=git_environment(),
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
                creationflags=_GIT_CREATIONFLAGS,
            )
        except _GIT_ERRORS:
            return None
        if out.returncode != 0:
            return None
        return out.stdout.strip() or None

    def toolchain(self) -> Toolchain:
        """The probed toolchain, re-probed on every call while unavailable and
        whenever the runtime it would choose, a version manager's file that
        picks the version, the binary that runs, the TypeScript package.json or
        the compiler file it loads changes, so a removed, replaced or newly
        shadowing node or bun, or a same-version reinstall, reaches the caches.
        """
        # The config last read, not `config()`: that waits on `_lock`, which the thread whose worker
        # probes here may hold. A newer `[frontend] root` moves the probe directory in the identity.
        loaded = self._config
        frontend = loaded.config.frontend if loaded is not None else None
        frontend_root = frontend.root if frontend is not None else None
        with self._toolchain_lock:
            cached = self._toolchain
            if (
                cached is not None
                and cached.available
                and cached.typescript_dir is not None
                and self._identity(cached, cached.typescript_dir, frontend_root) == self._toolchain_identity
            ):
                return cached
            with timings.span("typescript toolchain"):
                probed = self._find_toolchain(self.repo_root, frontend_root=frontend_root)
            self._toolchain = probed
            self._toolchain_identity = (
                self._identity(probed, probed.typescript_dir, frontend_root) if probed.typescript_dir else None
            )
            return probed

    def _identity(self, toolchain: Toolchain, ts_dir: Path, frontend_root: str | None) -> tuple[object, ...]:
        """Stat-only facts that change when a probe would answer differently;
        the runtime probe itself is cached by the binary's stamp and the version
        manager's files, so a re-probe after a change runs the binary only when
        something it reads is new.
        """
        try:
            package = FileStamp.from_stat((ts_dir / "package.json").stat())
        except OSError:
            package = None
        return (
            ts_bridge.runtime_identity(self.repo_root, frontend_root=frontend_root),
            ts_bridge.runtime_stamp(toolchain.runtime),
            package,
            ts_bridge.compiler_stamp(ts_dir),
        )

    def _toolchain_key(self, toolchain: Toolchain) -> tuple[str, ...]:
        if toolchain.available:
            return ("ok", *toolchain.stamp())
        problem = toolchain.problem
        return ("unavailable", problem.code if problem else "", str(problem.missing if problem else ""))

    def _facts_cache(self) -> FactsCache:
        if self._facts is None:
            self._facts = self.analyzers.make_facts_cache(self.repo_root, self.toolchain, self._clock)
        return self._facts

    def _symbol_index(self, config: Config) -> SymbolIndex:
        """The symbol index for ``config``'s layout; an edit that moves the layout replaces it, and any other
        config edit keeps it (the facts cache, which does not depend on the config, is kept either way).
        """
        from stack_intel.symbol_resolve import SymbolLayout

        layout = SymbolLayout.from_config(config)
        if self._symbols is None or self._symbols_layout != layout:
            self._symbols = self.analyzers.make_symbol_index(self.repo_root, self._facts_cache(), layout, self._clock)
            self._symbols_layout = layout
        return self._symbols

    def facts_cache(self) -> FactsCache:
        """The per-file TypeScript facts cache every frontend analysis here shares."""
        with self._lock:
            return self._facts_cache()

    def symbol_index(self) -> SymbolIndex:
        """The symbol index for the current config, sharing `facts_cache`."""
        with self._lock:
            return self._symbol_index(self.config("symbol_resolve"))

    @contextmanager
    def _step(self, analyzer: str, step: str) -> Generator[None]:
        try:
            yield
        except _PASSTHROUGH:
            raise
        except Exception as exc:
            raise AnalysisFailed.from_exception(analyzer, step, exc, self.repo_root) from exc

    def _helper_failed(self, analyzer: str, exc: ts_bridge.HelperError) -> HelperFailed:
        problem = FrontendProblem.from_helper_error(exc)
        self._helper_failures[exc.mode] = problem
        return HelperFailed(analyzer, problem)

    def _record_success(self, name: str, started: float, *, complete: bool) -> None:
        self.last_runtime_ms[name] = round((time.perf_counter() - started) * 1000)
        self.last_success_at[name] = time.time()
        self.last_errors.pop(name, None)
        self.last_state[name] = "complete" if complete else "incomplete"

    def _record_failure(self, name: str, exc: BaseException) -> None:
        self.last_errors[name] = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        self.failed_steps[name] = exc.step if isinstance(exc, AnalysisFailed) else None
        self.last_state[name] = "failed"

    def _repo_files(self, analyzer: str) -> RepoFiles:
        """The git-visible files; a git failure is `AnalysisFailed` at step
        ``list repository files``. Its message already carries git's stderr
        and the fix, so the exception type name would only add noise.
        """
        with self._step(analyzer, STEP_LIST_REPO_FILES):
            try:
                return self.analyzers.list_repo_files(self.repo_root)
            except RepoFilesError as exc:
                raise AnalysisFailed.build(analyzer, STEP_LIST_REPO_FILES, str(exc), self.repo_root, None) from exc

    def _fingerprint(self, walk: SourceWalk) -> _Fingerprint:
        racy_paths = walk.racy_paths(self.repo_root, self._clock())
        racy = bool(racy_paths)
        digest = hashlib.sha256(usedforsecurity=False)
        # A config edit can change what the analyzers do with the same files.
        digest.update(self._config_digest().encode())
        digest.update(walk.stamps().encode())
        racy_digest = content_digest(racy_paths) if racy else None
        return _Fingerprint(
            digest.hexdigest(),
            racy,
            walk.files,
            racy_paths=racy_paths,
            racy_digest=racy_digest,
            walk_failed=bool(walk.problems),
            walk=walk,
        )

    def _backend_fingerprint(self, analyzer: str, config: Config, visible: AbstractSet[str]) -> _Fingerprint:
        backend = config.require_backend()
        package = self.repo_root / backend.source_dir
        with self._step(analyzer, STEP_WALK_BACKEND):
            if not package.is_dir():
                rel = code_paths.rel_posix(package, self.repo_root)
                raise AnalysisFailed.build(
                    analyzer,
                    STEP_WALK_BACKEND,
                    f"backend package directory {rel} not found",
                    self.repo_root,
                    rel,
                )
            return self._fingerprint(backend_walk(self.repo_root, backend, visible))

    def _frontend_fingerprint(self, analyzer: str, config: Config, visible: AbstractSet[str]) -> _Fingerprint:
        from stack_intel import route_map

        frontend = config.require_frontend()
        root = self.repo_root / frontend.root
        with self._step(analyzer, STEP_WALK_FRONTEND):
            if not root.is_dir():
                return _Fingerprint(f"missing:{self._config_digest()}", racy=False, files=(), present=False)
            walk = walk_sources(
                self.repo_root,
                root,
                code_paths.TS_SUFFIXES,
                # package.json `imports` and `type` change module resolution, and the dependencies and names of
                # every package.json decide which import is a package.
                [rel for rel in (frontend.tsconfig, frontend.lockfile) if rel]
                + [posixpath.join(frontend.root, "package.json"), *route_map.package_manifests(visible)],
                "fingerprint frontend sources",
                visible,
                # The same walk the routes scan does, so build output and dot directories are never scanned.
                generated_parent=root,
                dot_directories=False,
            )
            return self._fingerprint(walk)

    def _scan_configs_settled(self) -> bool:
        configs = self._scan_configs
        return configs is None or configs.confirm(self._clock())

    def _backend_model(
        self, analyzer: str, config: Config, key: _Fingerprint, visible: AbstractSet[str]
    ) -> BackendModel | CapturedApp:
        if self._model is not None and self._model_key is not None and settled(self._model_key, key):
            self._model_key = key
            return self._model
        previous = getattr(self._model, "sources", None)
        with self._step(analyzer, STEP_BUILD_GRAPH), timings.span("backend model"):
            model = self.analyzers.build_backend_model(self.repo_root, config.require_backend(), previous, visible)
        self._model, self._model_key = model, key
        return model

    def get_backend_model(self) -> BackendModel:
        with self._lock:
            config = self.config("di_map")
            self._require_static(config)
            visible = self._repo_files("di_map").files
            return cast(
                "BackendModel",
                self._backend_model("di_map", config, self._backend_fingerprint("di_map", config, visible), visible),
            )

    def get_di(self) -> dict[str, Any]:
        with self._lock:
            return self._get_di(None)

    def _require_static(self, config: Config) -> None:
        if config.backend is not None and config.backend.source == "capture":
            raise NotAnalysed(config.display)

    def _get_di(self, visible: AbstractSet[str] | None) -> dict[str, Any]:
        """`get_di`, reusing ``visible`` when the caller already listed the files."""
        started = time.perf_counter()
        try:
            config = self.config("di_map")
            config.require(*ANALYZER_TABLES["di_map"])
            self._require_static(config)
            if visible is None:
                visible = self._repo_files("di_map").files
            key = self._backend_fingerprint("di_map", config, visible)
            model = self._backend_model("di_map", config, key, visible)
            if self._di is not None and self._di_model is model:
                return self._di
            with self._step("di_map", STEP_RESOLVE_DEPS):
                result = self.analyzers.build_di(model)
        except NotConfigured, NotAnalysed:
            raise
        except Exception as exc:
            self._record_failure("di_map", exc)
            raise
        self._di, self._di_model, self._di_digest = result, model, key.digest
        self._record_success("di_map", started, complete=bool(result.get("complete")))
        return result

    def _routes_cache_key(
        self, backend: _Fingerprint, frontend: _Fingerprint, toolchain: Toolchain
    ) -> tuple[object, ...]:
        return (backend.digest, *self._scan_cache_key(frontend, toolchain))

    def _scan_cache_key(self, frontend: _Fingerprint, toolchain: Toolchain) -> tuple[object, ...]:
        return (frontend.digest, self._toolchain_key(toolchain))

    def _frontend_scan(
        self,
        config: Config,
        backend: _Fingerprint,
        frontend: _Fingerprint,
        toolchain: Toolchain,
        visible: AbstractSet[str],
    ) -> tuple[BackendModel | CapturedApp, FrontendScan | FrontendUnavailable, bool]:
        """(model, scan, scanned). Reuses the cached scan while its sources and
        the toolchain are unchanged; otherwise the helper runs in a worker
        thread while this thread builds (or reuses) the backend model.

        A missing frontend or an unusable toolchain is cached like a scan: the
        key changes when either is fixed. A raised error never reaches the
        cache, and `get_routes` drops a crashed-helper scan.
        """
        key = self._scan_cache_key(frontend, toolchain)
        built = self._scan_built
        if (
            self._scan is not None
            and self._scan_key == key
            and built is not None
            and settled(built, frontend)
            and self._scan_configs_settled()
        ):
            return self._backend_model("route_map", config, backend, visible), self._scan, False
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                contextvars.copy_context().run,
                self.analyzers.scan_frontend,
                self.repo_root,
                config.require_frontend(),
                toolchain,
                list(frontend.files),
            )
            model = self._backend_model("route_map", config, backend, visible)
            with self._step("route_map", STEP_ROUTES_HELPER):
                scan = future.result()
        self._scan, self._scan_key, self._scan_built = scan, key, frontend
        reads = getattr(scan, "config_reads", None)
        self._scan_configs = None if reads is None else _ScanConfigs(reads)
        return model, scan, True

    def get_routes(self) -> dict[str, Any]:
        """Routes JSON v3. The TypeScript helper runs in a worker thread while this
        thread builds (or reuses) the backend model, so a cold call costs about
        the slower of the two plus matching. After a backend-only edit the
        cached frontend scan is reused, so only the model and matching rerun.
        """
        with self._lock, one_listing():
            started = time.perf_counter()
            try:
                config = self.config("route_map")
                config.require(*ANALYZER_TABLES["route_map"])
                visible = self._repo_files("route_map").files
                backend = self._backend_fingerprint("route_map", config, visible)
                frontend = self._frontend_fingerprint("route_map", config, visible)
                toolchain = self.toolchain()
                key = self._routes_cache_key(backend, frontend, toolchain)
                if (
                    self._routes is not None
                    and self._routes_key == key
                    and self._routes_settled(backend, frontend)
                    and not self._routes_helper_crashed()
                ):
                    return self._with_unread(self._named_routes(self._routes, config, visible), config, visible)
                model, scan, scanned = self._frontend_scan(config, backend, frontend, toolchain, visible)
                with self._step("route_map", STEP_MATCH_ROUTES):
                    result = self.analyzers.build_routes(model, scan)
                named = self._with_unread(self._named_routes(result, config, visible), config, visible)
            except NotConfigured:
                raise
            except Exception as exc:
                self._record_failure("route_map", exc)
                raise
            self._routes, self._routes_key = result, key
            self._routes_built = (backend, frontend)
            diag = next((d for d in result["diagnostics"] if d.get("kind") == "frontend_unavailable"), None)
            self._routes_frontend = (
                None if diag is None else routes_frontend_problem(diag, toolchain, frontend_present=frontend.present)
            )
            if self._routes_helper_crashed():
                # A crash may be transient, so the next routes call runs the
                # helper again instead of replaying the failure; the result
                # stays cached only for status to report.
                self._scan = self._scan_key = None
            # A reused scan says nothing new about the helper: a later crash
            # must not be cleared by a run that never started it.
            if scanned and self._routes_frontend is not None and self._routes_frontend.code == HELPER_FAILED:
                self._helper_failures[ROUTES_MODE] = self._routes_frontend
            elif scanned and self._routes_frontend is None and toolchain.available:
                self._helper_failures.pop(ROUTES_MODE, None)
            self._record_success("route_map", started, complete=bool(result.get("complete")))
            return named

    def _with_unread(self, result: dict[str, Any], config: Config, visible: AbstractSet[str]) -> dict[str, Any]:
        """``result`` with one limitation naming the files outside the frontend that may call the backend, reused
        while the result and the files that may hold script are unchanged.
        """
        if any(d.get("kind") == "frontend_unavailable" for d in result["diagnostics"]):
            return result
        # shape_frontend imports this module.
        from stack_intel.shape_frontend import SCRIPT_SUFFIXES, name_unread

        rels = tuple(sorted(rel for rel in visible if rel.endswith(SCRIPT_SUFFIXES)))
        stamps = self._stamps(rels)
        memo = self._unread
        if memo is not None and memo[0] is result and memo[1] == rels and _unchanged(memo[2], stamps):
            return memo[3]
        named = name_unread(result, self.repo_root, config, self._repo_files("route_map"))
        self._unread = (result, rels, stamps, named)
        return named

    def _named_routes(self, result: dict[str, Any], config: Config, visible: AbstractSet[str]) -> dict[str, Any]:
        """``result`` split by `route_strings.name_orphans`, reused while the
        result, the config and every file the search read are unchanged.
        """
        if any(d.get("kind") == "frontend_unavailable" for d in result["diagnostics"]):
            return result
        inner, outer = route_strings.search_files(visible, route_strings.search_roots(config))
        searched = (*inner, *outer)
        memo = self._named
        if (
            memo is not None
            and memo.source is result
            and memo.config_digest == self._config_digest()
            and memo.searched == searched
            and all(
                _unchanged(built, self._stamps(rels))
                for built, rels in zip(memo.stamps, (searched, memo.extra), strict=True)
            )
        ):
            return memo.result
        before = self._stamps(searched)
        with self._step("route_map", STEP_SEARCH_ROUTE_STRINGS):
            naming = route_strings.name_orphans(result, self.repo_root, config, visible)
        extra = tuple(rel for rel in naming.read if rel not in set(searched))
        self._named = _NamedRoutes(
            result, self._config_digest(), searched, (before, self._stamps(extra)), extra, naming.result
        )
        return naming.result

    def _stamps(self, rels: Sequence[str]) -> _Fingerprint:
        """The stamps of ``rels``, with git's racy-clean check as `_fingerprint` makes it."""
        now = self._clock()
        digest = hashlib.sha256(usedforsecurity=False)
        racy: list[Path] = []
        for rel in rels:
            path = self.repo_root / rel
            stamp = _path_stamp(path)
            digest.update(f"{rel}\0{stamp}\n".encode("utf-8", "surrogateescape"))
            if stamp is not None and code_paths.is_racy(stamp, now):
                racy.append(path)
        return _Fingerprint(
            digest.hexdigest(),
            bool(racy),
            racy_paths=tuple(racy),
            racy_digest=content_digest(racy) if racy else None,
        )

    def _routes_helper_crashed(self) -> bool:
        return self._routes_frontend is not None and self._routes_frontend.code == HELPER_FAILED

    def _routes_settled(self, backend: _Fingerprint, frontend: _Fingerprint) -> bool:
        built = self._routes_built
        return (
            built is not None
            and settled(built[0], backend)
            and settled(built[1], frontend)
            and self._scan_configs_settled()
        )

    def routes_frontend_problem(self) -> FrontendProblem | None:
        """Why the last routes result has no frontend; None when it has one."""
        return self._routes_frontend

    def frontend_root_problem(self, analyzer: str = "jsx_usage") -> FrontendProblem | None:
        """`FRONTEND_NOT_FOUND` when the checkout has no configured frontend root,
        worded as the routes scan words it.
        """
        root = self.config(analyzer).require_frontend().root
        problem = ts_bridge.frontend_not_found_problem(self.repo_root, root)
        return None if problem is None else FrontendProblem.from_toolchain(problem)

    def resolve_root(self, root: str) -> Path:
        """``root`` as an absolute directory inside the repo; `InvalidRoot`, or
        `FrontendNotFound` for a root inside a frontend root the checkout lacks,
        which is a missing frontend rather than a mistyped root.
        """
        if "\x00" in root:
            raise InvalidRoot(root, f"root {root!r} contains a NUL character, which no path can hold")
        repo = self.repo_root.resolve()
        try:
            candidate = (self.repo_root / root).resolve()
        except _RESOLVE_ERRORS as exc:
            raise InvalidRoot(root, f"root {root!r} could not be resolved ({type(exc).__name__}: {exc})") from exc
        if candidate != repo and repo not in candidate.parents:
            raise InvalidRoot(root, f"root {root!r} resolves to {candidate.as_posix()}, outside the repository {repo}")
        if not candidate.is_dir():
            frontend = (repo / self.config("jsx_usage").require_frontend().root).resolve()
            missing = self.frontend_root_problem()
            if missing is not None and (candidate == frontend or frontend in candidate.parents):
                raise FrontendNotFound("jsx_usage", missing)
            raise InvalidRoot(root, f"root {root!r}: {candidate.as_posix()} is not a directory")
        return candidate

    def get_jsx_usage(
        self,
        component: str,
        root: Path,
        *,
        include_self_close: bool = True,
        include_tests: bool = False,
    ) -> JsxResult:
        """Every query walks its own root (git-visible files with the JSX
        suffixes) and reads the per-file facts cache, so an edit to any scanned
        file shows up next call.
        """
        with self._lock:
            frontend = self.config("jsx_usage").require_frontend()
            toolchain = self.toolchain()
            if not toolchain.available:
                raise ToolchainUnavailable(ts_bridge.incomplete_toolchain_problem(toolchain))
            visible = self._repo_files("jsx_usage").files
            found: list[problems.Problem] = []
            with self._step("jsx_usage", STEP_FACTS_HELPER):
                try:
                    usages = self.analyzers.find_jsx_usage(
                        component,
                        root,
                        facts=self._facts_cache(),
                        repo_root=self.repo_root,
                        frontend_root=frontend.root,
                        include_self_close=include_self_close,
                        include_tests=include_tests,
                        problems=found,
                        visible=visible,
                    )
                except ts_bridge.HelperError as exc:
                    raise self._helper_failed("jsx_usage", exc) from exc
            self._helper_failures.pop(FACTS_MODE, None)
            if not usages:
                from stack_intel.jsx_usage import resolve_root

                scanned = resolve_root(Path(root), self.repo_root).relative_to(self.repo_root.resolve()).as_posix()
                index = self._symbol_index(self.config("jsx_usage"))
                if (unread := index.unread_files(component, "frontend", jsx_root=scanned)) is not None:
                    found.append(unread)
            return JsxResult(list(usages), found)

    def symbol_side(self, side: str) -> str:
        """The side a ``side`` search covers under the current config
        (`symbol_resolve.configured_side`). Raises `NotConfigured`.
        """
        from stack_intel import symbol_resolve

        return symbol_resolve.configured_side(self.config(), side)[0]

    def resolve_symbol(self, name: str, *, side: str, kind: str | None, file_hint: str | None) -> SymbolResult:
        """`SymbolIndex.resolve`; ``side="frontend"`` raises `ToolchainUnavailable`
        without a toolchain, ``side="both"`` returns backend candidates marked
        incomplete. ``both`` without ``[frontend]`` searches Python only and
        adds a `not_configured` limitation.
        """
        from stack_intel import symbol_resolve

        with self._lock:
            config = self.config("symbol_resolve")
            searched, note = symbol_resolve.configured_side(config, side)
            if searched == "frontend" and (missing := self.frontend_root_problem("symbol_resolve")) is not None:
                raise FrontendNotFound("symbol_resolve", missing)
            index = self._symbol_index(config)
            with self._step("symbol_resolve", STEP_RESOLVE_SYMBOL):
                try:
                    result = index.resolve(name, side=searched, kind_filter=kind, file_hint=file_hint)
                except ts_bridge.HelperError as exc:
                    raise self._helper_failed("symbol_resolve", exc) from exc
            if note is not None:
                result = dataclasses.replace(result, problems=[*result.problems, note])
            if searched != "backend":
                frontend_problem = getattr(result, "frontend_problem", None)
                if getattr(frontend_problem, "code", None) == HELPER_FAILED:
                    self._helper_failures[FACTS_MODE] = FrontendProblem(
                        HELPER_FAILED,
                        str(getattr(frontend_problem, "message", "")),
                        getattr(frontend_problem, "missing", None),
                        str(getattr(frontend_problem, "fix", None) or HELPER_FAILED_FIX),
                    )
                elif frontend_problem is None:
                    self._helper_failures.pop(FACTS_MODE, None)
            return result

    def protocol_implementers(self, protocol: str | None, *, file_hint: str | None) -> ProtocolFound:
        """A `queries.ProtocolFound`: with ``protocol``, the classes listed against the Protocol it names
        (`protocol_match.Matcher.implementers`), else every Protocol with its members. Python files anywhere
        in the repository, with or without ``[backend]``.
        """
        from stack_intel import queries
        from stack_intel.protocol_match import Matcher

        with self._lock:
            index = self._symbol_index(self.config("protocol_implementers"))
            with self._step("protocol_implementers", STEP_MATCH_PROTOCOLS):
                found: list[problems.Problem] = []
                table = index.class_table(found)
                matcher = Matcher(table, index, found)

                def entry(rec: ClassRec) -> queries.ProtocolEntry:
                    spec = matcher.spec(rec)
                    shape = matcher.shape(rec)
                    params = shape.type_params if shape is not None else ()
                    return queries.ProtocolEntry(rec, params, spec.members, spec.open or spec.unreadable)

                if protocol is None:
                    listing = tuple(entry(rec) for rec in queries.listed_protocols(table.records, file_hint))
                    if not listing and (unread := index.unread_files("Protocol", "backend")) is not None:
                        found.append(unread)
                    return queries.ProtocolFound("listing", listing=listing, problems=tuple(found))
                protocols, others = queries.named_classes(table.records, protocol, file_hint)
                if len(protocols) > 1:
                    return queries.ProtocolFound("ambiguous", candidates=tuple(protocols), problems=tuple(found))
                if not protocols and others:
                    return queries.ProtocolFound(
                        "not_a_protocol",
                        protocol=queries.ProtocolEntry(others[0], (), ()),
                        candidates=tuple(others) if len(others) > 1 else (),
                        problems=tuple(found),
                    )
                if not protocols:
                    suggestions = tuple(queries.protocol_suggestions(table.records, protocol))
                    if (unread := index.unread_files(protocol, "backend")) is not None:
                        found.append(unread)
                    return queries.ProtocolFound("not_found", suggestions=suggestions, problems=tuple(found))
                lists = matcher.implementers(protocols[0])
                chosen = entry(protocols[0])
                return queries.ProtocolFound("found", protocol=chosen, implementers=lists, problems=tuple(found))

    def registry_lookup(self) -> Answer:
        """Every configured registry resolved (`registries.resolve`). Raises `NotConfigured` without
        ``[[registries]]``. The answer is kept while the registries and every Python file's stamp are
        unchanged; a stamp inside git's racy window is never trusted.
        """
        from stack_intel import registries
        from stack_intel.repo_modules import RepoModules

        with self._lock:
            config = self.config("registry_lookup")
            if not config.registries:
                raise NotConfigured(("registries",), config.display)
            index = self._symbol_index(config)
            with self._step("registry_lookup", STEP_RESOLVE_REGISTRIES), one_listing():
                if self._repo_modules is None or self._repo_modules.index is not index:
                    self._repo_modules = RepoModules(index, clock=self._clock)
                    self._registries = None
                modules = self._repo_modules.load()
                key = (config.registries, modules.stamps)
                if modules.stamps is not None and self._registries is not None and self._registries[0] == key:
                    return self._registries[1]
                answer = registries.resolve(index, modules, config.registries)
                self._registries = (key, answer)
                return answer

    def unread_python(self, name: str) -> list[Any]:
        """The `files_not_read` limitation of a Python answer that found nothing, if any."""
        with self._lock:
            unread = self._symbol_index(self.config("registry_lookup")).unread_files(name, "backend")
        return [] if unread is None else [unread]

    def symbol_refs(
        self, name: str, *, view: nav.View, at: str | None, file_hint: str | None, side: str
    ) -> nav.NavAnswer:
        """Where the name is used or who calls it: `nav_python.navigate` for a Python definition,
        `nav_ts.navigate` for a TypeScript one. With ``side="both"`` a name both languages define is
        ambiguous until ``at``, ``file_hint`` or ``side`` picks one.

        One deadline covers the wait for the lock, the scan, the index and the engine. TypeScript is
        asked only when a TypeScript or JavaScript file spells the name. A name Python defines never
        waits for TypeScript's index: it is read from the facts already held, and when the files
        that spell the name are not among them the answer is Python's, with a note. Otherwise the
        index is read by a helper process, inside the deadline. The lock is released before the
        engine starts.
        """
        from stack_intel import nav_python, nav_ts, symbol_resolve

        owner, leaf = nav.split_name(name)
        place = nav.parse_at(at) if at is not None else None
        beyond: str | None = None
        if place is not None:
            # Every side reads a place by its path in the repository, however it was typed.
            inside = code_paths.path_in(self.repo_root, place[0])
            if inside is None:
                beyond = f"`{leaf}` on {at} is not searched: {place[0]} is outside the repository"
                if not Path(place[0]).is_absolute():
                    beyond += "; a relative path is read from the repository root"
            else:
                place = (inside, place[1])
                at = f"{place[0]}:{place[1]}"
        seconds = nav_python.DEADLINE_S
        until = time.monotonic() + seconds
        if not self._lock.acquire(blocking=False):
            # The scan needs no lock, so a call that may end as busy reads the files while it waits.
            spelled = self._spelled_unlocked(name, side, until)
            if not self._lock.acquire(timeout=max(until - time.monotonic(), 0.0)):
                return nav.failure(
                    name,
                    view,
                    "engine_busy",
                    f"busy: another analysis of this repository ran for the whole {seconds:g} s; no engine was asked",
                    "ask again when it has answered",
                    target=None,
                    engine="",
                    identifiers=spelled,
                    strings=(),
                    comments=0,
                )
        problems: list[Any] = []
        python: list[nav.Candidate] = []
        in_python: list[nav.Candidate] = []
        typescript: list[nav.Candidate] = []
        owners: list[nav.Candidate] = []
        started: nav_ts.Started | None = None
        toolchain: Toolchain | None = None
        unread: nav_python.EngineProblem | None = None
        # The TypeScript files whose index is not built, when what is built gives an answer.
        unbuilt: nav_python.EngineProblem | None = None
        index_fix = nav_python.FIX_NONE

        def candidates(found: SymbolResult) -> list[nav.Candidate]:
            problems.extend(found.problems)
            return listed(found.candidates)

        def listed(found: Iterable[Any]) -> list[nav.Candidate]:
            return [nav.Candidate(c.file, c.start_line, c.kind, c.scope, c.container, c.signature) for c in found]

        def narrowed(options: Sequence[nav.Candidate], of: str | None) -> list[nav.Candidate]:
            hinted = [c for c in options if not file_hint or symbol_resolve.file_hint_matches(c.file, file_hint)]
            return nav.narrow(hinted, of)

        try:
            if beyond is not None:
                return nav.NavAnswer(name=name, view=view, status="not_found", detail=beyond)
            with one_listing():
                config = self.config("symbol_refs")
                searched, _ = symbol_resolve.configured_side(config, side)
                index = self._symbol_index(config)
                visible = self._repo_files("symbol_refs").files
                if place is not None and (
                    outside := nav_python.unsearched(self.repo_root, visible, name, view, place, searched)
                ):
                    return outside
                frontend = config.frontend
                at_typescript = place is not None and place[0].endswith(code_paths.TS_SUFFIXES)
                wants_typescript = searched == "frontend" or at_typescript
                with self._step("symbol_refs", STEP_RESOLVE_SYMBOL):
                    if searched != "frontend":
                        python = candidates(index.resolve(leaf, side="backend"))
                    if frontend is not None and searched != "backend" and (place is None or at_typescript):
                        started = nav_ts.begin(self.repo_root, visible, name, deadline_s=seconds, until=until)
                    if started is not None and started.spells:
                        toolchain = self.toolchain()
                    in_python = narrowed(python, owner)
                    if started is not None and toolchain is not None and toolchain.available:
                        # The index holds no property of an interface: the owner is asked for it.
                        owner_leaf = nav.split_name(owner)[1] if owner is not None else None
                        try:
                            index_fix = nav_ts.fix_index(leaf, kept=self._facts_cache().keeps())
                            # A script in a dot directory does not stop the wait for TypeScript, whose
                            # definition may be the application's, unless `file_hint` chose it.
                            answered = any(file_hint or not code_paths.in_dot_dir(c.file) for c in in_python)
                            if answered and not wants_typescript:
                                # Python has an answer, so TypeScript's is taken only as far as its
                                # index is built: no helper is started or waited for.
                                spelling = started.scanned.files
                                held, cold = index.typescript_held([leaf, *filter(None, [owner_leaf])], spelling)
                                typescript = listed(held[leaf])
                                if owner_leaf is not None and not narrowed(typescript, owner):
                                    owners = listed(held[owner_leaf])
                                if started.scanned.stopped_after is not None:
                                    unread = nav_python.EngineProblem(
                                        "scan_timeout",
                                        "the files that spell the name were not all read in time",
                                        nav_python.FIX_TIMEOUT,
                                    )
                                elif cold:
                                    unbuilt = nav_python.EngineProblem(
                                        "engine_unavailable",
                                        f"its index is not built for {len(cold)} of the {len(spelling)} files "
                                        f"that spell `{leaf}`",
                                        index_fix,
                                    )
                                    if not narrowed(typescript, owner) and not owners:
                                        unread = unbuilt
                            else:
                                with ts_bridge.helper_deadline(until):
                                    typescript = candidates(index.resolve(leaf, side="frontend"))
                                    if owner_leaf is not None and not narrowed(typescript, owner):
                                        owners = candidates(index.resolve(owner_leaf, side="frontend"))
                        except ToolchainUnavailable as exc:
                            unread = nav_ts.problem_of(exc, seconds, index_fix)
                        except ts_bridge.HelperError as exc:
                            self._helper_failed("symbol_refs", exc)
                            unread = nav_ts.problem_of(exc, seconds, index_fix)
        finally:
            self._lock.release()

        unparsed = {
            p.file: (
                f"is over the {code_paths.MAX_PARSE_SIZE // (1024 * 1024)} MiB parse limit"
                if p.kind == "oversized_code_file"
                else nav_python.NOT_PARSED
            )
            for p in problems
            if p.kind in _NOT_PARSED and p.file is not None
        }

        def answer_python() -> nav.NavAnswer:
            return nav_python.navigate(
                self.repo_root,
                name,
                python,
                visible,
                unparsed,
                view=view,
                at=at,
                file_hint=file_hint,
                deadline_s=seconds,
                until=until,
            )

        def answer_typescript(began: nav_ts.Started, tools: Toolchain, config: FrontendConfig) -> nav.NavAnswer:
            return nav_ts.navigate(
                self.repo_root,
                name,
                typescript,
                owners,
                visible,
                toolchain=tools,
                frontend_root=config.root,
                tsconfig=config.tsconfig,
                view=view,
                at=at,
                file_hint=file_hint,
                started=began,
            )

        def unchecked(found: nav.NavAnswer, why: str) -> nav.NavAnswer:
            return dataclasses.replace(found, unchecked=(*found.unchecked, f"TypeScript: {why}"))

        with self._step("symbol_refs", STEP_NAVIGATE):
            if started is None or frontend is None or toolchain is None:
                if wants_typescript:
                    where = f" on {place[0]}:{place[1]}" if place is not None else " in a TypeScript or JavaScript file"
                    answer = nav.NavAnswer(
                        name=name, view=view, status="not_found", detail=f"`{leaf}` is not written{where}"
                    )
                else:
                    answer = answer_python()
            elif unread is not None or not toolchain.available:
                # `navigate` answers for a missing toolchain: not proven, with the sites that spell the name.
                if unread is None:
                    answer = answer_typescript(started, toolchain, frontend)
                else:
                    answer = nav_ts.failure(name, view, started, unread, engine=nav_ts.engine_label(toolchain))
                if not wants_typescript and in_python:
                    answer = unchecked(answer_python(), f"{answer.detail}. Fix: {answer.fix}")
                elif not wants_typescript:
                    detail = f"no definition in Python; TypeScript not checked: {answer.detail}"
                    answer = dataclasses.replace(answer, detail=detail)
            elif wants_typescript or not in_python:
                found_typescript = narrowed(typescript, owner) or narrowed(owners, nav.split_name(owner or "")[0])
                answer = (
                    answer_typescript(started, toolchain, frontend)
                    if found_typescript or wants_typescript
                    else answer_python()
                )
            elif in_typescript := narrowed(typescript, owner):
                answer = nav.NavAnswer(
                    name=name, view=view, status="ambiguous", candidates=(*in_python, *in_typescript)
                )
            elif narrowed(owners, nav.split_name(owner or "")[0]):
                # Python has `Owner.member`, and TypeScript an `Owner`: only its checker knows the members.
                asked = answer_typescript(started, toolchain, frontend)
                theirs: tuple[nav.Candidate, ...] = asked.candidates if asked.status == "ambiguous" else ()
                if (target := asked.target) is not None:
                    theirs = (nav.Candidate(target.file, target.line, target.kind, "member", owner, target.header),)
                if theirs:
                    answer = nav.NavAnswer(name=name, view=view, status="ambiguous", candidates=(*in_python, *theirs))
                elif asked.status == "not_found":
                    answer = answer_python()
                else:
                    answer = unchecked(answer_python(), f"{asked.detail}. Fix: {asked.fix}")
            else:
                answer = answer_python()
        if unbuilt is not None and unread is None:
            answer = unchecked(answer, f"{unbuilt.detail}. Fix: {unbuilt.fix}")
        # A file that does not parse is in the answer as not checked when it spells the name, and
        # says nothing about it otherwise.
        # One language's miss says nothing about an answer the other one gave.
        found = answer.status != "not_found"
        kept = tuple(p for p in problems if p.kind not in _NOT_PARSED and not (found and p.kind == "files_not_read"))
        return dataclasses.replace(answer, problems=kept)

    def consumers(self, definitions: Sequence[Any]) -> list[nav.NavAnswer] | FrontendProblem:
        """Who uses each of ``definitions`` (`nav_ts.Definition`: TypeScript functions named by their
        place), in the callers view: one `nav` helper request for all, under `symbol_refs`'s deadline.
        The problem when the toolchain cannot run the helper.
        """
        from stack_intel import nav_ts

        with self._lock:
            frontend = self.config("route_map").require_frontend()
            visible = self._repo_files("route_map").files
            toolchain = self.toolchain()
        if not toolchain.available:
            return FrontendProblem.from_toolchain(ts_bridge.incomplete_toolchain_problem(toolchain))
        return nav_ts.navigate_many(
            self.repo_root,
            definitions,
            visible,
            toolchain=toolchain,
            frontend_root=frontend.root,
            tsconfig=frontend.tsconfig,
            view="callers",
        )

    def _spelled_unlocked(self, name: str, side: str, until: float) -> tuple[nav.Site, ...]:
        """Every place a file of ``side`` spells the name, read without the lock and without the
        config: what a call that never gets the lock can still say.
        """
        from stack_intel import nav_python, nav_ts

        try:
            visible = self.analyzers.list_repo_files(self.repo_root).files
        except RepoFilesError:
            return ()
        sites: list[nav.Site] = []
        if side != "frontend":
            sites.extend(nav_python.spelled_sites(self.repo_root, visible, name, until))
        if side != "backend":
            sites.extend(nav_ts.spelled_sites(self.repo_root, visible, name, until))
        return tuple(sites)

    def repo_status(self, tracked: Collection[str]) -> dict[str, Any] | None:
        """The `status` repo block: the Cargo workspace and Go modules with their toolchain pins, read
        from the tracked files as they are (through the doc index, which keeps them parsed by stamp),
        with no range check. None without either.
        """
        cargo = CargoProject(tracked, lambda rel: self._doc_index_cache().cargo_file(rel)).status()
        go = GoProject(tracked, lambda rel: self._doc_index_cache().go_file(rel)).status()
        return None if cargo is None and go is None else {"cargo": cargo, "go": go}

    def navigation_status(self) -> dict[str, Any]:
        """The `status` navigation block. It reads the installed engine's version and starts no process."""
        from stack_intel import nav_python

        installed = nav_python.installed_version()
        return {
            "engine": nav_python.ENGINE,
            "installed": installed,
            "tested": nav_python.TESTED_TY,
            "usable": installed == nav_python.TESTED_TY,
        }

    def get_doc_report(
        self,
        docs: Collection[str] | None = None,
        *,
        symbols: bool = False,
        keep_going: bool = False,
        hints: bool = True,
        lines: Mapping[str, Sequence[range]] | None = None,
        whole_reads: bool = False,
        prose_commands: bool = False,
        wanted: Loaded | None = None,
        history_for: Callable[[Draft], bool] | None = None,
    ) -> DocReportResult:
        """The docs-vs-code report (`doc_refs.DocReport`) for the current
        checkout, with its frontend problems (`DocReportResult`).

        Shares the DI cache with the DI tools and the symbol index with symbol
        search; the per-file Markdown and code-word caches live in the doc
        index. Resolution itself runs on every call. The agent instruction files
        are always in scope; without ``[docs]`` they are all there is, and
        `NotConfigured` is raised only when there are none. `AnalysisFailed`
        for a git failure and any analyzer error. Without ``[backend]`` there
        are no routes, and without ``[frontend]`` no pages and no TypeScript
        definitions; the report says so (`doc_refs`). Python definitions are
        always indexed.

        Frontend definitions only add definition locations (a frontend name
        still resolves through tracked code words), so a missing toolchain or
        a crashed helper is reported as a limitation inside the report and
        never as a diagnostic; ``frontend_problems`` keeps the diagnostic for
        lookups whose answer needs those locations. Both come from one run
        under the lock, so a concurrent call cannot pair one report with
        another run's problems.

        Problems of files git does not track are dropped, as the report drops
        their symbol rows, routes and pages (`doc_refs.untracked_path`): CI's
        checkout has no such files, so they would make a local report differ
        from CI's. A problem whose ``file`` is not a repository path (a module
        name, no file) is kept. Only the DI limitations that can hide a live
        route (`problems.BACKEND_ROUTE_GAP_KINDS`) reach the report: the others
        say nothing about whether a route exists.

        ``docs`` limits the report to those docs (repo-relative POSIX paths;
        one that is not a checked doc is left out): each of them gets the
        references and verdicts the full report gives it, and what is a
        verdict over every doc (`DocReport.only`) is left out. The routes and
        pages are read only when one of those docs names a route under the
        routes check, and the symbols only when one runs the symbols check,
        so a doc without route references never builds the backend model.
        ``symbols=True`` reads the symbols whatever those docs check, for a
        caller that reads ``report.symbols`` and ``frontend_problems`` itself.
        ``keep_going=True`` is for a caller that writes generated regions: a
        backend analysis that raises does not fail the report: a ``routes``
        region is then not generated, with the error as its reason.

        ``lines`` (with ``docs``) focuses the report on what an edit of those
        lines can break: of each doc it resolves only the links and the
        references on the doc's lines there (none but the links for a doc it
        does not name), each as the full report resolves it, and reads the
        routes and the symbols only when one of those references does
        (`DocReport.lines`). ``whole_reads`` still reads the routes and the
        symbols when the docs' report without ``lines`` would, so an analysis
        that fails, or a stale captured table, reaches the caller as it does
        without ``lines``.

        ``wanted`` (with ``docs``; None: every reference) leaves references out
        (`DocIndex.report`). Without ``wanted.routes`` the routes are not read
        (unless ``whole_reads``) and the backend model is not built for them;
        without ``wanted.symbols`` neither the symbol table (unless
        ``symbols`` or ``whole_reads``) nor the code words are read for them.

        ``hints=False`` leaves out the search for the commit that removed a
        name that passes (`doc_fixes.FixBuilder.apply`), for a caller that
        shows no detail or fix of a passing reference. ``prose_commands``
        keeps a code span such as `just works` as a command when no recipe or
        task has its word (`DocIndex.report`). ``history_for`` says which
        failing references git history is searched for
        (`doc_fixes.FixBuilder.apply`); a report with it is not kept.

        The full report is kept in memory and returned again while nothing it
        was built from has changed (`_ReportInputs`). Only a report of every
        doc with its hints is kept or returned from there: the tools that share
        it show the hints.
        """
        if lines is not None and docs is None:
            raise ValueError("lines needs the docs it focuses")
        if wanted is not None and docs is None:
            raise ValueError("wanted needs the docs it leaves references out of")
        with self._lock, one_listing():
            from stack_intel import agent_files, agent_json, doc_refs

            if wanted is None:
                wanted = doc_refs.EVERYTHING
            config = self.config("doc_refs")
            files = self._repo_files("doc_refs")
            with self._step("doc_refs", STEP_READ_DOC_CONFIG):
                agents = config.agents or AgentsConfig()
                instruction = frozenset(agent_files.instruction_scope(self.repo_root, files, agents))
                roots = agent_files.skill_roots(agents)
                if config.docs is None and not instruction and not agent_json.reference_files(files.files):
                    raise NotConfigured(("docs",), config.display)
                build = (
                    doc_rules.DocRefsConfig.from_config
                    if config.docs is not None
                    else doc_rules.DocRefsConfig.agents_only
                )
                doc_config = build(config, self.repo_root, instruction, roots)
            index = self._doc_index_cache()
            whole = docs is None and hints and not prose_commands and history_for is None
            inputs = self._report_inputs(config, files) if whole else None
            kept_report = self._kept_report
            if inputs is not None and kept_report is not None and kept_report.holds(inputs, files, doc_config, index):
                return kept_report.result
            probes = ProbeLog()
            files = dataclasses.replace(files, probes=probes)
            only = None if docs is None else frozenset(docs)
            needs_routes, needs_symbols = (
                doc_refs.EVERYTHING
                if only is None
                else (
                    index.needs(files, doc_config, only, None)
                    if whole_reads
                    else index.needs(files, doc_config, only, lines, wanted=wanted)
                )
            )
            needs_symbols = needs_symbols or symbols
            di, routes_error = _NO_DI, None
            if config.backend is not None and needs_routes:
                if keep_going and not self.runtime_compatible():
                    running, required = self.runtime_versions()
                    routes_error = (
                        f"Python {running} is older than the backend's {required}; run with Python >={required}"
                    )
                else:
                    try:
                        di = (
                            self._captured_doc_di(config, files)
                            if config.backend.source == "capture"
                            else self._doc_di(config, files.files)
                        )
                    except AnalysisFailed as exc:
                        if not keep_going:
                            raise
                        routes_error = exc.message.splitlines()[0]
            symbol_rows, symbol_problems, frontend_problems, unindexed = (
                self._doc_symbols(config) if needs_symbols else ([], [], [], None)
            )

            def kept(file: object) -> bool:
                return not doc_refs.untracked_path(files, file if isinstance(file, str) else None)

            extra = [_as_problem(row) for row in di["diagnostics"] if kept(row.get("file"))]
            route_diagnostics = [row for row in di["diagnostics"] if kept(row.get("file"))]
            route_gaps = [
                row
                for row in di["analysis_limitations"]
                if row.get("kind") in problems.BACKEND_ROUTE_GAP_KINDS and kept(row.get("file"))
            ]
            with self._step("doc_refs", STEP_RESOLVE_DOC_REFS):
                try:
                    report = index.report(
                        files,
                        di["routes"],
                        di["unmounted_routes"],
                        route_gaps,
                        symbol_rows,
                        frontend_available=unindexed is None,
                        config=doc_config,
                        extra_problems=list(dict.fromkeys(extra)),
                        pages=self._page_provider(config) if needs_routes else None,
                        only=only,
                        route_diagnostics=route_diagnostics,
                        routes_error=routes_error,
                        lines=lines,
                        loaded=doc_refs.Loaded(needs_routes, needs_symbols),
                        hints=hints,
                        index_problems=list(dict.fromkeys(p for p in symbol_problems if kept(p.file))),
                        prose_commands=prose_commands,
                        wanted=wanted,
                        history_for=history_for,
                        frontend_cause=None if unindexed is None else (unindexed.message, unindexed.fix),
                    )
                except RepoFilesError as exc:
                    raise AnalysisFailed.build(
                        "doc_refs", STEP_RESOLVE_DOC_REFS, str(exc), self.repo_root, None
                    ) from exc
            result = DocReportResult(report, frontend_problems)
            if inputs is not None:
                read = getattr(index, "last_read", None)
                self._kept_report = (
                    None
                    if read is None or not self._read_last(config)
                    else _KeptReport.of(result, inputs, files, probes, read, self._clock())
                )
            return result

    def _doc_di(self, config: Config, visible: AbstractSet[str]) -> Mapping[str, list[Any]]:
        """The four lists of the DI result that the docs check reads (`_NO_DI`'s keys).

        They are kept in the fact store under `RouteInputs`' digest, so a
        process that finds them there never builds the backend model. Every
        caller gets them as JSON gives them back, whether they were just built
        or read from the store. A result is stored only when it has no
        diagnostic (one may be a failure that clears), does not name this
        checkout's absolute path, and no source changed while it was built.
        """
        backend = config.require_backend()
        key = self._backend_fingerprint("di_map", config, visible)
        in_memory = (
            self._di is not None
            and self._di_model is self._model
            and self._model_key is not None
            and settled(self._model_key, key)
        )
        before = (
            None if in_memory or key.walk is None else RouteInputs.of(self.repo_root, backend, key.walk, self._clock())
        )
        if before is not None and before.digest is not None:
            stored = _doc_di_rows(self._store.get(DOC_DI_ROWS, before.digest))
            if stored is not None:
                return stored
        di = self._get_di(visible)
        if self._doc_di_from is not None and self._doc_di_from[0] is di:
            return self._doc_di_from[1]
        rows, storable = doc_di_rows(self.repo_root, di)
        self._doc_di_from = (di, rows)
        if before is None or before.digest is None or not storable or not self._model_read(before.racy):
            return rows
        # The key's digest holds the config: the build reads it again and may have met a newer one.
        after = self._backend_fingerprint("di_map", config, visible)
        if (
            self._read_last(config)
            and after.digest == key.digest
            and after.walk is not None
            and RouteInputs.of(self.repo_root, backend, after.walk, self._clock()) == before
        ):
            self._store.put(DOC_DI_ROWS, before.digest, rows)
        return rows

    def _model_read(self, files: tuple[tuple[str, str | None], ...]) -> bool:
        """Whether the model of the DI result holds each of ``files`` as a module parsed from the bytes
        of that digest. A stamp too recent to trust cannot show which bytes a build read; this does.
        """
        if not files:
            return True
        from stack_intel.py_sources import PySources
        from stack_intel.router_facts import CachedModule

        sources = getattr(self._di_model, "sources", None)
        if not isinstance(sources, PySources):
            return False

        read = {str(m.path): m.record.digest for m in sources.modules.values() if isinstance(m, CachedModule)}
        return all(digest is not None and read.get(path) == digest for path, digest in files)

    def _captured_doc_di(self, config: Config, files: RepoFiles) -> Mapping[str, list[Any]]:
        """`_doc_di`'s lists from the captured route table. A capture file git does not track is no table:
        CI's checkout has none, and its library routes are located at it, so the report would drop them.
        """
        from stack_intel import app_routes, route_map

        backend = config.require_backend()
        key = self._backend_fingerprint("doc_refs", config, files.files)
        captured = self._backend_model("doc_refs", config, key, files.files)
        capture_file = backend.capture.file if backend.capture is not None else ""
        # Before staleness: CI's checkout has no untracked file, so a stale one there is a missing one.
        if capture_file not in files.tracked and (self.repo_root / capture_file).is_file():
            captured = app_routes.stale(backend, *app_routes.untracked_reason(capture_file, files.files))
        return {
            "routes": [dict(route_map.backend_row(route)) for route in captured.routes],
            "unmounted_routes": [],
            "diagnostics": [],
            "analysis_limitations": [dict(problem.as_limitation()) for problem in captured.limitations],
        }

    def build_backend_at(self, backend: BackendConfig, root: Path, visible: AbstractSet[str]) -> BackendModel:
        """The backend model of a copy of this checkout written at ``root`` (``doc_impact_facts.base_routes``
        writes the base commit's), on this runtime's builder where it has one, so a module with the same
        name, package flag and bytes as the work tree's is not parsed or analyzed again.
        """
        with self._lock:
            builds = self.analyzers.build_backend_model
            if isinstance(builds, _BackendBuilds):
                return builds.build_at(self.repo_root, backend, root, visible)
        from stack_intel import router_graph

        return router_graph.build_backend_model(
            root / backend.root,
            backend.package,
            backend.app,
            root,
            lock=backend.lock,
            library=backend.capture.file if backend.capture is not None else None,
            visible=visible,
            python_version_file=backend.python_version_file,
            store=self._store,
        )

    def _report_inputs(self, config: Config, files: RepoFiles) -> _ReportInputs:
        from stack_intel import route_map

        extras: list[str] = []
        if config.backend is not None:
            extras += _backend_extras(config.backend)
        if config.frontend is not None:
            frontend = config.frontend
            extras += [rel for rel in (frontend.tsconfig, frontend.lockfile) if rel]
            extras.append(posixpath.join(frontend.root, "package.json"))
            extras += route_map.package_manifests(files.files)
        now = self._clock()
        racy = False
        digest = hashlib.sha256(usedforsecurity=False)
        for rel in sorted({*files.files, *(_normalize_rel(rel) for rel in extras)}):
            path = self.repo_root / rel
            try:
                entry = path.lstat()
                # A symlink's own stamp does not change when its target does.
                target = path.stat() if stat.S_ISLNK(entry.st_mode) else None
            except OSError:
                digest.update(f"{rel}\0absent\n".encode("utf-8", "surrogateescape"))
                continue
            for st in (entry, target):
                if st is not None:
                    stamp = FileStamp.from_stat(st)
                    racy = racy or code_paths.is_racy(stamp, now)
                    digest.update(f"{rel}\0{stamp}\n".encode("utf-8", "surrogateescape"))
        toolchain = self._toolchain_key(self.toolchain()) if config.frontend is not None else ()
        return _ReportInputs(self._config_digest(), digest.hexdigest(), racy, _git_state(self.repo_root), toolchain)

    def _page_provider(self, config: Config) -> doc_rules.PageProvider:
        """The page provider for ``config``'s frontend, kept while its root and
        ``[frontend.pages]`` are unchanged so its facts stay cached.
        """
        if config.frontend is None:
            return doc_rules.NoPages()
        key = (config.frontend.root, config.frontend.pages)
        if self._pages is None or self._pages_key != key:
            self._pages = self.analyzers.make_pages(self.repo_root, config, self.toolchain, self._clock)
            self._pages_key = key
        return self._pages

    def get_agent_report(self) -> AgentReport:
        """The agent-file report for the current checkout. The conventional locations are checked with or
        without an ``[agents]`` table.
        """
        with self._lock:
            from stack_intel import agent_files

            agents = self.config("agent_files").agents or AgentsConfig()
            files = self._repo_files("agent_files")
            with self._step("agent_files", STEP_CHECK_AGENT_FILES):
                return agent_files.check(self.repo_root, agents, files)

    def _doc_index_cache(self) -> DocIndex:
        if self._doc_index is None:
            self._doc_index = self.analyzers.make_doc_index(self.repo_root, self._clock)
        return self._doc_index

    def _doc_symbols(
        self, config: Config
    ) -> tuple[list[Any], list[problems.Problem], list[problems.Problem], FrontendProblem | None]:
        """(symbol rows, Python index problems, frontend problems, why frontend
        definitions were not indexed, None when they were). The TypeScript helper runs in a
        worker thread while the Python index builds, as symbol search does
        with ``side="both"``. Python is indexed whatever the config says;
        without ``[frontend]`` TypeScript is not, and the toolchain is never
        probed.
        """
        index = self._symbol_index(config)
        backend: list[problems.Problem] = []
        frontend: list[problems.Problem] = []
        unavailable: FrontendProblem | None = None
        rows: list[Any] = []

        def scan_frontend() -> list[Any]:
            with timings.span("frontend scan"):
                return index.typescript_universe(frontend)

        # The span encloses the worker's, so it is listed first and its time is the phase's wall time.
        with timings.span("symbol index"), ThreadPoolExecutor(max_workers=1) as pool:
            # With this call's context, so the worker reads the report's own git listing (`one_listing`).
            run = contextvars.copy_context().run
            future = pool.submit(run, scan_frontend) if config.frontend is not None else None
            with self._step("doc_refs", STEP_INDEX_DOC_SYMBOLS):
                doc_index = self._doc_index_cache()
                symbols, code_words = index.python_universe(backend)
                for rel, stamp, words in code_words:
                    doc_index.seed_words(rel, stamp, words)
                rows.extend(symbols)
            if future is not None:
                with self._step("doc_refs", STEP_FACTS_HELPER):
                    try:
                        rows.extend(future.result())
                    except ToolchainUnavailable as exc:
                        unavailable = FrontendProblem.from_toolchain(exc.problem)
                    except ts_bridge.HelperError as exc:
                        unavailable = FrontendProblem.from_helper_error(exc)
                        self._helper_failures[FACTS_MODE] = unavailable
                    else:
                        self._helper_failures.pop(FACTS_MODE, None)
        if unavailable is not None:
            frontend.append(
                problems.diagnostic(
                    "frontend_unavailable",
                    stage=doc_rules.STAGE,
                    step=STEP_FACTS_HELPER,
                    file=unavailable.missing,
                    message=f"frontend definitions were not indexed: {unavailable.message}",
                    missing=unavailable.missing,
                    fix=unavailable.fix,
                    problem=unavailable.code,
                )
            )
        return rows, backend, frontend, unavailable

    def reset(self) -> None:
        """Drop every cache, so the next read rebuilds from source."""
        with self._lock:
            self._config = None
            self._model = self._model_key = None
            self._di = self._di_model = self._di_digest = None
            self._routes = self._routes_key = None
            self._routes_built = None
            self._named = self._unread = None
            self._scan = self._scan_key = None
            self._scan_built = None
            self._scan_configs = None
            self._routes_frontend = None
            self._helper_failures.clear()
            if isinstance(self.analyzers.build_backend_model, _BackendBuilds):
                self.analyzers.build_backend_model.clear()
            if self._facts is not None:
                self._facts.clear()
            self._symbols = self._symbols_layout = None
            self._repo_modules = self._registries = None
            if self._doc_index is not None:
                self._doc_index.clear()
            self._doc_index = None
            self._kept_report = None
            self._doc_di_from = None
            self._pages = self._pages_key = None
            with self._toolchain_lock:
                self._toolchain = None
            self.last_state.clear()

    def refresh(self) -> RefreshResult:
        """Drop every cache and rebuild now what the config configures: DI
        with ``[backend]``, routes with ``[backend]`` and ``[frontend]``.
        """
        with self._lock:
            self.reset()
            config = self.config()
            missing = config.missing(*ANALYZER_TABLES["route_map"])
            di = self.get_di() if config.backend is not None and config.backend.source == "static" else None
            routes = self.get_routes() if not missing else None
            built = [result for result in (di, routes) if result is not None]
            return RefreshResult(
                dependency_function_count=None if di is None else len(di["dependency_functions"]),
                di_route_count=None if di is None else len(di["routes"]),
                routes_summary=None if routes is None else dict(routes["summary"]),
                complete=all(bool(result["complete"]) for result in built) if built else None,
                diagnostics=_dedupe(d for result in built for d in result["diagnostics"]),
                limitations=_dedupe(lim for result in built for lim in result["analysis_limitations"]),
                frontend_problem=self._routes_frontend,
                not_configured=NotConfigured(missing, config.display) if missing else None,
            )

    def _load_counts(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, dict[str, Any]]]:
        """(counts, counts_error, counts_errors). Each analyzer runs in its own
        try, so one failure leaves the other's counts in place.
        """
        if not self.runtime_compatible():
            running, required = self.runtime_versions()
            error = {
                "error": "runtime_incompatible",
                "message": f"Python {running} is older than the backend's {required}; counts need DI and routes",
                "running": running,
                "required": required,
            }
            return None, error, {}
        counts: dict[str, Any] = {"di": None, "routes": None}
        errors: dict[str, dict[str, Any]] = {}
        loaders: tuple[tuple[str, Callable[[], dict[str, Any]]], ...] = (
            ("di", self.get_di),
            ("routes", self.get_routes),
        )
        for name, load in loaders:
            try:
                data = load()
            except NotConfigured as exc:
                analyzer = "di_map" if name == "di" else "route_map"
                errors[name] = {"error": "not_configured", "message": exc.describe(analyzer), **exc.fields()}
                continue
            except NotAnalysed as exc:
                errors[name] = {"error": "not_analysed", "message": str(exc)}
                continue
            except AnalysisFailed as exc:
                errors[name] = {
                    "error": "analysis_failed",
                    "message": exc.message,
                    "analyzer": exc.analyzer,
                    "step": exc.step,
                    "missing": exc.missing,
                }
                continue
            except Exception as exc:  # noqa: BLE001 -- one failure must not hide the other's counts
                errors[name] = {"error": "internal_error", "message": f"{name}: {type(exc).__name__}: {exc}"}
                continue
            frontend_problem = self._routes_frontend if name == "routes" else None
            if frontend_problem is not None:
                errors[name] = {"error": "frontend_unavailable", **frontend_problem.fields()}
                continue
            counts[name] = dict(data["summary"])
        return counts, None, errors

    def _revalidate(self, config: Config | None) -> tuple[bool, bool, RepoFiles | None]:
        """Drop caches whose sources changed; returns (di_fresh, routes_fresh,
        the git listing it compared, None when it had none).

        A cache and its analyzer state fall together, so status never reports a
        complete run next to a cache that no longer matches the sources. A cache
        whose sources are still inside the racy window is kept and reported as
        not fresh, because dropping it would show "not loaded" beside the run
        that just built it; once the window has passed, its content decides
        (`settled`), so it is either fresh again or dropped. Without a usable
        config or git listing nothing can be compared, so every cache drops.
        """
        backend: _Fingerprint | None = None
        frontend: _Fingerprint | None = None
        files: RepoFiles | None = None
        if config is not None:
            try:
                files = self._repo_files("di_map")
                visible = files.files
                if config.backend is not None:
                    backend = self._backend_fingerprint("di_map", config, visible)
                if config.frontend is not None:
                    frontend = self._frontend_fingerprint("route_map", config, visible)
            except AnalysisFailed:
                pass
        di_fresh = self._revalidate_di(backend)
        routes_fresh = self._revalidate_routes(backend, frontend)
        return di_fresh, routes_fresh, files

    def _revalidate_di(self, backend: _Fingerprint | None) -> bool:
        built = self._model_key
        fresh = backend is not None and built is not None and settled(built, backend)
        pending = backend is not None and built is not None and built.digest == backend.digest and backend.racy
        if not (fresh or pending):
            self._model = self._model_key = None
        if self._di is not None and (self._model is None or backend is None or self._di_digest != backend.digest):
            self._di = self._di_model = self._di_digest = None
            self.last_state.pop("di_map", None)
        return self._di is not None and fresh

    def _revalidate_routes(self, backend: _Fingerprint | None, frontend: _Fingerprint | None) -> bool:
        if self._routes is None:
            return False
        fresh = pending = False
        if (
            backend is not None
            and frontend is not None
            and self._routes_cache_key(backend, frontend, self.toolchain()) == self._routes_key
        ):
            fresh = self._routes_settled(backend, frontend)
            pending = not fresh and (backend.racy or frontend.racy)
        if not (fresh or pending):
            self._routes = self._routes_key = self._routes_built = None
            self._routes_frontend = None
            self.last_state.pop("route_map", None)
        return fresh

    def status(self, *, load_counts: bool = False) -> StatusSnapshot:
        """Cache health, completeness, toolchain and diagnostics, revalidated
        before reading. The probe never runs the TypeScript helper. A config
        that cannot be read is reported, not raised: status is how to see why.
        """
        with self._lock:
            config: Config | None
            try:
                config = self.config()
            except AnalysisFailed as exc:
                config, config_error = None, exc.message
            else:
                config_error = None
            counts: dict[str, Any] | None
            counts_error: dict[str, Any] | None
            counts_errors: dict[str, dict[str, Any]]
            counts, counts_error, counts_errors = (None, None, cast("dict[str, dict[str, Any]]", {}))
            if load_counts and config is not None:
                counts, counts_error, counts_errors = self._load_counts()
            di_fresh, routes_fresh, files = self._revalidate(config)

            loaded = [c for c in (self._di, self._routes) if c is not None]
            diagnostics = _dedupe(d for c in loaded for d in c["diagnostics"])
            limitations = _dedupe(lim for c in loaded for lim in c["analysis_limitations"])
            unconfigured = (
                set() if config is None else {name for name in ANALYZERS if config.missing(*ANALYZER_TABLES[name])}
            )
            states = {name: self.last_state.get(name, "not_run") for name in ANALYZERS if name not in unconfigured}
            fresh = {"di_map": di_fresh, "route_map": routes_fresh}
            complete: bool | None
            if any(s == "failed" for s in states.values()) or any(c["complete"] is False for c in loaded):
                complete = False
            elif states and all(fresh[name] and state == "complete" for name, state in states.items()):
                complete = True
            else:
                complete = None

            running = "{}.{}".format(*self.python_running[:2])
            required, compatible, version_file = None, None, None
            if config is not None:
                minimum, version_error = self._read_min_python()
                required = "{}.{}".format(*minimum)
                compatible = problems.runtime_is_compatible(minimum, self.python_running)
                if version_error is not None and config.backend is not None:
                    version_file = {"file": config.backend.python_version_file or "", "error": version_error}
            facts_stats = self._facts.stats() if self._facts is not None else None
            code = self.code_state()
            return StatusSnapshot(
                repo_root=str(self.repo_root),
                tool_dir=str(self.tool_dir),
                git_sha=self.git_sha(),
                complete=complete,
                code_stale=code.stale,
                python=sys.version.split()[0],
                executable=sys.executable,
                runtime_compatible=compatible,
                python_version_file=version_file,
                python_running=running,
                python_required=required,
                diagnostics=diagnostics,
                limitations=limitations,
                analyzers={
                    name: self._analyzer_status(name, configured=name not in unconfigured) for name in ANALYZERS
                },
                cache={
                    "backend_model": {"loaded": self._model is not None},
                    "di": {"loaded": self._di is not None, "fresh": di_fresh},
                    "routes": {"loaded": self._routes is not None, "fresh": routes_fresh},
                    "fact_store": self._store.stats(),
                },
                toolchain=(
                    toolchain_not_configured()
                    if config is not None and config.frontend is None
                    else toolchain_status(self.toolchain(), self.repo_root, facts_stats, self._helper_failures)
                ),
                counts=counts,
                counts_error=counts_error,
                counts_errors=counts_errors,
                code_unconfirmed=self.code_unconfirmed(code),
                fastapi={} if config is None or config.backend is None else self._fastapi_status(config.backend),
                library_capture=(
                    None
                    if config is None or config.backend is None
                    else self._library_status(config.backend, limitations)
                ),
                config={
                    "path": code_paths.rel_posix(self.config_file.path, self.repo_root),
                    "error": config_error,
                    "tables": None if config is None else list(config.tables),
                },
                navigation=self.navigation_status(),
                repo=None if files is None else self.repo_status(files.tracked),
            )

    def _fastapi_status(self, backend: BackendConfig) -> dict[str, Any]:
        model = include_models.read(self.repo_root, backend.lock)
        return {
            "fastapi_version": model.fastapi_version,
            "include_model": model.kind,
            "include_model_reason": model.reason,
            "source": model.source,
            "summary": include_models.describe(model),
        }

    def _library_status(self, backend: BackendConfig, limitations: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The capture file as the analysis reads it now, what the loaded DI applied of it
        (None until it is built), and why it is stale. The status never builds anything.
        """
        capture = backend.capture
        if capture is None:
            return None
        view = library_view.read(self.repo_root, capture.file, app=backend.app, lock=backend.lock)
        file = view.capture
        return {
            "file": capture.file,
            "present": (self.repo_root / capture.file).is_file(),
            "app": file["app"] if file is not None else None,
            "distributions": dict(file["distributions"]) if file is not None else {},
            "entries": {
                "includes": len(file["includes"]) if file is not None else 0,
                "routes": sum(len(i["routes"]) for i in file["includes"]) if file is not None else 0,
                "dependencies": len(file["dependencies"]) if file is not None else 0,
            },
            "applied": None if self._di is None else self._di.get("library"),
            "problems": [p.message for p in view.problems],
            "stale": [lim["message"] for lim in limitations if lim["kind"] == "library_capture_stale"],
        }

    def _analyzer_status(self, name: str, *, configured: bool) -> dict[str, Any]:
        state = self.last_state.get(name, "not_run") if configured else "not_configured"
        return {
            "state": state,
            "last_step": self.failed_steps.get(name) if state == "failed" else None,
            "last_success_at": self.last_success_at.get(name),
            "last_runtime_ms": self.last_runtime_ms.get(name),
            "last_error": self.last_errors.get(name) if state == "failed" else None,
        }
