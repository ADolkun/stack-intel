"""Which repository paths exist, as git sees them, for the docs check.

Git decides, not the filesystem: a path exists when it is tracked or untracked
but not ignored, so a local checkout full of generated or ignored files answers
the same as a clean CI checkout. Whether a path that is not listed is ignored is
judged by the repository's own rules (``git_ignores``). Paths are exact-case
strings, so a reference that only resolves on a case-insensitive filesystem still
fails on macOS.

Every answer that depends on letter case is case-sensitive, whatever the
checkout's ``core.ignorecase`` says: macOS sets it to true, which would make a
``.gitignore`` pattern ``qa/`` hide ``docs/QA/x.md`` locally but not in CI.

Every git call is one of the fixed commands in ``_GIT_COMMANDS``, chosen by
name, with no shell, the repository root or one of its initialized submodules
as ``cwd``, and a timeout; the paths ``ignored()`` and ``hidden()``
ask about go to git on stdin, never into argv. A git
failure raises ``RepoFilesError``; there is no filesystem fallback, so there is
no second, less deterministic mode.
"""

from __future__ import annotations

import ast
import contextvars
import dataclasses
import os
import posixpath
import threading
import warnings
from collections import deque
from collections.abc import Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, cast

from stack_intel import git_ignores
from stack_intel.code_paths import (
    GIT_ERRORS,
    GIT_TIMEOUT_S,
    PARSE_ERRORS,
    SKIP_DIRS,
    decode_python,
    directories_of,
    is_under,
    parse_python,
    spawn_git,
)
from stack_intel.doc_rules import STAGE
from stack_intel.file_reads import one_root_resolution, read_regular_file
from stack_intel.problems import Problem, limitation

_GITLINK_MODE = "160000"
_SYMLINK_MODE = "120000"
# git 2.34 (Ubuntu 22.04, the CI runners) refuses `ls-files -s --recurse-submodules` with this.
_RECURSE_STAGED_UNSUPPORTED = "unsupported mode"
_FIX = "run inside a git checkout; in a container, `git config --global --add safe.directory <repo>`"

# Ignore rules match case-sensitively here, as on CI's Linux checkout.
_CASE_SENSITIVE = ("-c", "core.ignorecase=false")
# Every command this module runs. Callers name one, so no argv a caller builds
# ever reaches `subprocess.run`.
_GIT_COMMANDS: dict[str, tuple[str, ...]] = {
    # Tracked files with their mode, recursing into initialized submodules,
    # where an uninitialized submodule stays a mode-160000 entry.
    "ls_tracked_recursive": ("git", "ls-files", "-z", "-s", "--recurse-submodules"),
    # The non-recursive listing names every gitlink of the repository it runs
    # in, initialized or not.
    "ls_tracked_top": ("git", "ls-files", "-z", "-s"),
    # Tracked files deleted from the work tree but not staged: git still lists
    # them as tracked, yet a doc naming one points at nothing. Neither this nor
    # the untracked listing can recurse into submodules, so both also run inside
    # each initialized one.
    "ls_deleted": ("git", "ls-files", "-z", "--deleted"),
    "ls_untracked": ("git", *_CASE_SENSITIVE, "ls-files", "-z", "--others", "--exclude-standard"),
    "check_ignore": ("git", *git_ignores.CHECK_SETTINGS, "check-ignore", "-z", "-v", "--stdin"),
    "check_hidden": ("git", *_CASE_SENSITIVE, "check-ignore", "-z", "--stdin"),
}


class RepoFilesError(RuntimeError):
    """git could not list the repository. ``stderr`` is git's own explanation
    (not a repository, dubious ownership, git missing); ``fix`` says what to do.
    """

    fix = _FIX

    def __init__(self, argv: tuple[str, ...], detail: str, returncode: int | None = None) -> None:
        self.argv = argv
        self.stderr = detail
        self.returncode = returncode
        status = f"exit {returncode}" if returncode is not None else "did not run"
        super().__init__(f"`{' '.join(argv)}` failed ({status}): {detail.strip() or 'no output'}. Fix: {_FIX}")


