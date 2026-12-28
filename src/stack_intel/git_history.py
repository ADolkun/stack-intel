"""What git knows beyond which files exist: the repository's own remotes, the
paths its history deleted, a deleted path's rename, the commit that removed a
definition, what a change
touched (its files, the lines it wrote and the content a path had before it)
and what a commit held (its files, their contents, the ones holding a text).

One fixed command per question, no shell, a timeout, and no exception for a
caller to handle: an answer git cannot give is an empty one. In the docs check
history decides the text of a fix, and whether a path that is not found may be
one the doc places outside this repository; a shallow clone, a budget that ran
out or a failing git costs a less exact fix, and the deleted paths read as
unknown, which keeps a path that is not found failing;
``doc-impact`` reads the base to prove a break, so there an answer git cannot
give costs a ``broken`` impact it cannot prove.
"""

from __future__ import annotations

import bisect
import difflib
import functools
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NamedTuple, cast
from urllib.parse import urlsplit

from stack_intel import git_ignores
from stack_intel.code_paths import GIT_CREATIONFLAGS, GIT_ERRORS, git_environment, spawn_git

_GIT_TIMEOUT_S = 10
# Why ``pushed_bases`` gives None.
PUSHED_UNLISTED = "git rev-list failed, so what the remote branches hold of HEAD is unknown"
_REPOSITORY_HOSTS = frozenset({"github.com", "gitlab.com", "codeberg.org", "bitbucket.org"})
_SCP_URL_RE = re.compile(r"[\w.-]+@([\w.-]+):(.+)")


