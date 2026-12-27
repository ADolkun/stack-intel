"""A workspace package as an install links it."""

from __future__ import annotations

import os
from pathlib import Path


def link_package(repo: Path, target: str, name: str = "shared") -> None:
    """``node_modules/@acme/<name>`` of ``repo`` as a link to ``target``."""
    scope = repo / "node_modules" / "@acme"
    scope.mkdir(parents=True, exist_ok=True)
    (scope / name).unlink(missing_ok=True)
    (scope / name).symlink_to(os.path.relpath(repo / target, scope), target_is_directory=True)
