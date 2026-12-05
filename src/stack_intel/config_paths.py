"""The repository paths a config names, for ``config-check``.

``backend.capture.python`` is left out: a fresh clone has no virtual
environment, and it need not exist until ``capture`` runs.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from stack_intel.config import Config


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
        yield "frontend.tsconfig", frontend.tsconfig
        if frontend.lockfile is not None:
            yield "frontend.lockfile", frontend.lockfile
        for module in frontend.pages.modules:
            yield "frontend.pages.modules", module
        if frontend.pages.public_dir is not None:
            yield "frontend.pages.public_dir", frontend.pages.public_dir
    if config.docs is not None and config.docs.reachability is not None:
        yield "docs.reachability.root", config.docs.reachability.root
    if (agents := config.agents) is not None:
        for skill_dir in agents.skill_dirs:
            yield "agents.skill_dirs", skill_dir
        if agents.instruction_map is not None:
            yield "agents.instruction_map.file", agents.instruction_map.file


def missing_paths(config: Config, repo_root: Path) -> list[tuple[str, str]]:
    """``(key, path)`` for each configured path that does not exist under ``repo_root``."""
    return [(key, path) for key, path in configured_paths(config) if not (repo_root / path).exists()]
