"""``stack-intel capture``: record what installed code contributes to the app, for the analysis to apply.

Static analysis cannot see into installed code: a router a library factory
builds, the dependencies a library callable reads from its signature. This
command finds those gaps statically, imports the configured app once under the
configured Python (``[backend.capture]``), and writes what the running app
shows at exactly those places to ``.stack-intel/library-capture.json``.

    stack-intel capture              # write the file
    stack-intel capture --check      # compare with the committed file, write nothing
    stack-intel capture --if-stale   # write it only when a static check says it is stale
    stack-intel capture --python P   # use P instead of the configured interpreter

A dependency behind a router the capture fills shows only once that router is
applied, so the gaps are read again with the capture so far applied, until none
is new.

A gap the app could not fill (a router that is not wholly from installed code, an
include that did not run once), and an entry the analysis would not apply once
recorded, are written to the file's ``unfilled`` key by identity only (the reason
the app gives can hold a path of this machine, so it is printed and not stored).

``--if-stale`` runs the analysis's own checks with the file applied, importing
nothing, and starts the app only when one of them finds the file stale: the file
does not exist or is malformed, the analysis reports ``library_capture_stale``, a
gap has neither an entry nor an ``unfilled`` record, or an ``unfilled`` record
matches no gap. Otherwise it exits 0. It cannot see a change to anything the
library call's result depends on other than the text of the include's router
argument or the binding's expression; ``--check`` can.

With ``[backend] source = "capture"`` the app is one the static analysis cannot
assemble, so there are no gaps to fill: the command records the app's whole
route table under the file's ``app_routes`` key instead (``app_routes.py``),
with the digest of its inputs. ``--if-stale`` then compares that digest with
the inputs now, importing nothing, and ``--check`` imports the app again and
compares the tables, with the lock's fields taken from the committed one, and
checks the committed digest against the inputs now (``check_app_routes``).

It refuses (exit 2, nothing written) when an installed version of ``fastapi``
or of a captured distribution differs from the repository's lock, since the
file would describe code the lock does not install; for a captured app, when a
distribution the import read is not locked at its installed version
(``check_locked``). ``--check`` exit codes: 0 equal, 1 different, 2 could not run.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from stack_intel import app_routes, fact_store, library_capture, library_view, problems, runner, toolchain_pins
from stack_intel.config import LOCK_FIX, BackendConfig, CaptureConfig
from stack_intel.file_reads import read_regular_text
from stack_intel.library_capture import CaptureFormatError, LibraryCapture
from stack_intel.library_view import LibraryView
from stack_intel.terminal import printable, printable_lines

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import RouteInputs
    from stack_intel.backend_model import BackendModel
    from stack_intel.cli import Context
    from stack_intel.repo_files import RepoFiles
    from stack_intel.result_types import DiResult


NO_LOCK = f"[backend] lock is not set: the installed versions cannot be checked against a lock. Fix: {LOCK_FIX}"


class CaptureError(Exception):
    """The capture could not be made; the message says why."""


@dataclass(frozen=True)
class IncludeGap:
    file: str
    site: library_capture.IncludeSite


@dataclass(frozen=True)
class BindingGap:
    id: str  # module:name
    bound_to: str


@dataclass(frozen=True)
class Gaps:
    """What the static analysis could not see and the running app can show."""

    includes: tuple[IncludeGap, ...]
    bindings: tuple[BindingGap, ...]  # external dependency bindings
    externals: tuple[str, ...]  # dotted names of installed callables the package uses as dependencies


def _visible(repo_root: Path) -> AbstractSet[str]:
    from stack_intel.repo_files import RepoFilesError, list_repo_files

    try:
        return list_repo_files(repo_root).files
    except RepoFilesError as exc:
        raise CaptureError(str(exc)) from exc


def _analyze(
    repo_root: Path, backend: BackendConfig, library: LibraryView | None, visible: AbstractSet[str] | None = None
) -> tuple[BackendModel, DiResult]:
    from stack_intel import di_map, router_graph

    model = router_graph.build_backend_model(
        repo_root / backend.root,
        backend.package,
        backend.app,
        repo_root,
        lock=backend.lock,
        library=library,
        visible=_visible(repo_root) if visible is None else visible,
        python_version_file=backend.python_version_file,
        store=fact_store.shared(repo_root),
    )
    di = di_map.build_di(model)
    if di["diagnostics"]:
        rows = problems.diagnostic_rows(di["diagnostics"])
        raise CaptureError("\n".join([problems.incomplete_banner(di["diagnostics"]), *rows]))
    return model, di


def _gaps(model: BackendModel, di: DiResult) -> Gaps:
    modules = {module.rel: module for module in model.sources.modules.values()}
    gap_lines = {
        (limitation["file"], limitation["line"])
        for limitation in di["analysis_limitations"]
        if limitation["kind"] == "unresolved_include" and limitation["file"] is not None
    }
    includes: list[IncludeGap] = []
    for rel in sorted({file for file, _ in gap_lines}):
        module = modules.get(rel)
        if module is None:
            continue
        includes.extend(
            IncludeGap(rel, site)
            for site in library_capture.include_sites(module.tree)
            if (rel, site.line) in gap_lines
        )

    bindings: set[BindingGap] = set()
    externals: set[str] = set()
    for entry in di["dependency_functions"].values():
        # A binding the capture filled carries the definition it recorded. One bound to a FastAPI
        # security instance has a runtime_id without it and is still asked for, so a capture file
        # keeps the entries it had before the analysis knew those instances.
        if entry["kind"] == "external" and "library" not in entry:
            bindings.add(BindingGap(entry["id"], entry.get("bound_to", "")))
        elif "external" in entry:
            externals.add(entry["external"])
    return Gaps(tuple(includes), tuple(sorted(bindings, key=lambda gap: gap.id)), tuple(sorted(externals)))


def static_gaps(repo_root: Path, backend: BackendConfig, library: LibraryView | None = None) -> Gaps:
    """The fillable gaps of the backend, found without importing anything. ``library``
    is a capture to apply first: what is still a gap with it applied.
    """
    return _gaps(*_analyze(repo_root, backend, library))


Identity = tuple[str | int, ...]


def _gap_identities(gaps: Gaps) -> set[Identity]:
    """Each gap's identity, as the capture file keys an entry."""
    return {
        *(("include", gap.file, gap.site.router, gap.site.occurrence) for gap in gaps.includes),
        *(("binding", gap.id, gap.bound_to) for gap in gaps.bindings),
        *(("external", name) for name in gaps.externals),
    }