class Budget:
    """A wall-clock allowance shared by the git calls of one run; ``None`` seconds never runs out."""

    def __init__(self, seconds: float | None, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._deadline = None if seconds is None else clock() + seconds

    def remaining(self) -> float | None:
        return None if self._deadline is None else max(0.0, self._deadline - self._clock())

    @property
    def expired(self) -> bool:
        remaining = self.remaining()
        return remaining is not None and remaining <= 0


def _timeout(budget: Budget | None) -> float | None:
    if budget is None:
        return _GIT_TIMEOUT_S
    remaining = budget.remaining()
    return remaining if remaining is None else min(remaining, _GIT_TIMEOUT_S)


_OVERRIDES: dict[str, str] = {}


@contextmanager
def environment(values: Mapping[str, str]) -> Generator[None]:
    """Run every git command of this module with ``values`` in its environment while the block runs
    (the Claude Code hooks read git through a copy of the index and a session object directory).
    """
    previous = dict(_OVERRIDES)
    _OVERRIDES.update(values)
    try:
        yield
    finally:
        _OVERRIDES.clear()
        _OVERRIDES.update(previous)


@contextmanager
def no_environment() -> Generator[None]:
    """Undo ``environment`` while the block runs, for git commands meant for another repository."""
    previous = dict(_OVERRIDES)
    _OVERRIDES.clear()
    try:
        yield
    finally:
        _OVERRIDES.update(previous)


class GitError(RuntimeError):
    """git failed where its silence would read as "nothing there"."""


def git_bytes(
    repo_root: Path,
    *args: str,
    budget: Budget | None = None,
    timeout: float | None = None,
    stdin: bytes | None = None,
    without: tuple[str, ...] = (),
) -> tuple[int | None, bytes]:
    """``git`` with the standard output undecoded (a ``-z`` listing keeps a path that is not UTF-8)."""
    limit = timeout if timeout is not None else _timeout(budget)
    if limit is not None and limit <= 0:
        return None, b""
    try:
        out = spawn_git(repo_root, *args, env=_OVERRIDES, stdin=stdin, timeout=limit, without=without)
    except GIT_ERRORS:
        return None, b""
    return out.returncode, out.stdout


def git(
    repo_root: Path,
    *args: str,
    budget: Budget | None = None,
    timeout: float | None = None,
    without: tuple[str, ...] = (),
) -> tuple[int | None, str]:
    """``(exit code, standard output)`` of one git command; the exit code is
    None when it did not run, ran out of time or the budget is spent.
    """
    code, out = git_bytes(repo_root, *args, budget=budget, timeout=timeout, without=without)
    return code, out.decode("utf-8", "replace")


def run_git(repo_root: Path, *args: str, budget: Budget | None = None) -> str | None:
    """git's standard output, or None when it did not run or exited non-zero."""  # noqa: D403 -- the first word is a command or an identifier
    code, out = git(repo_root, *args, budget=budget)
    return out if code == 0 else None


def repository_slug(url: str) -> str | None:
    """``host/owner/name`` (lower case, without ``.git``) of a URL on a known
    repository host, in https, ssh or scp form; None for any other URL or for
    one that names no repository.
    """
    scp = _SCP_URL_RE.fullmatch(url)
    if scp is not None and "://" not in url:
        host, path = scp.group(1), scp.group(2)
    else:
        parts = urlsplit(url)
        host, path = parts.hostname or "", parts.path
    host = host.lower().removeprefix("www.")
    segments = [segment for segment in path.split("/") if segment]
    if host not in _REPOSITORY_HOSTS or len(segments) < 2:
        return None
    name = segments[1].removesuffix(".git")
    return f"{host}/{segments[0]}/{name}".lower()


def remote_slugs(repo_root: Path) -> frozenset[str]:
    """The repository's own remotes as ``repository_slug`` names."""
    listing = run_git(repo_root, "config", "--get-regexp", r"^remote\..*\.url$")
    if listing is None:
        return frozenset()
    slugs = (repository_slug(line.partition(" ")[2].strip()) for line in listing.splitlines())
    return frozenset(slug for slug in slugs if slug)


def history_state(repo_root: Path) -> Literal["full", "shallow", "partial"]:
    """``shallow`` for a shallow clone, and when git cannot say: history that
    may be cut off proves nothing. ``partial`` for a clone that left objects on
    a promisor remote (``--filter``): they are never fetched here, so what
    needs them is cut off too.
    """
    if run_git(repo_root, "rev-parse", "--is-shallow-repository") != "false\n":
        return "shallow"
    return "partial" if partial_clone(repo_root) else "full"


def _promisor_remotes(repo_root: Path) -> list[str]:
    names: list[str] = []
    listing = run_git(repo_root, "config", "--type=bool", "--get-regexp", r"^remote\..*\.promisor$")
    for line in (listing or "").splitlines():
        key, _, value = line.partition(" ")
        if value == "true":
            names.append(key.removeprefix("remote.").removesuffix(".promisor"))
    named = run_git(repo_root, "config", "--get", "extensions.partialclone")
    if named is not None and named.strip():
        names.append(named.strip())
    return names


def partial_clone(repo_root: Path) -> bool:
    """Whether objects were left on a promisor remote, as ``git clone --filter`` does."""
    return bool(_promisor_remotes(repo_root))


def keeps_trees(repo_root: Path) -> bool:
    """Whether every promisor remote's filter omits blobs only (``blob:none``, ``blob:limit=``), so that every
    commit and tree is here and a path's history can be read. An absent or other filter may omit trees.
    """
    for name in _promisor_remotes(repo_root):
        selected = (run_git(repo_root, "config", "--get", f"remote.{name}.partialclonefilter") or "").strip()
        if selected != "blob:none" and not selected.startswith("blob:limit="):
            return False
    return True


def path_history_readable(repo_root: Path) -> bool:
    """Whether ``removed_paths`` can be answered: not in a shallow clone, nor in a partial one whose
    filter may omit trees.
    """
    state = history_state(repo_root)
    return state == "full" or (state == "partial" and keeps_trees(repo_root))


def lacks_objects(repo_root: Path, base: str) -> bool | None:
    """Whether a path that differs between ``base`` and ``HEAD`` has, at ``base``, a blob this clone does not
    hold (a partial clone's), so that the path reads as absent there; None when git cannot say. Only trees are
    read to find the paths, and one ``cat-file --batch-check`` asks for their base-side blobs.
    """
    code, listing = git_bytes(repo_root, "diff", "--raw", "--no-renames", "--no-abbrev", "-z", base, "HEAD")
    if code != 0:
        return None
    fields = iter(listing.split(b"\0"))
    ids: list[bytes] = []
    for meta in fields:
        if not meta.startswith(b":"):
            continue
        next(fields, b"")
        old_mode, _, old_id, *_ = meta[1:].split(b" ")
        if old_mode != b"160000" and old_id.strip(b"0"):
            ids.append(old_id)
    if not ids:
        return False
    code, out = git_bytes(repo_root, "cat-file", "--batch-check", stdin=b"\n".join(ids) + b"\n")
    if code != 0:
        return None
    return any(line.endswith(b" missing") for line in out.splitlines())


def lacks_files(repo_root: Path, commit: str) -> bool | None:
    """Whether ``commit`` has a file whose blob this clone does not hold; None when git cannot say."""
    code, listing = git_bytes(repo_root, "ls-tree", "-r", "-z", "--full-tree", commit)
    if code != 0:
        return None
    metas = (entry.partition(b"\t")[0].split() for entry in listing.split(b"\0") if entry)
    ids = [object_id for _, kind, object_id in metas if kind == b"blob"]
    if not ids:
        return False
    code, out = git_bytes(repo_root, "cat-file", "--batch-check", stdin=b"\n".join(ids) + b"\n")
    if code != 0:
        return None
    return any(line.endswith(b" missing") for line in out.splitlines())


# Past this many commits the deleted-paths scan is not run, so whether it runs does not depend on
# the machine; the timeout only guards against a hang.
MAX_HISTORY_COMMITS = 50_000
REMOVED_PATHS_TIMEOUT_S = 10.0

HistoryUnknown = Literal["history_too_long", "history_timeout", "history_unreadable"]


class RemovedPaths(NamedTuple):
    """``paths``: every file path a commit reachable from HEAD deleted, None when git cannot say.
    ``unknown``: the limitation kind that says why, when it is one the report names.
    """

    paths: frozenset[str] | None
    unknown: HistoryUnknown | None = None


def removed_paths(
    repo_root: Path,
    *,
    max_commits: int | None = None,
    timeout: float = REMOVED_PATHS_TIMEOUT_S,
    cache_dir: Path | None = None,
) -> RemovedPaths:
    """The file paths history deleted, from one ``git log`` over trees only: a rename deletes its old
    path, and a merge is read against its first parent, so a file only a side branch added and its
    merge dropped is not seen. Unknown where ``path_history_readable`` says the history may be cut
    off, where HEAD has more than ``max_commits`` (default ``MAX_HISTORY_COMMITS``) commits, where git
    failed, and where it did not answer within ``timeout`` seconds.

    An answer git gave (the paths, or ``history_too_long``) is kept in ``cache_dir`` under
    ``_deleted_key`` and given again while that key holds.
    """
    if not path_history_readable(repo_root):
        return RemovedPaths(None)
    limit = MAX_HISTORY_COMMITS if max_commits is None else max_commits
    key = None if cache_dir is None else _deleted_key(repo_root, limit, timeout)
    if cache_dir is None or key is None:
        return _scan_removed_paths(repo_root, limit, timeout)
    cache_file = _cache_path(cache_dir, repo_root, (), "deleted")
    kept = _load_deleted(cache_file, key)
    if kept is not None:
        return kept
    found = _scan_removed_paths(repo_root, limit, timeout)
    if found.paths is not None or found.unknown == "history_too_long":
        kept_paths = "too_long" if found.paths is None else sorted(found.paths)
        _save_json(cache_file, {"version": _DELETED_VERSION, "key": key, "paths": kept_paths})
    return found


def uncommitted_deletions(repo_root: Path) -> RemovedPaths:
    """The paths under ``repo_root`` that ``HEAD`` holds and the index or the work tree no longer does, a rename's
    old path among them. Never cached: an edit of the work tree changes it.
    """
    # Plumbing: ``git diff`` refreshes the index under ``index.lock``, which fails a concurrent ``git add``.
    code, out = git_bytes(
        repo_root,
        "diff-index",
        "--name-only",
        "--no-renames",
        "--diff-filter=D",
        "--relative",
        "--ignore-submodules=dirty",
        "-z",
        "HEAD",
        "--",
        timeout=REMOVED_PATHS_TIMEOUT_S,
    )
    if code != 0:
        return RemovedPaths(None, _failure(code))
    return RemovedPaths(frozenset(name.decode("utf-8", "replace") for name in out.split(b"\0") if name))


def uncommitted_renames(repo_root: Path) -> dict[str, Rename]:
    """The renames staged against ``HEAD``, by old path; ``sha`` is empty, no commit has them yet. Only those
    the listing proves (``_Contents``). Empty where git did not answer.
    """
    code, out = git_bytes(
        repo_root,
        "diff-index",
        "--cached",
        "--raw",
        "-M",
        "--no-rename-empty",
        "--diff-filter=ADR",
        "--relative",
        "--ignore-submodules=dirty",
        "-z",
        "HEAD",
        "--",
        timeout=REMOVED_PATHS_TIMEOUT_S,
    )
    entries = list(_raw_entries(out.decode("utf-8", "replace").split("\0") if code == 0 else []))
    # git scores a file whose lines were only reordered as identical.
    reordered = {entry.old for entry in entries if entry.status == f"R{IDENTICAL}" and entry.before != entry.after}
    return {
        old: Rename(old, new, "", IDENTICAL - 1 if old in reordered and score == IDENTICAL else score)
        for old, (new, score, sure) in _read_renames(entries).items()
        if sure
    }


def folder_files(repo_root: Path, rev: str, folder: str) -> list[str]:
    """The paths ``rev`` holds under ``folder``; empty when git cannot say."""
    code, out = git_bytes(repo_root, "--literal-pathspecs", "ls-tree", "-r", "-z", "--name-only", rev, f"{folder}/")
    return _split_paths(out) if code == 0 else []


def moved_folder(moves: Mapping[str, str | None], held: Sequence[str], folder: str) -> str | None:
    """The folder that every one of ``held``, the files of ``folder``, moved to by ``moves``, each keeping its
    place in it; None where one did not, where they went to more than one, or up into a parent of ``folder``.
    """
    targets: set[str] = set()
    for old in held:
        new, tail = moves.get(old), old.removeprefix(folder)
        targets.add(new.removesuffix(tail) if new is not None and new.endswith(tail) else "")
    found = targets.pop() if len(targets) == 1 else ""
    return None if not found or folder.startswith(f"{found}/") else found


def folder_destination(
    held: Sequence[str], now: Mapping[str, str | None], folder: str, past: Mapping[str, str | None]
) -> str | None:
    """Where ``folder`` moved: ``moved_folder`` of ``held`` by ``now``, unless as many of the files that left it
    before as of ``held`` are not in that folder. ``past``: each path history deleted under it, with where that
    file is now, None for nowhere.
    """
    new = moved_folder(now, held, folder)
    if new is None:
        return None
    elsewhere = sum(at != new + old.removeprefix(folder) for old, at in past.items() if old not in held)
    return new if elsewhere < len(held) else None


class _RawEntry(NamedTuple):
    """One entry of a ``--raw -z`` listing: ``before`` and ``after`` are blob ids, ``new`` is "" except for a
    rename.
    """

    status: str
    before: str
    after: str
    old: str
    new: str


def _raw_entries(fields: Iterable[str]) -> Iterator[_RawEntry]:
    fields = iter(fields)
    for token in fields:
        header = token.lstrip("\n")
        if header.startswith(":"):
            *_, before, after, status = header.split()
            old = next(fields, "")
            yield _RawEntry(status, before, after, old, next(fields, "") if status[0] in "RC" else "")


def _read_renames(entries: Sequence[_RawEntry]) -> dict[str, tuple[str, int, bool]]:
    """``{old path: (new path, similarity, sure)}`` for the renames of a listing. git's pair is kept where
    ``_Contents`` does not prove it (``sure`` is False): the file did move, though maybe not there.
    """
    held = _Contents(
        ((entry.before, entry.old) for entry in entries if entry.status[0] in "DR"),
        ((entry.after, entry.new or entry.old) for entry in entries if entry.status[0] in "AR"),
    )
    found = {
        entry.old: (entry.new, int(entry.status[1:]), held.proves(entry.old, entry.new, entry.before, entry.after))
        for entry in entries
        if entry.status[0] == "R" and entry.new
    }
    for blob in held.removed:
        found.update({old: (new, IDENTICAL, True) for old, new in held.moved_with_folders(blob).items()})
    return found


class _Contents:
    """The files one change removed and added, by the blob each held. git pairs files of one content by chance."""

    def __init__(self, removed: Iterable[tuple[str, str]], added: Iterable[tuple[str, str]]) -> None:
        self.removed: dict[str, set[str]] = {}
        self.added: dict[str, set[str]] = {}
        for held, listed in ((self.removed, removed), (self.added, added)):
            for blob, path in listed:
                held.setdefault(blob, set()).add(path)
        self._moved: dict[str, dict[str, str]] = {}

    def proves(self, old: str, new: str, before: str, after: str) -> bool:
        """Whether ``old``, which held ``before``, is known to be what became ``new``."""
        alone = len(self.removed.get(before, ())) == len(self.added.get(after, ())) == 1
        if alone and (before != after or before != _blob_id(b"", len(before))):
            return True
        return before == after and self.moved_with_folders(before).get(old) == new

    def moved_with_folders(self, blob: str) -> dict[str, str]:
        """``{old: new}`` where each removed file of ``blob`` is one added file under another folder, and no
        added one is left over; else nothing.
        """
        if blob not in self._moved:
            removed, added = self.removed.get(blob, set()), self.added.get(blob, set())
            pairs: dict[str, str] = {}
            for new in added:
                parts = new.split("/")
                owners = removed.intersection("/".join(parts[start:]) for start in range(1, len(parts)))
                if len(owners) != 1:
                    break
                pairs[owners.pop()] = new
            self._moved[blob] = pairs if len(pairs) == len(added) == len(removed) else {}
        return self._moved[blob]


def _scan_removed_paths(repo_root: Path, limit: int, timeout: float) -> RemovedPaths:
    code, out = git_bytes(repo_root, "rev-list", "--count", f"--max-count={limit + 1}", "HEAD", timeout=timeout)
    if code != 0 or not out.strip().isdigit():
        return RemovedPaths(None, _failure(code))
    if int(out) > limit:
        return RemovedPaths(None, "history_too_long")
    code, out = git_bytes(
        repo_root,
        "log",
        "--format=",
        "--name-only",
        "--no-renames",
        "--diff-filter=D",
        "--diff-merges=first-parent",
        "--relative",
        # The user's settings would hide an ignored submodule's deletion, print signatures or
        # colour the names; with these the listing depends on the commits alone (``_deleted_key``).
        "--ignore-submodules=none",
        "--no-show-signature",
        "--no-color",
        "-z",
        "HEAD",
        timeout=timeout,
    )
    if code != 0:
        return RemovedPaths(None, _failure(code))
    names = (item.strip(b"\n").decode("utf-8", "replace") for item in out.split(b"\0"))
    return RemovedPaths(frozenset(name for name in names if name))


_DELETED_VERSION = 1
# What decides which commits ``git log HEAD`` walks besides HEAD itself.
_HISTORY_ENV = ("GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE")


def _deleted_key(repo_root: Path, limit: int, timeout: float) -> str | None:
    """What ``_scan_removed_paths`` gives depends on: the commits HEAD reaches (``_history_inputs``) and
    the commit limit. None when git cannot say (an unborn HEAD) or the running code has no digest.
    """
    inputs = _history_inputs(repo_root, timeout=timeout)
    if inputs is None:
        return None
    head, parts = inputs
    return _digest([*parts, head, str(limit)])


def _digest(parts: Sequence[str]) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def _history_inputs(repo_root: Path, *, timeout: float | None) -> tuple[str, list[str]] | None:
    """HEAD's commit, and what else decides the commits ``git log HEAD`` walks and how this package reads
    them: every replace ref with its target and, when there is one, the ``core.useReplaceRefs`` that turns
    them off, the grafts file's bytes and the environment that moves them; the git binary (path and
    stamp); and the code of this package, which chose the listings' options. Those options leave no
    other setting of the user's in play. None when git cannot say (an unborn HEAD) or the running code
    has no digest (``FactStore.running_code``).
    """
    env = git_environment(_OVERRIDES)
    replace_base = env.get("GIT_REPLACE_REF_BASE") or "refs/replace/"
    glob = f"--glob={replace_base.rstrip('/')}/*"
    # One call: the common git directory, HEAD's commit, each replace ref's target, then its name.
    code, out = git(
        repo_root, "rev-parse", "--git-common-dir", "HEAD^{commit}", glob, "--symbolic-full-name", glob, timeout=timeout
    )
    lines = out.splitlines()
    if code != 0 or len(lines) < 2:
        return None
    common, head, replaced = lines[0], lines[1], lines[2:]
    settings = ""
    if replaced:
        # Whether git applies the replace refs it has: config of any scope, `-c` or GIT_CONFIG_*.
        code, settings = git(repo_root, "config", "--type=bool", "--get", "core.useReplaceRefs", timeout=timeout)
        if code not in (0, 1):
            return None
    # A relative GIT_GRAFT_FILE is read from where git runs, which ``-C`` makes the repository root.
    graft_file = repo_root / (env.get("GIT_GRAFT_FILE") or Path(common) / "info" / "grafts")
    try:
        grafts = hashlib.sha256(graft_file.read_bytes()).hexdigest()
    except FileNotFoundError:
        grafts = "absent"
    except OSError:
        return None
    binary = shutil.which("git", path=env.get("PATH"))
    if binary is None:
        return None
    try:
        stat = Path(binary).resolve().stat()
    except OSError:
        return None
    code_digest = _analysis_code()
    if code_digest is None:
        return None
    parts = [
        code_digest,
        str(repo_root.resolve()),
        common,
        *replaced,
        settings,
        grafts,
        *(f"{name}={env.get(name)}" for name in _HISTORY_ENV),
        f"{Path(binary).resolve()} {stat.st_mtime_ns} {stat.st_size} {stat.st_ino}",
    ]
    return head, parts


def _analysis_code() -> str | None:
    from stack_intel import fact_store

    return fact_store.shared().running_code()


def _load_deleted(path: Path, key: str) -> RemovedPaths | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _DELETED_VERSION or data["key"] != key:
            return None
        paths = data["paths"]
        if paths == "too_long":
            return RemovedPaths(None, "history_too_long")
        if not isinstance(paths, list) or not all(isinstance(name, str) and name for name in paths):
            return None
        return RemovedPaths(frozenset(paths))
    except OSError, ValueError, KeyError, TypeError:
        return None


def _failure(code: int | None) -> HistoryUnknown:
    return "history_timeout" if code is None else "history_unreadable"


IDENTICAL = 100
# How many renames of one file are followed.
RENAME_HOPS = 5


@dataclass(frozen=True)
class Rename:
    """``old`` became ``new`` in commit ``sha``, empty for a staged rename; ``similarity`` is git's percentage
    (100: identical content, else the file may be an unrelated one that took its place). Not ``sure``: ``old``
    moved, and git's choice of ``new`` among files of one content may be wrong.
    """

    old: str
    new: str
    sha: str
    similarity: int
    sure: bool = True
    folder: bool = False


def renamed_path(repo_root: Path, path: str, *, budget: Budget | None = None) -> Rename | None:
    """Where the commit that deleted ``path`` moved it, if it did.

    The deleting commit is found by the path alone (a log that also asked for
    renames would drop it), and its rename pairs are read from that commit. A
    deletion made inside a merge commit finds nothing. The caller checks that
    ``new`` still exists and follows a chain.
    """
    return _renamed_alone(repo_root, path, budget)[1]


def _renamed_alone(repo_root: Path, path: str, budget: Budget | None) -> tuple[bool, Rename | None, str]:
    """``renamed_path``, with whether git answered (a None it gives when git failed is no answer) and the
    full name of the renaming commit.
    """
    code, out = git(
        repo_root,
        "--literal-pathspecs",
        "log",
        "--diff-filter=D",
        "-n",
        "1",
        "--format=%H %h",
        "--",
        path,
        budget=budget,
    )
    full, _, sha = out.strip().partition(" ")
    if code != 0:
        return False, None, ""
    if not sha:
        return True, None, ""
    code, listing = git(
        repo_root,
        "show",
        "-M",
        "--relative",
        "--raw",
        "--no-abbrev",
        "-z",
        "--format=",
        full,
        budget=budget,
    )
    if code != 0:
        return False, None, ""
    found = _read_renames(list(_raw_entries(listing.split("\0")))).get(path)
    if found is not None:
        return True, Rename(path, found[0], sha, found[1], found[2]), full
    return True, None, ""


class _Deletion(NamedTuple):
    """The commit that deleted a path, by its full name and committer time; ``new`` where it renamed the
    path. ``count``: how many of the commits read deleted the path, this one included.
    """

    sha: str
    time: int
    new: str | None
    similarity: int
    count: int
    sure: bool = True


def _newer(kept: _Deletion | None, other: _Deletion) -> _Deletion:
    """The later of two deletions of one path by committer time (``kept`` on a tie), so that the order in
    which ranges of history were read does not change the answer.
    """
    if kept is None:
        return other
    winner = other if other.time > kept.time else kept
    return winner._replace(count=kept.count + other.count)


def _merged(older: Mapping[str, _Deletion], newer: Mapping[str, _Deletion]) -> dict[str, _Deletion]:
    out = dict(newer)
    for path, deletion in older.items():
        out[path] = _newer(out.get(path), deletion)
    return out


class _Segment(NamedTuple):
    """A range of history still to read (``rev-list`` form), with the last commit read of it so far and
    that commit's time: a commit of the range not read yet is no newer (the walk is newest first).
    """

    revision: str
    last: str | None = None
    frontier: int | None = None


@dataclass(frozen=True)
class Renames:
    """The newest deletion of each path (``renames``). With ``todo`` left, a path's deletion is known only
    when no commit still to read can be newer, and a path not held is unknown.
    """

    older: Mapping[str, _Deletion]
    found: Mapping[str, _Deletion]
    todo: Sequence[_Segment] = ()
    head: str = ""
    key: str | None = None

    @property
    def complete(self) -> bool:
        return not self.todo

    @functools.cached_property
    def _deleted(self) -> list[str]:
        return sorted({*self.older, *self.found})

    def under(self, folder: str) -> dict[str, _Deletion]:
        """The newest deletion of each path read under ``folder``."""
        start = bisect.bisect_left(self._deleted, f"{folder}/")
        # "0" is the character after "/".
        end = bisect.bisect_left(self._deleted, f"{folder}0", start)
        return {path: cast("_Deletion", self.lookup(path)[1]) for path in self._deleted[start:end]}

    def lookup(self, path: str) -> tuple[bool, _Deletion | None]:
        """Whether the answer is known, and the deletion (None: the path was never deleted)."""
        kept, read = self.older.get(path), self.found.get(path)
        deletion = kept if read is None else _newer(read, kept) if kept is not None else read
        if self.complete:
            return True, deletion
        if deletion is None or any(segment.frontier is None for segment in self.todo):
            return False, deletion
        return deletion.time >= max(segment.frontier or 0 for segment in self.todo), deletion


class _RenamePass(NamedTuple):
    """The state of ``renames`` at ``head``: ``older`` is complete for the history ``base`` reaches,
    ``found`` holds what the commits read since gave, and ``todo`` the ranges still to read, newest
    first. Complete when ``todo`` is empty.
    """

    head: str
    base: str | None
    older: dict[str, _Deletion]
    found: dict[str, _Deletion]
    todo: list[_Segment]


def renames(repo_root: Path, *, cache_dir: Path | None = None, budget: Budget | None = None) -> Renames:
    """What ``renamed_path`` gives for every path at once, from one ``git log`` over the history. Merges
    are left out, as there. A path's answer is its newest deletion by committer time. Unlike the log of
    one path, the walk does not simplify the history to that path, so a deletion on a side branch can
    name another commit, and can hide a rename on the mainline (``HistoryReader.renamed_path`` asks
    such a path on its own).

    The map is kept in ``cache_dir`` with HEAD, under a key of what else decides the walk
    (``_history_inputs``). A HEAD that descends from the kept one reads the commits since first and
    then what the kept pass had left; any other reads the whole history again. A pass the budget cuts
    short keeps the commits it read to their end, and the next run reads on from the last of them.
    """
    inputs = _history_inputs(repo_root, timeout=_timeout(budget))
    if inputs is None:
        head = (run_git(repo_root, "rev-parse", "HEAD", budget=budget) or "").strip()
        key = None
    else:
        head, parts = inputs
        code, limit = git(repo_root, "config", "--get", "diff.renameLimit", budget=budget)
        key = _digest([*parts, "renames", limit.strip()]) if code in (0, 1) else None
    if not head:
        return Renames({}, {}, [_Segment("HEAD")])
    cache_file = None if cache_dir is None or key is None else _cache_path(cache_dir, repo_root, (), "renames")
    kept = None if cache_file is None or key is None else _load_renames(cache_file, key)
    descends = None if kept is None or kept.head == head else _is_ancestor(repo_root, kept.head, head, budget)
    if kept is not None and kept.head == head:
        state = kept
    elif kept is not None and descends is None:
        # Git could not say, which keeps the map for a run that can.
        return Renames({}, {}, [_Segment(head)], head)
    elif kept is not None and descends:
        state = kept._replace(head=head, todo=[_Segment(f"{kept.head}..{head}"), *kept.todo])
    else:
        state = _RenamePass(head, None, {}, {}, [_Segment(head)])
    found, todo = dict(state.found), list(state.todo)
    while todo:
        segment = todo[0]
        skip = 0
        if segment.last is not None:
            listed = run_git(repo_root, "rev-list", "--no-merges", segment.revision, budget=budget)
            if listed is None:
                break
            commits = listed.split()
            if segment.last not in commits:
                # A range of fixed commits always lists them; reading it again would count them twice.
                return Renames({}, {}, [_Segment(head)], head)
            skip = commits.index(segment.last) + 1
        read, last, complete = _read_deletions(repo_root, segment.revision, skip, budget)
        found = _merged(read, found)
        if not complete:
            todo[0] = segment if last is None else segment._replace(last=last.sha, frontier=last.time)
            break
        todo.pop(0)
    if todo:
        state = state._replace(found=found, todo=todo)
    else:
        state = _RenamePass(head, head, _merged(state.older, found), {}, [])
    if state != kept and cache_file is not None and key is not None:
        _save_renames(cache_file, key, state)
    return Renames(state.older, state.found, state.todo, head, key)


def _load_asked(path: Path, key: str, head: str) -> dict[str, Rename | None]:
    """The answers ``renamed_path`` gave alone at ``head`` (``HistoryReader.renamed_path``)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["key"] != key or data["head"] != head:
            return {}
        out: dict[str, Rename | None] = {}
        for old, row in data["answers"].items():
            if row is None:
                out[old] = None
                continue
            new, sha, similarity, sure = row
            if not (
                isinstance(new, str) and isinstance(sha, str) and isinstance(similarity, int) and isinstance(sure, bool)
            ):
                return {}
            out[old] = Rename(old, new, sha, similarity, sure)
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return {}
    else:
        return out


def _save_asked(path: Path, key: str, head: str, answers: Mapping[str, Rename | None]) -> None:
    rows = {
        old: None if rename is None else [rename.new, rename.sha, rename.similarity, rename.sure]
        for old, rename in answers.items()
    }
    _save_json(path, {"key": key, "head": head, "answers": rows})


def _is_ancestor(repo_root: Path, older: str, newer: str, budget: Budget | None) -> bool | None:
    """None when git ran out of time; a commit git no longer has (exit 128) is no ancestor."""
    code = git(repo_root, "merge-base", "--is-ancestor", older, newer, budget=budget)[0]
    return None if code is None else code == 0


def _read_deletions(
    repo_root: Path, revision: str, skip: int, budget: Budget | None
) -> tuple[dict[str, _Deletion], _Deletion | None, bool]:
    """The newest deletion of each path in ``revision`` past its first ``skip`` commits (``--skip`` counts
    the commits the filter hides too, as ``rev-list --no-merges`` lists them), the last commit read to
    its end (``sha`` and ``time`` only), and whether git read to the end of the range.
    """
    if budget is not None and budget.expired:
        return {}, None, False
    argv = [
        "git",
        "-C",
        str(repo_root),
        "log",
        "--no-merges",
        "-M",
        "--diff-filter=ADR",
        "--raw",
        "--no-abbrev",
        "--relative",
        "--no-show-signature",
        "-z",
        f"--format={_HEADER}%H %ct",
        f"--skip={skip}",
        revision,
        "--",
    ]
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=git_environment(_OVERRIDES),
            creationflags=GIT_CREATIONFLAGS,
        )
    except GIT_ERRORS:
        return {}, None, False
    assert proc.stdout is not None
    remaining = None if budget is None else budget.remaining()
    watchdog = None if remaining is None else threading.Timer(remaining, proc.kill)
    if watchdog is not None:
        watchdog.start()
    try:
        out = proc.stdout.read()
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join()
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        returncode = proc.wait()
    complete = returncode == 0
    commits: list[tuple[str, int, list[str]]] = []
    for token in out.decode("utf-8", "replace").split("\0"):
        if token.startswith(_HEADER):
            sha, _, time_text = token[1:].partition(" ")
            commits.append((sha, int(time_text) if time_text.isdigit() else 0, []))
        elif commits:
            commits[-1][2].append(token)
    if not complete:
        # The commit git was killed in may be cut anywhere, a path included.
        commits = commits[:-1]
    found: dict[str, _Deletion] = {}
    for sha, when, fields in commits:
        entries = list(_raw_entries(fields))
        renamed = _read_renames(entries)
        for entry in entries:
            if entry.status[0] in "DR":
                new, similarity, sure = renamed.get(entry.old, (None, 0, True))
                found[entry.old] = _newer(found.get(entry.old), _Deletion(sha, when, new, similarity, 1, sure))
    last = None if not commits else _Deletion(commits[-1][0], commits[-1][1], None, 0, 1)
    return found, last, complete


def _deletion_rows(deletions: Mapping[str, _Deletion]) -> dict[str, list[object]]:
    return {path: list(deletion) for path, deletion in sorted(deletions.items())}


def _deletion_map(rows: Mapping[str, list[object]]) -> dict[str, _Deletion]:
    out: dict[str, _Deletion] = {}
    for path, row in rows.items():
        sha, when, new, similarity, count, sure = row
        if not (
            isinstance(sha, str)
            and isinstance(when, int)
            and (new is None or isinstance(new, str))
            and isinstance(similarity, int)
            and isinstance(count, int)
            and isinstance(sure, bool)
        ):
            raise TypeError(path)
        out[path] = _Deletion(sha, when, new, similarity, count, sure)
    return out


def _load_renames(path: Path, key: str) -> _RenamePass | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["key"] != key:
            return None
        head, base = data["head"], data["base"]
        if not isinstance(head, str) or not (base is None or isinstance(base, str)):
            return None
        todo: list[_Segment] = []
        for revision, last, frontier in data["todo"]:
            if not (
                isinstance(revision, str)
                and (last is None or isinstance(last, str))
                and (frontier is None or isinstance(frontier, int))
            ):
                return None
            todo.append(_Segment(revision, last, frontier))
        return _RenamePass(head, base, _deletion_map(data["older"]), _deletion_map(data["found"]), todo)
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None


def _save_renames(path: Path, key: str, state: _RenamePass) -> None:
    _save_json(
        path,
        {
            "key": key,
            "head": state.head,
            "base": state.base,
            "older": _deletion_rows(state.older),
            "found": _deletion_rows(state.found),
            "todo": [list(segment) for segment in state.todo],
        },
    )


@dataclass(frozen=True)
class Change:
    """The latest commit that removed a definition of a name, with the names it
    defined in the files whose changed lines hold that name (a candidate for
    what the removed name became).
    """

    sha: str
    date: str
    added: tuple[str, ...] = ()


_NAME_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_MODIFIERS = (
    r"(?:(?:export|default|declare|abstract|async|pub|public|private|protected|static|final|unsafe|extern)\s+)*"
)
_KEYWORDS = r"(?:def|class|function|interface|type|enum|const|let|var|fn|struct|trait|func)"
_HEADER = "\x01"
_CACHE_VERSION = 4
_WORD_RE = re.compile(rb"[A-Za-z0-9_]+")


def _definition_patterns(name: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """A line that defines ``name`` (a regex group): after a keyword (``def``,
    ``class``, ``function``, ``const``…), or assigned at the start of a line
    (a module or class constant, never a local deeper in).
    """
    keyword = re.compile(rf"\s*{_MODIFIERS}{_KEYWORDS}\s+\*?\s*({name})(?![A-Za-z0-9_$])")
    assigned = re.compile(rf"(?: {{0,4}}|\t)({name})\s*(?::[^=\n]+)?=(?![=>])")
    return keyword, assigned


def _defined_names(patterns: tuple[re.Pattern[str], re.Pattern[str]], line: str) -> list[str]:
    return [match.group(1) for pattern in patterns if (match := pattern.match(line)) is not None]


def defines_at_head(repo_root: Path, name: str, pathspecs: Sequence[str]) -> bool:
    """Whether a line of ``HEAD`` defines ``name``, by the rule that reads a removal from history."""
    # The user's `grep.lineNumber`, `grep.column` or `color.grep` would put text before the line.
    shape = ("--no-color", "--no-line-number", "--no-column", "-h", "-I")
    _, out = git_bytes(repo_root, "grep", *shape, "-w", "-F", "-e", name, "HEAD", "--", *pathspecs)
    patterns = _definition_patterns(re.escape(name))
    return any(_defined_names(patterns, line) for line in out.decode("utf-8", "replace").splitlines())


def _mentions(names: Collection[str]) -> Callable[[bytes], set[str]]:
    """The reader of which ``names`` a changed line holds, by the rule of the ``-G`` pattern of ``_scan``
    for one name: the name with no ``[A-Za-z0-9_]`` on either side. Git reads bytes (every git here runs
    under ``LC_ALL=C``), so the line is read as bytes too.
    """
    plain = {name.encode(): name for name in names if "$" not in name}
    # ``$`` is part of a name and not of a word, so such a name is not one of a line's words.
    dollar = [
        (name, re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(name.encode()) + rb"(?![A-Za-z0-9_])"))
        for name in names
        if "$" in name
    ]

    def read(line: bytes) -> set[str]:
        held = {plain[word] for word in _WORD_RE.findall(line) if word in plain}
        if dollar and b"$" in line:
            held.update(name for name, pattern in dollar if pattern.search(line))
        return held

    return read


def _scan(
    repo_root: Path,
    names: Collection[str],
    since: str | None,
    head: str,
    pathspecs: Collection[str],
    budget: Budget | None,
    every: set[str] | None = None,
) -> tuple[dict[str, tuple[Change, bool]], bool]:
    """The latest removal of each name in ``since..head`` (all history without
    ``since``), with whether git's default walk holds its commit, and whether the whole range was read.

    One pattern holds every name, so git prints a file when any of them is on one of its changed lines.
    A name's answer must not depend on the others searched with it: the definitions its commit added
    are read only from the files that hold the name itself on a changed line, which are the files git
    prints when the name is searched alone.

    Every commit of the range is read (``--full-history``), but the answer is the latest removal on git's
    default walk of the pathspecs (``rev-list``, in its order), which leaves out a side branch a merge took
    nothing from. Only a name that walk finds no removal of takes the latest from the other commits: a later
    merge can still make that removal the one HEAD shows. A pass cut short answers only from the walk's
    commits before the first one it did not read, and nothing from the others.

    With ``every``, git prints every changed file, which gives each name the same answer (a file that
    holds none of the names adds nothing to one), and the name of each definition a removed line held
    is added to ``every`` while it has at most ``MAX_DEFINED_NAMES``: no name outside it had a definition
    removed in the range.
    """
    revision = head if since is None else f"{since}..{head}"
    argv = ["git", "-C", str(repo_root), "log", "--full-history"]
    if every is None:
        alternatives = "|".join(re.escape(name) for name in names)
        argv += ["-E", "-G", f"(^|[^A-Za-z0-9_])({alternatives})([^A-Za-z0-9_]|$)"]
    argv += [
        "-p",
        "-U0",
        # ``-G`` always diffs with this algorithm, whatever ``diff.algorithm`` says: with another one the
        # printed lines would not be the lines the pattern was matched on.
        "--diff-algorithm=myers",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        f"--format={_HEADER}%h%x09%cs%x09%H",
        revision,
        "--",
        *pathspecs,
    ]
    if budget is not None and budget.expired:
        return {}, False
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=git_environment(_OVERRIDES),
            creationflags=GIT_CREATIONFLAGS,
        )
    except GIT_ERRORS:
        return {}, False
    assert proc.stdout is not None
    wanted = _definition_patterns("|".join(re.escape(name) for name in names)) if names else None
    anything = _definition_patterns(r"[A-Za-z_$][A-Za-z0-9_$]*")
    mentioned = _mentions(names)
    commit: tuple[str, str, str] | None = None
    removed: set[str] = set()
    files: list[tuple[set[str], list[str]]] = []
    in_header = False
    finished: list[tuple[str, dict[str, Change]]] = []

    def finish() -> None:
        if commit is None:
            return
        changes: dict[str, Change] = {}
        for name in sorted(removed):
            added = [new for held, defined in files if name in held for new in defined]
            if name not in added:
                changes[name] = Change(commit[0], commit[1], tuple(dict.fromkeys(added)))
        finished.append((commit[2], changes))

    def listing(*history: str) -> list[str] | None:
        code, listed = git(repo_root, "rev-list", "--no-merges", *history, revision, "--", *pathspecs, budget=budget)
        return listed.split() if code == 0 else None

    # Which commits git's default walk holds, and the order of every commit, read while git prints the changes.
    listings = ThreadPoolExecutor(max_workers=2) if names else None
    walk_job = None if listings is None else listings.submit(listing)
    order_job = None if listings is None else listings.submit(listing, "--full-history")

    # git can run for minutes before its first line, so the budget is a deadline on the process.
    remaining = None if budget is None else budget.remaining()
    watchdog = None if remaining is None else threading.Timer(remaining, proc.kill)
    if watchdog is not None:
        watchdog.start()
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith(_HEADER):
                finish()
                sha, _, rest = line[1:].partition("\t")
                date, _, full = rest.partition("\t")
                commit, removed, files, in_header = (
                    (sha, date, full),
                    cast("set[str]", set()),
                    cast("list[tuple[set[str], list[str]]]", []),
                    False,
                )
            elif line.startswith("diff --git"):
                in_header = True
                files.append((set(), []))
            elif line.startswith("@@ "):
                in_header = False
            elif in_header or commit is None:
                continue
            elif line.startswith(("-", "+")):
                if not files:
                    continue
                held, defined = files[-1]
                if len(held) < len(names):
                    held.update(mentioned(raw[1:].rstrip(b"\n")))
                if line.startswith("-"):
                    if wanted is not None:
                        removed.update(_defined_names(wanted, line[1:]))
                    if every is not None and len(every) <= MAX_DEFINED_NAMES:
                        every.update(_defined_names(anything, line[1:]))
                elif names:
                    defined.extend(_defined_names(anything, line[1:]))
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join()
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        returncode = proc.wait()
    # The last commit is whole only when git ended by itself. One the budget's kill cut short may
    # define the name again in a file git had not printed yet, so it is no removal.
    complete = returncode == 0
    if complete:
        finish()
    if listings is None or walk_job is None or order_job is None:
        return {}, complete
    walk, every_commit = walk_job.result(), order_job.result()
    listings.shutdown()
    if walk is None or every_commit is None:
        return {}, False
    place = {sha: index for index, sha in enumerate(walk)}
    order = {sha: position for position, sha in enumerate(every_commit)}
    walked: dict[str, tuple[int, Change]] = {}
    beside: dict[str, Change] = {}
    for sha, changes in finished:
        index = place.get(sha)
        for name, change in changes.items():
            if index is None:
                beside.setdefault(name, change)
            elif name not in walked or index < walked[name][0]:
                walked[name] = (index, change)
    # git prints the commits in the order ``order`` lists them, skipping those ``-G`` leaves out, so a pass
    # cut short has read every commit up to the last one it finished.
    passed = max((order.get(sha, -1) for sha, _ in finished), default=-1)
    unread = (
        len(walk)
        if complete
        else next((index for index, sha in enumerate(walk) if order.get(sha, len(order)) > passed), len(walk))
    )
    found = {name: (change, True) for name, (index, change) in walked.items() if index < unread}
    if complete:
        for name, change in beside.items():
            found.setdefault(name, (change, False))
    return found, complete


_WORDS_VERSION = 2


def names_never_in_code(
    repo_root: Path, names: Collection[str], pathspecs: Sequence[str], *, cache_dir: Path | None, budget: Budget | None
) -> set[str]:
    """The ``names`` that no line of ``pathspecs`` holds in ``HEAD`` or the index, and none held in a commit
    ``HEAD`` reaches. None of them where git did not run or was cut short: only a whole read says so.
    """
    code, out = git(repo_root, "rev-parse", "--verify", "-q", "HEAD^{commit}", budget=budget)
    if code != 0 or not names:
        return set()
    head = out.strip()
    mentioned = _mentions(names)
    words = [argument for name in sorted(names) for argument in ("-e", name)]
    wanted = set(names)
    for tree in ((head,), ()):
        options = ("--no-color", "-h", "-I", "-w", "-F", *(() if tree else ("--cached",)))
        code, lines = git_bytes(repo_root, "grep", *options, *words, *tree, "--", *pathspecs, budget=budget)
        if code not in (0, 1):
            return set()
        for line in lines.splitlines():
            wanted -= mentioned(line)

    path = None if cache_dir is None else _cache_path(cache_dir, repo_root, pathspecs, "words")
    # Per name: the commit at which history held no line with it, "?" and that commit where the search of it
    # was cut short, or None once a line did.
    known: dict[str, str | None] = {}
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["version"] == _WORDS_VERSION:
                known = dict(data["names"])
        except OSError, ValueError, KeyError, TypeError:
            pass
    wanted = {name for name in wanted if known.get(name, "") not in (None, f"?{head}")}
    since: dict[str, set[str]] = {}
    for name in wanted:
        answered = known.get(name) or ""
        # A search cut short read an unknown part of history, so at another commit all of it is read again.
        since.setdefault("" if answered.startswith("?") else answered, set()).add(name)
    absent: set[str] = set()
    for old, group in since.items():
        unheld = group
        if old != head:
            kept = old and git(repo_root, "cat-file", "-e", f"{old}^{{commit}}", budget=budget)[0] == 0
            held, whole = _history_holds(repo_root, group, f"{old}..{head}" if kept else head, pathspecs, budget)
            known.update(dict.fromkeys(held))
            if not whole:
                known.update(dict.fromkeys(group - held, f"?{head}"))
                continue
            unheld = group - held
        absent |= unheld
        known.update(dict.fromkeys(unheld, head))
    if path is not None and since:
        _save_json(path, {"version": _WORDS_VERSION, "names": known})
    return absent


def _history_holds(
    repo_root: Path, names: Collection[str], revision: str, pathspecs: Sequence[str], budget: Budget | None
) -> tuple[set[str], bool]:
    """The ``names`` a line of a diff in ``revision`` holds, and whether that answers for all of them:
    every name was found, or the range was read to its end.
    """
    if budget is not None and budget.expired:
        return set(), False
    alternatives = "|".join(re.escape(name) for name in names)
    argv = ["git", "-C", str(repo_root), "log", "--full-history", "-E"]
    argv += ["-G", f"(^|[^A-Za-z0-9_])({alternatives})([^A-Za-z0-9_]|$)", "-p", "-U0", "--diff-algorithm=myers"]
    argv += ["--no-color", "--no-ext-diff", "--no-textconv", "--format=", revision, "--", *pathspecs]
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=git_environment(_OVERRIDES),
            creationflags=GIT_CREATIONFLAGS,
        )
    except GIT_ERRORS:
        return set(), False
    assert proc.stdout is not None
    remaining = None if budget is None else budget.remaining()
    watchdog = None if remaining is None else threading.Timer(remaining, proc.kill)
    if watchdog is not None:
        watchdog.start()
    mentioned = _mentions(names)
    held: set[str] = set()
    try:
        for line in proc.stdout:
            if line.startswith((b"-", b"+")):
                held |= mentioned(line[1:].rstrip(b"\n"))
                if len(held) == len(names):
                    break
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join()
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        returncode = proc.wait()
    return held, len(held) == len(names) or returncode == 0


def _cache_path(cache_dir: Path, repo_root: Path, pathspecs: Collection[str], kind: str = "removed") -> Path:
    key = hashlib.sha256("\0".join([str(repo_root.resolve()), *sorted(pathspecs)]).encode()).hexdigest()[:24]
    return cache_dir / f"{kind}-{key}.json"


class _Cached(NamedTuple):
    """The commit a name was searched up to, the removal found (None: none),
    and whether the search was cut short: then nothing is known beyond
    ``change``. ``capped``: a capped search (``HistoryReader.find_removed``
    with ``seconds``) cut it short, which a search with the whole budget does
    not take as its answer. ``walked``: git's default walk holds the removal's
    commit (``_scan``).
    """

    sha: str
    change: Change | None
    partial: bool = False
    capped: bool = False
    walked: bool = True


def _load_cache(path: Path | None) -> dict[str, _Cached]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _CACHE_VERSION:
            return {}
        out: dict[str, _Cached] = {}
        for name, entry in data["names"].items():
            change = entry["change"]
            found = None if change is None else Change(change["sha"], change["date"], tuple(change["added"]))
            out[name] = _Cached(
                entry["sha"], found, bool(entry["partial"]), bool(entry.get("capped", False)), bool(entry["walked"])
            )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return {}
    else:
        return out


def _save_cache(path: Path | None, entries: Mapping[str, _Cached]) -> None:
    if path is None:
        return
    data = {
        "version": _CACHE_VERSION,
        "names": {
            name: {
                "sha": entry.sha,
                "change": None
                if entry.change is None
                else {"sha": entry.change.sha, "date": entry.change.date, "added": entry.change.added},
                "partial": entry.partial,
                "capped": entry.capped,
                "walked": entry.walked,
            }
            for name, entry in sorted(entries.items())
        },
    }
    _save_json(path, data)


_DEFINED_VERSION = 2
# A history of committed bundles removes a local in nearly every line: 2.3 million names, a 29 MB list.
# 100,000 names load in about 10 ms (12 MB); the histories measured removed 3,000 at most.
MAX_DEFINED_NAMES = 100_000
_TOO_MANY: Literal["too_many"] = "too_many"


def _load_defined(path: Path) -> tuple[str, frozenset[str]] | Literal["too_many"] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != _DEFINED_VERSION:
            return None
        names = data["names"]
        if names == _TOO_MANY:
            return _TOO_MANY
        if not isinstance(data["sha"], str) or not isinstance(names, list):
            return None
        if not all(isinstance(name, str) for name in names):
            return None
        return data["sha"], frozenset(names)
    except OSError, ValueError, KeyError, TypeError:
        return None


def _save_json(path: Path, data: object) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(path)
    except OSError:
        return


def _save_defined(path: Path, head: str, names: Collection[str]) -> None:
    """Keep ``names`` as the list at ``head``; past ``MAX_DEFINED_NAMES``, that this history keeps none."""
    kept = _TOO_MANY if len(names) > MAX_DEFINED_NAMES else sorted(names)
    _save_json(path, {"version": _DEFINED_VERSION, "sha": head, "names": kept})


def _defined_at(
    repo_root: Path, head: str, pathspecs: Collection[str], path: Path, budget: Budget | None
) -> frozenset[str] | Literal["too_many"] | None:
    """Every name a definition of which a commit reachable from ``head`` removed, or more: the names kept at
    an earlier commit with those of the commits since (``kept..head``, which holds every commit ``head``
    reaches and the kept commit does not, whether or not ``head`` descends from it). None when nothing is
    kept or git could not read the commits since; ``"too_many"`` when the history has more than the list
    keeps.
    """
    kept = _load_defined(path)
    if not isinstance(kept, tuple):
        return kept
    sha, names = kept
    if sha == head:
        return names
    since: set[str] = set()
    _, complete = _scan(repo_root, (), sha, head, pathspecs, budget, every=since)
    if not complete:
        return None
    _save_defined(path, head, names | since)
    return _TOO_MANY if len(names | since) > MAX_DEFINED_NAMES else names | since


def removed_definitions(
    repo_root: Path,
    names: Iterable[str],
    pathspecs: Collection[str],
    *,
    cache_dir: Path | None = None,
    budget: Budget | None = None,
    capped: bool = False,
    searched: set[str] | None = None,
) -> dict[str, Change]:
    r"""The latest commit that removed a definition of each name (a ``def``,
    ``class``, ``function``, ``const``… line, or a constant assigned at the
    start of a line) without defining it again in the same commit. A name no
    commit removed is absent; so is every name the budget or git cut short.
    ``searched`` is filled with the names whose history was read to its end,
    which tells the two apart.

    All names go through one ``git log`` pass, because a scan of the whole
    history costs seconds. ``-E`` with an explicit boundary class is the form
    git's regex finds identifiers with (``\b`` matches nothing there).

    The answer per name is kept in ``cache_dir`` with the commit it was
    searched up to: when ``HEAD`` descends from it, only the commits since are
    read and merged, otherwise the name is searched again. Git lists the newest
    commit first, so a removal found before the budget ran out is the latest one
    and is kept; the commit git was cut short in is not read. A name not found
    by then is marked as cut short at this ``HEAD``, so the next run at the same
    ``HEAD`` does not pay for the same pass again;
    a mark a ``capped`` search left is redone by one that is not.

    A name no answer is kept for needs a pass over the whole history. The first such pass reads every
    change, and keeps the names of all the definitions history removed (``_defined_at``), extended by
    the commits since at a later ``HEAD``: a name outside them is answered without git.
    """
    wanted = sorted({name for name in names if _NAME_RE.fullmatch(name)})
    code, head_out = git(repo_root, "rev-parse", "HEAD", budget=budget)
    head = head_out.strip()
    if not wanted or code != 0 or not head:
        return {}
    cache_file = None if cache_dir is None else _cache_path(cache_dir, repo_root, pathspecs)
    cached = _load_cache(cache_file)
    descends: dict[str, bool] = {}
    searched_from: dict[str | None, list[str]] = {}
    answers: dict[str, Change | None] = {}
    read_whole: set[str] = set()
    for name in wanted:
        entry = cached.get(name)
        if entry is not None and entry.sha == head and (capped or not entry.capped):
            answers[name] = entry.change
            if not entry.partial:
                read_whole.add(name)
            continue
        if entry is not None and not entry.partial:
            if entry.sha not in descends:
                descends[entry.sha] = (
                    git(repo_root, "merge-base", "--is-ancestor", entry.sha, head, budget=budget)[0] == 0
                )
            if descends[entry.sha]:
                searched_from.setdefault(entry.sha, []).append(name)
                continue
        searched_from.setdefault(None, []).append(name)
    updated = dict(cached)
    roots = searched_from.pop(None, [])
    every: set[str] | None = None
    defined_file = None if cache_dir is None else _cache_path(cache_dir, repo_root, pathspecs, "defined")
    if roots and defined_file is not None:
        defined = _defined_at(repo_root, head, pathspecs, defined_file, budget)
        if defined is None:
            every = set()
        elif isinstance(defined, frozenset):
            for name in roots:
                if name not in defined:
                    answers[name] = None
                    updated[name] = _Cached(head, None)
                    read_whole.add(name)
            roots = [name for name in roots if name in defined]
    if roots:
        searched_from[None] = roots
    for since, group in searched_from.items():
        found, complete = _scan(repo_root, group, since, head, pathspecs, budget, every if since is None else None)
        if since is None and complete and every is not None and defined_file is not None:
            _save_defined(defined_file, head, every)
        if complete:
            read_whole.update(group)
        for name in group:
            kept = cached[name] if since is not None else None
            change, walked = _latest(found.get(name), kept)
            if complete or name in found:
                answers[name] = change
                updated[name] = _Cached(head, change, walked=walked)
            elif budget is not None and budget.expired:
                answers[name] = change
                updated[name] = _Cached(head, change, partial=True, capped=capped, walked=walked)
    if updated != cached:
        _save_cache(cache_file, updated)
    if searched is not None:
        searched.update(read_whole)
    return {name: change for name, change in answers.items() if change is not None}


def _latest(new: tuple[Change, bool] | None, kept: _Cached | None) -> tuple[Change | None, bool]:
    """A name's answer from the commits since ``kept`` and the one kept: a removal git's default walk holds
    wins over one it skips, and of two of the same kind the newer one.
    """
    if new is not None and new[1]:
        return new
    if kept is not None and kept.change is not None and kept.walked:
        return kept.change, True
    if new is not None:
        return new
    return (None, True) if kept is None else (kept.change, kept.walked)


def _mark_capped(repo_root: Path, names: Iterable[str], pathspecs: Collection[str], *, cache_dir: Path | None) -> None:
    """Keep ``names`` as cut short by a capped search at this ``HEAD`` in the
    cache of ``pathspecs`` (``removed_definitions``), each with the removal
    it already has, so another capped search at the same ``HEAD`` skips them.
    """
    head = run_git(repo_root, "rev-parse", "HEAD")
    if cache_dir is None or head is None or not head.strip():
        return
    cache_file = _cache_path(cache_dir, repo_root, pathspecs)
    cached = _load_cache(cache_file)
    updated = dict(cached)
    for name in names:
        entry = cached.get(name)
        if _NAME_RE.fullmatch(name) and (entry is None or entry.sha != head.strip()):
            updated[name] = _Cached(head.strip(), None if entry is None else entry.change, partial=True, capped=True)
    if updated != cached:
        _save_cache(cache_file, updated)


def history_cache_dir(repo_root: Path) -> Path | None:
    """Where the per-name removal answers and the rename map are kept: the user's cache, never the audited repository
    (None there: the answers are not kept).
    """
    from stack_intel.ts_bridge import repo_cache_dir

    return repo_cache_dir(repo_root, "history")


# The rename map's pass takes at most this share of what the budget has left, and the lookups of the
# paths it cannot answer stop while this reserve share is left for the removal searches after them.
_RENAME_PASS_SHARE = 0.4
_HISTORY_RESERVE_SHARE = 0.4


def _followed(found: Renames, path: str, exists: Callable[[str], bool]) -> Rename | None:
    current, similarity = path, IDENTICAL
    for _ in range(RENAME_HOPS):
        deletion = found.lookup(current)[1]
        if deletion is None or deletion.new is None or not deletion.sure:
            return None
        current, similarity = deletion.new, min(similarity, deletion.similarity)
        if exists(current):
            return Rename(path, current, deletion.sha, similarity)
    return None


class HistoryReader:
    """The git facts a fix may use, within one run's ``budget``: a rename, and
    the removal of a definition (``find`` the names first, so one pass serves
    them all). Without full history every answer is None.
    """

    def __init__(self, repo_root: Path, *, cache_dir: Path | None = None, budget: Budget | None = None) -> None:
        self.repo_root = repo_root
        self.cache_dir = cache_dir
        self.budget = budget if budget is not None else Budget(10.0)
        self._full: bool | None = None
        self._removed: dict[str, Change] = {}
        self._never_removed: set[str] = set()
        self._renames: Renames | None = None
        self._lookups: Budget | None = None
        self._short: dict[str, str] = {}
        self._merges: bool | None = None
        self._asked: dict[str, Rename | None] = {}
        self._asked_file: Path | None = None

    @property
    def full(self) -> bool:
        if self._full is None:
            self._full = history_state(self.repo_root) == "full"
        return self._full

    def renamed_path(self, path: str) -> Rename | None:
        answer = self._answer(path)
        if answer is None:
            return None
        self._abbreviate({answer.sha})
        return replace(answer, sha=self._short.get(answer.sha, answer.sha))

    def renamed_paths(self, paths: Iterable[str]) -> None:
        """Answer ``paths`` ahead of ``renamed_path``, so their commits are abbreviated in one call."""
        answers = [self._answer(path) for path in dict.fromkeys(paths)]
        self._abbreviate({answer.sha for answer in answers if answer is not None})

    def _answer(self, path: str) -> Rename | None:
        """``renamed_path`` with the commit's full name. From the map of every deletion (``renames``), read within
        ``_RENAME_PASS_SHARE`` of the budget. In a history with merges, the walk's newest deletion of a path deleted
        more than once can be one on a side branch that ``git log -- <path>`` simplifies away, so there the map answers
        only a path one commit deleted, and only once complete. Any other path is asked on its own while
        ``_HISTORY_RESERVE_SHARE`` of the budget is left for the searches after it, and the answer git gave is kept at
        HEAD.
        """
        if not self.full:
            return None
        renamed = self._rename_map()
        known, deletion = renamed.lookup(path)
        if known and deletion is None:
            return None
        if known and deletion is not None and ((renamed.complete and deletion.count == 1) or not self._has_merges()):
            if deletion.new is None:
                return None
            return Rename(path, deletion.new, deletion.sha, deletion.similarity, deletion.sure)
        if path not in self._asked:
            answered, answer, full = _renamed_alone(self.repo_root, path, self._lookups)
            if not answered:
                return None
            if answer is not None:
                self._short[full] = answer.sha
                answer = replace(answer, sha=full)
            self._asked[path] = answer
            if self._asked_file is not None and renamed.key is not None:
                _save_asked(self._asked_file, renamed.key, renamed.head, self._asked)
        return self._asked[path]

    def _rename_map(self) -> Renames:
        if self._renames is None:
            remaining = self.budget.remaining()
            if remaining is None:
                self._renames = renames(self.repo_root, cache_dir=self.cache_dir, budget=self.budget)
                self._lookups = self.budget
            else:
                share = Budget(remaining * _RENAME_PASS_SHARE)
                self._renames = renames(self.repo_root, cache_dir=self.cache_dir, budget=share)
                left = self.budget.remaining() or 0.0
                self._lookups = Budget(max(0.0, left - remaining * _HISTORY_RESERVE_SHARE))
            if self.cache_dir is not None and self._renames.key is not None:
                self._asked_file = _cache_path(self.cache_dir, self.repo_root, (), "asked-renames")
                self._asked = _load_asked(self._asked_file, self._renames.key, self._renames.head)
        return self._renames

    def moved_from(
        self, folder: str, exists: Callable[[str], bool]
    ) -> tuple[list[str], dict[str, Rename | None]] | None:
        """What the newest commit that deleted from ``folder`` deleted there, and where each path any commit
        deleted under it is now (the first it moved to that ``exists``, None for nowhere). From the map of every
        deletion alone, so no git call for each file; None without the whole map.
        """
        if not self.full or not (found := self._rename_map()).complete:
            return None
        under = found.under(folder)
        newest = max(under.values(), key=lambda deletion: deletion.time).sha if under else ""
        now = {path: _followed(found, path, exists) for path in under}
        self._abbreviate({moved.sha for moved in now.values() if moved is not None})
        return [path for path, deletion in under.items() if deletion.sha == newest], {
            path: None if moved is None else replace(moved, sha=self._short.get(moved.sha, moved.sha))
            for path, moved in now.items()
        }

    def _has_merges(self) -> bool:
        """True also when git cannot say, which asks the path on its own."""
        if self._merges is None:
            self._merges = (
                run_git(self.repo_root, "rev-list", "--merges", "-n", "1", "HEAD", budget=self._lookups) != ""
            )
        return self._merges

    def _abbreviate(self, shas: Collection[str]) -> None:
        """Each of ``shas`` as ``%h`` writes it now (an abbreviation kept from an earlier run could be shorter
        than a fresh lookup's once the repository has grown), in one call under the whole budget, which the
        lookups on their own may have spent; a commit git cannot abbreviate keeps its full name.
        """
        missing = sorted(sha for sha in shas if sha not in self._short)
        if not missing:
            return
        code, out = self._short_names(missing)
        if code not in (0, None):
            # ``--ignore-missing`` skips a name git cannot resolve, not a well-formed one it does not have.
            code, listed = git_bytes(
                self.repo_root,
                "cat-file",
                "--batch-check=%(objectname)",
                budget=self.budget,
                stdin="".join(f"{sha}\n" for sha in missing).encode(),
            )
            held = [line for line in listed.decode("utf-8", "replace").splitlines() if " " not in line]
            if code != 0 or not held:
                return
            code, out = self._short_names(held)
        if code != 0:
            return
        for line in out.decode("utf-8", "replace").splitlines():
            full, _, short = line.partition(" ")
            if short:
                self._short[full] = short

    def _short_names(self, shas: Sequence[str]) -> tuple[int | None, bytes]:
        return git_bytes(
            self.repo_root,
            "log",
            "--no-walk=unsorted",
            "--stdin",
            "--ignore-missing",
            "--format=%H %h",
            budget=self.budget,
            stdin="".join(f"{sha}\n" for sha in shas).encode(),
        )

    def find_removed(
        self, names: Iterable[str], groups: Sequence[Collection[str]], *, seconds: float | None = None
    ) -> None:
        """Search each group of pathspecs in turn for the names still unfound, so a
        slow group (committed bundles) comes last and cannot starve the others.
        ``seconds`` caps this search below what the run's budget has left.
        """
        budget = self.budget
        if seconds is not None:
            remaining = budget.remaining()
            budget = Budget(seconds if remaining is None else min(seconds, remaining))
        pending = set(names)
        cut_short: set[str] = set()
        for index, pathspecs in enumerate(groups if self.full else ()):
            searched: set[str] = set()
            found = removed_definitions(
                self.repo_root,
                pending,
                pathspecs,
                cache_dir=self.cache_dir,
                budget=budget,
                capped=seconds is not None,
                searched=searched,
            )
            self._removed.update(found)
            cut_short |= pending - searched
            pending -= found.keys()
            if not pending:
                break
            if budget.expired:
                if index + 1 < len(groups):
                    cut_short |= pending
                # A capped search gets one try per HEAD: without the marks the groups it did not reach
                # would each cost a capped pass in the runs after it.
                if seconds is not None:
                    for rest in groups[index:]:
                        _mark_capped(self.repo_root, pending, rest, cache_dir=self.cache_dir)
                break
        if self.full:
            self._never_removed |= pending - cut_short

    def removed(self, name: str) -> Change | None:
        return self._removed.get(name)

    def never_removed(self, name: str) -> bool:
        """Whether a ``find_removed`` read every group to its end for ``name`` and found no removal."""
        return name in self._never_removed and name not in self._removed

    def never_in_code(self, names: Collection[str], pathspecs: Sequence[str]) -> set[str]:
        """``names_never_in_code`` within the run's budget; none of them without full history."""
        if not self.full:
            return set()
        return names_never_in_code(self.repo_root, names, pathspecs, cache_dir=self.cache_dir, budget=self.budget)


ScopeKind = Literal["base", "staged", "unstaged"]
_MAX_PAIRED_CANDIDATES = 100_000
_MAX_PAIRED_BYTES = 1 << 20
_MIN_SIMILARITY = 50
_GREP_NEEDLES = 100
_REGULAR_MODES = frozenset({"100644", "100755"})
_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_C_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, '"': 34, "\\": 92}


@dataclass(frozen=True)
class Scope:
    """What a change is measured over. ``base``: the commit the work tree
    (``base``) or the index (``staged``) is compared with. ``unstaged`` is the
    work tree against the index, plus untracked files.
    """

    kind: ScopeKind
    base: str | None = None


class FileChange(NamedTuple):
    """One path a change touched: ``A``dded, ``M``odified, ``D``eleted or ``R``enamed
    (``old_path`` is where it was). ``similarity`` is git's percentage for a
    rename; ``untracked``: the new path is not in the index. ``unpaired``: an untracked
    new file that may be a moved file whose pairing was skipped (too many candidates).
    ``chance``: a rename whose pair git may have chosen by chance, so its old content is this one's but its
    old path need not be (``flag_chance_renames``).
    """

    status: Literal["A", "M", "D", "R"]
    path: str
    old_path: str | None = None
    similarity: int = 100
    untracked: bool = False
    unpaired: bool = False
    chance: bool = False

    @property
    def paths(self) -> tuple[str, ...]:
        """Every path the change names: the old one too for a rename."""
        return (self.path,) if self.old_path is None else (self.old_path, self.path)


def resolve_base(repo_root: Path, rev: str, *, budget: Budget | None = None) -> str | None:
    """The commit a branch at ``rev`` forked from ``HEAD`` (``rev`` itself for
    ``HEAD``); None for an unknown revision, an unborn ``HEAD`` and a shallow
    clone that lacks the common ancestor. ``rev`` must not start with ``-``.
    """
    code, out = git(repo_root, "merge-base", rev, "HEAD", budget=budget)
    sha = out.strip()
    return sha if code == 0 and sha else None


def merge_bases(repo_root: Path, rev: str, *, budget: Budget | None = None) -> list[str]:
    """Every commit ``resolve_base`` could give: two or more where ``rev`` and ``HEAD`` merged each other."""
    code, out = git(repo_root, "merge-base", "--all", rev, "HEAD", budget=budget)
    return out.split() if code == 0 else []


def head_commit(repo_root: Path, *, budget: Budget | None = None) -> str | None:
    code, out = git(repo_root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}", budget=budget)
    sha = out.strip()
    return sha if code == 0 and sha else None


def pushed_bases(repo_root: Path, commit: str) -> list[str] | None:
    """The newest commits under ``commit`` that a remote branch holds, one per merged side, the nearest first;
    None when git could not list them.
    """
    # Names alone: the default format reads each ref's object, so a ref to a missing one would read as no ref.
    refs = run_git(repo_root, "for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes")
    if refs == "":
        return []
    listed = None if refs is None else run_git(repo_root, "rev-list", "--boundary", commit, "--not", "--remotes")
    if listed is None:
        return None
    if not listed:
        return [commit]
    edges = [line[1:] for line in listed.split() if line.startswith("-")]
    if len(edges) > 1:
        # A side that another one contains, such as an old fork point, says nothing the newer one does not.
        edges = (run_git(repo_root, "merge-base", "--independent", *edges) or "").split() or edges

    def behind(edge: str) -> int:
        return int(run_git(repo_root, "rev-list", "--count", f"{edge}..{commit}") or 0)

    return sorted(edges, key=behind)


def _split_paths(data: bytes) -> list[str]:
    return [item.decode("utf-8", "surrogateescape") for item in data.split(b"\0") if item]


def safe_path(path: str) -> bool:
    """Whether a path from a git tree stays under the directory it is joined to: relative, with no
    empty, ``.`` or ``..`` component and no backslash or NUL. git stores such names when a tree is
    written by hand (``git mktree``), and a fetch does not reject them unless ``transfer.fsckObjects`` is on.
    """
    return (
        bool(path)
        and not path.startswith("/")
        and "\\" not in path
        and "\0" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _name_status(listing: bytes) -> list[FileChange]:
    """The changes of a ``diff --name-status -z`` listing; an entry naming a path ``safe_path`` rejects is left out."""
    fields = iter(_split_paths(listing))
    out: list[FileChange] = []
    for status in fields:
        if status[0] in "RC":
            old, new = next(fields, ""), next(fields, "")
            if status[0] == "R" and safe_path(old) and safe_path(new):
                out.append(FileChange("R", new, old, int(status[1:] or 0)))
            elif safe_path(new):
                out.append(FileChange("A", new))
            continue
        path = next(fields, "")
        if not safe_path(path):
            continue
        out.append(FileChange("D" if status[0] == "D" else "A" if status[0] == "A" else "M", path))
    return out


def batch_blobs(
    repo_root: Path, rev: str, paths: Sequence[str], budget: Budget | None = None
) -> dict[str, bytes | None]:
    """What each of ``paths`` held at ``rev``, in one ``git cat-file --batch``: None for a path git answers with no
    blob. A path it was not asked for, or did not answer, is absent.
    """
    names = [path for path in paths if "\n" not in path]
    held: dict[str, bytes | None] = {}
    if not names:
        return held
    request = "".join(f"{rev}:./{path}\n" for path in names).encode("utf-8", "surrogateescape")
    code, out = git_bytes(repo_root, "cat-file", "--batch", stdin=request, budget=budget)
    if code != 0:
        return held
    at = 0
    for path in names:
        end = out.find(b"\n", at)
        if end < 0:
            break
        line = out[at:end]
        header = line.split()
        at = end + 1
        # A name with spaces makes a "missing" line any number of words long.
        if line.endswith(b" missing") or len(header) != 3 or not header[2].isdigit():
            held[path] = None
            continue
        size = int(header[2])
        if at + size >= len(out):
            break
        held[path] = out[at : at + size] if header[1] == b"blob" else None
        at += size + 1
    return held


def blob_contents(repo_root: Path, rev: str, paths: Sequence[str], budget: Budget | None = None) -> dict[str, bytes]:
    """What each of ``paths`` held at ``rev``, in one ``git cat-file --batch``; a path with no blob is absent."""
    held = batch_blobs(repo_root, rev, paths, budget)
    return {path: data for path, data in held.items() if data is not None}


def _read_regular(path: Path) -> bytes | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_PAIRED_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _similarity(old: bytes, new: bytes) -> int:
    """The percentage of distinct lines the two contents share."""
    before, after = set(old.splitlines()), set(new.splitlines())
    union = len(before | after)
    return 100 * len(before & after) // union if union else 0


def _pair_moves(repo_root: Path, base: str, changes: list[FileChange], budget: Budget | None) -> list[FileChange]:
    """Pair a deleted path with the untracked file it became, which is how an
    unstaged ``mv`` looks: git sees a deletion and a new file. Identical content
    pairs when the pair is the only one with that content; otherwise the most
    similar contents pair, from ``_MIN_SIMILARITY`` percent of shared lines up.
    """
    deleted = [change for change in changes if change.status == "D"]
    suffixes = {posixpath.splitext(change.path)[1] for change in deleted}
    created = [
        change
        for change in changes
        if change.status == "A" and change.untracked and posixpath.splitext(change.path)[1] in suffixes
    ]
    if not deleted or not created:
        return changes
    if len(deleted) * len(created) > _MAX_PAIRED_CANDIDATES:
        flagged = {change.path for change in created}
        return [
            change._replace(unpaired=True) if change.path in flagged and change.untracked else change
            for change in changes
        ]
    before = blob_contents(repo_root, base, [change.path for change in deleted], budget)
    after = {change.path: data for change in created if (data := _read_regular(repo_root / change.path)) is not None}
    paired = _pairs(before, after)
    gone = {old for old, _ in paired.values()}
    return [
        FileChange("R", change.path, paired[change.path][0], paired[change.path][1], untracked=True)
        if change.path in paired and change.untracked
        else change
        for change in changes
        if change.path not in gone or change.status != "D"
    ]


def _pairs(before: Mapping[str, bytes], after: Mapping[str, bytes]) -> dict[str, tuple[str, int]]:
    """``{new path: (old path, similarity)}`` for each content that has a partner."""
    old_by_content: dict[bytes, list[str]] = {}
    for path, data in before.items():
        old_by_content.setdefault(data, []).append(path)
    new_by_content: dict[bytes, list[str]] = {}
    for path, data in after.items():
        new_by_content.setdefault(data, []).append(path)
    paired: dict[str, tuple[str, int]] = {}
    for data, olds in old_by_content.items():
        news = new_by_content.get(data, ())
        if len(olds) == 1 and len(news) == 1:
            paired[news[0]] = (olds[0], IDENTICAL)
    free_old = {path for path in before if path not in {old for old, _ in paired.values()}}
    free_new = {path for path in after if path not in paired}
    scores = sorted(
        ((_similarity(before[old], after[new]), old, new) for old in free_old for new in free_new if before[old]),
        key=lambda item: (-item[0], item[1], item[2]),
    )
    for score, old, new in scores:
        if score < _MIN_SIMILARITY:
            break
        if old in free_old and new in free_new:
            paired[new] = (old, score)
            free_old.discard(old)
            free_new.discard(new)
    return paired


def changed_files(repo_root: Path, scope: Scope, *, budget: Budget | None = None) -> list[FileChange] | None:
    """The paths ``scope`` changed, sorted. A ``base`` scope compares the work
    tree with ``scope.base`` (committed, staged, unstaged and untracked changes
    alike) and pairs an unstaged move by content; ``staged`` is the index against
    ``scope.base``. None when git cannot say.
    """
    argv = ["diff", "--name-status", "-M", "-l1000", "-z", "--no-ext-diff", "--relative"]
    if scope.kind == "staged":
        argv.append("--cached")
    if scope.kind != "unstaged" and scope.base is not None:
        argv.append(scope.base)
    listing_untracked = scope.kind != "staged"
    with ThreadPoolExecutor(max_workers=2) as pool:
        untracked = ("ls-files", "-z", "--others", *git_ignores.listing_rules(repo_root))
        others_job = pool.submit(git_bytes, repo_root, *untracked, budget=budget) if listing_untracked else None
        code, listing = git_bytes(repo_root, *argv, budget=budget)
        others = others_job.result() if others_job is not None else (0, b"")
    if code != 0 or others[0] != 0:
        return None
    changes = _name_status(listing)
    if listing_untracked:
        changes += [FileChange("A", path, untracked=True) for path in _split_paths(others[1]) if not path.endswith("/")]
        if scope.kind == "base" and scope.base is not None:
            changes = _pair_moves(repo_root, scope.base, changes, budget)
    return sorted(changes, key=lambda change: change.path)


def flag_chance_renames(
    repo_root: Path, scope: Scope, changes: Sequence[FileChange], *, budget: Budget | None = None
) -> list[FileChange]:
    """``changes``, with ``chance`` set on each rename that may have been chosen by chance: another removed or
    added file holds the same content, the files are empty, or git does not say what one of them holds.
    """
    if scope.base is None or not any(change.status == "R" for change in changes):
        return list(changes)
    removed = [change.old_path or change.path for change in changes if change.status in ("D", "R")]
    added = [change.path for change in changes if change.status in ("A", "R")]
    # ``git diff`` without a base compares the work tree with the index.
    before = _index_ids(repo_root, budget) if scope.kind == "unstaged" else _tree_ids(repo_root, scope.base, budget)
    after = _index_ids(repo_root, budget)
    if scope.kind != "staged":
        dirty = _dirty_paths(repo_root, budget)
        read = [path for path in added if path not in after or path in dirty]
        length = len(next(iter(before.values()), ""))
        for path in read:
            after.pop(path, None)
        after.update(_work_tree_ids(repo_root, read, length, budget))
    held = _Contents(
        ((before[path], path) for path in removed if path in before),
        ((after[path], path) for path in added if path in after),
    )

    def by_chance(change: FileChange) -> bool:
        old_path = change.old_path or ""
        old, new = before.get(old_path), after.get(change.path)
        return old is None or new is None or not held.proves(old_path, change.path, old, new)

    return [
        change._replace(chance=True) if change.status == "R" and by_chance(change) else change for change in changes
    ]


def _dirty_paths(repo_root: Path, budget: Budget | None) -> frozenset[str]:
    """The paths whose file may differ from the index; git reads none of them to say so."""
    code, out = git_bytes(repo_root, "diff-files", "--name-only", "--relative", "-z", budget=budget)
    return frozenset(_split_paths(out) if code == 0 else ())


def _tree_ids(repo_root: Path, rev: str, budget: Budget | None) -> dict[str, str]:
    """The blob id of each path ``rev`` holds, or nothing where git did not answer."""
    code, out = git_bytes(repo_root, "ls-tree", "-r", "-z", rev, budget=budget)
    entries = (item.partition("\t") for item in _split_paths(out) if code == 0)
    return {path: meta.split()[2] for meta, tab, path in entries if tab}


def _index_ids(repo_root: Path, budget: Budget | None) -> dict[str, str]:
    """The blob id of each path in the index, or nothing where git did not answer."""
    code, out = git_bytes(repo_root, "ls-files", "-s", "-z", budget=budget)
    entries = (item.partition("\t") for item in _split_paths(out) if code == 0)
    return {path: meta.split()[1] for meta, tab, path in entries if tab}


def _blob_id(data: bytes, length: int) -> str:
    """The id git gives ``data``, in the object format whose ids are ``length`` long."""
    algorithm = hashlib.sha256 if length == hashlib.sha256().digest_size * 2 else hashlib.sha1
    return algorithm(b"blob %d\0%s" % (len(data), data), usedforsecurity=False).hexdigest()


def _work_tree_ids(repo_root: Path, paths: Sequence[str], length: int, budget: Budget | None) -> dict[str, str]:
    """The id git would store for each file or link of ``paths`` in the work tree, git's filters applied."""
    found: dict[str, str] = {}
    files: list[str] = []
    for path in paths:
        full = repo_root / path
        try:
            if full.is_symlink():
                found[path] = _blob_id(os.fsencode(os.readlink(full)), length)  # noqa: PTH115 -- Path rewrites the target
            elif full.is_file() and os.access(full, os.R_OK) and "\n" not in path:
                files.append(path)
        except OSError:
            continue
    if files:
        found.update(zip(files, hash_files(repo_root, files, budget=budget) or (), strict=False))
    return found


def hash_files(repo_root: Path, paths: Sequence[str], *, budget: Budget | None = None) -> list[str] | None:
    """The id git would store for each of ``paths``, files of the work tree below ``repo_root`` with no newline
    in their names; None when git cannot say.
    """
    # ``--stdin-paths`` reads from the top of the git repository, which may lie above ``repo_root``.
    code, prefix = git_bytes(repo_root, "rev-parse", "--show-prefix", budget=budget)
    if code != 0:
        return None
    # git C-unquotes a line that starts with a double quote; `./` keeps each path literal.
    start = b"./" + prefix.rstrip(b"\n")
    asked = b"".join(start + f"{path}\n".encode("utf-8", "surrogateescape") for path in paths)
    code, out = git_bytes(repo_root, "hash-object", "--stdin-paths", budget=budget, stdin=asked)
    return out.decode("ascii", "replace").split() if code == 0 else None


def _unquote(name: str) -> str:
    """A path as ``git diff`` writes it: quoted with C escapes when it holds a quote, a backslash or a control
    character.
    """
    if not (name.startswith('"') and name.endswith('"') and len(name) >= 2):
        return name.removesuffix("\t")
    raw = bytearray()
    body = name[1:-1].encode("utf-8", "surrogateescape")
    index = 0
    while index < len(body):
        char = chr(body[index])
        if char != "\\" or index + 1 >= len(body):
            raw.append(body[index])
            index += 1
            continue
        following = chr(body[index + 1])
        if following in _C_ESCAPES:
            raw.append(_C_ESCAPES[following])
            index += 2
        elif following in "01234567":
            digits = body[index + 1 : index + 4].decode("ascii", "ignore")
            octal = re.match(r"[0-7]{1,3}", digits)
            width = len(octal[0]) if octal else 1
            raw.append(int(octal[0], 8) & 0xFF if octal else body[index + 1])
            index += 1 + width
        else:
            raw.append(body[index + 1])
            index += 2
    return raw.decode("utf-8", "surrogateescape")


def _lines_of(data: bytes) -> list[bytes]:
    return data.splitlines()


def _written_untracked(
    repo_root: Path, scope: Scope, change: FileChange, held: Mapping[str, bytes | None]
) -> tuple[range, ...]:
    """The lines of an untracked path that ``scope`` wrote: all of a new file, none of an
    unchanged move, and of a move with edits those that differ from the content it moved from.
    """
    try:
        data = (repo_root / change.path).read_bytes()
    except OSError:
        return ()
    lines = _lines_of(data)
    if change.status == "A":
        return (range(1, len(lines) + 1),) if lines else ()
    if change.similarity >= IDENTICAL or scope.base is None or change.old_path is None:
        return ()
    old = held[change.old_path] if change.old_path in held else show(repo_root, scope.base, change.old_path)
    if old is None:
        return ()
    matcher = difflib.SequenceMatcher(None, _lines_of(old), lines, autojunk=False)
    return tuple(
        range(start + 1, end + 1) for tag, _, _, start, end in matcher.get_opcodes() if tag in ("replace", "insert")
    )


def merge_heads(repo_root: Path) -> list[str]:
    """The commits a merge that waits for its commit brings in, several for an octopus; none outside a merge."""
    code, printed = git(repo_root, "rev-parse", "--git-path", "MERGE_HEAD")
    if code != 0:
        return []
    try:
        return (repo_root / printed.strip()).read_text(encoding="ascii", errors="replace").split()
    except OSError:
        return []


def changed_lines(
    repo_root: Path, scope: Scope, changes: Iterable[FileChange], *, budget: Budget | None = None
) -> dict[str, tuple[range, ...]]:
    """The lines each changed path has now that ``scope`` wrote (``git diff -U0``,
    head side), by path, in one git call; an untracked file is written whole unless it
    is a move (see ``_pair_moves``), which wrote only what differs from its old content,
    and a pure deletion or a rename with no edit writes none. A path git cannot
    diff is absent; ``GitError`` where the diff itself fails.
    """
    listed = list(changes)
    tracked = [change for change in listed if change.status != "D" and not change.untracked]
    out: dict[str, tuple[range, ...]] = {}
    moved = [c.old_path for c in listed if c.untracked and c.old_path is not None and c.similarity < IDENTICAL]
    held = {} if scope.base is None else batch_blobs(repo_root, scope.base, moved, budget)
    for change in listed:
        if change.untracked and change.status != "D":
            out[change.path] = _written_untracked(repo_root, scope, change, held)
    if not tracked:
        return out
    argv = [
        "--literal-pathspecs",
        "-c",
        "core.quotepath=false",
        "diff",
        "-U0",
        # `diff.interHunkContext` would put the unchanged lines between two hunks into one of them.
        "--inter-hunk-context=0",
        "-M",
        # A low `diff.renameLimit` would read a renamed file as a new one. Git's default: with no limit a
        # large change outlasts the time git has here.
        "-l1000",
        "--no-color",
        "--no-ext-diff",
        "--relative",
    ]
    argv += ["--no-textconv", "--src-prefix=a/", "--dst-prefix=b/"]
    if scope.kind == "staged":
        argv.append("--cached")
    if scope.kind != "unstaged" and scope.base is not None:
        argv.append(scope.base)
    argv += ["--", *dict.fromkeys(path for change in tracked for path in change.paths)]
    # `GIT_DIFF_OPTS` overrides `-U0`, which would count context lines as written.
    code, text = git(repo_root, *argv, budget=budget, without=("GIT_DIFF_OPTS",))
    if code != 0:
        raise GitError("git could not say which lines changed")
    ranges: dict[str, list[range]] = {}
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("+++ "):
            name = line[4:]
            current = None if name == "/dev/null" else _unquote(name)[2:]
            if current is not None:
                ranges.setdefault(current, [])
        elif current is not None and (hunk := _HUNK_RE.match(line)) is not None:
            start, count = int(hunk[1]), int(hunk[2]) if hunk[2] is not None else 1
            if count:
                ranges[current].append(range(start, start + count))
    out.update({path: tuple(found) for path, found in ranges.items()})
    return out


def show(repo_root: Path, rev: str, path: str, *, budget: Budget | None = None) -> bytes | None:
    """The bytes ``path`` had at ``rev`` (no filter or text conversion), None when it had none or the clone
    lacks the blob. Callers take None as no evidence, never as proof of absence: ``object_type`` says
    whether the path was there.
    """
    code, data = git_bytes(repo_root, "cat-file", "blob", f"{rev}:./{path}", budget=budget)
    return data if code == 0 else None


def is_link(repo_root: Path, rev: str, path: str) -> bool:
    """Whether what ``rev`` had at ``path`` is a symlink, whose blob is its target's path."""
    code, out = git_bytes(repo_root, "ls-tree", "-z", rev, "--", path)
    return code == 0 and out.startswith(b"120000 ")


def _tree_entry(repo_root: Path, rev: str, path: str, budget: Budget | None) -> str | None:
    """The type ``ls-tree`` gives the entry ``rev`` has at ``path`` (``blob``, ``tree``, ``commit`` for a submodule),
    None when it has none or git cannot say. Only trees are read, so an object a partial clone lacks
    still has its type: it is not mistaken for an absent path.
    """
    code, out = git_bytes(repo_root, "ls-tree", "-z", rev, "--", path, budget=budget)
    if code != 0:
        return None
    for entry in out.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        if name.decode("utf-8", "surrogateescape") == path:
            return meta.split(b" ")[1].decode("ascii", "replace")
    return None


def exists_at(repo_root: Path, rev: str, path: str, *, budget: Budget | None = None) -> bool:
    """Whether ``rev`` had a file or directory at ``path``."""
    return object_type(repo_root, rev, path, budget=budget) is not None


def object_type(repo_root: Path, rev: str, path: str, *, budget: Budget | None = None) -> str | None:
    """``blob`` or ``tree`` for what ``rev`` had at ``path`` (``""`` is the root), None when it had nothing. A
    blob a partial clone has not downloaded is still a ``blob``.
    """
    path = path.rstrip("/")
    if path == "":
        code, _ = git_bytes(repo_root, "cat-file", "-e", f"{rev}^{{tree}}", budget=budget)
        return "tree" if code == 0 else None
    kind = _tree_entry(repo_root, rev, path, budget)
    return kind if kind in ("blob", "tree") else None


def object_types(repo_root: Path, rev: str, paths: Sequence[str]) -> dict[str, str | None]:
    """``object_type`` of each of ``paths``, none of them the root, in one git process; empty when git cannot say."""
    if not paths:
        return {}
    # -t: also the entry of a directory another asked path makes git list the inside of.
    code, out = git_bytes(repo_root, "ls-tree", "-t", "-z", rev, "--", *paths)
    if code != 0:
        return {}
    found: dict[str, str] = {}
    for entry in _split_paths(out):
        meta, _, name = entry.partition("\t")
        found[name] = meta.split(" ")[1]
    return {path: kind if (kind := found.get(path)) in ("blob", "tree") else None for path in paths}


def tree_files(
    repo_root: Path,
    rev: str,
    paths: Sequence[str] = (),
    *,
    budget: Budget | None = None,
    needed: Callable[[str], bool] | None = None,
) -> list[str] | None:
    """The regular files ``rev`` holds (under ``paths`` when given); symlinks and submodules are left
    out. None when git cannot list them or one of them has a path ``safe_path`` rejects; with ``needed``,
    a rejected path it says no for is left out instead.
    """
    code, out = git_bytes(repo_root, "ls-tree", "-r", "-z", rev, "--", *paths, budget=budget)
    if code != 0:
        return None
    files: list[str] = []
    for entry in _split_paths(out):
        meta, _, path = entry.partition("\t")
        if not safe_path(path):
            if needed is not None and not needed(path):
                continue
            return None
        if meta.split(" ", 1)[0] in _REGULAR_MODES:
            files.append(path)
    return files


def tree_entries(repo_root: Path, rev: str, mode: str) -> dict[str, str] | None:
    """The entries of ``mode`` that ``rev`` holds, each path with its object, those with a path ``safe_path``
    rejects left out. None when git cannot list them.
    """
    code, out = git_bytes(repo_root, "ls-tree", "-r", "-z", rev)
    if code != 0:
        return None
    entries = (entry.partition("\t") for entry in _split_paths(out))
    return {path: meta.split(" ")[2] for meta, _, path in entries if meta.startswith(f"{mode} ") and safe_path(path)}


def files_holding(
    repo_root: Path, rev: str | None, needles: Sequence[str], *, budget: Budget | None = None
) -> set[str] | None:
    """The text files of ``rev`` (None: the work tree's tracked files) that hold one of ``needles`` as a
    literal, None when git grep cannot say.
    """
    found: set[str] = set()
    prefix = f"{rev}:" if rev is not None else ""
    for start in range(0, len(needles), _GREP_NEEDLES):
        argv = ["grep", "--no-color", "-l", "-z", "-F", "-I"]
        for needle in needles[start : start + _GREP_NEEDLES]:
            argv += ["-e", needle]
        code, out = git_bytes(repo_root, *argv, *([rev] if rev is not None else []), budget=budget)
        if code not in (0, 1):
            return None
        found.update(path.removeprefix(prefix) for path in _split_paths(out))
    return found
