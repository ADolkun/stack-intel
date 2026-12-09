"""A git-free ``RepoFiles`` for the docs-check tests."""

from __future__ import annotations

import os
import posixpath
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from stack_intel.repo_files import IgnoreRule, RepoFiles


@dataclass(frozen=True)
class FakeRepoFiles(RepoFiles):
    """``RepoFiles`` without git: ``ignore_rules()`` answers from a fixed set, each path
    ignored by a rule that names it whole, and records each batch it was asked in ``asked``."""

    ignored_paths: frozenset[str] = field(default_factory=frozenset)
    asked: list[set[str]] = field(default_factory=list, compare=False)

    def ignore_rules(self, paths: Iterable[str]) -> dict[str, IgnoreRule]:
        wanted = set(paths)
        self.asked.append(wanted)
        return {p: IgnoreRule(".gitignore", 1, p.rstrip("/")) for p in wanted if p.rstrip("/") in self.ignored_paths}


def repo_files_on_disk(repo_root: Path, *, untracked: Iterable[str] = ()) -> FakeRepoFiles:
    """Every file under ``repo_root`` (``.git`` excluded) as tracked, except
    ``untracked``, which are git-visible but not tracked."""
    files: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            files.add((Path(dirpath) / name).relative_to(repo_root).as_posix())
    dirs: set[str] = set()
    for path in files:
        parent = posixpath.dirname(path)
        while parent:
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    return FakeRepoFiles(
        repo_root=repo_root,
        files=frozenset(files),
        tracked=frozenset(files - set(untracked)),
        dirs=frozenset(dirs),
    )