def _include_identity(entry: Mapping[str, Any]) -> Identity:
    return ("include", entry["file"], entry["router"], entry["occurrence"])


def _dependency_identity(entry: Mapping[str, Any]) -> Identity:
    if "binding" in entry:
        return ("binding", entry["binding"], entry["bound_to"])
    return ("external", entry["external"])


def _entry_identity(entry: Mapping[str, Any]) -> Identity:
    return _include_identity(entry) if "router" in entry else _dependency_identity(entry)


def _describe(identity: Identity) -> str:
    match identity:
        case ("include", file, router, occurrence):
            return f"include_router {router} #{occurrence} at {file}"
        case ("binding", binding, bound_to):
            return f"dependency {binding} (= {bound_to})"
        case _:
            return f"dependency {identity[1]}"


def stale_reasons(
    repo_root: Path, backend: BackendConfig, capture_config: CaptureConfig, *, keep_routes: bool = False
) -> list[str]:
    """Why the capture file needs refreshing, found without starting the app; empty when it is fresh.

    The file is applied as the analysis applies it, so whatever the analysis reports as
    stale is stale here. A gap the file has no entry for is stale unless the file records
    it as unfilled, and so is an unfilled record that matches no gap. With ``keep_routes``,
    a fresh file leaves the model's route rows in the fact store (`_keep_route_rows`).
    """
    from stack_intel import analysis_runtime

    visible: AbstractSet[str] | None = None
    before: RouteInputs | None = None
    if keep_routes:
        with contextlib.suppress(CaptureError):
            visible = _visible(repo_root)
            # Taken before the file is read and compared after the build, so the rows
            # are only kept for the inputs the model was built from.
            before = analysis_runtime.route_inputs(repo_root, backend, visible, time.time_ns())
    view = library_view.read(repo_root, capture_config.file, app=backend.app, lock=backend.lock)
    if malformed := [problem.message for problem in view.problems if problem.is_diagnostic]:
        return malformed
    if view.capture is None and not view.problems:
        return [f"{capture_config.file} does not exist"]
    model, di = _analyze(repo_root, backend, view, visible)
    reasons = [lim["message"] for lim in di["analysis_limitations"] if lim["kind"] == "library_capture_stale"]
    gaps = _gap_identities(_gaps(model, di))
    filled: set[Identity] = set()
    unfilled: set[Identity] = set()
    if view.capture is not None:
        filled = {_include_identity(entry) for entry in view.capture["includes"]}
        filled |= {_dependency_identity(entry) for entry in view.capture["dependencies"]}
        recorded = library_capture.unfilled_of(view.capture)
        unfilled = {_include_identity(entry) for entry in recorded["includes"]}
        unfilled |= {_dependency_identity(entry) for entry in recorded["dependencies"]}
    reasons += [
        f"{_describe(gap)} has no entry in {capture_config.file}" for gap in sorted(gaps - filled - unfilled, key=str)
    ]
    reasons += [
        f"{_describe(gap)} is recorded as not captured but is no longer a gap"
        for gap in sorted(unfilled - gaps, key=str)
    ]
    if before is not None and visible is not None and not reasons:
        _keep_route_rows(repo_root, backend, visible, before, di)
    return reasons


def _keep_route_rows(
    repo_root: Path, backend: BackendConfig, visible: AbstractSet[str], before: RouteInputs, di: DiResult
) -> None:
    """Store the rows the docs check reads from DI under the digest of the inputs, as the
    docs check stores them (``analysis_runtime._doc_di``), so the next ``doc-check`` or
    ``doc-impact`` finds them instead of building the model again. Not while a stamp is
    racy, and only when the inputs are the same after the build as before it.
    """
    from stack_intel import analysis_runtime

    rows, storable = analysis_runtime.doc_di_rows(repo_root, di)
    if not storable or before.digest is None or before.racy:
        return
    if analysis_runtime.route_inputs(repo_root, backend, visible, time.time_ns()) != before:
        return
    fact_store.shared(repo_root).put(analysis_runtime.DOC_DI_ROWS, before.digest, rows)


