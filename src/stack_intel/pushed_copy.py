"""A checkout of ``HEAD`` beside the cache, for a check of what a push sends rather than of the work tree."""

from __future__ import annotations

import fcntl
import hashlib
import os
import posixpath
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from stack_intel import git_history, route_check, ts_bridge

if TYPE_CHECKING:
    from collections.abc import Generator

_GITLINK = "160000"


class CopyFailed(Exception):
    """``HEAD`` differs from the work tree and could not be checked out."""


@contextmanager
def of_head(repo_root: Path, needed: str) -> Generator[Path | None]:
    """A checkout of ``HEAD`` while the block runs, or None where the work tree is what ``HEAD`` holds.
    ``needed``: a file the copy has to hold to be checked at all.
    """
    with route_check.outside_the_hook():
        head = git_history.head_commit(repo_root)
        if head is None or git_history.run_git(repo_root, "--no-optional-locks", "status", "--porcelain") == "":
            yield None
            return
        with _directory(repo_root) as directory:
            tree = directory / "tree"
            _fill(repo_root, tree, head, needed)
            yield tree


def _fill(repo_root: Path, tree: Path, head: str, needed: str) -> None:
    try:
        with git_history.environment({"GIT_LFS_SKIP_SMUDGE": "1"}):
            packages = _check_out(repo_root, tree, head)
        if not (tree / needed).is_file():
            raise CopyFailed(f"commit {head[:12]} holds no {needed}")
        route_check.link_packages(repo_root, tree, packages)
    except OSError as exc:
        raise CopyFailed(str(exc)) from exc


@contextmanager
def _directory(repo_root: Path) -> Generator[Path]:
    """One directory per repository, so that the caches keyed by a path are warm on the next push."""
    cache = ts_bridge.cache_dir()
    if ts_bridge.inside_repository(cache, repo_root):
        with tempfile.TemporaryDirectory(prefix="stack-intel-pushed-") as scratch:
            yield Path(scratch).resolve()
        return
    directory = cache / "pushed" / hashlib.sha256(os.fsencode(repo_root.resolve())).hexdigest()[:16]
    try:
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / "lock").open("w", encoding="utf-8")
    except OSError as exc:
        raise CopyFailed(str(exc)) from exc
    with lock:
        # Agents sharing a checkout push at once; the second waits for the tree.
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory.resolve()


def _check_out(source: Path, tree: Path, commit: str) -> list[str]:
    """``commit`` of ``source`` and of its checked out submodules; the directories with a ``package.json``."""
    # The tree of the last push is kept: a file git does not rewrite keeps its times, so the caches stay warm.
    if not _move(tree, commit):
        shutil.rmtree(tree, ignore_errors=True)
        _run(source, "clone", "-q", "--shared", "--no-checkout", str(source.resolve()), str(tree))
        if not _move(tree, commit):
            raise CopyFailed(f"git could not check out {commit[:12]}")
    # git lists the files of an active submodule only, and a fresh clone holds no such setting.
    _run(tree, "config", "submodule.active", ".")
    listed = git_history.run_git(tree, "ls-tree", "-r", "-z", "--full-tree", commit)
    if listed is None:
        raise CopyFailed("git could not list the commit's files")
    packages: list[str] = []
    for entry in filter(None, listed.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, _, sha = meta.split()
        if posixpath.basename(path) == "package.json":
            packages.append(posixpath.dirname(path))
        if mode == _GITLINK and git_history.safe_path(path) and (source / path / ".git").exists():
            packages += [posixpath.join(path, inner) for inner in _check_out(source / path, tree / path, sha)]
    return packages


def _move(tree: Path, commit: str) -> bool:
    """Whether the checkout at ``tree`` now holds ``commit`` and nothing else."""
    if not (tree / ".git").is_dir():
        return False
    checkout = ("-c", "core.hooksPath=/dev/null", "checkout", "-q", "-f", "--detach", commit)
    return all(git_history.run_git(tree, *args) is not None for args in (checkout, ("clean", "-ffdxq")))


def _run(root: Path, *args: str) -> None:
    if git_history.run_git(root, *args) is None:
        raise CopyFailed(f"git {args[0]} failed")
