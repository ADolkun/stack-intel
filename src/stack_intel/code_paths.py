"""File walking, file stamps and source-text helpers shared by every analyzer.

One walk rule (skip directories, suffix filter, sorted repo-relative POSIX
paths) and one test-file rule for Python and JS/TS, so the analyzers agree on
which files exist and which of them are tests.
"""

from __future__ import annotations

import ast
import hashlib
import io
import os
import posixpath
import re
import shutil
import subprocess
import tokenize
from collections.abc import Generator, Iterable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from stack_intel.file_reads import read_regular_file
from stack_intel.problems import Problem, diagnostic

# Installed or generated code, never in git: the docs check reads a path through one as local-only.
SKIP_DIRS = frozenset({"node_modules", "__pycache__", ".next", "dist", ".git", ".venv", "venv"})
# What no walk enters: those, tool environments, and `.yarn`, which is committed but holds the package
# manager's own bundles.
UNWALKED_DIRS = SKIP_DIRS | {".tox", ".nox", ".yarn"}
# Build, coverage and test-report output that frontend tooling writes at the top
# of the frontend root. Skipped only there: the same names are legitimate deeper
# (a Next.js `app/build/` route segment, a backend `coverage` package).
FRONTEND_GENERATED_DIRS = frozenset(
    {"coverage", "out", "build", "playwright-report", "test-results", "storybook-static"}
)
TS_SUFFIXES: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
# `.ts/.mts/.cts` cannot contain JSX, so JSX queries never read them.
JSX_SUFFIXES: tuple[str, ...] = (".tsx", ".jsx", ".js", ".mjs", ".cjs")
PY_SUFFIXES: tuple[str, ...] = (".py",)
_HELD_RE = re.compile(r"(?<!\w)[^\W\d]\w*")

# git's "racy clean" window: a file changed this close to the moment its stamp
# was cached can change again within the same timestamp tick without changing
# its stamp, so its content hash is checked too.
RACY_WINDOW_NS = 2_000_000_000

# What a `git` subprocess can raise before it returns: OSError (git missing, or
# a cwd that is gone) or SubprocessError (a timeout).
GIT_ERRORS: tuple[type[Exception], ...] = (OSError, subprocess.SubprocessError)
GIT_TIMEOUT_S = 30
# What `ast.parse` raises for source it cannot turn into a tree: bad syntax, a
# null byte, or nesting deeper than the parser or the C stack allow.
PARSE_ERRORS: tuple[type[BaseException], ...] = (SyntaxError, ValueError, RecursionError, MemoryError)
# CPython's tree takes 100 to 600 bytes of memory per byte of source, by the
# source's shape. A generated module of `NAME = value` lines this size peaks
# under 1 GB in a docs check; the largest hand-written module measured is
# 2.75 MiB.
MAX_PARSE_SIZE = 5 * 1024 * 1024
# Without CREATE_NO_WINDOW every `git` call flashes a console window on Windows;
# the constant exists only there, and its value is fixed by the Win32 API.
GIT_CREATIONFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def git_environment(overrides: Mapping[str, str] | None = None, *, without: tuple[str, ...] = ()) -> dict[str, str]:
    """The environment of every ``git`` stack-intel starts: messages in English (some are matched), and
    no lazy fetch from a promisor remote, so an object a partial clone lacks reads as absent instead
    of starting a download. Git older than 2.45 ignores ``GIT_NO_LAZY_FETCH``, which is why a partial
    clone is also treated as limited history (``git_history.history_state``).
    """
    inherited = {name: value for name, value in os.environ.items() if name not in without}
    return {**inherited, **(overrides or {}), "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1"}