def _request(backend: BackendConfig, gaps: Gaps) -> dict[str, Any]:
    return {
        "package": backend.package,
        "includes": [{"file": gap.file, "start": gap.site.line, "end": gap.site.end_line} for gap in gaps.includes],
        "dependencies": [{"binding": gap.id} for gap in gaps.bindings]
        + [{"external": name} for name in gaps.externals],
    }


@dataclass
class _Recorded:
    """What the oracle recorded over one or more runs, and for each gap that is not filled a note and an ``unfilled``
    record.
    """

    includes: list[Any] = field(default_factory=list)
    dependencies: list[Any] = field(default_factory=list)
    callables: dict[str, Any] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    unfilled_includes: list[Any] = field(default_factory=list)
    unfilled_dependencies: list[Any] = field(default_factory=list)

    def add(self, gaps: Gaps, result: Mapping[str, Any]) -> None:
        for gap, record in zip(gaps.includes, result["includes"], strict=True):
            label = f"include_router at {gap.file}:{gap.site.line} ({gap.site.router})"
            if "reason" in record:
                self.notes.append(f"{label}: {record['reason']}")
                self.unfilled_includes.append(
                    {"file": gap.file, "router": gap.site.router, "occurrence": gap.site.occurrence}
                )
                continue
            self.callables.update(record["callables"])
            self.includes.append(
                {
                    "file": gap.file,
                    "router": gap.site.router,
                    "occurrence": gap.site.occurrence,
                    "routes": record["routes"],
                }
            )
        requested: list[dict[str, str]] = [{"binding": gap.id, "bound_to": gap.bound_to} for gap in gaps.bindings]
        requested += [{"external": name} for name in gaps.externals]
        for item, record in zip(requested, result["dependencies"], strict=True):
            if "reason" in record:
                self.notes.append(f"dependency {item.get('binding') or item['external']}: {record['reason']}")
                self.unfilled_dependencies.append(dict(item))
                continue
            self.callables.update(record["callables"])
            self.dependencies.append({**item, "id": record["id"], "sub": record["sub"]})
        self.versions.update(result["versions"])

    def move_unapplied(self, left: Gaps) -> bool:
        """Moves each recorded entry that is still among ``left``, the gaps remaining with the record applied,
        to the unfilled ones: the analysis does not apply it. Whether any moved.
        """
        keys = _gap_identities(left)
        moved = [entry for entry in (*self.includes, *self.dependencies) if _entry_identity(entry) in keys]
        for entry in moved:
            identity = _entry_identity(entry)
            self.notes.append(f"{_describe(identity)}: the analysis cannot apply what the app showed for it")
            if entry in self.includes:
                self.includes.remove(entry)
                self.unfilled_includes.append({key: entry[key] for key in ("file", "router", "occurrence")})
            else:
                self.dependencies.remove(entry)
                self.unfilled_dependencies.append(
                    {key: entry[key] for key in ("binding", "bound_to", "external") if key in entry}
                )
        return bool(moved)

    def capture(self, backend: BackendConfig) -> LibraryCapture:
        named = library_capture.named_callables(self.includes, self.dependencies)
        callables = {callable_id: location for callable_id, location in self.callables.items() if callable_id in named}
        used = {"fastapi", *(location["dist"] for location in callables.values())}
        for include in self.includes:
            used.update(route["location"]["dist"] for route in include["routes"])
        data: dict[str, Any] = {
            "format": library_capture.FORMAT,
            "app": backend.app,
            "distributions": {name: self.versions[name] for name in sorted(used)},
            "includes": self.includes,
            "dependencies": self.dependencies,
            "callables": callables,
        }
        if self.unfilled_includes or self.unfilled_dependencies:
            data["unfilled"] = {
                "includes": sorted(self.unfilled_includes, key=library_capture.include_key),
                "dependencies": sorted(self.unfilled_dependencies, key=library_capture.dependency_key),
            }
        return library_capture.from_json(data)


def check_versions(capture: LibraryCapture, repo_root: Path, backend: BackendConfig) -> None:
    """Raises ``CaptureError`` when an installed distribution is not the locked version."""
    if backend.lock is None:
        raise CaptureError(NO_LOCK)
    lock = repo_root / backend.lock
    try:
        locked = toolchain_pins.locked_versions(lock, tuple(capture["distributions"]), repo_root)
    except toolchain_pins.PinError as exc:
        raise CaptureError(str(exc)) from exc
    drift = [
        f"{name} {installed} is installed but {backend.lock} locks {locked[name]}"
        for name, installed in capture["distributions"].items()
        if installed != locked[name]
    ]
    if drift:
        directory = PurePosixPath(backend.lock).parent
        raise CaptureError(
            "the environment does not match the lock, so the capture would describe code the lock does not install: "
            + "; ".join(drift)
            + f". Run `uv sync --locked` in {directory} and capture again."
        )


