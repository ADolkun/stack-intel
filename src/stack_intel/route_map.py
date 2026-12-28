"""Frontend ↔ backend route map.

Backend routes come from the FastAPI router graph (``BackendModel.routes``, in
Starlette dispatch order). Frontend calls come from the TypeScript helper's
``routes`` mode, which resolves API clients, URL builders and constants with the
TypeScript checker. ``route_matching`` pairs them.

Usage:
    stack-intel dump routes              # human-readable output
    stack-intel dump routes --json       # routes JSON v3
    stack-intel dump routes --unmatched  # only unmatched routes and calls

Exit codes: 0 complete, 2 incomplete (diagnostics present), 1 refused or failed.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import posixpath
import sys
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast

from stack_intel import code_paths, fact_store, provision, queries, route_matching, route_strings, ts_bridge
from stack_intel import include_model as include_models
from stack_intel.backend_model import BackendModel, LiveRoute
from stack_intel.cli import Context
from stack_intel.code_paths import (
    TEST_DIR_SEGMENTS,
    TS_SUFFIXES,
    TS_TEST_FILE_RE,
    SourceFile,
    is_test_path,
    iter_source_files,
    rel_posix,
)
from stack_intel.config import CLIENTS_FIX, BackendConfig, Config, FrontendConfig, NotConfigured
from stack_intel.file_reads import read_regular_file
from stack_intel.problems import (
    Problem,
    diagnostic,
    incomplete_banner,
    limitation,
    limitations_banner,
    partition,
    runtime_refusal,
)
from stack_intel.repo_files import RepoFilesError, list_repo_files
from stack_intel.result_types import (
    SCHEMA_VERSION,
    BackendRouteRow,
    DiagnosticDict,
    FrontendCallRow,
    MatchBackendSide,
    MatchFrontendSide,
    MatchRow,
    RoutesCallJson,
    RoutesConfigReadsJson,
    RoutesResponse,
    RoutesResult,
    RoutesUnresolvedJson,
    library_row,
    mount_site_rows,
    route_where,
)
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.app_routes import CapturedApp

STAGE = "frontend routes"
WEBSOCKET_MARKER = "/ws/"
MAX_URL_VARIANTS = 16
MAX_EVAL_DEPTH = 32

# Unresolved reasons about the URL value (unresolved_frontend_path); the rest
# are about the call's shape (unparsed_frontend_callsite).
_URL_REASONS = frozenset(
    {"url_not_static", "url_not_path", "url_written", "url_assigned", "url_behind_path", "base_path_missing"}
)
# Helper `files_failed` steps -> diagnostic kind; an entry's own `kind`
# (parse_failed: the parser threw and the file was left out) wins.
_FAILED_STEP_KINDS = {
    "read file": "read_failed",
    "read tsconfig": "read_failed",
    "decode file": "decode_failed",
    "parse file": "typescript_syntax_error",
}
_FAILED_KINDS = frozenset({"parse_failed"})
_UNRESOLVED_TEXT = {
    "url_not_static": (
        "evaluate url",
        "the URL does not evaluate to a path (it starts with a value the analyzer cannot read)",
    ),
    "url_not_path": ("evaluate url", "the URL evaluates to text that does not start with /"),
    "url_written": ("read written url", "the URL reads a member that the program writes elsewhere"),
    "url_assigned": (
        "evaluate url",
        "the URL starts with a parameter that its function assigns again, so what it starts with is not known",
    ),
    "url_behind_path": (
        "evaluate url",
        "it sends the client's own URL behind a path that base_path does not name, so it is no route of its own",
    ),
    "base_path_missing": ("read base_path", "the client puts a path before its URL, which its config does not name"),
    "client_reference_not_called": ("read call", "the client is referenced without being called"),
    "instance_base_unknown": ("read call", "the instance is made here, with options that may set its baseURL"),
    "fetch_uncertain": (
        "read call",
        "what is called may be `fetch` or something else, so whether this is its request is unknown",
    ),
    "spread_arguments": ("read call", "the URL or init argument comes from a spread"),
    "options_not_object": ("read call", "the options argument is not an object literal with a url property"),
    "client_not_resolved": (
        "resolve client",
        "the type checker cannot tell what value it holds, so whether it is an API client is unknown",
    ),
    "client_ambiguous": ("resolve client", "the class declares both a static and an instance member with that name"),
    "client_subclassed": (
        "resolve client",
        "the client's class is extended, and a subclass may change the requests it makes",
    ),
    "dynamic_member": ("read call", "the client's class reads `this` with a computed key, which may call the client"),
}


# What the helper found that left a client unproven, by `written.how`.
_UNPROVEN_CLIENT = {
    "written": ("the program writes it elsewhere", "written at"),
    "unrun": ("loading its file may not run the export", "exported at"),
    "late": ("it is read before the line that exports it runs", "exported at"),
}


def _unresolved_message(rel: str, item: RoutesUnresolvedJson, why: str, reason: str) -> str:
    where = f"{rel}:{item.get('line')}"
    text = item.get("text", "")
    if reason == "client_not_resolved":
        # Not a failure: the callee's name matches a client and nothing proves otherwise.
        return f"{where}: could not resolve callee {item.get('client')}: {why} ({reason}): {text}"
    if reason == "base_path_missing" and item.get("paths_differ"):
        return (
            f"{where}: {item.get('client')}: the client puts different paths before its URL, so no one base_path "
            "fits all of its requests, and its calls are listed without them: give each path a client of its own, "
            f'or set `base_path = ""` to have the calls read as given ({reason})'
        )
    if reason == "base_path_missing":
        value = item.get("base_path")
        add = f"base_path = {json.dumps(value)}" if value else "base_path with the whole path"
        stripped = 'or `base_path = ""` where something strips that path before the backend'
        return (
            f"{where}: {item.get('client')}: {why}, so its calls are listed without it: add {add}, {stripped} "
            f"({reason})"
        )
    return f"{where}: {item.get('client')} call not matched: {why} ({reason}): {text}"


@dataclass(frozen=True)
class Wrapper:
    """A top-level function the helper proves passes its URL parameter on to a known client unchanged, as the
    ``call`` client it would be, or a method of a top-level class (``export`` is the class, ``member`` the method),
    as the ``method`` client it would be; ``via`` names the clients it goes through, innermost last, and
    ``endpoint_calls`` counts its non-test calls that are not a forward inside another wrapper. ``where_missing``:
    ``base_path`` is added only to a URL that lacks it. ``based_lines`` are its requests whose URL starts with the
    server's address, ``server_env`` the environment variable that address is read from, and ``server_origin`` the one
    written as its fallback: "" for the page's own, None where nothing says it. ``inners`` are the ``key`` of each
    wrapper it goes through. One that reads its URL from an object it is handed has the property in ``url_property``
    and the object's position in ``url_arg``: the ``options`` client it would be. ``method_property`` is where that
    object gives its method, or, where ``nested_method``, the init that may name it.
    """

    module: str
    export: str
    url_arg: int
    init_arg: int | None
    default_method: str
    base_path: str
    via: tuple[str, ...]
    line: int
    endpoint_calls: int
    member: str | None = None
    where_missing: bool = False
    based_lines: tuple[int, ...] = ()
    server_env: str | None = None
    server_origin: str | None = ""
    inners: tuple[tuple[str, str, str | None], ...] = ()
    url_property: str | None = None
    method_property: str | None = None
    nested_method: bool = False

    @property
    def key(self) -> tuple[str, str, str | None]:
        return self.module, self.export, self.member


@dataclass(frozen=True)
class MethodEntry:
    """The keys of a ``method`` client entry that name a refused method, short of the ``base_path`` that the
    ``field`` it builds its URLs from holds.
    """

    export: str
    member: str
    url_arg: int
    init_arg: int
    default_method: str
    field: str


@dataclass(frozen=True)
class RefusedWrapper:
    """A function that passes a parameter on to a known client, but not in a way init proves. ``hand``: a
    hand-written client entry can still name it. ``entry``: that entry but for its ``base_path``. ``replaced``: it
    replaces the global ``fetch`` and does not send what its caller gave.
    """

    file: str
    line: int
    name: str
    why: str
    hand: bool = False
    entry: MethodEntry | None = None
    replaced: bool = False


@dataclass(frozen=True)
class InstanceServer:
    """What the ``baseURL`` of a configured instance names: the path it puts before a URL, the environment variables
    the address comes from, each taken to hold an origin, and the hosts written out, "" for the page's own.
    """

    path: str
    variables: tuple[str, ...]
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class FrontendScan:
    """The helper's ``routes`` response, with paths made repo-relative and every
    helper problem converted to a registered diagnostic or limitation.
    """

    calls: list[dict[str, Any]]  # RoutesCallJson with `file` repo-relative
    problems: list[Problem]
    files_scanned: int
    typescript_version: str | None
    timings_ms: dict[str, int] = field(default_factory=dict)
    # On a kept scan, how long the reading it was kept from took.
    read_ms: int = 0
    # The name each configured client goes by in ``calls``, in the config's order.
    client_names: tuple[str, ...] = ()
    # None when the helper could not record them (no host filesystem API).
    config_reads: ConfigReads | None = None
    # The files the scan read that it was not given.
    program_reads: ConfigReads | None = None
    # Asked for by ``init`` alone (``propose_wrappers``).
    wrappers: tuple[Wrapper, ...] = ()
    refused_wrappers: tuple[RefusedWrapper, ...] = ()
    # ``(client label, file, line)`` of each call, or reference, the scan could not read.
    unresolved_reads: frozenset[tuple[str, str, int]] = frozenset()
    # ``(file, line)`` of each replacement of ``fetch`` that may change what is sent, which refuses nothing.
    unproven_patches: tuple[tuple[str, int], ...] = ()
    # ``(file, line, unsure)`` of each call that is or may be of the configured global ``fetch``.
    fetch_sites: tuple[tuple[str, int, bool], ...] = ()
    # Asked for by ``init``: for each configured client in order, what an instance's ``baseURL`` names.
    instance_servers: tuple[InstanceServer | None, ...] = ()


@dataclass(frozen=True)
class ConfigReads:
    """What a scan looked up: each file read with the SHA-256 of its bytes (None
    when it could not be read), each existence probe (``kind`` "file" or
    "directory") with its answer, and each path asked for its link with where
    it led inside the repository; for one led outside it or to an installed
    package, ``/``, the SHA-256 of what is there and the way there from the root. Other answers to the same
    lookups could give another reading.
    """

    files: tuple[tuple[Path, str | None], ...]
    probes: tuple[tuple[Path, str, bool], ...]
    links: tuple[tuple[Path, str | None], ...] = ()

    @classmethod
    def from_response(cls, raw: RoutesConfigReadsJson | None, root: Path) -> ConfigReads | None:
        if raw is None:
            return None
        real_root = root.resolve()
        return cls(
            files=tuple((Path(f["path"]), f["sha256"]) for f in raw["files"]),
            probes=tuple((Path(p["path"]), p["kind"], p["exists"]) for p in raw["probes"]),
            links=tuple((Path(k["path"]), _link_target(k["target"], real_root)) for k in raw.get("links", ())),
        )

    def to_row(self, root: Path) -> ConfigReads:
        """With every path relative to ``root``, to keep for another checkout."""
        return self._moved(lambda path: Path(os.path.relpath(path, root)))

    def from_row(self, root: Path) -> ConfigReads:
        return self._moved(lambda path: Path(os.path.normpath(root / path)))

    def _moved(self, move: Callable[[Path], Path]) -> ConfigReads:
        return ConfigReads(
            files=tuple((move(path), sha256) for path, sha256 in self.files),
            probes=tuple((move(path), kind, exists) for path, kind, exists in self.probes),
            links=tuple((move(path), target) for path, target in self.links),
        )


def _link_target(real: str, real_root: Path) -> str:
    # The helper gets the name as the disk has it and Python the name as written, which differ in case or accent form
    # where the filesystem takes either.
    path, root = Path(_folded(real)), Path(_folded(str(real_root)))
    if not path.is_relative_to(root) or "node_modules" in path.parts:
        # Another checkout may have another version of a package there, which the path does not tell. The way there
        # does: a copy of a base revision links the packages of the work tree it was made for, and what a config there
        # extends is read from that one.
        return f"/{code_paths.file_digest(Path(real))}/{os.path.relpath(path, root)}"
    return path.relative_to(root).as_posix()


def _same_link(kept: str | None, now: str) -> bool:
    """Whether a link that read as ``kept`` reads the same as ``now``. Where the way ``kept`` records stays in the
    root, the digest is enough: a copy of a base revision reaches the packages of its work tree by another way, and
    each file read there is checked through the copy.
    """
    if kept == now:
        return True
    if kept is None or not kept.startswith("/"):
        return False
    digest, _, way = kept[1:].partition("/")
    # The other way ends as this one does, unless the link leads to another version installed beside it.
    return now.startswith(f"/{digest}/") and now.endswith(f"/{way}") and way != ".." and not way.startswith("../")


def _folded(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


@dataclass
class ScanReads:
    """What a scan read that the frontend fingerprint does not cover: what its
    config reader and module resolution looked up, and its program's unlisted
    files (`ConfigReads`). They are only known once the helper has run, so they
    are checked against what the helper got, not against stamps taken before the
    scan: whoever keeps a scan stores these beside it and asks `confirm`.
    """

    root: Path
    config: ConfigReads | None
    program: ConfigReads | None = None
    # The stamps of the read files when their content last matched, once
    # they are past the racy window: equal stamps then confirm without a read.
    confirmed: str | None = None

    def confirm(self, now: int) -> bool:
        recorded = [reads for reads in (self.config, self.program) if reads is not None]
        for path, kind, exists in (probe for reads in recorded for probe in reads.probes):
            if (path.is_file() if kind == "file" else path.is_dir()) != exists:
                return False
        real_root = self.root.resolve()
        for path, target in (link for reads in recorded for link in reads.links):
            if not _same_link(target, _link_target(os.path.realpath(path), real_root)):
                return False
        files = [file for reads in recorded for file in reads.files]
        stamps = [(path, code_paths.path_stamp(path)) for path, _ in files]
        digest = hashlib.sha256(usedforsecurity=False)
        digest.update("\n".join(f"{path}\0{stamp}" for path, stamp in stamps).encode("utf-8", "surrogateescape"))
        key = digest.hexdigest()
        if key == self.confirmed:
            return True
        # No digest for a program file: the helper could not show that the compiler read what is there.
        if self.program is not None and any(sha256 is None for _, sha256 in self.program.files):
            return False
        # Stamps first, then content: an edit after the stamps changes them.
        if any(code_paths.file_digest(path) != sha256 for path, sha256 in files):
            return False
        if not any(stamp is not None and code_paths.is_racy(stamp, now) for _, stamp in stamps):
            self.confirmed = key
        return True


@dataclass(frozen=True)
class FrontendUnavailable:
    """The frontend could not be analyzed at all; the backend side is still usable."""

    message: str  # names the missing path or the failed operation
    missing: str | None
    fix: str
    problems: list[Problem] = field(default_factory=list)
    # The ts_bridge.ProblemCode behind it ("helper_failed" for a crashed helper),
    # "frontend_not_found" or "no_clients"; the diagnostic carries it as ``problem``.
    code: str | None = None

    def diagnostic(self) -> Problem:
        # The fix travels in its own field; renderers add it once.
        return diagnostic(
            "frontend_unavailable",
            stage=STAGE,
            step="analyze frontend",
            file=self.missing,
            message=self.message,
            missing=self.missing,
            fix=self.fix,
            problem=self.code,
        )

    @classmethod
    def from_problem(cls, problem: ts_bridge.ToolchainProblem, problems: list[Problem]) -> FrontendUnavailable:
        return cls(problem.message, problem.missing, problem.fix, problems, problem.code)


_DEPENDENCY_KEYS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_LOCAL_SPECS = ("workspace:", "file:", "link:", "portal:")


def package_manifests(visible: Collection[str]) -> list[str]:
    """Every git-visible ``package.json``: the ones the package names are read from (see ``declared_packages``)."""
    return sorted(rel for rel in visible if posixpath.basename(rel) == "package.json")


def declared_packages(repo_root: Path, frontend_root: str, visible: Collection[str]) -> list[str]:
    """The registry packages an import may name, whatever is installed: the dependencies that a ``package.json``
    between the frontend root and the repository root declares, less the workspace and local ones (``workspace:``,
    ``file:``, ``link:``, ``portal:``) and the name of any ``package.json`` of the repository, which CI would have
    no install to link.
    """
    manifests: dict[str, dict[str, object]] = {}
    for rel in package_manifests(visible):
        try:
            data = json.loads(read_regular_file(repo_root / rel, repo_root))
        except OSError, ValueError, RecursionError:
            continue
        if isinstance(data, dict):
            manifests[rel] = data
    local = {name for data in manifests.values() if isinstance(name := data.get("name"), str)}
    names: set[str] = set()
    directory = posixpath.normpath(frontend_root)
    while True:
        data = manifests.get(posixpath.join(directory, "package.json") if directory != "." else "package.json", {})
        for key in _DEPENDENCY_KEYS:
            if isinstance(table := data.get(key), dict):
                names.update(
                    name
                    for name, spec in table.items()
                    if not (isinstance(spec, str) and spec.startswith(_LOCAL_SPECS))
                )
        if directory == ".":
            break
        directory = posixpath.dirname(directory) or "."
    return sorted(names - local)


def routes_request(
    repo_root: Path,
    frontend: FrontendConfig,
    files: Sequence[SourceFile],
    *,
    packages: Sequence[str] = (),
    propose_wrappers: bool = False,
    set_aside_replaced: bool = False,
) -> dict[str, object]:
    """The ``routes`` helper request for these files (``protocol`` and the TS dir are added by ``run_helper``).

    URL builders are looked for in the modules of the configured clients: a
    client module exports the functions that name the paths its clients call.
    With ``propose_wrappers`` the helper also answers the functions that wrap a
    configured client (``init``'s proposal). With ``set_aside_replaced`` what a
    replaced ``fetch`` requests for its caller gives no call and no diagnostic.
    """
    builder_modules = dict.fromkeys(spec.module for spec in frontend.clients if spec.module is not None)
    flags = {"propose_wrappers": propose_wrappers, "set_aside_replaced": set_aside_replaced}
    extra = {name: True for name, asked in flags.items() if asked}
    return {
        **extra,
        "repo_root": str(repo_root),
        "frontend_root": str(repo_root / frontend.root),
        "tsconfig": None if frontend.tsconfig is None else str(repo_root / frontend.tsconfig),
        "files": [{"path": str(f.path), "is_test": is_test_path(f.rel)} for f in files],
        # For the files the helper reads that are not listed here.
        "test_rule": {"dirs": sorted(TEST_DIR_SEGMENTS), "name": TS_TEST_FILE_RE.pattern},
        "clients": [spec.as_request() for spec in frontend.clients],
        "builder_modules": list(builder_modules),
        "packages": list(packages),
        "websocket_marker": WEBSOCKET_MARKER,
        "limits": {"max_url_variants": MAX_URL_VARIANTS, "max_eval_depth": MAX_EVAL_DEPTH},
    }


def scan_frontend(
    repo_root: Path,
    frontend: FrontendConfig,
    toolchain: ts_bridge.Toolchain,
    files: Sequence[SourceFile] | None = None,
    *,
    run_helper: Callable[..., Mapping[str, Any]] = ts_bridge.run_helper,
    propose_wrappers: bool = False,
    set_aside_replaced: bool = False,
    store: fact_store.FactStore = fact_store.NO_STORE,
    wait: bool = True,
) -> FrontendScan | FrontendUnavailable:
    """Run the ``routes`` helper over the frontend, or take the scan ``store`` keeps of the same one (``kept_scan``).

    ``files`` defaults to every git-visible ``TS_SUFFIXES`` file under the
    frontend root (``RepoFilesError`` when git cannot list the repository). A
    missing frontend root, an unavailable toolchain or a failed helper run
    returns ``FrontendUnavailable`` instead of raising, so callers can still
    report the backend. So does a frontend with no clients, without a scan.
    """
    if not frontend.clients:
        message = "[frontend] has no [[frontend.clients]] entry, so no frontend call to the backend can be found"
        return FrontendUnavailable(message, None, CLIENTS_FIX, code=ts_bridge.NO_CLIENTS)
    frontend_root = repo_root / frontend.root
    missing_root = ts_bridge.frontend_not_found_problem(repo_root, frontend.root)
    if missing_root is not None:
        return FrontendUnavailable.from_problem(missing_root, [])
    walk_problems: list[Problem] = []
    visible = list_repo_files(repo_root).files
    if files is None:
        files = iter_source_files(
            frontend_root,
            TS_SUFFIXES,
            repo_root,
            walk_problems,
            stage=STAGE,
            generated_parent=frontend_root,
            visible=visible,
            # The app's requests: agent skills, CI scripts and Storybook make none of them.
            dot_directories=False,
        )
    if not toolchain.available:
        return FrontendUnavailable.from_problem(ts_bridge.incomplete_toolchain_problem(toolchain), walk_problems)
    request = routes_request(
        repo_root,
        frontend,
        files,
        packages=declared_packages(repo_root, frontend.root, visible),
        propose_wrappers=propose_wrappers,
        set_aside_replaced=set_aside_replaced,
    )
    scanned = frozenset(f.rel for f in files)

    def read() -> tuple[FrontendScan | FrontendUnavailable, RoutesResponse | None]:
        try:
            response = run_helper(toolchain, "routes", request, timeout_s=ts_bridge.ROUTES_TIMEOUT_S)
        except ts_bridge.ToolchainUnavailable as exc:
            return FrontendUnavailable.from_problem(exc.problem, []), None
        except ts_bridge.HelperError as exc:
            return FrontendUnavailable.from_problem(exc.problem(), []), None
        answer = cast("RoutesResponse", response)
        return _scan_from_response(answer, repo_root, frontend.root, scanned, []), answer

    if store is fact_store.NO_STORE:
        scan = read()[0]
    else:
        from stack_intel import kept_scan

        scan = kept_scan.kept(store, repo_root, request, files, toolchain, read, wait=wait)
    return dataclasses.replace(scan, problems=[*walk_problems, *scan.problems])


def _rel(path: str, repo_root: Path) -> str:
    return rel_posix(Path(path), repo_root)


def _relative_message(message: str, abs_path: str, rel: str) -> str:
    return message.replace(abs_path, rel) if abs_path else message


def _missing_module_message(rel: str, frontend_root: str, scanned: frozenset[str]) -> str:
    message = f"{rel}: API client module not found, so calls to its clients were not found"
    beside = posixpath.normpath(posixpath.join(frontend_root, rel))
    # Only a scanned file would load, so a gitignored one there is no fix.
    if beside != posixpath.normpath(rel) and beside in scanned:
        message += f"; did you mean {beside}? (`module` is repository-relative)"
    return message


def _unlisted(
    reads: RoutesConfigReadsJson | None, repo_root: Path, scanned: frozenset[str]
) -> RoutesConfigReadsJson | None:
    """The program's reads without the files the scan was given, whose stamps the caller holds."""
    if reads is None:
        return None
    return {**reads, "files": [f for f in reads["files"] if _rel(f["path"], repo_root) not in scanned]}


def _scan_from_response(
    response: RoutesResponse, repo_root: Path, frontend_root: str, scanned: frozenset[str], problems: list[Problem]
) -> FrontendScan:
    problems = list(problems)
    for module in response.get("missing_client_modules", []):
        rel, _, export = module.partition("#")
        message = (
            f"{rel}: client {export} is not declared in the module, so its calls were not found"
            if export
            else _missing_module_message(rel, frontend_root, scanned)
        )
        problems.append(
            diagnostic("frontend_client_module_missing", stage=STAGE, step="resolve client", file=rel, message=message)
        )
    for failed in response.get("files_failed", []):
        rel = _rel(failed["file"], repo_root)
        step = failed.get("step") or "extract calls"
        own = failed.get("kind")
        kind = own if own in _FAILED_KINDS else _FAILED_STEP_KINDS.get(step, "analysis_failed")
        message = _relative_message(failed.get("message", ""), failed["file"], rel)
        if kind == "typescript_syntax_error":
            message = f"{message}; results come from TypeScript's recovered tree"
        problems.append(diagnostic(kind, stage=STAGE, step=step, file=rel, message=message))
    for item in response.get("unresolved", []):
        rel = _rel(item["file"], repo_root)
        reason = item.get("reason", "url_not_static")
        step, why = _UNRESOLVED_TEXT.get(reason, ("read call", reason))
        if written := item.get("written"):
            at = f"{_rel(written['file'], repo_root)}:{written['line']}"
            placed = "written at"
            if reason == "client_not_resolved":
                cause, placed = _UNPROVEN_CLIENT[written.get("how", "written")]
                why = f"{cause}, so whether it is an API client is unknown"
            why = f"{why} (`{written['member']}`, {placed} {at})"
        kind = "unresolved_frontend_path" if reason in _URL_REASONS else "unparsed_frontend_callsite"
        problems.append(
            diagnostic(
                kind,
                stage=STAGE,
                step=step,
                file=rel,
                line=item.get("line"),
                message=_unresolved_message(rel, item, why, reason),
            )
        )
    for item in response.get("limitations", []):
        rel = _rel(item["file"], repo_root)
        problems.append(
            limitation(
                item["kind"],
                stage=STAGE,
                file=rel,
                line=item.get("line"),
                message=_relative_message(item.get("message", ""), item["file"], rel),
            )
        )
    calls = cast(
        "list[dict[str, Any]]", [{**call, "file": _rel(call["file"], repo_root)} for call in response.get("calls", [])]
    )
    wrappers = tuple(
        Wrapper(
            module=_rel(w["file"], repo_root),
            export=w["export"],
            url_arg=w["url_arg"],
            init_arg=w["init_arg"],
            default_method=w["default_method"],
            base_path=w["base_path"],
            via=tuple(w["via"]),
            line=w["line"],
            endpoint_calls=w["endpoint_calls"],
            member=w.get("member"),
            where_missing=w["where_missing"],
            based_lines=tuple(w["based_lines"]),
            server_env=w["server_env"],
            server_origin=w["server_origin"],
            inners=tuple((_rel(file, repo_root), export, member) for file, export, member in w["inners"]),
            url_property=w["url_property"],
            method_property=w["method_property"],
            nested_method=w["nested_method"],
        )
        for w in response.get("wrappers", [])
    )
    refused = tuple(
        RefusedWrapper(
            _rel(r["file"], repo_root),
            r["line"],
            r["name"],
            r["why"],
            r.get("hand", False),
            MethodEntry(**cast("dict[str, Any]", r["template"])) if "template" in r else None,
            r.get("replaced", False),
        )
        for r in response.get("refused_wrappers", [])
    )
    return FrontendScan(
        calls=calls,
        # A line may read a client several times, each read reporting the same thing.
        problems=list(dict.fromkeys(problems)),
        client_names=tuple(response.get("client_names", [])),
        unresolved_reads=frozenset(
            (item["client"], _rel(item["file"], repo_root), item["line"])
            for item in response.get("unresolved", [])
            if "client" in item
        ),
        fetch_sites=tuple(
            (_rel(p["file"], repo_root), p["line"], p["unsure"]) for p in response.get("fetch_sites", [])
        ),
        files_scanned=len(scanned),
        typescript_version=response.get("typescript_version"),
        timings_ms=dict(response.get("timings_ms") or {}),
        config_reads=ConfigReads.from_response(response.get("config_reads"), repo_root),
        program_reads=ConfigReads.from_response(
            _unlisted(response.get("program_reads"), repo_root, scanned), repo_root
        ),
        wrappers=wrappers,
        refused_wrappers=refused,
        unproven_patches=tuple((_rel(p["file"], repo_root), p["line"]) for p in response.get("unproven_patches", [])),
        instance_servers=tuple(
            None if s is None else InstanceServer(s["path"], tuple(s["variables"]), tuple(s["hosts"]))
            for s in response.get("instance_servers", [])
        ),
    )


def backend_row(route: LiveRoute) -> BackendRouteRow:
    return {
        "method": route.method,
        "path": route.path,
        "kind": route.kind,
        "handler": route.handler,
        "handler_id": route.handler_id,
        "file": route.file,
        "line": route.line,
        "mount": route.mount,
        "mount_sites": mount_site_rows(route.sites),
        "order": route.order,
        "library": library_row(route.library),
    }


def _backend_side(route: LiveRoute) -> MatchBackendSide:
    return {
        "method": route.method,
        "path": route.path,
        "handler": route.handler,
        "file": route.file,
        "line": route.line,
        "library": library_row(route.library),
    }


def _frontend_side(row: FrontendCallRow) -> MatchFrontendSide:
    return {
        "method": row["method"],
        "path": row["path"],
        "raw_path": row["raw_path"],
        "function": row["function"],
        "file": row["file"],
        "line": row["line"],
        "def_line": row["def_line"],
        "client": row["client"],
    }


_CallRow = tuple[FrontendCallRow, route_matching.FrontendUrl]


def frontend_rows(calls: Sequence[Mapping[str, object]]) -> list[_CallRow]:
    """One row per call and distinct URL variant.

    Rows dedupe on ``(file, line, column, method, path)``: two calls on
    the same line of different files, or at different columns of one line,
    stay separate; two variants of one call that prepare to the same path
    (``/squads?{q}`` and ``/squads``) collapse.
    """
    out: list[_CallRow] = []
    seen: set[tuple[str, int, int, str, str]] = set()
    for call in cast("Sequence[RoutesCallJson]", calls):
        kind = "websocket" if call["kind"] == "websocket" else "http"
        for variant in call.get("urls", []):
            url = route_matching.prepare_url(variant["parts"], call["method"], kind, variant.get("confidence", "exact"))
            path = route_matching.display_path(url)
            key = (call["file"], call["line"], call["column"], call["method"], path)
            if key in seen:
                continue
            seen.add(key)
            row: FrontendCallRow = {
                "method": call["method"],
                "path": path,
                "raw_path": call.get("raw", ""),
                "kind": call["kind"],
                "client": call.get("client"),
                "builder": call.get("builder"),
                "function": call.get("function"),
                "file": call["file"],
                "line": call["line"],
                "def_line": call.get("def_line"),
                "name_line": call.get("name_line"),
                "name_column": call.get("name_column"),
                "column": call["column"],
                "confidence": variant.get("confidence", "exact"),
                "origin": variant.get("origin", "literal"),
                "is_test": bool(cast("bool | None", call.get("is_test"))),
                "callee": call.get("callee"),
                "callee_line": call.get("callee_line"),
                "callee_column": call.get("callee_column"),
            }
            out.append((row, url))
    return out


@dataclass
class _Matched:
    matches: list[tuple[int, MatchRow]] = field(default_factory=list)  # (route order, row)
    orders: set[int] = field(default_factory=set)  # routes with a caller
    calls: set[tuple[str, int, int]] = field(default_factory=set)  # (file, line, column) with a route
    frontend_only: list[MatchFrontendSide] = field(default_factory=list)
    # Readings `match` drops for an exact one, at routes registered before it (`CompiledRoutes.readings`).
    earlier: list[tuple[int, MatchRow]] = field(default_factory=list)


def _match_rows(compiled: route_matching.CompiledRoutes, rows: list[_CallRow]) -> _Matched:
    """Match every frontend row; match rows come out in route order."""
    out = _Matched()
    for row, url in rows:
        found, earlier = compiled.readings(url)
        if not found:
            out.frontend_only.append(_frontend_side(row))
            continue
        out.calls.add((row["file"], row["line"], row["column"]))
        for m in found:
            out.orders.add(m.route.order)
            out.matches.append((m.route.order, _match_row(m, row)))
        out.earlier.extend((m.route.order, _match_row(m, row)) for m in earlier)

    def order(item: tuple[int, MatchRow]) -> tuple[int, str, int]:
        return item[0], item[1]["frontend"]["file"], item[1]["frontend"]["line"]

    out.matches.sort(key=order)
    out.earlier.sort(key=order)
    return out


def _match_row(m: route_matching.Match, row: FrontendCallRow) -> MatchRow:
    return {
        "backend": _backend_side(m.route),
        "frontend": _frontend_side(row),
        "confidence": m.confidence,
        "reason": m.reason,
    }


def _product_rows(calls: Sequence[Mapping[str, object]]) -> list[_CallRow]:
    """One (row, URL) per call and URL variant outside test files, by position."""
    rows = [(row, url) for row, url in frontend_rows(calls) if not row["is_test"]]
    rows.sort(key=lambda item: (item[0]["file"], item[0]["line"], item[0]["column"], item[0]["path"]))
    return rows


def _coverage(matched_routes: int, backend_routes: int) -> float:
    return round(matched_routes / backend_routes * 100, 1) if backend_routes else 0.0


def build_routes(model: BackendModel | CapturedApp, scan: FrontendScan | FrontendUnavailable) -> RoutesResult:
    """Routes JSON v3 from the backend model and a frontend scan.

    Test-file calls are counted in ``summary.test_calls_skipped`` and left out
    of ``frontend_calls`` and matching. When the frontend is unavailable the
    backend routes are still returned, every route is backend-only, and a
    ``frontend_unavailable`` diagnostic marks the result incomplete.
    """
    problems: list[Problem] = [*model.diagnostics, *model.limitations, *scan.problems]
    if isinstance(scan, FrontendUnavailable):
        problems.append(scan.diagnostic())
        calls: list[dict[str, Any]] = []
    else:
        calls = scan.calls
    test_calls = {(c["file"], c["line"], c["column"]) for c in calls if c.get("is_test")}
    rows = _product_rows(calls)
    compiled = route_matching.compile_backend(
        model.routes, redirect_slashes=model.redirect_slashes, starlette=model.starlette
    )
    matched = _match_rows(compiled, rows)

    found_diagnostics, found_limitations = partition(problems)
    diagnostics = [p.as_diagnostic() for p in found_diagnostics]
    limitations = [p.as_limitation() for p in found_limitations]
    complete = not diagnostics
    ordered = sorted(model.routes, key=lambda r: r.order)
    repository = [r for r in ordered if r.library is None]
    installed = [r for r in ordered if r.library is not None]
    matched_installed = {r.order for r in installed} & matched.orders
    matched_repository = matched.orders - matched_installed
    backend_routes = [backend_row(r) for r in repository]
    backend_only = [_backend_side(r) for r in repository if r.order not in matched.orders]
    call_ids = {(row["file"], row["line"], row["column"]) for row, _ in rows}
    coverage = _coverage(len(matched_repository), len(backend_routes)) if complete else None
    return {
        "schema_version": SCHEMA_VERSION,
        "complete": complete,
        "app": include_models.app_block(model),
        "diagnostics": diagnostics,
        "analysis_limitations": limitations,
        "backend_routes": backend_routes,
        "library_routes": [backend_row(r) for r in installed],
        "frontend_calls": [row for row, _ in rows],
        "matches": [m for _, m in matched.matches],
        "earlier_matches": [m for _, m in matched.earlier],
        "backend_only": backend_only,
        "backend_only_string_referenced": [],
        "frontend_only": matched.frontend_only,
        "unmounted_routes": [backend_row(r) for r in model.unmounted_routes],
        "summary": {
            "backend_routes": len(backend_routes),
            "library_routes": len(installed),
            "matched_library_routes": len(matched_installed),
            "frontend_calls": len(call_ids),
            "matched_routes": len(matched_repository),
            "matched_calls": len(matched.calls),
            "match_rows": len(matched.matches),
            "backend_only": len(backend_only),
            "backend_only_string_referenced": 0,
            "frontend_only": len(matched.frontend_only),
            "test_calls_skipped": len(test_calls),
            "coverage_pct": coverage,
        },
    }


def build_backend_model(repo_root: Path, backend: BackendConfig) -> BackendModel | CapturedApp:
    """The live backend model for the configured app, from the git-visible
    files, or with ``source = "capture"`` the captured route table. Raises
    ``RepoFilesError`` when git cannot list them.
    """
    from stack_intel import router_graph  # deferred: the CLI is the only caller that builds its own model

    if backend.source == "capture":
        from stack_intel import app_routes

        return app_routes.load(repo_root, backend, app_routes.WorkTree(repo_root, list_repo_files(repo_root).files))
    return router_graph.build_backend_model(
        repo_root / backend.root,
        backend.package,
        backend.app,
        repo_root,
        lock=backend.lock,
        library=backend.capture.file if backend.capture is not None else None,
        visible=list_repo_files(repo_root).files,
        python_version_file=backend.python_version_file,
    )


def compute_routes(
    repo_root: Path,
    config: Config,
    *,
    toolchain: ts_bridge.Toolchain | None = None,
    model_builder: Callable[[Path, BackendConfig], BackendModel | CapturedApp] | None = None,
) -> RoutesResult:
    """Build the backend model and scan the frontend concurrently, then match.

    The helper is a separate process, so the scan overlaps the backend
    build instead of adding to it.
    """
    backend, frontend = config.require_backend(), config.require_frontend()
    toolchain = toolchain or provision.find_toolchain(repo_root, frontend_root=frontend.root)
    with ThreadPoolExecutor(max_workers=1) as pool:
        scan_future = pool.submit(scan_frontend, repo_root, frontend, toolchain, store=fact_store.shared(repo_root))
        model = (model_builder or build_backend_model)(repo_root, backend)
        scan = scan_future.result()
    result = build_routes(model, scan)
    if any(d["kind"] == "frontend_unavailable" for d in result["diagnostics"]):
        return result
    # shape_frontend imports this module.
    from stack_intel.shape_frontend import name_unread

    files = list_repo_files(repo_root)
    named = route_strings.name_orphans(result, repo_root, config, files.files).result
    return cast("RoutesResult", name_unread(named, repo_root, config, files))


def _fmt_front(side: MatchFrontendSide) -> str:
    fn = side["function"] or "(module)"
    defined = f"def {side['def_line']} · " if side["def_line"] else ""
    return f"{fn}()  [{side['file']}:{defined}call {side['line']}]"


def without_frontend(result: RoutesResult) -> dict[str, Any]:
    """``result`` with the orphan lists and the counts that need the frontend set to null: a result whose
    frontend was not analyzed has every route unmatched, which says nothing about its callers.
    """
    summary = {**result["summary"], **dict.fromkeys(queries.FRONTEND_SUMMARY_KEYS)}
    orphans = dict.fromkeys(("backend_only", "backend_only_string_referenced", "frontend_only"))
    return {**result, **orphans, "summary": summary}


def print_report(result: RoutesResult, *, unmatched_only: bool = False, out: TextIO | None = None) -> None:
    """Human-readable route map. An incomplete result leads with its banner."""
    out = out or sys.stdout

    def w(text: str = "") -> None:
        print(printable(text), file=out)

    if result["diagnostics"]:
        print(incomplete_banner(result["diagnostics"]), file=out)
    shown = queries.report_limitations(result, {queries.ROUTE_LIST}, result["backend_routes"])
    if shown:
        print(limitations_banner(shown, total=len(result["analysis_limitations"])), file=out)
    if (unavailable := queries.frontend_unavailable_diagnostic(result)) is not None:
        # Without the frontend no route can be called backend-only: list the routes, claim no orphan.
        w()
        w(f"Backend routes ({len(result['backend_routes'])})")
        for r in result["backend_routes"]:
            w(f"  {r['method']:<7} {r['path']}  {r['handler']}()  [{r['file']}:{r['line']}]")
        w()
        w("Summary")
        w(f"  Backend routes:  {result['summary']['backend_routes']}")
        if result["summary"]["library_routes"]:
            w(f"  Library routes:  {result['summary']['library_routes']}")
        w(f"  Frontend:        not analyzed: {queries.frontend_problem_text(unavailable)}")
        return
    if not unmatched_only:
        w()
        w(f"Matched ({result['summary']['match_rows']} rows)")
        for m in result["matches"]:
            b, f = m["backend"], m["frontend"]
            tag = "" if m["confidence"] == "exact" else f"  (possible: {m['reason']})"
            w(f"  {b['method']:<7} {b['path']}  ←  {_fmt_front(f)}{tag}")
            w(f"          handler {b['handler']}()  [{route_where(b)}]")
    w()
    w(f"Backend only ({len(result['backend_only'])})")
    for r in result["backend_only"]:
        where = f"[{r['file']}:{r['line']}]"
        w(f"  {r['method']:<7} {r['path']}  {r['handler']}()  {where}{route_strings.mention_note(r)}")
    named = result["backend_only_string_referenced"]
    if named:
        w()
        w(f"Backend only, but named by a string ({len(named)})")
        for r in named:
            w(
                f"  {r['method']:<7} {r['path']}  {r['handler']}()  [{r['file']}:{r['line']}]  named at "
                f"{route_strings.site_labels(r['strings'])}"
            )
    w()
    w(f"Frontend only ({len(result['frontend_only'])})")
    for c in result["frontend_only"]:
        w(f"  {c['method']:<7} {c['path']}  {_fmt_front(c)}")
    s = result["summary"]
    w()
    w("Summary")
    named_count = (
        f", {s['backend_only_string_referenced']} named by a string" if s["backend_only_string_referenced"] else ""
    )
    w(
        f"  Backend routes:  {s['backend_routes']} ({s['matched_routes']} matched, "
        f"{s['backend_only']} backend-only{named_count})"
    )
    if s["library_routes"]:
        w(f"  Library routes:  {s['library_routes']} ({s['matched_library_routes']} matched)")
    w(
        f"  Frontend calls:  {s['frontend_calls']} ({s['matched_calls']} matched, {s['frontend_only']} unmatched rows, "
        f"{s['test_calls_skipped']} test-file calls skipped)"
    )
    coverage = "n/a (incomplete)" if s["coverage_pct"] is None else f"{s['coverage_pct']}% of backend routes"
    w(f"  Coverage:        {coverage}")
    bounds = queries.orphan_gaps(result).summary_bounds(s)
    loose = [f"{key} {queries.BOUND_WORDS[bound]}" for key, bound in bounds.items() if bound in queries.BOUND_WORDS]
    if loose:
        w(f"  Bounds:          {', '.join(loose)} (the findings above can move them)")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="print routes JSON v3")
    parser.add_argument(
        "--unmatched",
        action="store_true",
        help="only unmatched routes and calls; refused when the frontend was not analyzed",
    )


