"""The frontend scan kept in the fact store, for the next process or checkout that would make the same one.

A scan follows from the helper's request, the bytes of the listed files and the tools, which are its
key, and from what the helper looked up beside them (`route_map.ScanReads`), which is stored with it
and asked again before it is used. No absolute path is in the key or in the value, so a copy of the
checkout finds it too.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from stack_intel import code_paths, fact_store, reading_turns, ts_bridge
from stack_intel.route_map import FrontendScan, FrontendUnavailable, ScanReads

if TYPE_CHECKING:
    from stack_intel.code_paths import SourceFile
    from stack_intel.result_types import RoutesResponse

# Checkouts with the same sources can differ in ignored modules and installed packages.
KEPT_PER_KEY = 4
# A failure at one of these steps can clear by itself.
_PASSING_STEPS = frozenset({"read file", "extract calls"})
_SCANS = fact_store.Fact("route_map.scan_frontend", tuple[FrontendScan, ...])

# The scan, and the helper's answer it was made from; None without one.
Read = Callable[[], "tuple[FrontendScan | FrontendUnavailable, RoutesResponse | None]"]


def kept(
    store: fact_store.FactStore,
    repo_root: Path,
    request: Mapping[str, object],
    files: Sequence[SourceFile],
    toolchain: ts_bridge.Toolchain,
    read: Read,
    *,
    wait: bool = True,
) -> FrontendScan | FrontendUnavailable:
    """The kept scan of ``request`` when what it looked up reads the same, else what ``read`` gives, kept
    when it can be. A kept scan carries no timings. Where another reads the same state it is waited for,
    or without ``wait``, ``BlockingIOError``.
    """
    sources = {file.rel: code_paths.file_digest(file.path) for file in files}
    # One set for the user, whichever cache this process was given.
    places = ts_bridge.cache_dir({}) / "places"
    # Another TypeScript than the pinned one is not told apart by its version.
    if not toolchain.pinned or None in sources.values():
        with reading_turns.turn(None, places, repo_root, _never):
            return read()[0]
    key = _key(repo_root, request, files, sources, toolchain)
    if (scan := _load(store, key, repo_root)) is not None:
        return scan
    if store.state == "off":
        with reading_turns.turn(None, places, repo_root, _never):
            return read()[0]
    # Without this the readers of one state pile up, and a hook that would have found the scan reads beside them.
    state = cast("Path", store.path).parent / f"reading-{key[:2]}.lock"
    with reading_turns.turn(state, places, repo_root, lambda: _load(store, key, repo_root), wait=wait) as made:
        if made is not None or (made := _load(store, key, repo_root)) is not None:
            return made
        # What a reader reads is only to be kept, and cannot be once a file changed while it waited.
        if not wait and any(code_paths.file_digest(file.path) != sources[file.rel] for file in files):
            raise BlockingIOError
        scan, response = read()
        if response is not None and isinstance(scan, FrontendScan):
            _keep(store, key, repo_root, scan, response, sources)
    return scan


def _never() -> None:
    """Nothing to take in place of a reading that is not kept."""


def _key(
    repo_root: Path,
    request: Mapping[str, object],
    files: Sequence[SourceFile],
    sources: Mapping[str, str | None],
    toolchain: ts_bridge.Toolchain,
) -> str:
    listed = cast("Sequence[Mapping[str, object]]", request["files"])
    body = {
        **request,
        "repo_root": ".",
        "frontend_root": os.path.relpath(str(request["frontend_root"]), repo_root),
        "tsconfig": None if request["tsconfig"] is None else os.path.relpath(str(request["tsconfig"]), repo_root),
        "files": [[file.rel, row["is_test"], sources[file.rel]] for file, row in zip(files, listed, strict=True)],
        "tools": toolchain.stamp(),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8"), usedforsecurity=False).hexdigest()


def _load(store: fact_store.FactStore, key: str, root: Path) -> FrontendScan | None:
    for row in _SCANS.load(store, key) or ():
        config, program = (
            None if reads is None else reads.from_row(root) for reads in (row.config_reads, row.program_reads)
        )
        if ScanReads(root, config, program).confirm(time.time_ns()):
            return dataclasses.replace(row, config_reads=config, program_reads=program)
    return None


def _keep(
    store: fact_store.FactStore,
    key: str,
    root: Path,
    scan: FrontendScan,
    response: RoutesResponse,
    sources: Mapping[str, str | None],
) -> None:
    config, program = scan.config_reads, scan.program_reads
    if config is None or program is None or any(problem.step in _PASSING_STEPS for problem in scan.problems):
        return
    # The compiler read what the key holds, and what else it read is still there.
    seen = {code_paths.rel_posix(Path(f["path"]), root): f["sha256"] for f in response["program_reads"]["files"]}
    if any(seen.get(rel) != digest for rel, digest in sources.items()):
        return
    if not ScanReads(root, config, program).confirm(time.time_ns()):
        return
    row = dataclasses.replace(
        scan,
        timings_ms={},
        read_ms=sum(scan.timings_ms.values()),
        config_reads=config.to_row(root),
        program_reads=program.to_row(root),
    )
    if _names(dataclasses.asdict(row), {root, root.resolve()}):
        return
    _SCANS.save(store, key, (row, *(_SCANS.load(store, key) or ()))[:KEPT_PER_KEY])
    # A hook may be ended before its exit.
    store.flush()


def _names(row: object, roots: set[Path]) -> bool:
    """Whether ``row`` holds one of ``roots``, as a path of its own or inside a message."""
    text = json.dumps(row, default=str, ensure_ascii=False)
    # As JSON writes it, and not as a part of a longer name such as `frontend/app` for a checkout at `/app`.
    written = (re.escape(json.dumps(str(root), ensure_ascii=False)[1:-1]) for root in roots)
    return any(re.search(rf"(?<![\w.-]){name}(?![\w.-])", text) is not None for name in written)