def _settle(repo_root: Path, backend: BackendConfig, capture_config: CaptureConfig, recorded: _Recorded) -> Gaps:
    """The gaps left with ``recorded`` applied, after moving to the unfilled ones every entry the analysis
    does not apply. Moving one can hide a dependency behind it, so the gaps are read again until none moves.
    """
    while True:
        left = static_gaps(repo_root, backend, LibraryView(capture_config.file, recorded.capture(backend), ()))
        if not recorded.move_unapplied(left):
            return left


def make_capture(
    repo_root: Path, backend: BackendConfig, capture_config: CaptureConfig, python: Path
) -> tuple[LibraryCapture, list[str]]:
    """Runs the app under ``python`` and returns the capture of the gaps found statically, with notes on the unfilled
    ones.
    """
    arguments = [
        "--import-root",
        str(repo_root / backend.root),
        "--repo-root",
        str(repo_root),
        "--app",
        backend.app,
    ]
    recorded = _Recorded()
    gaps = static_gaps(repo_root, backend)
    asked: set[tuple[str, str]] = set()
    try:
        # A dependency behind a router the capture fills shows only once that router is applied, so the gaps
        # are read again until none is new. Each pass asks only gaps not asked before, and the gaps are finite.
        while True:
            result = runner.run_oracle(python, arguments, dict(capture_config.env), request=_request(backend, gaps))
            recorded.add(gaps, result)
            asked |= {("binding", gap.id) for gap in gaps.bindings} | {("external", name) for name in gaps.externals}
            later = _settle(repo_root, backend, capture_config, recorded)
            gaps = Gaps(
                (),
                tuple(gap for gap in later.bindings if ("binding", gap.id) not in asked),
                tuple(name for name in later.externals if ("external", name) not in asked),
            )
            if not gaps.bindings and not gaps.externals:
                break
        capture = recorded.capture(backend)
    except (runner.OracleRunError, CaptureFormatError) as exc:
        raise CaptureError(str(exc)) from exc
    check_versions(capture, repo_root, backend)
    return capture, recorded.notes


def _app_route(row: Mapping[str, Any], method: str, files: AbstractSet[str]) -> library_capture.AppRoute:
    """A route of the oracle's dump as the table records it: located in the repository when its ``def``
    is in one of ``files``, the ones git lists, and attributed to installed code when the oracle could.
    A ``def`` anywhere else, as in the standard library or an environment's packages (also one inside
    the repository), has a path that differs by machine, which is not recorded.
    """
    file, line, library = row.get("file"), row.get("line"), row.get("library")
    inside = library is None and isinstance(file, str) and isinstance(line, int) and file in files
    handler = str(row["handler_id"])
    route: library_capture.AppRoute = {
        "method": method,
        "path": str(row["path"]),
        "name": str(row.get("handler") or handler.rpartition(":")[2].rpartition(".")[2]),
        "handler": handler,
        "file": file if inside else None,
        "line": line if inside else None,
    }
    if library is not None:
        route["library"] = {"dist": library["dist"], "file": library["file"], "line": library["line"]}
    return route


def _of_this_machine(file: str | None) -> bool:
    """Whether a route's ``file`` is where one machine installed the code: an absolute path, or one into
    an environment inside the repository.
    """
    if file is None:
        return False
    path = PurePosixPath(file)
    return path.is_absolute() or not {"site-packages", "dist-packages"}.isdisjoint(path.parts)


def _route_table(
    result: Mapping[str, Any], inputs: app_routes.Inputs, recorded: app_routes.Recorded, files: AbstractSet[str]
) -> library_capture.AppRoutes:
    """The ``app_routes`` table of the oracle's ``--routes-only`` dump, in dispatch order."""
    ordered: list[tuple[tuple[int, int, int], library_capture.AppRoute]] = []
    mounts: list[library_capture.AppMount] = [
        {"path": mount["path"], "app": mount["app"], **({"static_files": True} if mount.get("static_files") else {})}
        for mount in result["mounts"]
        if mount["app"] != "FastAPI"
    ]
    for index, row in enumerate(result["routes"]):
        ordered.append(((row["order"], 1, index), _app_route(row, row["method"], files)))
    for index, row in enumerate(result["other_routes"]):
        if "handler_id" not in row:
            mounts.append({"path": row["path"], "app": row["kind"]})
            continue
        methods = ["WS"] if row["kind"] == "WebSocketRoute" else row["methods"]
        if not methods:
            mounts.append({"path": row["path"], "app": f"{row['kind']} of any method"})
        ordered.extend(((row["order"], 0, index), _app_route(row, method, files)) for method in methods)
    return {
        "inputs": inputs.digest,
        "input_ids": inputs.ids,
        "input_parts": inputs.parts,
        "input_files": list(recorded.files),
        "input_dirs": list(recorded.dirs),
        "input_module_dirs": list(recorded.module_dirs),
        "entry_points": list(recorded.projects),
        "input_distributions": list(recorded.distributions),
        "redirect_slashes": bool(result["redirect_slashes"]),
        "routes": [route for _, route in sorted(ordered, key=lambda item: item[0])],
        "mounts": mounts,
    }