def spawn_git(
    directory: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
    timeout: float | None = None,
    without: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    """``git`` in ``directory``, in ``git_environment(env, without=without)``, its output captured; raises
    ``GIT_ERRORS``.

    Called so that Python starts it with ``posix_spawn``: the program by its path, ``-C`` for ``cwd``
    and descriptors left open. A forked child has to be scheduled before its parent goes on, which cost
    a hook seconds on a busy machine. Python's own descriptors are not inherited, and the ones the
    process was started with are marked so at entry (``keep_descriptors_from_children``); macOS makes
    a new pipe so only just after creating it, so a git started in that moment may hold one too.
    """

    def run(program: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [program, "-C", str(directory), *args],
            env=git_environment(env, without=without),
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=GIT_CREATIONFLAGS,
            # On Windows a process started at the same time would inherit this one's pipes.
            close_fds=os.name == "nt",
        )

    found = shutil.which("git")
    if found is not None:
        # An executable file first on PATH may still not start, as a script without `#!`; the bare
        # name goes on to the next git on PATH.
        with suppress(OSError):
            return run(found)
    return run("git")


class HookRepositoryUnknown(Exception):
    """A hook's environment names its repository relative to a folder the hook has left."""

    def __init__(self, name: str, value: str) -> None:
        super().__init__(
            f"could not tell which repository this git hook is for: git gave it `{name}={value}`, relative to the "
            f"folder it ran the hook in, and the hook left that folder for {Path.cwd()}. In the hook, before it "
            "changes folder, set GIT_DIR and GIT_WORK_TREE to absolute paths."
        )


@contextmanager
def hook_git_variables(directory: Path) -> Generator[HookRepositoryUnknown | None]:
    """While the block runs, what a git hook exports holds for a git command started in ``directory``.

    A hook of a linked worktree gets ``GIT_DIR`` with no ``GIT_WORK_TREE``, and a git command started below the
    top of the work tree then takes its own folder for the top: ``GIT_DIR`` is taken out where git finds the
    same repository without it. Under ``git --work-tree`` both are given and may be relative to the hook's folder.
    And what a superproject's hook exports, its index included, is taken out for a ``directory`` in a submodule.

    Yields why no repository can be told from the variables, where none can: the block then runs without them.
    """
    names = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
    exported = {name: os.environ[name] for name in names if name in os.environ}
    unknown = None
    try:
        if exported:
            for name in exported:
                del os.environ[name]
            try:
                placed = _placed(exported, directory.resolve())
            except HookRepositoryUnknown as exc:
                unknown = exc
            else:
                os.environ.update(placed)
                _leave_out_hook_variables(directory, placed)
        yield unknown
    finally:
        os.environ.update(exported)


def _leave_out_hook_variables(directory: Path, exported: Mapping[str, str]) -> None:
    named = Path(exported["GIT_DIR"]).resolve() if "GIT_DIR" in exported else None
    work_tree = exported.get("GIT_WORK_TREE")
    os.environ.pop("GIT_DIR", None)
    os.environ.pop("GIT_WORK_TREE", None)
    asked = _git_path(directory, "rev-parse", "--absolute-git-dir")
    if not work_tree and asked is not None and asked == named:
        return
    here = _git_path(Path(), "rev-parse", "--absolute-git-dir")
    # git exports the index of the repository it runs a hook for: where it names no ``GIT_DIR``, that tells which.
    hooked = named or _index_owner(exported.get("GIT_INDEX_FILE")) or here
    if asked is not None and asked != hooked:
        tree = _named_work_tree(work_tree, hooked)
        if (
            here == hooked
            or (hooked is not None and _is_submodule(directory, asked, hooked))
            or (tree is not None and _is_apart(directory, tree))
        ):
            # The hook's repository is not the one asked about, so its index is not either.
            index = exported.get("GIT_INDEX_FILE")
            # git reads a relative one from the top of the work tree.
            absolute = index is not None and Path(index).is_absolute()
            top = Path() if absolute else tree or _git_path(Path(), "rev-parse", "--show-toplevel")
            if index and top is not None and (top / index).resolve().parent == hooked:
                del os.environ["GIT_INDEX_FILE"]
            return
    for name in ("GIT_DIR", "GIT_WORK_TREE"):
        if value := exported.get(name):
            os.environ[name] = str(Path(value).absolute())


def _placed(exported: Mapping[str, str], directory: Path) -> dict[str, str]:
    """``exported`` with each path git gave from the folder it ran the hook in made absolute, since a hook may have
    changed folder.
    """
    placed = dict(exported)
    git_dir = placed.get("GIT_DIR")
    if git_dir is None:
        # git's own default, from the top of whichever repository is read: in a submodule it names nothing.
        if placed.get("GIT_INDEX_FILE") == ".git/index":
            del placed["GIT_INDEX_FILE"]
        return placed
    if not Path(git_dir).is_absolute() and not (Path(git_dir) / "HEAD").is_file():
        started = _hook_folder(git_dir)
        if started is not None:
            return {name: str(started / value) for name, value in placed.items()}
        if not Path(git_dir).exists():
            return _as_found(placed, directory, "GIT_DIR")
    work_tree = placed.get("GIT_WORK_TREE")
    if work_tree and not Path(work_tree).is_absolute():
        # Where the value leads, and where git moved the hook to: ``..`` from a subfolder stays ``..`` at the top.
        folders = (Path(work_tree).resolve(), Path.cwd())
        store = Path(placed["GIT_DIR"]).resolve()
        found = _holding_folder(store, placed.get("GIT_INDEX_FILE"), folders)
        if found is None:
            asked = _git_path(directory, "rev-parse", "--absolute-git-dir")
            if asked in (None, store) or _is_apart(directory, folders[0]):
                return _as_found(placed, directory, "GIT_WORK_TREE")
            # The repository of ``directory`` holds the folder without being the hook's, as under an overlay.
            found = folders[0]
        placed["GIT_WORK_TREE"] = str(found)
    return placed


def _hook_folder(git_dir: str) -> Path | None:
    """The folder above this one that a relative ``git_dir`` leads to a repository from. A ``.git`` file here gives
    way only to the repository it is a submodule of: a linked work tree's is its own.
    """
    started = next((folder for folder in Path.cwd().parents if (folder / git_dir / "HEAD").is_file()), None)
    if started is None or not Path(git_dir).exists():
        return started
    here = _git_path(Path(), f"--git-dir={git_dir}", "rev-parse", "--absolute-git-dir")
    modules = (started / git_dir).resolve() / "modules"
    return started if here is not None and here.is_relative_to(modules) else None


def _holding_folder(store: Path, index: str | None, folders: tuple[Path, ...]) -> Path | None:
    """The first of ``folders`` that has any file of the index of ``store``, the first where the index names none."""
    env = {"GIT_INDEX_FILE": str(Path(index).resolve())} if index and Path(index).is_file() else None
    args = (f"--git-dir={store}", "--work-tree=.", "ls-files", "-t", "-z")
    try:
        listed = spawn_git(Path(), *args, env=env, timeout=GIT_TIMEOUT_S)
    except GIT_ERRORS:
        return folders[0]
    paths = [os.fsdecode(entry[2:]) for entry in listed.stdout.split(b"\0") if entry[:1] not in (b"", b"S")]
    if not paths:
        return folders[0]
    return next((folder for folder in folders if any(os.path.lexists(folder / path) for path in paths)), None)


def _as_found(placed: Mapping[str, str], directory: Path, name: str) -> dict[str, str]:
    """What is left of ``placed`` where ``name`` cannot be followed: git finds a repository from ``directory``
    itself, and keeps the hook's index unless it is another repository's. Raises where git finds none.
    """
    asked = _git_path(directory, "rev-parse", "--absolute-git-dir")
    if asked is None:
        raise HookRepositoryUnknown(name, placed[name])
    index = placed.get("GIT_INDEX_FILE")
    if index and Path(index).is_absolute() and _index_owner(index) in (None, asked):
        return {"GIT_INDEX_FILE": index}
    return {}


def _is_submodule(directory: Path, asked: Path, store: Path) -> bool:
    """Whether ``directory``, whose repository is ``asked``, is in a submodule of the one kept in ``store``."""
    if asked.is_relative_to(store / "modules"):
        return True
    # One added from a clone already there keeps its own ``.git`` folder.
    top = _git_path(directory, "rev-parse", "--show-superproject-working-tree")
    return top is not None and _git_path(top, "rev-parse", "--absolute-git-dir") == store


def _index_owner(index: str | None) -> Path | None:
    """The git directory ``index`` lies in, None for one kept anywhere else."""
    if not index or not Path(index).is_absolute():
        return None
    folder = Path(index).parent.resolve()
    return folder if (folder / "HEAD").is_file() else None


def _named_work_tree(work_tree: str | None, store: Path | None) -> Path | None:
    """The work tree that ``GIT_WORK_TREE`` or the settings of ``store`` name, None where neither does: git then
    takes the current folder, which a hook may have changed.
    """
    if work_tree:
        return Path(work_tree).resolve()
    if store is None or _git_path(Path(), f"--git-dir={store}", "config", "core.worktree") is None:
        return None
    return _git_path(Path(), f"--git-dir={store}", "rev-parse", "--show-toplevel")


def _is_apart(directory: Path, work_tree: Path) -> bool:
    """Whether ``directory`` is in a repository of its own that does not hold ``work_tree``: one inside it or beside
    it, such as a submodule of a store kept elsewhere. An overlay's own repository holds it, and is left alone.
    """
    top = _git_path(directory, "rev-parse", "--show-toplevel")
    # By what the folders are: a setting may spell one in another letter case.
    return top is not None and not any(_same_folder(top, folder) for folder in (work_tree, *work_tree.parents))


def _same_folder(one: Path, other: Path) -> bool:
    with suppress(OSError):
        return one.samefile(other)
    return False


def _git_path(directory: Path, *asked: str) -> Path | None:
    """The path ``git <asked>`` prints from ``directory``, None when git cannot say."""
    try:
        found = spawn_git(directory, *asked, timeout=GIT_TIMEOUT_S)
    except GIT_ERRORS:
        return None
    printed = found.stdout.rstrip(b"\r\n")
    if found.returncode != 0 or not printed:
        return None
    return Path(os.fsdecode(printed)).resolve()


def path_in(root: Path, path: str) -> str | None:
    """``path``, absolute or relative to ``root``, as a path below it; None where it leads outside. The file
    need not exist, and ``root`` may be spelled through a symbolic link above it.
    """
    typed = root / path
    followed = typed.resolve()
    spellings = [followed if typed.name == ".." else typed.parent.resolve() / typed.name, followed]
    # A link below the root is kept as typed. Not with a `..`, which after a link leads where the link does.
    if ".." not in typed.parts:
        spellings.insert(0, typed)
    for spelled in spellings:
        for base in (root, root.resolve()):
            if spelled.is_relative_to(base):
                return spelled.relative_to(base).as_posix()
    return None


def keep_descriptors_from_children() -> None:
    """Mark what this process was started with above standard error as not for its children: a daemon
    git starts would hold a caller's pipe open.
    """
    try:
        names = [entry.name for entry in Path("/dev/fd").iterdir()]
    except OSError:
        return
    for name in names:
        if int(name) > 2:
            with suppress(OSError):
                os.set_inheritable(int(name), False)  # noqa: FBT003 -- os takes it by position only


TEST_DIR_SEGMENTS = frozenset({"__tests__", "__mocks__", "test", "tests", "e2e"})
# Also read by the route scan helper, so it stays a pattern JavaScript reads alike.
TS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
_TEST_FILE_RES = (
    TS_TEST_FILE_RE,
    re.compile(r"^test_.*\.py$"),
    re.compile(r"_test\.py$"),
)
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")
# Decoding failures: a bad or unknown coding cookie raises SyntaxError from
# tokenize.detect_encoding, LookupError for an unknown codec, and
# UnicodeDecodeError for bytes the codec rejects.
_DECODE_ERRORS: tuple[type[Exception], ...] = (SyntaxError, LookupError, UnicodeDecodeError)


class SourceTooLarge(ValueError):
    """Python source over ``MAX_PARSE_SIZE``, which is not parsed. A ``ValueError``, as ``ast.parse``
    raises for a null byte, so every reader handles it as source that does not parse.
    """

    def __init__(self) -> None:
        super().__init__(f"the source is over the {MAX_PARSE_SIZE // (1024 * 1024)} MiB parse limit")


def parse_python(source: str, filename: str = "<unknown>") -> ast.Module:
    """``ast.parse`` of a repository's Python source, refusing source over ``MAX_PARSE_SIZE``
    characters (bytes, for ASCII) with ``SourceTooLarge``. Bytes go through ``decode_python`` first.
    """
    if len(source) > MAX_PARSE_SIZE:
        raise SourceTooLarge
    return ast.parse(source, filename=filename)


@dataclass(frozen=True)
class FileStamp:
    """What a cached file is compared by. ``ctime_ns`` is there because, unlike
    the modification time, the kernel sets it on every content or metadata
    change and nothing can set it back (``os.utime``, ``touch -r`` and
    ``cp -p`` restore mtime only), so a same-size rewrite with its mtime
    restored still changes the stamp, as with git's ``core.trustctime``. On
    Windows it is the creation time, which adds nothing but costs nothing.
    """

    mtime_ns: int
    size: int
    ino: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> FileStamp:
        return cls(st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)

    @property
    def changed_ns(self) -> int:
        """When the file last changed as far as the stamp can tell: the newer of
        mtime and ctime, so a restored mtime cannot make a fresh write look old.
        """
        return max(self.mtime_ns, self.ctime_ns)


@dataclass(frozen=True)
class SourceFile:
    path: Path  # absolute
    rel: str  # repo-relative POSIX, or the absolute POSIX path outside the repo
    stamp: FileStamp


def rel_posix(path: Path, repo_root: Path) -> str:
    """Repo-relative POSIX path, or the absolute POSIX path when outside the repo."""
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        pass
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def is_under(path: str, base: str) -> bool:
    """Repo-relative POSIX ``path`` is ``base`` or inside the directory ``base``
    (a trailing slash on ``base`` is ignored), by whole segments: ``vendor/subway``
    is not under ``vendor/sub``.
    """
    base = base.rstrip("/")
    return path == base or path.startswith(base + "/")


def cache_key(path: Path | str) -> str:
    """Key for per-file caches: case-insensitive filesystems map to one entry."""
    return os.path.normcase(str(path))


def _real_key(path: Path | str) -> str:
    """``cache_key`` of the real path, so a relative or symlinked spelling of
    the same directory compares equal.
    """
    return cache_key(os.path.realpath(path))


def _stat(entry: os.DirEntry[str]) -> os.stat_result:
    return entry.stat(follow_symlinks=False)


def iter_source_files(
    root: Path,
    suffixes: tuple[str, ...],
    repo_root: Path,
    problems: list[Problem],
    *,
    stage: str = "walk sources",
    generated_parent: Path | None = None,
    visible: AbstractSet[str] | None = None,
    dot_directories: bool = True,
) -> list[SourceFile]:
    """Every file under ``root`` ending in one of ``suffixes``, sorted by ``rel``.

    Skips ``UNWALKED_DIRS`` and symlinks. With ``visible``
    (``RepoFiles.files``: tracked plus untracked-not-ignored), a file whose
    ``rel`` is not in it is skipped, so ignored build output is never read, and
    a directory that holds none of them is not entered (an ignored data
    directory can hold more directories than the rest of the repository). With
    ``generated_parent`` (frontend walks pass the frontend root), the
    ``FRONTEND_GENERATED_DIRS`` that are direct children of that directory are
    skipped too. Without ``visible`` nothing says which dot directories hold the
    repository's own files, so all of them are skipped, as they are without
    ``dot_directories``. A directory that
    cannot be listed adds a ``list_failed`` diagnostic (step ``list directory``)
    and a file that cannot be stat'd adds ``stat_failed`` (step ``stat file``),
    so a walk that covers fewer files never passes as complete. ``stage`` names
    the caller in those diagnostics.
    """
    found: list[SourceFile] = []
    generated_key = _real_key(generated_parent) if generated_parent is not None else None
    prefix = str(repo_root) + os.sep

    def rel_of(path: Path) -> str:
        # `rel_posix` without pathlib for a path spelled under `repo_root`, the walk's usual case.
        spelled = str(path)
        if spelled.startswith(prefix):
            return spelled[len(prefix) :].replace(os.sep, "/")
        return rel_posix(path, repo_root)

    dot_directories = dot_directories and visible is not None
    wanted = directories_of(rel for rel in visible if rel.endswith(suffixes)) if visible is not None else None
    stack: list[str] = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                listed = list(entries)
        except OSError as exc:
            problems.append(
                diagnostic(
                    "list_failed",
                    stage=stage,
                    step="list directory",
                    file=rel_of(Path(current)),
                    exc=exc,
                )
            )
            continue
        for entry in listed:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = not is_dir and entry.is_file(follow_symlinks=False)
            except OSError as exc:
                problems.append(
                    diagnostic(
                        "stat_failed",
                        stage=stage,
                        step="stat file",
                        file=rel_of(Path(entry.path)),
                        exc=exc,
                    )
                )
                continue
            if is_dir:
                generated = (
                    generated_key is not None
                    and entry.name in FRONTEND_GENERATED_DIRS
                    and _real_key(current) == generated_key
                )
                if entry.name in UNWALKED_DIRS or generated or (not dot_directories and entry.name.startswith(".")):
                    continue
                if wanted is None or rel_of(Path(entry.path)) in wanted:
                    stack.append(entry.path)
                continue
            if not is_file or not entry.name.endswith(suffixes):
                continue
            path = Path(entry.path)
            rel = rel_of(path)
            if visible is not None and rel not in visible:
                continue
            try:
                stamp = FileStamp.from_stat(_stat(entry))
            except OSError as exc:
                problems.append(diagnostic("stat_failed", stage=stage, step="stat file", file=rel, exc=exc))
                continue
            found.append(SourceFile(path=path, rel=rel, stamp=stamp))
    found.sort(key=lambda f: f.rel)
    return found


def directories_of(rels: Iterable[str], found: set[str] | None = None) -> set[str]:
    """Every directory above the repo-relative POSIX paths ``rels``, added to ``found`` when given.
    ``found`` must already hold the parents of each directory in it, since a climb stops at the
    first parent it holds.
    """
    found = set() if found is None else found
    for rel in rels:
        parent = posixpath.dirname(rel)
        while parent and parent not in found:
            found.add(parent)
            parent = posixpath.dirname(parent)
    return found


def under_skip_dir(rel: str) -> bool:
    """Whether a directory above the file is one of ``UNWALKED_DIRS``."""
    return any(part in UNWALKED_DIRS for part in rel.split("/")[:-1])


# Component files that hold code no walk reads.
FRAMEWORK_SUFFIXES = (".vue", ".svelte", ".astro", ".mdx")


def in_dot_dir(rel: str) -> bool:
    """Whether a directory above the file has a name that starts with a dot: agent skills and hooks, CI
    scripts, Storybook. Python cannot import from one, so what it defines is not the application's.
    """
    return any(part.startswith(".") for part in rel.split("/")[:-1])


def is_test_path(rel: str) -> bool:
    """One test-file rule for Python and JS/TS.

    True when a directory segment is ``__tests__``, ``__mocks__``, ``test``,
    ``tests`` or ``e2e``, or the file name is ``*.test.*``/``*.spec.*`` (JS/TS),
    ``test_*.py``, ``*_test.py`` or ``conftest.py``.
    """
    parts = rel.replace("\\", "/").split("/")
    if any(part in TEST_DIR_SEGMENTS for part in parts[:-1]):
        return True
    name = parts[-1]
    return name == "conftest.py" or any(rx.search(name) for rx in _TEST_FILE_RES)


def is_claim_file(rel: str) -> bool:
    """Whether a doc's claim that a name is in ``rel`` is checked: Python, TypeScript and JavaScript only."""
    return rel.endswith((".pyi", *PY_SUFFIXES, *TS_SUFFIXES))


def holds_word(text: str, name: str) -> bool:
    """Whether ``name`` occurs in ``text`` as a whole word, in code, comments or strings, in this letter case."""
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) is not None