def _run_git(
    cwd: Path, command: str, stdin: bytes | None = None, ok: tuple[int, ...] = (0,), *, submodule: bool = False
) -> bytes:
    """Run the ``_GIT_COMMANDS`` entry ``command`` in ``cwd`` (the repository
    root or an initialized ``submodule``'s).
    """
    argv = _GIT_COMMANDS[command]
    try:
        # `git_environment` keeps the English that `_RECURSE_STAGED_UNSUPPORTED` is matched in.
        # What a hook exports of its git directory, index and work tree is the superproject's, never a submodule's.
        without = ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE") if submodule else ()
        out = spawn_git(cwd, *argv[1:], stdin=stdin, timeout=GIT_TIMEOUT_S, without=without)
    except GIT_ERRORS as exc:
        raise RepoFilesError(argv, f"{type(exc).__name__}: {exc}") from exc
    if out.returncode not in ok:
        raise RepoFilesError(argv, out.stderr.decode("utf-8", "replace"), out.returncode)
    return out.stdout


def _split_z(data: bytes) -> list[str]:
    # git prints paths as raw bytes; surrogateescape keeps a non-UTF-8 name
    # round-trippable instead of failing the whole listing.
    return [item.decode("utf-8", "surrogateescape") for item in data.split(b"\0") if item]


def _staged(data: bytes) -> list[tuple[str, str]]:
    r"""``(mode, path)`` from ``ls-files -s -z`` lines ``<mode> <sha> <stage>\t<path>``."""
    entries: list[tuple[str, str]] = []
    for item in _split_z(data):
        meta, _, path = item.partition("\t")
        entries.append((meta.split(" ", 1)[0], path))
    return entries


def _parents(path: str) -> Iterable[str]:
    parent = posixpath.dirname(path)
    while parent:
        yield parent
        parent = posixpath.dirname(parent)


class Unfollowed(NamedTuple):
    """A tracked symlink a path looks into that the docs check does not follow, and why."""

    link: str
    why: str


@dataclass
class ProbeLog:
    """What a ``RepoFiles`` was asked about paths its listing does not settle,
    and what it answered: whether git ignores a path, and whether a path is
    on disk. Neither shows in the listing or in any listed file's stamp, so a
    result kept for later is still good only while each question gets the
    same answer (``still_hold``).
    """

    ignored: dict[str, bool] = field(default_factory=dict)
    on_disk: dict[str, bool] = field(default_factory=dict)
    named: dict[tuple[str, frozenset[str]], tuple[str, ...]] = field(default_factory=dict)
    # A tracked file's text, None when it could not be read (`tracked_text`).
    texts: dict[str, str | None] = field(default_factory=dict)

    def still_hold(self, files: RepoFiles) -> bool:
        """Whether ``files`` (another listing of the same checkout) answers every question the same way.
        Raises ``RepoFilesError``.
        """
        asked = dataclasses.replace(files, probes=None)
        if any(asked.on_disk(path) != answer for path, answer in self.on_disk.items()):
            return False
        if any(asked.named_in(directory, names) != answer for (directory, names), answer in self.named.items()):
            return False
        if any(asked.tracked_text(path) != text for path, text in self.texts.items()):
            return False
        return asked.ignored(self.ignored) == {path for path, answer in self.ignored.items() if answer}