def capture_app_routes(
    repo_root: Path,
    backend: BackendConfig,
    capture_config: CaptureConfig,
    python: Path,
    index: app_routes.Index | None = None,
) -> LibraryCapture:
    """Runs the app under ``python`` and returns a capture file holding its route table (``app_routes``),
    whose digest reads the work tree, or ``index`` when given: then everything the import read must be
    staged as it is in the work tree.
    """
    from stack_intel.repo_files import RepoFilesError, list_repo_files

    def work_tree(recorded: app_routes.Recorded) -> tuple[RepoFiles, app_routes.Inputs]:
        try:
            files = list_repo_files(repo_root)
            tree = app_routes.WorkTree(repo_root, files.files)
            return files, app_routes.inputs_digest(backend, capture_config, python, tree, recorded)
        except (RepoFilesError, app_routes.InputsUnknown) as exc:
            raise CaptureError(str(exc)) from exc

    try:
        have = app_routes.interpreter_version(python)
        want = app_routes.interpreter_version(repo_root / capture_config.python)
    except app_routes.InputsUnknown as exc:
        raise CaptureError(str(exc)) from exc
    if have != want:
        # The analysis reads the configured interpreter's version, so such a table would never be fresh.
        raise CaptureError(
            f"{python} is Python {have}, but [backend.capture] python {capture_config.python} is Python {want}; "
            "capture with an interpreter of the configured version"
        )
    lock = backend.lock
    if lock is None:
        raise CaptureError(NO_LOCK)
    changed = CaptureError("the code, lock or config changed while the app was imported; capture again")
    tree, before = work_tree(app_routes.Recorded())
    lock_before = _lock_id(repo_root, lock)
    arguments = ["--import-root", str(repo_root / backend.root), "--repo-root", str(repo_root)]
    if backend.package is not None:
        arguments += ["--package", backend.package]
    arguments += ["--app", backend.app, "--routes-only"]
    try:
        result = runner.run_oracle(python, arguments, dict(capture_config.env))
    except runner.OracleRunError as exc:
        raise CaptureError(str(exc)) from exc
    try:
        reads = app_routes.import_reads(repo_root, result["reads"], tree.files, tree.ignored)
    except RepoFilesError as exc:
        raise CaptureError(str(exc)) from exc
    if reads.refused:
        raise CaptureError(
            "the import read what the table's digest cannot cover, so a change to it could not make the table "
            f"stale: {', '.join(reads.refused)}. Make the build independent of it (for example through "
            "[backend.capture] env), or let git track it"
        )
    for rel, seen in reads.files.items():
        if seen is not None and hashlib.sha256(_bytes(repo_root, rel)).hexdigest() != seen:
            raise changed
    sources = app_routes.WorkTree(repo_root, tree.files)
    try:
        if stale := installed_stale(reads, sources):
            raise CaptureError(f"the installed metadata of {stale} is stale; run `uv sync`")
        own = app_routes.own_project(backend, sources)
    except app_routes.InputsUnknown as exc:
        raise CaptureError(str(exc)) from exc
    recorded = app_routes.Recorded(
        tuple(sorted(reads.files)),
        reads.dirs,
        tuple(sorted({*reads.projects, *filter(None, [own])})),
        reads.module_dirs,
        tuple(reads.distributions),
    )
    after, digest = work_tree(recorded)
    modules = set(reads.module_dirs)
    if (
        work_tree(app_routes.Recorded())[1].digest != before.digest
        or _lock_id(repo_root, lock) != lock_before
        or app_routes.listings(after.files, reads.dirs, modules) != app_routes.listings(tree.files, reads.dirs, modules)
    ):
        raise changed
    if index is not None:
        named = named_files(backend, index, after.files, recorded.files)
        if differ := unstaged(index, after.files, [*reads.files, *recorded.project_files], recorded, named):
            raise CaptureError(not_staged_message(differ))
        try:
            digest = app_routes.inputs_digest(backend, capture_config, python, index, recorded)
        except app_routes.InputsUnknown as exc:
            raise CaptureError(str(exc)) from exc
    table = _route_table(result, digest, recorded, after.files)
    used = {"fastapi", *(route["library"]["dist"] for route in table["routes"] if "library" in route)}
    if uncounted := sorted(used - set(reads.distributions)):
        raise CaptureError(
            f"the capture could not tell which installed files the import loaded belong to {', '.join(uncounted)}, "
            "so the table could not see a lock change to it"
        )
    try:
        capture = library_capture.from_json(
            {
                **library_capture.empty(backend.app),
                "distributions": {name: result["versions"][name] for name in sorted(used)},
                "app_routes": table,
            }
        )
    except CaptureFormatError as exc:
        raise CaptureError(str(exc)) from exc
    try:
        locks = app_routes.locked(sources if index is None else index, lock)
    except app_routes.InputsUnknown as exc:
        raise CaptureError(str(exc)) from exc
    check_locked({**reads.distributions, **capture["distributions"]}, locks, lock)
    return capture