def held_names(text: str) -> set[str]:
    """Every name ``holds_word`` finds in ``text``."""
    return set(_HELD_RE.findall(text))


def split_source_lines(text: str) -> list[str]:
    r"""Split Python source the way ``ast`` counts lines (``\r\n``, ``\r``, ``\n``).

    ``str.splitlines`` also breaks on form feeds, ``\x85`` and U+2028, which
    would shift every later line number.
    """
    return _LINE_BREAK_RE.split(text)


def read_python_source(
    path: Path,
    rel: str | None = None,
    *,
    stage: str = "read python source",
) -> tuple[str | None, Problem | None]:
    """Read and decode a Python file the way the interpreter does (PEP 263, BOM).

    Returns ``(text, None)`` or ``(None, problem)`` where the problem is a
    ``read_failed`` (step ``read file``) or ``decode_failed`` (step
    ``decode file``) diagnostic naming ``rel`` (default: the POSIX path).
    """
    text, _, problem = _read_python(path, rel, stage=stage, digest=False)
    return text, problem


def read_python_source_with_digest(
    path: Path,
    rel: str | None = None,
    *,
    stage: str = "read python source",
) -> tuple[str | None, str | None, Problem | None]:
    """``read_python_source`` plus the SHA-256 of exactly the bytes it decoded,
    from the same read: a cache that stores the digest beside what it derived
    from the text can never pair it with other bytes. The digest is None only
    when the read failed.
    """
    return _read_python(path, rel, stage=stage, digest=True)