@dataclass(frozen=True)
class RepoFiles:
    """The git-visible paths of one checkout.

    ``files``: tracked plus untracked-not-ignored files, in the repository and
    in every initialized submodule (nested ones included, each read with its
    own ignore rules); a tracked file deleted from the work tree is in
    neither. ``tracked``: tracked files only, for the symbol and word
    tables, so an untracked scratch file never makes a name resolve locally
    that fails in CI. ``dirs``: every parent of ``files``, every
    submodule path and every untracked directory git lists as a unit (a nested
    repository). ``submodules``: top-level and uninitialized nested gitlink
    paths; ``uninitialized_submodules``: those with no file checked out.
    ``symlinks``: each tracked symlink with its target as the work tree has
    it, None when it cannot be read (a checkout without symlink support).
    ``probes``: where ``ignored`` and ``on_disk`` note what they were asked.
    """

    repo_root: Path
    files: frozenset[str]
    tracked: frozenset[str]
    dirs: frozenset[str]
    submodules: frozenset[str] = field(default_factory=frozenset)
    uninitialized_submodules: frozenset[str] = field(default_factory=frozenset)
    symlinks: Mapping[str, str | None] = field(
        default_factory=lambda: MappingProxyType(cast("dict[str, str | None]", {})), hash=False
    )
    probes: ProbeLog | None = field(default=None, compare=False, repr=False)

    @property
    def has_python(self) -> bool:
        """A tracked ``.py`` file of the repository itself: an untracked one, or one of a submodule, is not in
        a clean checkout of it, so texts generated from it would be stale there.
        """
        prefixes = tuple(f"{path}/" for path in self.submodules)
        return any(rel.endswith(".py") and not rel.startswith(prefixes) for rel in self.tracked)

    @property
    def has_protocols(self) -> bool:
        """A class of a tracked ``.py`` file, as ``has_python`` counts them, that names ``Protocol`` as a base."""
        prefixes = tuple(f"{path}/" for path in self.submodules)
        return any(
            rel.endswith(".py")
            and not rel.startswith(prefixes)
            and SKIP_DIRS.isdisjoint(rel.split("/")[:-1])
            and _declares_protocol(self.repo_root, rel)
            for rel in sorted(self.tracked)
        )

    def on_disk(self, path: str) -> bool:
        """Something is at ``path`` in the work tree, whether git lists it or not. Raises ``OSError`` or ``ValueError``
        as ``Path.exists`` does.
        """
        found = (self.repo_root / path).exists()
        if self.probes is not None:
            self.probes.on_disk[path] = found
        return found

    def named_in(self, directory: str, names: frozenset[str]) -> tuple[str, ...]:
        """The entries of ``directory`` in the work tree whose lowercase name is one of ``names``, whether
        git lists them or not (a file it ignores, a letter-case variant), sorted; () when it cannot be read.
        """
        try:
            found = tuple(sorted(n for n in os.listdir(self.repo_root / directory) if n.lower() in names))
        except OSError, ValueError:
            found = ()
        if self.probes is not None:
            self.probes.named[(directory, names)] = found
        return found

    def exists(self, path: str) -> bool:
        """``path`` (repo-relative POSIX, no trailing slash) is a git-visible file or directory."""
        return path in self.files or path in self.dirs

    def uninitialized_submodule_of(self, path: str) -> str | None:
        """The uninitialized submodule ``path`` points into (or is), if any."""
        for sub in self.uninitialized_submodules:
            if is_under(path, sub):
                return sub
        return None

    def tracked_text(self, path: str) -> str | None:
        """The work-tree text of the tracked file ``path``, None when it cannot be read as UTF-8."""
        try:
            text: str | None = (self.repo_root / path).read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            text = None
        if self.probes is not None:
            self.probes.texts[path] = text
        return text

    def ignored(self, paths: Iterable[str]) -> frozenset[str]:
        """The subset of ``paths`` that the repository's ``.gitignore`` files ignore (``git check-ignore``,
        without the user's rules).

        Paths are repo-relative POSIX; a trailing ``/`` asks about a directory
        pattern such as ``build/``. Some paths are answered "not ignored"
        without asking, because git would fail the whole batch on them: a path
        with a NUL (cannot be passed), an empty, absolute or ``..``-escaping
        path (outside the repository), and a path inside a submodule (git
        refuses paths that cross into one). A path starting with ``:`` is a
        path, not pathspec magic. A path that is a work-tree symlink
        with a trailing ``/``, or goes through one, is answered by asking about
        the symlink itself (see ``_symlink_in``), because git refuses to look
        beyond a symlink. Paths are normalized first, so a ``.`` or ``..``
        component can't hide a symlink (``./.env/``, ``.env/.``).
        """
        paths = list(paths)
        found = self._checked(paths, "check_ignore")
        if self.probes is not None:
            self.probes.ignored.update((path, path in found) for path in paths)
        return found

    def hidden(self, paths: Iterable[str]) -> frozenset[str]:
        """The subset of ``paths``, read as ``ignored`` reads them, that git leaves out of this checkout: by the
        repository's rules or by the user's own. It says why the listing lacks a path, or whether ``git add``
        would take it: never a verdict a clone should share.
        """
        return self._checked(paths, "check_hidden")

    def users_own(self, paths: Iterable[str]) -> frozenset[str]:
        """The subset of ``paths`` that only the user's rules leave out. A clone has none of them, so one on disk
        here answers nothing.
        """
        paths = list(paths)
        return self.hidden(paths) - self.ignored(paths)

    def _checked(self, paths: Iterable[str], command: str) -> frozenset[str]:
        query = {p: self._query_for(p) for p in paths if self._askable(p)}
        asked = sorted(set(query.values()))
        if not asked:
            return frozenset()
        # git reads a leading ':' as pathspec magic (`:!x`) and fails the whole
        # batch; check-ignore refuses --literal-pathspecs, but a `./` prefix
        # makes it a plain path, and git echoes each path as it was sent.
        sent = {f"./{p}" if p.startswith(":") else p: p for p in asked}
        payload = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in sent)
        # Exit 1 means "nothing is ignored"; only >1 is a failure.
        out = _run_git(self.repo_root, command, stdin=payload, ok=(0, 1))
        if command == "check_ignore":
            try:
                out = git_ignores.ignored(self.repo_root, out)
            except GIT_ERRORS as exc:
                raise RepoFilesError(_GIT_COMMANDS[command], f"{type(exc).__name__}: {exc}") from exc
        answered = frozenset(sent.get(p, p) for p in _split_z(out))
        return frozenset(p for p, q in query.items() if q in answered)

    def through_symlink(self, path: str) -> str | Unfollowed | None:
        """The repository path ``path`` reaches through the outermost tracked symlink it looks
        into (as ``_symlink_in`` reads "looks into"), None when it looks into none. A symlink is
        followed only to a path inside the repository that looks into no tracked symlink itself,
        so a chain or a cycle is ``Unfollowed``, as is one that leaves the repository or cannot be
        read. A trailing ``/`` stays.
        """
        link = self.tracked_symlink_in(path)
        if link is None:
            return None
        target = self.symlinks[link]
        if target is None:
            return Unfollowed(link, f"{link} is a symlink whose target cannot be read")
        if target.startswith("/"):
            return Unfollowed(link, f"{link} is a symlink to the absolute path {target}")
        joined = posixpath.join(posixpath.dirname(link), target)
        reached = posixpath.normpath(joined)
        if reached == ".." or reached.startswith("../"):
            return Unfollowed(link, f"{link} is a symlink to {target}, outside the repository")
        rest = path[len(link) + 1 :]
        followed = rest if reached == "." else posixpath.join(reached, rest)
        # The OS resolves each component in turn, so `deep/../real` goes through `deep` even
        # though `normpath` drops it.
        parts = joined.split("/")
        passed = (posixpath.normpath("/".join(parts[:end])) for end in range(1, len(parts) + 1))
        if any(step in self.symlinks for step in passed) or self.tracked_symlink_in(followed) is not None:
            return Unfollowed(link, f"{link} is a symlink to {target}, which leads through another symlink")
        return followed

    def tracked_symlink_in(self, path: str) -> str | None:
        """The outermost tracked symlink ``path`` looks into, if any."""
        if not self.symlinks:
            return None
        parts = path.rstrip("/").split("/")
        looked_into = len(parts) if path.endswith("/") else len(parts) - 1
        for end in range(1, looked_into + 1):
            prefix = "/".join(parts[:end])
            if prefix in self.symlinks:
                return prefix
        return None

    def _query_for(self, path: str) -> str:
        """What git is asked about ``path``: its normalized form (still naming a
        directory when ``path`` did), or the symlink that form looks into.
        """
        normalized = posixpath.normpath(path)
        if path.endswith(("/", "/.", "/..")):
            normalized += "/"
        return self._symlink_in(normalized) or normalized

    def _symlink_in(self, path: str) -> str | None:
        """The outermost work-tree symlink that ``path`` looks into, if any.

        Worktree checkouts symlink untracked files such as ``.env`` to the main
        checkout, and git fails the whole ``check-ignore`` batch on ``.env/`` or
        ``.env/x`` ("beyond a symbolic link"). Asking about the symlink itself
        works, and git ignores everything under an ignored path, so its answer
        stands for the path's. A final component without a trailing ``/`` is
        not looked into, so it is asked as it is.
        """
        parts = path.rstrip("/").split("/")
        looked_into = len(parts) if path.endswith("/") else len(parts) - 1
        for end in range(1, looked_into + 1):
            prefix = "/".join(parts[:end])
            if prefix in self.symlinks or (self.repo_root / prefix).is_symlink():
                return prefix
        return None

    def _askable(self, path: str) -> bool:
        if not path or "\0" in path or path.startswith("/"):
            return False
        bare = path.rstrip("/")
        normalized = posixpath.normpath(bare) if bare else ""
        if not normalized or normalized == "." or normalized.split("/", 1)[0] == "..":
            return False
        return not any(is_under(normalized, sub) for sub in self.submodules)

    def submodule_limitations(self, stage: str = STAGE) -> list[Problem]:
        """One ``submodule_missing`` limitation per uninitialized submodule:
        references into it cannot be checked here, but the result stays usable
        (CI checks out submodules and does check them).
        """
        return [
            limitation(
                "submodule_missing",
                stage=stage,
                file=sub,
                line=None,
                message=(
                    f"submodule {sub} is not checked out, so references into it are not checked; "
                    "run `git submodule update --init --recursive`"
                ),
            )
            for sub in sorted(self.uninitialized_submodules)
        ]