def _lock_id(repo_root: Path, lock: str) -> dict[str, str]:
    """The lock's blob id, to see it change while the app is imported."""
    try:
        return app_routes.blob_ids(repo_root, [lock])
    except app_routes.InputsUnknown as exc:
        raise CaptureError(
            f"{lock} cannot be hashed, so a change to it while the app is imported could not be seen: {exc}"
        ) from exc


def check_locked(installed: Mapping[str, str], locks: app_routes.LockInputs, lock: str) -> None:
    """Raises ``CaptureError`` when a distribution of ``installed`` (by normalized name, with its version)
    is not locked, or not at that version. The workspace's own projects are exempt: their code is
    digested from the repository, so a version bump that was locked and not synced changes nothing.
    """
    directory = PurePosixPath(lock).parent
    member = set(locks.members)
    if unlocked := sorted(name for name in installed if name not in locks.versions):
        read = ", ".join(f"{name} {installed[name]}" for name in unlocked)
        raise CaptureError(
            f"the import read {read}, which {lock} does not lock, so the table could not see it change. Run "
            f"`uv sync --locked` in {directory}, which removes what the lock does not install, or add "
            f"{', '.join(unlocked)} to the project's dependencies and run `uv lock`"
        )
    drift = [
        f"{name} {version} is installed but {lock} locks {locks.versions_text(name)}"
        for name, version in installed.items()
        if name not in member and "" not in locks.versions[name] and version not in locks.versions[name]
    ]
    if drift:
        raise CaptureError(
            "the environment does not match the lock, so the capture would describe code the lock does not install: "
            + "; ".join(drift)
            + f". Run `uv sync --locked` in {directory} and capture again."
        )


def _bytes(repo_root: Path, rel: str) -> bytes:
    try:
        return (repo_root / rel).read_bytes()
    except OSError as exc:
        raise CaptureError(f"{rel}, which the import read, cannot be read ({type(exc).__name__})") from exc


def compare(path: Path, capture: LibraryCapture, root: Path) -> list[str]:
    """What differs between the file at ``path``, in the repository ``root``,
    and ``capture``; empty when they are equal.
    """
    expected = library_capture.dumps(capture)
    try:
        committed = read_regular_text(path, root)
    except FileNotFoundError:
        return [f"{path.name} does not exist"]
    except OSError as exc:
        raise CaptureError(f"{path}: cannot read it ({type(exc).__name__}: {exc})") from exc
    if committed == expected:
        return []
    try:
        lines = library_capture.differences(library_capture.loads(committed), capture)
    except CaptureFormatError as exc:
        return [f"the committed file is not valid: {exc}"]
    return lines or ["the file's bytes differ from what capture writes"]


def add_arguments(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="compare with the committed file and write nothing")
    mode.add_argument(
        "--if-stale",
        action="store_true",
        help=(
            "write the file only when a static check, which does not start the app, finds it stale "
            "(it cannot see what a library call depends on beyond its own text, such as an argument from "
            "another module; --check can)"
        ),
    )
    parser.add_argument("--python", type=Path, help="a Python with the app's dependencies (default: the config's)")


def run(args: argparse.Namespace, context: Context) -> int:
    repo_root, backend = context.repo_root, context.config.backend
    if backend is None:
        reason = "nothing to refresh" if args.if_stale else "there is no app to capture"
        print(f"capture: {context.config.display} has no [backend] table; {reason}", file=sys.stderr)
        return 0 if args.if_stale else 2
    if args.if_stale and backend.capture is None:
        print(f"capture: {context.config.display} has no [backend.capture] table; nothing to refresh", file=sys.stderr)
        return 0
    if (refusal := problems.runtime_refusal(repo_root, backend.python_version_file)) is not None:
        print(refusal, file=sys.stderr)
        return 2
    capture_config = backend.capture
    if capture_config is None:
        print(f"capture: {context.config.display}: needs a [backend.capture] table with python = ...", file=sys.stderr)
        return 2
    if backend.source == "capture":
        return _run_app_routes(args, repo_root, backend, capture_config, context.config.display)
    try:
        if args.if_stale:
            if not (reasons := stale_reasons(repo_root, backend, capture_config, keep_routes=True)):
                print(f"capture: {capture_config.file} is up to date (static check)")
                return 0
            print(f"capture: {capture_config.file} is stale, starting the app:", file=sys.stderr)
            for reason in reasons:
                print(printable(f"  {reason}"), file=sys.stderr)
        python = runner.interpreter(args.python, capture_config, repo_root)
        capture, notes = make_capture(repo_root, backend, capture_config, python)
        path = repo_root / capture_config.file
        different = compare(path, capture, repo_root) if args.check else []
    except (CaptureError, runner.OracleRunError) as exc:
        print(printable_lines(f"capture: {exc}".split("\n")), file=sys.stderr)
        return 2
    for note in notes:
        print(printable(f"capture: not captured, {note}"), file=sys.stderr)
    routes = sum(len(include["routes"]) for include in capture["includes"])
    summary = f"{len(capture['includes'])} includes ({routes} routes), {len(capture['dependencies'])} dependencies"
    if args.check:
        if different:
            print(f"capture: {capture_config.file} is out of date; run stack-intel capture", file=sys.stderr)
            for line in different:
                print(printable(f"  {line}"))
            return 1
        print(f"capture: {capture_config.file} is up to date ({summary})")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(library_capture.dumps(capture), encoding="utf-8")
    print(f"capture: wrote {capture_config.file}: {summary}")
    return 0