def read_bytes_with_digest(
    path: Path,
    rel: str | None = None,
    *,
    stage: str = "read file",
) -> tuple[bytes | None, str | None, Problem | None]:
    """``(bytes, SHA-256 of those bytes, None)`` from one read, or ``(None,
    None, problem)`` with a ``read_failed`` diagnostic (step ``read file``).
    """
    try:
        data = read_file_bytes(path)
    except OSError as exc:
        name = rel if rel is not None else path.as_posix()
        return None, None, diagnostic("read_failed", stage=stage, step="read file", file=name, exc=exc)
    return data, bytes_digest(data), None


def _read_python(
    path: Path, rel: str | None, *, stage: str, digest: bool
) -> tuple[str | None, str | None, Problem | None]:
    name = rel if rel is not None else path.as_posix()
    try:
        data = read_file_bytes(path)
    except OSError as exc:
        return None, None, diagnostic("read_failed", stage=stage, step="read file", file=name, exc=exc)
    hashed = bytes_digest(data) if digest else None
    try:
        return decode_python(data), hashed, None
    except _DECODE_ERRORS as exc:
        return None, hashed, diagnostic("decode_failed", stage=stage, step="decode file", file=name, exc=exc)


def decode_python(data: bytes) -> str:
    """Python bytes decoded as the interpreter does (PEP 263, BOM), so ``parse_python`` measures them in
    characters as it does text. Raises ``SyntaxError`` (a bad coding cookie), ``LookupError`` (an
    unknown codec) or ``UnicodeDecodeError``.
    """
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


