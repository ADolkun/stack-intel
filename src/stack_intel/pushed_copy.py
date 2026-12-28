"""A checkout of a commit beside the cache, for a check of what a push sends or of what a change started from."""

from __future__ import annotations

import fcntl
import hashlib
import os
import posixpath
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from stack_intel import git_history, git_ignores, repo_files, route_check, ts_bridge
from stack_intel.config import ConfigFile
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from stack_intel.config import Config

_GITLINK = "160000"
# A checkout of a very large repository outlives the limit of a read.
_TIMEOUT_S = 600.0


class CopyFailed(Exception):
    """What ``HEAD`` holds could not be told apart from the work tree, or could not be checked out."""


def run_on_head(
    repo_root: Path, config: Path | None, prog: str, run: Callable[[Path, Path | None, str | None], int]
) -> int:
    """``run(root, config, head)`` on what ``HEAD`` holds, for ``prog``'s ``--pushed``: on a copy where the work
    tree differs, else, or when no copy can be made, on the work tree, which the last line on stderr says.
    ``head``: the commit, read once before the run; None where no ``HEAD`` is sure.
    """
    in_copy = config
    needed = ConfigFile.locate(repo_root, config).display
    if config is not None:
        given, top = Path(os.path.realpath(config)), Path(os.path.realpath(repo_root))
        if given.is_relative_to(top):
            needed = given.relative_to(top).as_posix()
            in_copy = Path(needed)
    head = None
    try:
        with at_head(repo_root) as head, of_head(repo_root, head, needed) as copy:
            if copy is not None:
                # A version manager's pin is often ignored by git, so no copy holds it.
                with ts_bridge.probing_in(repo_root):
                    code = run(copy, None if in_copy is None else copy / in_copy, head)
                sys.stderr.write(f"{prog}: checked commit {head[:12]}, not the uncommitted changes\n")
                return code
    except CopyFailed as exc:
        sys.stderr.write(f"{printable(f'{prog}: checked the work tree, uncommitted changes included: {exc}')}\n")
    return run(repo_root, config, head)


def link_interpreter(source: Path, root: Path, config: Config) -> None:
    """The work tree's capture interpreter, without which a captured route table reads as stale."""
    backend = config.backend
    if backend is None or backend.source != "capture" or backend.capture is None:
        return
    try:
        link = route_check.link_interpreter(source, root, backend.capture.python)
        if link is None:
            return
        top = git_history.run_git(root, "rev-parse", "--show-toplevel")
        if top is None:
            raise CopyFailed("git could not name the top of the copy")
        tree = Path(top.removesuffix("\n"))
        # `.venv/` in a `.gitignore` does not match a link, which git would then list. A git template
        # directory may leave a clone without `info/`.
        exclude = git_ignores.copy_excludes(tree)
        exclude.parent.mkdir(exist_ok=True)
        line = f"/{link.relative_to(tree).as_posix()}\n"
        held = exclude.read_text(encoding="utf-8", errors="surrogateescape") if exclude.is_file() else ""
        # A whole line: `/.venv` is also the end of `/backend/.venv`.
        if line.removesuffix("\n") not in held.splitlines():
            with exclude.open("a", encoding="utf-8", errors="surrogateescape") as file:
                file.write(f"\n{line}")
    except OSError as exc:
        raise CopyFailed(str(exc)) from exc


@contextmanager
def at_head(repo_root: Path) -> Generator[str]:
    """``HEAD`` of the repository that holds ``repo_root``, with the git hook's variables off while the block runs.
    ``CopyFailed`` where that is not sure to be the commit the hook runs for.
    """
    # As git read it for the hook, whose variables may be all that names its repository.
    named = git_history.head_commit(repo_root)
    with route_check.outside_the_hook():
        head = git_history.head_commit(repo_root)
        if head is None:
            raise CopyFailed("git reads no HEAD commit from this folder")
        # A superproject's variables name its own HEAD, which says nothing of a submodule's.
        if named not in (None, head) and not git_history.run_git(
            repo_root, "rev-parse", "--show-superproject-working-tree"
        ):
            raise CopyFailed("git reads another repository's HEAD from this folder")
        yield head


@contextmanager
def of_head(repo_root: Path, head: str, needed: str) -> Generator[Path | None]:
    """``repo_root`` as ``head``, its ``HEAD``, holds it, while the block runs, or None where the work tree is that
    already. ``needed``: a file, from ``repo_root``, the copy has to hold to be checked at all.
    """
    if work_tree_is_head(repo_root):
        yield None
        return
    with _checked_out(repo_root, head) as root:
        if not (root / needed).is_file():
            raise CopyFailed(f"commit {head[:12]} holds no {needed}")
        yield root


@contextmanager
def of_commit(repo_root: Path, commit: str) -> Generator[Path]:
    """``repo_root`` as ``commit`` holds it, while the block runs, in a directory and under a lock of its own:
    a caller that holds ``of_head``'s copy takes this one too.
    """
    with route_check.outside_the_hook(), _checked_out(repo_root, commit, "base") as root:
        if not root.is_dir():
            raise CopyFailed(f"commit {commit[:12]} holds no folder {repo_root}")
        yield root