def installed_stale(reads: app_routes.ImportReads, tree: app_routes.Snapshot) -> str | None:
    """The name of a repository project whose installed metadata the import read and whose entry points
    differ from the static ``[project]`` tables it declares: a leftover ``.egg-info`` could otherwise
    put routes in the table that a fresh install lacks.
    """
    for project, copies in reads.installed.items():
        source = app_routes.entry_point_source(project, tree)
        if source is not None and source.declared is not None and any(c != source.declared for c in copies):
            return source.name
    return None


def named_files(
    backend: BackendConfig, index: app_routes.Index, visible: AbstractSet[str], read: Iterable[str]
) -> list[str]:
    """The module files the index's digest reads by name, and those in a submodule, whose files the index
    does not list. An untracked one elsewhere does not count: the import found it only if it read it.
    """
    read = tuple(read)
    staged = app_routes.named_paths(backend, index.files, read)
    in_submodules = [rel for rel in app_routes.named_paths(backend, visible, read) if index.submodule_of(rel)]
    return sorted({rel for rel in (*staged, *in_submodules) if not rel.endswith("/")})


def unstaged(
    index: app_routes.Index,
    visible: AbstractSet[str],
    rels: Iterable[str],
    listed: app_routes.Recorded | None = None,
    named: Iterable[str] = (),
) -> list[str]:
    """Which of ``rels``, and of the directories ``listed`` records, the work tree holds otherwise than
    the index: an unstaged edit or deletion, a file git does not track, or other names in a directory.
    Of ``named``, read by name only, just one that is there on one side alone counts.
    """
    found: list[str] = []

    def untracked(rel: str) -> str:
        submodule = index.submodule_of(rel)
        return f"{rel} (in the submodule {submodule})" if submodule else f"{rel} (untracked)"

    rels = sorted(set(rels))
    changed = index.differing(rels)
    for rel in rels:
        if rel in changed:
            found.append(rel)
        elif rel in visible and rel not in index.files:
            found.append(untracked(rel))
    for rel in sorted(set(named) - set(rels)):
        if rel in index.files and not (index.repo_root / rel).is_file():
            found.append(f"{rel} (removed)")
        elif rel in visible and rel not in index.files:
            found.append(untracked(rel))
    dirs, modules = (listed.dirs, set(listed.module_dirs)) if listed else ((), set())
    work, staged = app_routes.listings(visible, dirs, modules), app_routes.listings(index.files, dirs, modules)
    found += [f"{directory}/ (the names in it)" for directory in dirs if work[directory] != staged[directory]]
    return found


def not_staged_message(differ: Sequence[str]) -> str:
    return (
        f"{', '.join(differ)} differ between the work tree and the index, so a table captured now would not "
        "describe the index; stage or stash them, then run capture --if-stale again"
    )


def _digested(backend: BackendConfig, config_file: str) -> list[str]:
    return [*([backend.lock] if backend.lock else []), config_file]


def _is_lock_part(key: str) -> bool:
    return key in ("lock", "locked") or key.startswith("locked:")


def check_app_routes(
    repo_root: Path, backend: BackendConfig, capture_config: CaptureConfig, made: LibraryCapture
) -> tuple[list[str], str | None]:
    """``capture --check`` of a captured app's table: what differs between the committed file and ``made``,
    the capture made now, and a note when only the distributions the import read differ.

    Which distributions the import reads can depend on the platform and the sync groups (an import of
    one only on some machines), so the lock's fields (``inputs``, ``input_distributions`` and the lock's
    ``input_parts``) are taken from the committed table and everything else is compared byte for byte.
    The committed ``inputs`` must then be the digest of the work tree over what the committed table
    records, as the analysis computes it.
    """
    path = repo_root / capture_config.file
    committed = app_routes.read_capture(repo_root, capture_config)
    if isinstance(committed, app_routes.NoTable) or "app_routes" not in made:
        return compare(path, made, repo_root), None
    assert "app_routes" in committed
    old, new = committed["app_routes"], made["app_routes"]
    table = new.copy()
    table["inputs"] = old["inputs"]
    parts = {key: value for key, value in new.get("input_parts", {}).items() if not _is_lock_part(key)}
    parts |= {key: value for key, value in old.get("input_parts", {}).items() if _is_lock_part(key)}
    table["input_parts"] = dict(sorted(parts.items()))
    table.pop("input_distributions", None)
    if "input_distributions" in old:
        table["input_distributions"] = old["input_distributions"]
    lines = compared = compare(path, {**made, "app_routes": table}, repo_root)
    tree = app_routes.WorkTree(repo_root, _visible(repo_root))
    try:
        now = app_routes.inputs_digest(
            backend, capture_config, repo_root / capture_config.python, tree, app_routes.Recorded.of(old)
        )
        stale = None if now.digest == old["inputs"] else app_routes.what_changed(old, now, tree)
    except app_routes.InputsUnknown as exc:
        stale = str(exc)
    if stale is not None:
        lines = [f"{library_capture.INPUTS_CHANGED}: {stale}"]
        lines += [line for line in compared if not line.startswith(library_capture.INPUTS_CHANGED)]
    if lines and any(_of_this_machine(route["file"]) for route in old["routes"]):
        # First, since `verify` shows only the first rows.
        lines.insert(
            0,
            "the committed table records where one machine installed a handler's code, as earlier releases "
            "did; run stack-intel capture and commit it",
        )
    if lines or old.get("input_distributions") == new.get("input_distributions") or backend.lock is None:
        return lines, None
    try:
        return [], _counted_note(old, new, app_routes.locked(tree, backend.lock))
    except app_routes.InputsUnknown as exc:
        raise CaptureError(str(exc)) from exc