def _initialized_submodules(repo_root: Path, top: list[tuple[str, str]], recursive: list[tuple[str, str]]) -> list[str]:
    """Every submodule the recursive listing expanded, nested ones included,
    parents first. A nested gitlink is only named by the listing of the
    submodule that holds it, so each initialized one is listed in turn.
    """
    expanded = {parent for _, path in recursive for parent in _parents(path)}
    queue = deque(sorted(path for mode, path in top if mode == _GITLINK_MODE and path in expanded))
    found: list[str] = []
    while queue:
        sub = queue.popleft()
        found.append(sub)
        nested = _staged(_run_git(repo_root / sub, "ls_tracked_top", submodule=True))
        queue.extend(
            sorted(f"{sub}/{path}" for mode, path in nested if mode == _GITLINK_MODE and f"{sub}/{path}" in expanded)
        )
    return found


def _staged_by_hand(directory: Path, prefix: str = "") -> list[tuple[str, str]]:
    """``ls-files -s --recurse-submodules`` for a git that refuses it. A submodule
    without its own ``.git`` is not initialized and stays a gitlink entry (git run
    inside it would list the superproject).
    """
    entries: list[tuple[str, str]] = []
    for mode, path in _staged(_run_git(directory, "ls_tracked_top", submodule=bool(prefix))):
        if mode == _GITLINK_MODE and (directory / path / ".git").exists():
            entries.extend(_staged_by_hand(directory / path, f"{prefix}{path}/"))
        else:
            entries.append((mode, f"{prefix}{path}"))
    return entries


