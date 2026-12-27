"""The frontend calls a session left without a backend route, for the Stop hook."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from stack_intel import route_check, route_judgement
from stack_intel.code_paths import PY_SUFFIXES, TS_SUFFIXES
from stack_intel.doc_impact_facts import base_routes

_PARAMETER = re.compile(r"\{[^{}:]*(?=[:}])")

if TYPE_CHECKING:
    from stack_intel.analysis_runtime import AnalysisRuntime
    from stack_intel.config import BackendConfig, Config
    from stack_intel.git_history import FileChange


@dataclass(frozen=True)
class Found:
    """``calls`` that ``route-check`` would fail on, or why it cannot say."""

    calls: tuple[route_check.Call, ...] = ()
    unchecked: str | None = None


def _backend(config: Config, path: str) -> bool:
    backend = config.backend
    assert backend is not None
    if path == backend.lock:
        return True
    source = posixpath.normpath(backend.source_dir)
    return path.endswith(PY_SUFFIXES) and (source == "." or route_judgement.within(path, source))


def _frontend(config: Config, path: str) -> bool:
    frontend = config.frontend
    assert frontend is not None
    roots = [frontend.root, *(client.module for client in frontend.clients if client.module)]
    return path.endswith((*TS_SUFFIXES, ".json", ".jsonc")) and any(
        root == "." or route_judgement.within(path, root) for root in map(posixpath.normpath, roots)
    )


def reads_frontend(config: Config, changes: Sequence[FileChange]) -> bool:
    """Whether ``changes`` touch what a frontend call is read from."""
    return any(_frontend(config, path) for change in changes for path in change.paths)


def _unnamed(path: str) -> str:
    """``path`` with its parameters unnamed and their converters kept, which say what they take."""
    return _PARAMETER.sub("{", path)


def applies(config: Config, changes: Sequence[FileChange]) -> bool:
    """Whether ``changes`` touch what a backend route or a frontend call is read from."""
    if config.backend is None or config.frontend is None or not config.frontend.clients:
        return False
    return any(_backend(config, path) or _frontend(config, path) for change in changes for path in change.paths)


def _routes_stand(repo_root: Path, backend: BackendConfig, base: str, runtime: AnalysisRuntime) -> bool:
    """Whether every route of ``base`` is still mounted, as two backend models tell it: a change to the
    backend alone then takes no call's route, and the frontend need not be read.
    """
    if backend.source == "capture":
        return False
    try:
        before = base_routes(
            repo_root, backend, base, lambda at, visible: runtime.build_backend_at(backend, at, visible)
        )
        now = runtime.get_backend_model()
    except Exception:  # noqa: BLE001 -- the whole comparison then says what is wrong
        return False
    if before is None or now.diagnostics:
        return False
    mounted = {(route.method, _unnamed(route.path)) for route in now.routes}
    return all((method, _unnamed(path)) in mounted for method, path, _, _ in before.routes)


def compare(
    repo_root: Path,
    config: Config,
    base: str,
    left_out: frozenset[str],
    changes: Sequence[FileChange],
    runtime: AnalysisRuntime,
) -> Found:
    """``route-check`` of the work tree against ``base``, the session's start. ``left_out`` are the files
    changed before it that the start does not hold.
    """
    assert config.backend is not None
    if not reads_frontend(config, changes) and _routes_stand(repo_root, config.backend, base, runtime):
        return Found()
    if any(path.endswith((*PY_SUFFIXES, *TS_SUFFIXES)) for path in left_out):
        return Found(unchecked="code that was changed when the session started is not in its record")
    try:
        report = route_check.analyze(repo_root, config, base, None, runtime)
    except route_check.Blind as exc:
        return Found(unchecked=str(exc))
    if not report.whole:
        return Found(unchecked="the routes at the session's start could not be read")
    return Found(tuple(call for call in report.broken if call.file not in left_out))