def _counted_note(old: library_capture.AppRoutes, new: library_capture.AppRoutes, locks: app_routes.LockInputs) -> str:
    """What ``--check`` says when the import here reads other distributions than the committed table
    counts, each added one with the versions the lock holds (the installed one among them, as the capture
    checked).
    """
    was, is_ = set(old.get("input_distributions", ())), set(new.get("input_distributions", ()))
    clauses = []
    if added := sorted(is_ - was):
        named = ", ".join(f"+{name} {locks.versions_text(name, '|')}" for name in added)
        clauses.append(f"reads distributions the committed table does not count ({named})")
    if removed := sorted(was - is_):
        clauses.append(f"does not read some it counts ({', '.join(f'-{name}' for name in removed)})")
    return (
        f"the import here {' and '.join(clauses)}; the table is up to date, and a lock change to those alone "
        "does not make it stale"
    )


def _untracked_note(capture_file: str, files: AbstractSet[str]) -> None:
    reason, fix = app_routes.untracked_reason(capture_file, files)
    print(printable(f"capture: {reason}, so the docs check in CI has no route table; {fix}"), file=sys.stderr)


def _run_app_routes(
    args: argparse.Namespace, repo_root: Path, backend: BackendConfig, capture_config: CaptureConfig, config_file: str
) -> int:
    """``--if-stale`` decides against the index, the commit being made: a table that matches it is up to
    date whatever else the work tree holds, and a stale one is captured again only from inputs the index
    holds as they are. ``--check`` and a plain capture read the work tree.
    """
    from stack_intel.repo_files import RepoFilesError, list_repo_files

    path = repo_root / capture_config.file
    warn: list[str] = []
    try:
        listed = list_repo_files(repo_root)
        files = listed.files
        untracked = capture_config.file not in listed.tracked
        index = None if args.check else app_routes.Index(repo_root)
        if args.if_stale and index is not None:
            loaded = app_routes.load(repo_root, backend, index)
            if loaded.stale is None:
                print(f"capture: {capture_config.file} is up to date (its staged inputs are unchanged)")
                if untracked:
                    _untracked_note(capture_config.file, files)
                return 0
            named = named_files(backend, index, files, app_routes.recorded_inputs(repo_root, backend).files)
            if differ := unstaged(index, files, _digested(backend, config_file), named=named):
                print(printable(f"capture: {not_staged_message(differ)}"), file=sys.stderr)
                return 2
            problem = loaded.limitations[0]
            reason = problem.message.removesuffix(f": {problem.fix}")
            print(printable(f"capture: {reason}; starting the app"), file=sys.stderr)
        python = runner.interpreter(args.python, capture_config, repo_root)
        capture = capture_app_routes(repo_root, backend, capture_config, python, index if args.if_stale else None)
        different, note = check_app_routes(repo_root, backend, capture_config, capture) if args.check else ([], None)
        if index is not None and not args.if_stale:
            assert "app_routes" in capture
            recorded = app_routes.Recorded.of(capture["app_routes"])
            read = [*_digested(backend, config_file), *recorded.files, *recorded.project_files]
            warn = unstaged(index, files, read, recorded)
    except (CaptureError, runner.OracleRunError, RepoFilesError, app_routes.InputsUnknown) as exc:
        print(printable_lines(f"capture: {exc}".split("\n")), file=sys.stderr)
        return 2
    routes = capture["app_routes"]["routes"] if "app_routes" in capture else []
    installed = sum(1 for route in routes if route["file"] is None)
    summary = f"{len(routes)} routes ({installed} with a handler outside the repository)"
    if args.check:
        if different:
            print(f"capture: {capture_config.file} is out of date; run stack-intel capture", file=sys.stderr)
            for line in different:
                print(printable(f"  {line}"))
            return 1
        if note is not None:
            print(printable(f"capture: note: {note}."), file=sys.stderr)
        print(f"capture: {capture_config.file} is up to date ({summary})")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(library_capture.dumps(capture), encoding="utf-8")
    print(f"capture: wrote {capture_config.file}: {summary}")
    if untracked:
        _untracked_note(capture_config.file, list_repo_files(repo_root).files)
    if warn:
        print(
            printable(
                f"capture: the table reflects changes the index does not hold ({', '.join(warn)}); "
                "commit them with it, or CI's capture --check will differ"
            ),
            file=sys.stderr,
        )
    return 0