def _fix_suffix(d: DiagnosticDict) -> str:
    return f" Fix: {d['fix']}" if d.get("fix") else ""


def run(args: argparse.Namespace, context: Context) -> int:
    repo_root, config = context.repo_root, context.config
    try:
        config.require("backend", "frontend")
        backend = config.require_backend()
    except NotConfigured as exc:
        print(f"stack-intel: {exc.describe('dump routes')}", file=sys.stderr)
        return 1
    if (refusal := runtime_refusal(repo_root, backend.python_version_file)) is not None:
        print(refusal, file=sys.stderr)
        return 1
    try:
        result = compute_routes(repo_root, context.config)
    except RepoFilesError as exc:
        print(printable(f"stack-intel: {exc}"), file=sys.stderr)
        return 2
    unavailable = next((d for d in result["diagnostics"] if d["kind"] == "frontend_unavailable"), None)
    if args.unmatched and unavailable is not None:
        print(
            printable(
                "stack-intel: dump routes --unmatched: the frontend could not be analyzed, and backend-only and "
                f"frontend-only lists need both sides: {queries.frontend_problem_text(unavailable)}"
            ),
            file=sys.stderr,
        )
        return 2
    if args.json:
        print(json.dumps(result if unavailable is None else without_frontend(result), indent=2))
        if result["diagnostics"]:
            print(incomplete_banner(result["diagnostics"]), file=sys.stderr)
    else:
        print_report(result, unmatched_only=args.unmatched)
    for d in result["diagnostics"]:
        print(printable(f"  [{d['kind']}] {d['message']}{_fix_suffix(d)}"), file=sys.stderr)
    if result["diagnostics"]:
        return 2
    return 0