def _staged_recursive(repo_root: Path, top: list[tuple[str, str]]) -> list[tuple[str, str]]:
    # Without a gitlink there is nothing to recurse into: the listings are identical.
    if not any(mode == _GITLINK_MODE for mode, _ in top):
        return top
    try:
        return _staged(_run_git(repo_root, "ls_tracked_recursive"))
    except RepoFilesError as exc:
        if _RECURSE_STAGED_UNSUPPORTED not in exc.stderr:
            raise
    return _staged_by_hand(repo_root)


@dataclass
class _Listings:
    lock: threading.Lock = field(default_factory=threading.Lock)
    found: dict[Path, RepoFiles] = field(default_factory=dict)


_one_listing: contextvars.ContextVar[_Listings | None] = contextvars.ContextVar("one_listing", default=None)


@contextmanager
def one_listing() -> Generator[None]:
    """Inside the block, ``list_repo_files`` asks git once per repository and
    every caller gets that listing: one check reads the docs, the symbol index
    and the agent files from the same view of the checkout, and a listing is
    four git processes. Its reads resolve each root once
    (``file_reads.one_root_resolution``). It holds for the block's own call chain only (a
    context variable): another thread's calls list for themselves, and a
    worker thread shares the listing when it is started with a copy of the
    context. Blocks nest; the listing ends with the outermost one.
    """
    if _one_listing.get() is not None:
        yield
        return
    token = _one_listing.set(_Listings())
    try:
        with one_root_resolution():
            yield
    finally:
        _one_listing.reset(token)


# By path: the file's stamp and whether it declares a Protocol. A server asks at every doc report.
_protocol_files: dict[Path, tuple[tuple[int, int], bool]] = {}


def _declares_protocol(repo_root: Path, rel: str) -> bool:
    path = repo_root / rel
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        held = _protocol_files.get(path)
        if held is None or held[0] != stamp:
            held = _protocol_files[path] = (stamp, _names_protocol(read_regular_file(path, repo_root)))
    except OSError:
        return False
    return held[1]


# Names the Protocol scan's parse, so that its warnings about the repository's code stay out of hooks and CI logs.
# Registered once: `warnings.catch_warnings` is not safe beside the server's threads.
_SCAN_NAME = "<protocol-scan>"
warnings.filterwarnings("ignore", category=SyntaxWarning, module=_SCAN_NAME)


