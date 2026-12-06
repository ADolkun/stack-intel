"""The route table of an app the static analysis cannot assemble (``[backend] source = "capture"``).

``stack-intel capture`` imports the app the way ``runtime-check`` does
(``runner.run_oracle``) and records its routes under the capture file's
``app_routes`` key, with ``inputs``: a digest of everything that can change the
table while the table's own text stays the same:

- the content of every ``.py`` file under ``backend.root`` that git lists
  (tracked, or untracked and not ignored), read from the work tree, so an
  unstaged edit counts, and of every other git-visible repository file the
  import read (``input_files``: a module reached through ``PYTHONPATH``, a data
  file). A capture whose import read a file the digest cannot cover (one git
  ignores, or one outside the repository, the interpreter's own prefixes, the
  private temporary directory, distribution metadata and the operating system's
  files) is refused;
- the content of ``backend.lock``;
- ``app``, ``package`` and the ``[backend.capture] env`` names and values;
- the capture interpreter's ``major.minor`` version, read from its
  ``pyvenv.cfg`` without starting it;
- `SCHEMA`, this tool's version of the table.

The analysis computes the digest again whenever those inputs change. A missing
table, a table whose digest differs, and a capture file git does not track for
the docs check all give no routes and a ``routes_capture_stale`` limitation that
says why: every route reference is then ``not_checked``, and no list of
unmatched routes or calls is confirmed. A fresh table is the backend side of
route matching and of the docs check. Its library routes (a handler outside the
repository) are never backend-only.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import posixpath
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from stack_intel import problems
from stack_intel.backend_model import (
    NO_INCLUDE_MODEL,
    CapturedEndpoint,
    IncludeModel,
    Library,
    LiveRoute,
)
from stack_intel.config import BackendConfig, CaptureConfig
from stack_intel.library_capture import AppRoute, AppRoutes, CaptureFormatError, LibraryCapture
from stack_intel.problems import Problem

# Part of the digest: a change to what the table records or how it is read makes every older table stale.
SCHEMA = 2
STAGE = "captured routes"
FIX = "run stack-intel capture"


class InputsUnknown(Exception):
    """The digest cannot be computed; the message says why."""


def pyvenv_candidates(python: str) -> tuple[str, str]:
    """Where an interpreter's ``pyvenv.cfg`` may be, beside it or one directory up (PEP 405),
    as repository-relative paths."""
    directory = PurePosixPath(python).parent
    return (str(directory / "pyvenv.cfg"), str(directory.parent / "pyvenv.cfg"))


def interpreter_version(python: Path) -> str:
    """The ``major.minor`` version a virtual environment's ``pyvenv.cfg`` records. uv writes
    ``version_info``, ``venv`` writes ``version``; both reduce to the same text, so a capture
    made with one tool is fresh for the other."""
    for path in (python.parent / "pyvenv.cfg", python.parent.parent / "pyvenv.cfg"):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as exc:
            raise InputsUnknown(f"{path} cannot be read ({type(exc).__name__})") from exc
        values = {}
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key.strip()] = value.strip()
        version = values.get("version_info") or values.get("version")
        parts = (version or "").split(".")
        if len(parts) < 2 or not all(part.isdigit() for part in parts[:2]):
            raise InputsUnknown(f"{path} records no Python version")
        return ".".join(parts[:2])
    raise InputsUnknown(
        f"{python} has no pyvenv.cfg, so its version cannot be read without starting it; "
        "set [backend.capture] python to a virtual environment's interpreter"
    )


def _is_source(rel: str, backend: BackendConfig) -> bool:
    root = posixpath.normpath(backend.root)
    return rel.endswith(".py") and (root == "." or rel == root or rel.startswith(root + "/"))


def input_files(backend: BackendConfig, visible: AbstractSet[str]) -> list[str]:
    """The ``.py`` files under ``backend.root`` the digest reads, sorted."""
    return sorted(rel for rel in visible if _is_source(rel, backend))


def is_input(rel: str, backend: BackendConfig, recorded: AbstractSet[str] = frozenset()) -> bool:
    """Whether a change to ``rel`` can make the table stale or replace it: a source the digest
    reads (``recorded``: the table's ``input_files``), the lock or the capture file."""
    capture = backend.capture
    return (
        _is_source(rel, backend)
        or rel in recorded
        or rel == backend.lock
        or (capture is not None and rel == capture.file)
    )


def recorded_inputs(repo_root: Path, backend: BackendConfig) -> tuple[str, ...]:
    """The committed table's ``input_files``; none when there is no readable table."""
    capture = backend.capture
    if capture is None:
        return ()
    path = repo_root / capture.file
    try:
        stat = path.stat()
    except OSError:
        return ()
    return _recorded_inputs(path, repo_root, stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=8)
def _recorded_inputs(path: Path, repo_root: Path, _mtime_ns: int, _size: int) -> tuple[str, ...]:
    from stack_intel import library_capture

    try:
        data = library_capture.read(path, repo_root)
    except OSError, UnicodeDecodeError, CaptureFormatError:
        return ()
    return tuple(data.get("app_routes", {}).get("input_files", ()))


def inputs_digest(
    repo_root: Path,
    backend: BackendConfig,
    capture: CaptureConfig,
    python: Path,
    visible: AbstractSet[str],
    extra: Sequence[str] = (),
) -> str:
    """The digest of everything that can change the table, with ``python`` as the capture interpreter
    and ``extra`` the repository files outside the root the import read. Raises ``InputsUnknown``."""
    digest = hashlib.sha256(usedforsecurity=False)

    def add(*parts: str | bytes) -> None:
        for part in parts:
            data = part if isinstance(part, bytes) else part.encode("utf-8", "surrogateescape")
            digest.update(f"{len(data)}:".encode())
            digest.update(data)

    add("schema", str(SCHEMA), "app", backend.app, "package", backend.package)
    for name, value in capture.env:
        add("env", name, value)
    add("python", interpreter_version(python))
    if backend.lock is not None:
        add("lock", backend.lock, _content(repo_root, backend.lock, missing=b"\0absent"))
    for rel in input_files(backend, visible):
        add("source", rel, _content(repo_root, rel))
    for rel in extra:
        if rel not in visible:
            raise InputsUnknown(f"{rel}, which the import read, is no longer a file git lists")
        add("read", rel, _content(repo_root, rel))
    return digest.hexdigest()


# The operating system's own files (a platform version, the MIME types table) are the machine's, not the app's.
SYSTEM_DIRS = ("/etc", "/private/etc", "/System", "/usr/share", "/usr/lib", "/dev")
_METADATA_DIRS = (".dist-info", ".egg-info")


@dataclass(frozen=True)
class ImportReads:
    """What the import read: ``inputs``, git-visible repository files with the sha256 the oracle saw
    when it first read each, and ``refused``, the files the digest cannot cover, as the user knows them."""

    inputs: dict[str, str | None]
    refused: tuple[str, ...]


def import_reads(repo_root: Path, reads: Mapping[str, Any], visible: AbstractSet[str]) -> ImportReads:
    root = repo_root.resolve()
    skipped = [PurePosixPath(p) for p in (*reads["prefixes"], *reads["private"], *SYSTEM_DIRS)]
    inputs: dict[str, str | None] = {}
    refused: list[str] = []
    for item in reads["files"]:
        path = PurePosixPath(item["path"])
        if any(path.is_relative_to(base) for base in skipped):
            continue
        # Distribution metadata (an editable install's .egg-info) is what the lock pins.
        if any(part.endswith(_METADATA_DIRS) for part in path.parts[:-1]):
            continue
        if path.is_relative_to(root):
            rel = path.relative_to(root).as_posix()
            if rel in visible:
                inputs[rel] = item["sha256"]
            else:
                refused.append(f"{rel} (git ignores it)")
        else:
            refused.append(f"{path} (outside the repository)")
    return ImportReads(inputs, tuple(refused))


def _content(repo_root: Path, rel: str, *, missing: bytes | None = None) -> bytes:
    # Followed through symlinks, as the import reads it.
    try:
        return (repo_root / rel).read_bytes()
    except FileNotFoundError as exc:
        if missing is not None:
            return missing
        raise InputsUnknown(f"{rel} is listed by git but does not exist") from exc
    except OSError as exc:
        raise InputsUnknown(f"{rel} cannot be read ({type(exc).__name__})") from exc


@dataclass(frozen=True)
class CapturedApp:
    """The route side of a captured app: what `route_map.build_routes` and the docs check read of a
    `BackendModel`. ``stale`` says why there are no routes; None when the table is fresh."""

    app_id: str
    redirect_slashes: bool
    routes: tuple[LiveRoute, ...]
    limitations: tuple[Problem, ...]
    stale: str | None = None
    include_model: IncludeModel = NO_INCLUDE_MODEL
    unmounted_routes: tuple[LiveRoute, ...] = ()
    diagnostics: tuple[Problem, ...] = ()


def stale_limitation(reason: str, fix: str = FIX) -> Problem:
    # No file: the docs check drops a problem of an untracked file, and this one must never be dropped.
    return problems.limitation(
        problems.ROUTES_CAPTURE_STALE, stage=STAGE, file=None, line=None, message=f"{reason}: {fix}", fix=fix
    )


def stale(backend: BackendConfig, reason: str, fix: str = FIX) -> CapturedApp:
    return CapturedApp(backend.app, True, (), (stale_limitation(reason, fix),), stale=f"{reason}: {fix}")


def _library(route: AppRoute, versions: dict[str, str]) -> Library:
    if "library" in route:
        where = route["library"]
        return Library(where["dist"], versions.get(where["dist"], ""), where["file"], where["line"])
    # Outside the repository and in no installed distribution: the handler's module is all that is known.
    return Library("no distribution", "", route["handler"].partition(":")[0], 1)


def _live_routes(table: AppRoutes, versions: dict[str, str], capture_file: str) -> tuple[LiveRoute, ...]:
    routes: list[LiveRoute] = []
    for order, route in enumerate(table["routes"]):
        file, line = route["file"], route["line"]
        inside = file is not None and line is not None
        library = None if inside else _library(route, versions)
        # A handler outside the repository is located at the capture file, the place that records it.
        where, at = (file, line) if file is not None and line is not None else (capture_file, 1)
        routes.append(
            LiveRoute(
                method=route["method"],
                path=route["path"],
                kind="websocket" if route["method"] == "WS" else "http",
                handler=route["name"],
                handler_id=route["handler"],
                file=where,
                line=at,
                registered_file=where,
                registered_line=at,
                chain=(),
                mount="static",
                layers=(),
                order=order,
                endpoint=CapturedEndpoint(route["handler"], library, ()),
            )
        )
    return tuple(routes)


def _mount_limitations(table: AppRoutes) -> tuple[Problem, ...]:
    found: list[Problem] = []
    for mount in table["mounts"]:
        problem = problems.limitation(
            "asgi_mount",
            stage=STAGE,
            file=None,
            line=None,
            message=(
                f"the captured app mounts {mount['app']} at {mount['path'] or '/'}, an application that is not a "
                "FastAPI app; its routes are not in the captured table"
            ),
        )
        found.append(
            dataclasses.replace(problem, prefix=mount["path"].rstrip("/"), static_files=mount["app"] == "StaticFiles")
        )
    return tuple(found)


def read_capture(repo_root: Path, capture: CaptureConfig) -> LibraryCapture | str:
    """The capture file, or why there is no table to read."""
    from stack_intel import library_capture

    try:
        data = library_capture.read(repo_root / capture.file, repo_root)
    except FileNotFoundError:
        return f"there is no route capture ({capture.file} does not exist)"
    except (OSError, UnicodeDecodeError) as exc:
        return f"the route capture {capture.file} cannot be read ({type(exc).__name__})"
    except CaptureFormatError as exc:
        return f"the route capture {capture.file} is not valid ({exc})"
    if "app_routes" not in data:
        return f"there is no route capture ({capture.file} has no app_routes)"
    return data


def load(repo_root: Path, backend: BackendConfig, visible: AbstractSet[str]) -> CapturedApp:
    """The captured routes of the app, or none with the reason when the table is missing or stale."""
    capture = backend.capture
    if capture is None:
        return stale(backend, 'source = "capture" needs [backend.capture]')
    data = read_capture(repo_root, capture)
    if isinstance(data, str):
        return stale(backend, data)
    table = data["app_routes"]
    if not any((repo_root / candidate).is_file() for candidate in pyvenv_candidates(capture.python)):
        return stale(
            backend,
            f"the capture interpreter {capture.python} does not exist here (no pyvenv.cfg beside it), so the "
            "table cannot be shown fresh",
            "run `uv sync` in this job before the docs check",
        )
    try:
        current = inputs_digest(
            repo_root, backend, capture, repo_root / capture.python, visible, table.get("input_files", ())
        )
    except InputsUnknown as exc:
        return stale(backend, f"the route capture cannot be shown fresh: {exc}")
    if table["inputs"] != current:
        return stale(
            backend,
            f"the route capture is stale (the code, lock, config or interpreter changed since {capture.file} was written)",
        )
    versions = data["distributions"]
    return CapturedApp(
        backend.app,
        table["redirect_slashes"],
        _live_routes(table, versions, capture.file),
        _mount_limitations(table),
        include_model=IncludeModel(
            "unknown", versions.get("fastapi"), capture.file, "the routes come from the captured table"
        ),
    )


def fingerprint_files(repo_root: Path, backend: BackendConfig, visible: AbstractSet[str]) -> list[str]:
    """Every file whose change can make the table stale, for a cache to watch."""
    capture = backend.capture
    extras = [
        *([backend.lock] if backend.lock else []),
        *input_files(backend, visible),
        *recorded_inputs(repo_root, backend),
    ]
    if capture is not None:
        extras += [capture.file, *pyvenv_candidates(capture.python)]
    return extras