@contextmanager
def _checked_out(repo_root: Path, commit: str, side: str = "") -> Generator[Path]:
    """The folder that is ``repo_root`` in a checkout of ``commit``, one checkout for each ``side``."""
    top = git_history.run_git(repo_root, "rev-parse", "--show-toplevel")
    prefix = git_history.run_git(repo_root, "rev-parse", "--show-prefix")
    if top is None or prefix is None:
        raise CopyFailed("git could not name the top of the work tree")
    source = Path(top.removesuffix("\n"))
    with _directory(source, side) as directory:
        # Under the repository's own name, which the docs check reads.
        tree = directory / "tree" / source.name
        _fill(source, tree, commit)
        yield tree / prefix.removesuffix("\n")


def work_tree_is_head(repo_root: Path) -> bool:
    """Whether nothing differs, the settings and flags that hide a change included."""
    # Untracked files are listed apart: status reads the user's ignore files as well as the repository's.
    status = git_history.run_git(
        repo_root,
        *("--no-optional-locks", "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=untracked"),
    )
    if status != "":
        return False
    # A lower-case tag is assume-unchanged, `S` skip-worktree: status reads neither file.
    tags = git_history.run_git(repo_root, "ls-files", "-v", "--", ":/")
    top = git_history.run_git(repo_root, "rev-parse", "--show-toplevel")
    if tags is None or top is None or not all(line.startswith("H ") for line in tags.splitlines()):
        return False
    try:
        return not repo_files.holds_untracked(Path(top.removesuffix("\n")))
    except repo_files.RepoFilesError:
        return False


def _fill(source: Path, tree: Path, head: str) -> None:
    try:
        with git_history.environment({"GIT_LFS_SKIP_SMUDGE": "1"}):
            packages = _check_out(source, tree, head)
        route_check.link_packages(source, tree, packages)
    except OSError as exc:
        raise CopyFailed(str(exc)) from exc


@contextmanager
def _directory(source: Path, side: str) -> Generator[Path]:
    """One directory per repository and side, so that the caches keyed by a path are warm on the next push."""
    cache = ts_bridge.cache_dir()
    if ts_bridge.inside_repository(cache, source):
        with tempfile.TemporaryDirectory(prefix="stack-intel-pushed-") as scratch:
            yield Path(scratch).resolve()
        return
    directory = cache / "pushed" / hashlib.sha256(os.fsencode(source.resolve())).hexdigest()[:16] / side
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
    # The copy reaches no promisor remote: without this, each push would clone and then fail.
    if git_history.partial_clone(source) and git_history.lacks_files(source, commit) is not False:
        raise CopyFailed("this partial clone does not hold every file of the commit")
    # The tree of the last push is kept: a file git does not rewrite keeps its times, so the caches stay warm.
    if not _move(tree, commit):
        shutil.rmtree(tree, ignore_errors=True)
        clone = ("clone", "-q", "--shared", "--no-checkout", str(source.resolve()), str(tree))
        if git_history.git(source, *clone, timeout=_TIMEOUT_S)[0] != 0:
            raise CopyFailed("git clone failed")
        if not _move(tree, commit):
            raise CopyFailed(f"git could not check out {commit[:12]}")
    _copy_remotes(source, tree)
    # git lists the files of an active submodule only, and a fresh clone holds no such setting.
    _in_copy(tree, "config", "submodule.active", ".")
    listed = _in_copy(tree, "ls-tree", "-r", "-z", "--full-tree", commit)
    packages: list[str] = []
    for entry in filter(None, listed.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, _, sha = meta.split()
        if posixpath.basename(path) == "package.json":
            packages.append(posixpath.dirname(path))
        if mode != _GITLINK or not git_history.safe_path(path):
            continue
        if (source / path / ".git").exists():
            packages += [posixpath.join(path, inner) for inner in _check_out(source / path, tree / path, sha)]
        elif (tree / path / ".git").exists():
            shutil.rmtree(tree / path)
            (tree / path).mkdir()
    return packages


def _on_copy(tree: Path, *args: str) -> tuple[int | None, str]:
    # The repository is named: from a copy with a damaged `.git`, git would search upwards and could
    # check out over the user's own work tree.
    return git_history.git(tree, f"--git-dir={tree / '.git'}", f"--work-tree={tree}", *args, timeout=_TIMEOUT_S)


def _in_copy(tree: Path, *args: str) -> str:
    code, out = _on_copy(tree, *args)
    if code != 0:
        raise CopyFailed(f"git {args[0]} failed in the copy")
    return out


def _move(tree: Path, commit: str) -> bool:
    """Whether the checkout at ``tree`` now holds ``commit`` and nothing else."""
    if not (tree / ".git").is_dir():
        return False
    # A killed run leaves these, and only the holder of the lock writes here.
    for left in ("index.lock", "config.lock"):
        (tree / ".git" / left).unlink(missing_ok=True)
    checkout = ("-c", "core.hooksPath=/dev/null", "checkout", "-q", "-f", "--detach", commit)
    return all(_on_copy(tree, *args)[0] == 0 for args in (checkout, ("clean", "-ffdxq")))


def _copy_remotes(source: Path, tree: Path) -> None:
    """The docs check reads the repository's own URLs from its remotes; a clone's origin is a path on this disk."""
    pattern = ("--get-regexp", r"^remote\..*\.url$")
    held = _on_copy(tree, "config", "--local", "--name-only", *pattern)[1]
    for key in set(held.splitlines()):
        _in_copy(tree, "config", "--unset-all", key)
    for line in (git_history.run_git(source, "config", *pattern) or "").splitlines():
        key, _, url = line.partition(" ")
        _in_copy(tree, "config", "--add", key, url)