def read_file_bytes(path: Path) -> bytes:
    """Every source read goes through here, so a test can change a file right
    after it was read and check that no cache keeps the old result. Refuses
    what ``file_reads.read_regular_file`` refuses, with an ``OSError``.
    """
    return read_regular_file(path)


def bytes_digest(data: bytes) -> str:
    return hashlib.sha256(data, usedforsecurity=False).hexdigest()


def file_digest(path: Path) -> str | None:
    try:
        return bytes_digest(read_file_bytes(path))
    except OSError:
        return None


def path_stamp(path: Path) -> FileStamp | None:
    try:
        return FileStamp.from_stat(path.stat())
    except OSError:
        return None


def is_racy(stamp: FileStamp, now_ns: int, window_ns: int = RACY_WINDOW_NS) -> bool:
    """True when ``stamp`` is too recent (or in the future) to trust alone.

    Measured from ``changed_ns``: a write in the same tick as the stamp changes
    neither mtime nor ctime, so either one being recent makes the stamp racy.
    """
    return now_ns - stamp.changed_ns < window_ns


def content_digest(path: Path) -> str:
    """Hex SHA-256 of the file's bytes, for change detection only. To store a
    digest beside data derived from the file, take both from one read
    (``read_python_source_with_digest``, ``read_bytes_with_digest``), or take
    the digest before that read, so a later edit can only force a re-read.
    """
    return bytes_digest(read_file_bytes(path))


def fingerprint(files: Iterable[SourceFile]) -> str:
    """Hex SHA-256 over ``(rel, mtime_ns, size, ino, ctime_ns)`` of every file, order-independent."""
    digest = hashlib.sha256(usedforsecurity=False)
    stamps = sorted((f.rel, f.stamp.mtime_ns, f.stamp.size, f.stamp.ino, f.stamp.ctime_ns) for f in files)
    for rel, mtime_ns, size, ino, ctime_ns in stamps:
        digest.update(f"{rel}\0{mtime_ns}\0{size}\0{ino}\0{ctime_ns}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()
