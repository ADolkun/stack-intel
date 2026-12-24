"""The repository paths a config names, for ``config-check``.

Existence is decided by git, as everywhere else: a path git ignores, or that
differs from a tracked one in letter case, is missing, as on a CI checkout.

``backend.capture.python`` is left out: a fresh clone has no virtual
environment, and it need not exist until ``capture`` runs.
"""

from __future__ import annotations

import posixpath
from collections.abc import Iterator
from pathlib import Path

from stack_intel.config import LOCK_FIX, Config
from stack_intel.repo_files import list_repo_files

DIRECTORY_KEYS = frozenset(
    {"backend.root", "frontend.root", "frontend.pages.public_dir", "agents.skill_dirs", "docs.home_paths"}
)


def configured_paths(config: Config) -> Iterator[tuple[str, str]]:
    """``(key, path)`` for every path the config names, in the order of the docs."""
    if (backend := config.backend) is not None:
        yield "backend.root", backend.root
        if backend.lock is not None:
            yield "backend.lock", backend.lock
        if backend.python_version_file is not None:
            yield "backend.python_version_file", backend.python_version_file
    if (frontend := config.frontend) is not None:
        yield "frontend.root", frontend.root
        if frontend.tsconfig is not None:
            yield "frontend.tsconfig", frontend.tsconfig
        if frontend.lockfile is not None:
            yield "frontend.lockfile", frontend.lockfile
        for module in frontend.pages.modules:
            yield "frontend.pages.modules", module
        if frontend.pages.public_dir is not None:
            yield "frontend.pages.public_dir", frontend.pages.public_dir
    if config.docs is not None and config.docs.reachability is not None:
        yield "docs.reachability.root", config.docs.reachability.root
    if config.docs is not None:
        for _, directory in config.docs.home_paths:
            yield "docs.home_paths", directory
    if (agents := config.agents) is not None:
        for skill_dir in agents.skill_dirs:
            yield "agents.skill_dirs", skill_dir
        if agents.instruction_map is not None:
            yield "agents.instruction_map.file", agents.instruction_map.file


def missing_paths(config: Config, repo_root: Path) -> list[tuple[str, str, str]]:
    """``(key, path, problem)`` for each configured path that is not the file or
    directory its key needs among the git-visible paths of ``repo_root``.
    Raises ``RepoFilesError``.
    """
    configured = list(configured_paths(config))
    if not configured:
        return []
    visible = list_repo_files(repo_root)
    found: list[tuple[str, str, str]] = []
    for key, path in configured:
        normal = posixpath.normpath(path)
        is_file, is_dir = normal in visible.files, normal == "." or normal in visible.dirs
        if key in DIRECTORY_KEYS:
            problem = None if is_dir else "is a file, not a directory" if is_file else "does not exist in this checkout"
        else:
            problem = None if is_file else "is a directory, not a file" if is_dir else "does not exist in this checkout"
        if problem is not None:
            found.append((key, path, problem))
    return found


def missing_keys(config: Config) -> list[tuple[str, str, str]]:
    """``(key, what needs it, fix)`` for each optional key the rest of the config makes required."""
    backend = config.backend
    if backend is not None and backend.source == "capture" and backend.lock is None:
        return [("backend.lock", 'which source = "capture" needs', LOCK_FIX)]
    return []