def _names_protocol(data: bytes) -> bool:
    """A class of the source has ``typing``'s ``Protocol`` as a base, or the source does not parse."""
    if b"Protocol" not in data:
        return False
    try:
        nodes = list(ast.walk(parse_python(decode_python(data), _SCAN_NAME)))
    except (*PARSE_ERRORS, LookupError):
        return True
    imports = [node for node in nodes if isinstance(node, ast.ImportFrom)]
    names = {"Protocol"}
    for node in imports:
        for alias in node.names:
            if alias.name == "Protocol" and node.module == "asyncio" and alias.asname is None:
                names.discard("Protocol")
            elif alias.name == "Protocol" and node.module != "asyncio" and alias.asname:
                names.add(alias.asname)
    for node in nodes:
        for base in node.bases if isinstance(node, ast.ClassDef) else ():
            named = base.value if isinstance(base, ast.Subscript) else base
            if isinstance(named, ast.Name) and named.id in names:
                return True
            if (
                isinstance(named, ast.Attribute)
                and named.attr == "Protocol"
                and not (isinstance(named.value, ast.Name) and named.value.id == "asyncio")
            ):
                return True
    return False


def has_protocols(repo_root: Path) -> bool | None:
    """`RepoFiles.has_protocols` of the checkout; None when it cannot be listed."""
    try:
        return list_repo_files(repo_root).has_protocols
    except RepoFilesError:
        return None


def has_python(repo_root: Path) -> bool | None:
    """`RepoFiles.has_python` of the checkout; None when it cannot be listed."""
    try:
        return list_repo_files(repo_root).has_python
    except RepoFilesError:
        return None


def list_repo_files(repo_root: Path) -> RepoFiles:
    """List the checkout's git-visible paths. Raises ``RepoFilesError``."""
    listings = _one_listing.get()
    if listings is None:
        return _list_repo_files(repo_root)
    # Listed under the lock, so a worker thread waits for this listing instead of asking git again.
    with listings.lock:
        held = listings.found.get(repo_root)
        if held is None:
            held = listings.found[repo_root] = _list_repo_files(repo_root)
        return held


def _list_repo_files(repo_root: Path) -> RepoFiles:
    """The untracked and deleted listings run beside the tracked ones. All of them finish before
    any error is raised, and the error raised is the first in the order the listings ran in
    one after another: tracked, recursive, untracked, deleted. So a listing that fails at once
    (not a repository) still waits for three git processes.
    """
    with ThreadPoolExecutor(max_workers=2) as pool:
        untracked_run = pool.submit(_run_git, repo_root, "ls_untracked")
        deleted_run = pool.submit(_run_git, repo_root, "ls_deleted")
        top = _staged(_run_git(repo_root, "ls_tracked_top"))
        recursive = _staged_recursive(repo_root, top)
    untracked = _split_z(untracked_run.result())
    deleted = set(_split_z(deleted_run.result()))
    for sub in _initialized_submodules(repo_root, top, recursive):
        untracked.extend(
            f"{sub}/{path}" for path in _split_z(_run_git(repo_root / sub, "ls_untracked", submodule=True))
        )
        deleted.update(f"{sub}/{path}" for path in _split_z(_run_git(repo_root / sub, "ls_deleted", submodule=True)))

    tracked = frozenset(path for mode, path in recursive if mode != _GITLINK_MODE) - deleted
    symlinks = {path: _link_target(repo_root / path) for mode, path in recursive if mode == _SYMLINK_MODE}
    gitlinks = {path for mode, path in top if mode == _GITLINK_MODE}
    # A gitlink the recursive listing still shows was not recursed into.
    unexpanded = {path for mode, path in recursive if mode == _GITLINK_MODE}
    files = set(tracked)
    dirs: set[str] = set(gitlinks | unexpanded)
    for path in untracked:
        # An untracked directory with its own .git is listed once, as `dir/`.
        if path.endswith("/"):
            dirs.add(path.rstrip("/"))
        else:
            files.add(path)
    tracked_dirs = directories_of(tracked)
    dirs |= directories_of((files - tracked) | dirs, set(tracked_dirs))
    uninitialized = (gitlinks | unexpanded) - tracked_dirs
    return RepoFiles(
        repo_root=repo_root,
        files=frozenset(files),
        tracked=tracked,
        dirs=frozenset(dirs),
        submodules=frozenset(gitlinks | unexpanded),
        uninitialized_submodules=frozenset(uninitialized),
        symlinks=MappingProxyType({path: target for path, target in symlinks.items() if path in tracked}),
    )


def _link_target(path: Path) -> str | None:
    """A symlink's target; with ``core.symlinks=false`` (Git for Windows' default) git checks one
    out as a plain file holding the target.
    """
    try:
        return os.readlink(path)
    except OSError:
        pass
    try:
        return path.read_text(encoding="utf-8") if path.is_file() else None
    except OSError, UnicodeDecodeError:
        return None
