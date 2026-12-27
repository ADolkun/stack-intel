"""The stages of a Dockerfile, as far as a run reference needs them: the repository directory each stage's
``WORKDIR`` holds through its ``COPY`` instructions, its ``ENV``, what it copies from other stages, and the
``RUN`` instructions that install a project into a venv, so that a stage running a venv another stage built
gets that project's installed root.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from stack_intel.file_reads import read_regular_file
from stack_intel.installed_project import Checkout, Env, installed_root
from stack_intel.shell_words import (
    ASSIGNMENT,
    SHELL_KEYWORDS,
    changes_directory,
    command_items,
    logical_lines,
    option_table,
    python_m,
    read_options,
    repo_join,
    shell_tokens,
)


def _unread_uv(key: str) -> bool:
    return key.startswith("UV_") and key not in _UV_ENV


class Install(NamedTuple):
    """A ``RUN`` that installs the project WORKDIR holds (``project``, None when that cannot be told) into the
    venv at ``venv`` (None when that cannot be told).
    """

    project: str | None
    venv: str | None
    editable: bool


# The options of ``uv sync`` that install the project into the project's environment, from ``uv sync --help``.
_UV_SYNC = option_table(
    "--locked --frozen --no-dev --dev --no-editable --compile-bytecode --no-cache --all-extras --offline "
    "--inexact --exact -q --quiet -v --verbose --no-progress --no-python-downloads",
    "--extra --group --no-group --python -p --link-mode --cache-dir",
)
# Options with which ``uv sync`` installs the dependencies and not the project.
_UV_SYNC_DEPENDENCIES = frozenset({"--no-install-project", "--only-dev", "--only-group", "--no-install-workspace"})
# The uv settings an image may set without changing which project uv sync installs, or where.
_UV_ENV = frozenset(
    {"UV_PROJECT_ENVIRONMENT", "UV_NO_EDITABLE", "UV_COMPILE_BYTECODE", "UV_LINK_MODE", "UV_PYTHON_DOWNLOADS"}
    | {"UV_PYTHON", "UV_PYTHON_PREFERENCE", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_NO_CACHE", "UV_FROZEN"}
    | {
        "UV_LOCKED",
        "UV_NO_DEV",
        "UV_VERSION",
        "UV_TOOL_BIN_DIR",
        "UV_SYSTEM_PYTHON",
        "UV_NO_PROGRESS",
        "UV_CONCURRENT_DOWNLOADS",
    }
)
# The options of ``pip install`` that change neither what it installs from where nor where it installs.
_PIP_INSTALL = option_table(
    "--no-cache-dir --upgrade -U --no-deps --compile --no-compile -q --quiet --disable-pip-version-check "
    "--prefer-binary --no-input --no-warn-script-location --force-reinstall --ignore-installed -I",
    "-i --index-url --extra-index-url --root-user-action --progress-bar --only-binary --no-binary --timeout --retries",
)
# Subcommands of pip and uv that install nothing into an environment.
_PIP_READS = frozenset({"--version", "-V", "freeze", "list", "show", "check", "config", "cache", "download"})
_UV_READS = frozenset({"venv", "lock", "export", "version", "--version", "cache"})
_INSTALLERS = frozenset({"pip", "pip3", "uv", "poetry", "pdm", "pipenv", "conda", "mamba", "micromamba", "pipx"})
# Commands that run the command after them.
_WRAPPERS = frozenset({"env", "sudo", "exec", "xargs", "nohup", "time", "command"})
_ARCHIVES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz", ".tar.zst")
_TRUE = frozenset({"1", "true", "yes", "on"})
_WILDCARD = re.compile(r"[*?\[]")
# COPY flags that change which of a source's files it copies, or where: init reads neither.
_UNREAD_COPY_FLAGS = frozenset({"--parents", "--exclude"})
# Files whose absence from an image can change what an import from its WORKDIR finds.
_MODULES = (".py", ".so", ".pyd")


class _Unread(Exception):
    """A ``COPY`` source whose files init cannot tell; its message says why, when init can."""


def _under(path: str, directory: str) -> bool:
    return path == directory or path.startswith(f"{directory.rstrip('/')}/")


class Image:
    """One Dockerfile stage: its ``WORKDIR``, the directories its ``COPY`` instructions place, its ``ENV``,
    what it copies from other stages and images, and the ``RUN`` instructions that install a project.
    """

    def __init__(
        self,
        contexts: Sequence[str],
        checkout: Checkout,
        dockerfile: str,
        name: str | None = None,
        base: str | None = None,
        earlier: tuple[Image, ...] = (),
    ) -> None:
        self.checkout = checkout
        self.files = checkout.files
        self.dockerfile = dockerfile
        self.contexts = list(dict.fromkeys(contexts))
        self.name = name
        self.base = base  # the image or stage FROM names
        self.earlier = earlier  # the stages before it, in order
        self.workdir = "/"
        self.entry: tuple[tuple[int, ...], list[str]] | None = None
        self.cmd: tuple[tuple[int, ...], list[str]] | None = None
        self.copies: list[tuple[list[str], str, bool]] = []
        self.copy_unread = False  # a repository COPY whose flags init does not read
        self.stage_copies: list[tuple[str, str, str]] = []  # COPY --from: (stage or image, source, destination)
        self.env: dict[str, str] = {}
        self.env_unread = False  # an ENV or ARG that may set what an install or an import reads
        self.path_unread = False  # one of them may set what is installed, or what a command or an import finds
        self.installs: list[Install | None] = []  # None: a RUN that installs in a way init cannot read
        self.unread_at: int | None = None  # the line of the first instruction init could not read
        self.adds: list[tuple[list[str], str]] = []  # each local ADD: its sources and destination
        self._rules: dict[str, list[re.Pattern[str] | None]] = {}  # the ignore rules of each build context
        self._unpacks: dict[str, bool] = {}  # whether ADD may unpack each source

    def _is_dir(self, rel: str) -> bool:
        return (
            rel == ""
            or any(path.startswith(f"{rel}/") for path in self.files)
            or any(_under(sub, rel) for sub in self.checkout.uninitialized)
        )

    def _unchecked(self, rel: str) -> bool:
        """Whether ``rel`` is in an uninitialized submodule, whose files init cannot see."""
        return any(_under(rel, sub) for sub in self.checkout.uninitialized)

    def copy(self, words: list[str], *, add: bool = False) -> None:
        stage = next((word.partition("=")[2] for word in words if word.startswith("--from=")), None)
        args = [word for word in words if not word.startswith("--")]
        if len(args) < 2:
            return
        *sources, dest = args
        # A destination ending in "/", ".", or naming the WORKDIR itself is a directory the sources go into.
        into = dest.endswith(("/", "/.")) or dest in (".", "./") or len(sources) > 1
        if not dest.startswith("/"):
            dest = posixpath.join(self.workdir, dest)
        if stage is not None:
            self.stage_copies.extend(
                (stage.lower(), posixpath.normpath(source), posixpath.normpath(dest)) for source in sources
            )
            return
        if any(word.startswith("--from") for word in words):
            return
        if any(word.partition("=")[0] in _UNREAD_COPY_FLAGS for word in words):
            self.copy_unread = True
        into = into or posixpath.normpath(dest) == posixpath.normpath(self.workdir)
        if add and any(_WILDCARD.search(source) for source in sources):
            self.copy_unread = True  # each match may be an archive ADD unpacks
        elif add:
            self.adds.append((sources, posixpath.normpath(dest)))
        self.copies.append((sources, posixpath.normpath(dest), into))

    @property
    def archives(self) -> list[str]:
        """Where an ``ADD`` may unpack a local archive, with contents init does not read."""
        return [dest for sources, dest in self.adds if any(map(self._may_unpack, sources))]

    def _may_unpack(self, source: str) -> bool:
        """Whether ``ADD`` may unpack ``source``: BuildKit unpacks a file whose content is a tar archive,
        compressed or not, whatever its name.
        """
        if source not in self._unpacks:
            self._unpacks[source] = source.lower().endswith(_ARCHIVES) or any(
                repo is not None and repo in self.files and _archive_bytes(self.checkout.root / repo)
                for repo in (repo_join(context, source.removesuffix("/") or ".") for context in self.contexts)
            )
        return self._unpacks[source]

    def set_env(self, argument: str, *, arg: bool = False) -> None:
        try:
            words = shlex.split(argument)
        except ValueError:
            self.env_unread = self.path_unread = True
            return
        if not arg and words and "=" not in words[0]:
            words = [f"{words[0]}={' '.join(words[1:])}"]  # the legacy form, ENV KEY value
        for word in words:
            key = word.partition("=")[0]
            if arg:
                # A build argument is in the environment of every RUN after it, with a value init cannot see.
                self.env_unread = self.env_unread or key.startswith("UV_") or key in ("PATH", "PYTHONPATH")
                self.path_unread = self.path_unread or key in ("PATH", "PYTHONPATH") or _unread_uv(key)
            else:
                self.env[key] = word.partition("=")[2]

    def run(self, words: list[str], *, bind: bool) -> None:
        commands = _simple_commands(words)
        if commands is None:
            if _names_installer(_flat(words)):
                self.installs.append(None)
            return
        for written in commands:
            command = written
            env = dict(self.env)
            while command and (assigned := ASSIGNMENT.fullmatch(command[0])):
                env[assigned[1]] = assigned[2]
                command = command[1:]
            found = self._install(command, env) if _names_installer(command) else []
            self.installs.extend(None if bind else install for install in found)

    def _install(self, command: list[str], env: dict[str, str]) -> list[Install | None]:
        """What one simple command that names an installer installs: the project, nothing but packages from
        an index (``[]``), or what init cannot read (``[None]``).
        """
        names = [posixpath.basename(word) for word in command]
        if "$" in "".join(command[:3]):
            return [None]
        if names[:1] == ["uv"]:
            if command[1:2] == ["sync"]:
                return self._uv_sync(command[2:], env)
            return [] if command[1:2] and command[1] in _UV_READS else [None]
        pip = 0 if names[:1] in (["pip"], ["pip3"]) else 2 if python_m(command[:2]) and names[2:3] == ["pip"] else None
        if pip is None:
            return [None]
        if command[pip + 1 : pip + 2] != ["install"]:
            return [] if command[pip + 1 : pip + 2] and command[pip + 1] in _PIP_READS else [None]
        return self._pip_install(command[0], command[pip + 2 :], env)

    def _pip_install(self, launcher: str, args: list[str], env: dict[str, str]) -> list[Install | None]:
        """``pip install``: of the project in ``WORKDIR`` (``.``, ``.[extras]``, ``-e .`` or ``-e`` and the
        ``WORKDIR`` itself) and of packages by name; any other source or option is not read.
        """
        project = editable = False
        at = 0
        while at < len(args):
            word = args[at]
            option, equals, value = word.partition("=")
            if option in ("-e", "--editable"):
                target = value if equals else args[at + 1] if at + 1 < len(args) else ""
                at += 1 if equals else 2
                if not self._is_project(target):
                    return [None]
                project = editable = True
                continue
            if word.startswith("-"):
                end, unknown = read_options(args, at, _PIP_INSTALL)
                if unknown is not None or end == at:
                    return [None]
                at = end
                continue
            if self._is_project(word):
                project = True
            elif "/" in word or word.startswith(".") or ":" in word or "@" in word:
                return [None]
            at += 1
        if not project:
            return []
        return [Install(self._project(), self._venv_of(launcher, env), editable)]

    def _is_project(self, target: str) -> bool:
        path = target.partition("[")[0]
        return path in (".", "./") or (path.startswith("/") and posixpath.normpath(path) == self.workdir)

    def _uv_sync(self, options: list[str], env: dict[str, str]) -> list[Install | None]:
        at = 0
        flags: set[str] = set()
        while at < len(options):
            option, equals, _ = options[at].partition("=")
            if option in _UV_SYNC_DEPENDENCIES:
                return []
            values = _UV_SYNC.get(option)
            if values is None or (equals and not values):
                return [None]
            flags.add(option)
            at += 1 + (values if not equals else 0)
        if any(map(_unread_uv, env)) or "$" in self.workdir:
            return [None]
        venv = env.get("UV_PROJECT_ENVIRONMENT", ".venv")
        editable = "--no-editable" not in flags and env.get("UV_NO_EDITABLE", "").lower() not in _TRUE
        path = None if "$" in venv else posixpath.normpath(posixpath.join(self.workdir, venv))
        return [Install(self._project(), path, editable)]

    def _project(self) -> str | None:
        """The repository directory of the project a ``RUN`` installs from ``WORKDIR``: the one ``WORKDIR``
        holds, when every repository ``COPY`` at, under or around it maps each path to the same path under
        that directory and no archive is unpacked there.
        """
        project, workdir, placed = self.cwd(), self.workdir, self._resolved()
        if project is None or placed is None or "$" in workdir:
            return None
        if any(_under(dest, workdir) or _under(workdir, dest) for dest in self.archives):
            return None
        for source, at, _ in placed:
            if _under(at, workdir):
                below = at[len(workdir.rstrip("/")) + 1 :] if at != workdir else "."
                repo, expected = source, repo_join(project, below)
            elif _under(workdir, at):
                repo, expected = repo_join(source, workdir[len(at.rstrip("/")) + 1 :]), project
            else:
                continue
            if repo != expected:
                return None
        return project

    def _venv_of(self, launcher: str, env: dict[str, str]) -> str | None:
        """The venv a ``pip`` or ``python`` runs from: the one its path names, else the one whose ``bin`` is
        first on ``PATH``.
        """
        bin_dir = posixpath.dirname(launcher) if "/" in launcher else env.get("PATH", "").split(":")[0]
        if not bin_dir or "$" in bin_dir or posixpath.basename(bin_dir) != "bin":
            return None
        return posixpath.dirname(posixpath.normpath(posixpath.join(self.workdir, bin_dir)))

    def installed(self, checkout: Checkout) -> Env | None:
        """The environment of the venv this stage copies from an earlier stage at the same path, for the
        command it runs from its ``WORKDIR``; None when it copies nothing from an earlier stage. A
        ``PYTHONPATH`` the external base image sets is not seen.
        """
        stages = {str(index): stage for index, stage in enumerate(self.earlier)}
        stages.update((stage.name.lower(), stage) for stage in self.earlier if stage.name)
        copied = [(stages[name], source, dest) for name, source, dest in self.stage_copies if name in stages]
        if not copied:
            return None
        venvs = [
            (stage, dest)
            for stage, source, dest in copied
            if source == dest and any(install is None or install.venv == dest for install in stage.installs)
        ]
        if len(venvs) != 1:
            return Env(None, "it copies no one venv an earlier stage installs the project into, at the same path")
        stage, venv = venvs[0]
        bin_dir = f"{venv}/bin"
        env = Env(None, None, None, bin_dir, self.env.get("PATH", "").split(":")[0] == bin_dir)
        why = self._not_installed(stage, venv)
        if why is not None:
            return replace(env, why=why)
        project = next(install.project for install in reversed(stage.installs) if install and install.venv == venv)
        root, why = installed_root(checkout, project or "", self._lands)
        if why is None and (None in stage.installs or stage.env_unread or self.env_unread):
            return replace(env, why=self._unread_why(stage), unread=True)
        return replace(env, root=root, why=why)

    def copied(self) -> tuple[str, ...]:
        """The repository paths, as COPY patterns, that this stage or an earlier one copies in."""
        joined = (
            posixpath.normpath(posixpath.join(context, source.lstrip("/")))
            for stage in (*self.earlier, self)
            for context in stage.contexts
            for sources, _, _ in stage.copies
            for source in sources
            if "$" not in source
        )
        return tuple(dict.fromkeys("" if path == "." else path for path in joined))

    def unread(self) -> tuple[bool, bool, int]:
        """What of this stage init could not read."""
        return self.env_unread, self.path_unread, self.installs.count(None)

    def _unread_why(self, stage: Image) -> str:
        """Why the environment is unread, with the first instruction that made it so."""
        line = stage.unread_at or self.unread_at
        return _UNREAD if line is None else f"{_UNREAD} ({self.dockerfile}:{line})"

    def _not_installed(self, stage: Image, venv: str) -> str | None:
        names = {str(index) for index in range(len(self.earlier))} | {s.name.lower() for s in self.earlier if s.name}
        into = [install for install in stage.installs if install is not None and install.venv == venv]
        others = [dest for name, source, dest in self.stage_copies if (source, dest) != (venv, venv)]
        placed = [at for _, at, _ in self._resolved() or ()]
        if (self.base or "").lower() in names or (stage.base or "").lower() in names:
            return "a stage it uses builds on another stage, whose files init does not follow"
        # Without an install init can read, or with a path it cannot, the other checks have nothing to check.
        if not into or stage.path_unread or self.path_unread:
            return self._unread_why(stage)
        if into[-1].editable:
            return f"{venv} holds the project installed editable, from a source the runtime stage does not hold"
        if len({install.project for install in into}) != 1 or into[-1].project is None:
            return f"the project installed into {venv} is not one init can place"
        if "PYTHONPATH" in self.env:
            return "the runtime stage sets PYTHONPATH"
        if self.installs:
            return "the runtime stage installs packages itself"
        if any(_under(dest, venv) for dest in (*others, *placed, *self.archives)):
            return f"a COPY or ADD places files in {venv}"
        if any(_under(dest, self.workdir) or _under(self.workdir, dest) for dest in self.archives):
            return _MAY_UNPACK
        if "$" in self.workdir or self._resolved() is None:
            return "init cannot tell what the runtime stage's WORKDIR holds"
        if any(_under(dest, self.workdir) or _under(self.workdir, dest) for dest in others):
            return "a COPY --from of something else than the venv places files in its WORKDIR"
        return None

    def _resolved(self) -> list[tuple[str, str, bool]] | None:
        """Each repository ``COPY`` source as (its repository path, where it lands, whether it is a file),
        from the first build context in which every source exists; None when there is none, or when that
        context has a source whose files init cannot tell. A wildcard source stands for each path it matches.
        """
        chosen = self._chosen()
        return chosen[1] if isinstance(chosen, tuple) else None

    def _chosen(self) -> tuple[str, list[tuple[str, str, bool]]] | str | None:
        """The build context `_resolved` reads, with what it places there; else why not, when init can say."""
        if self.copy_unread:
            return None
        for context in self.contexts:
            try:
                placed = self._placed(context)
            except _Unread as unread:
                return str(unread) or None
            if placed is not None:
                return context, placed
        return None

    def _placed(self, context: str) -> list[tuple[str, str, bool]] | None:
        placed: list[tuple[str, str, bool]] = []
        for sources, dest, into in self.copies:
            for source in sources:
                if _remote(source):
                    raise _Unread(f"{source} is a remote source, whose files init does not read")
                if _WILDCARD.search(source):
                    found = self._matches(context, source)
                else:
                    repo = repo_join(context, source.removesuffix("/") or ".")
                    if repo is None or (repo not in self.files and not self._is_dir(repo)):
                        return None
                    found = [repo]
                for repo in found:
                    if repo in self.files and not self._regular(repo) and self._link_file(context, repo) is None:
                        if _under(dest, self.workdir) or _under(self.workdir, dest):
                            raise _Unread(f"{repo} is a symbolic link {_UNRESOLVED_LINK}")
                        placed.append((repo, dest, False))
                        continue
                    if repo in self.files:
                        placed.append((repo, posixpath.join(dest, posixpath.basename(repo)) if into else dest, True))
                    else:
                        placed.append((repo, dest, False))  # COPY puts a directory's contents at dest
        return placed

    def _matches(self, context: str, source: str) -> list[str]:
        r"""The git-visible files and directories under ``context`` that the wildcard ``source`` names, sorted.
        BuildKit and the classic builder match it with Go's ``filepath.Match`` against each path's name under
        the context, so ``*`` and ``?`` stay within one path segment (``**`` is two ``*``), and a pattern that
        matches nothing copies nothing. Raises ``_Unread`` for a pattern init does not match exactly (a
        ``[`` class, a ``\`` escape, a variable, an absolute path or ``..``), one that may match inside an
        uninitialized submodule or a symbolic link, and a match a ``.dockerignore`` may leave out of the
        context. Not seen: a file or directory git ignores, which a local build context holds and a checkout
        does not.
        """
        pattern = posixpath.normpath(source)
        segments = pattern.split("/")
        if any(char in source for char in "[\\$") or pattern.startswith("/") or ".." in segments:
            raise _Unread
        if pattern != source.removeprefix("./"):
            raise _Unread  # BuildKit cleans the pattern and the classic builder does not: they match apart
        matchers = [_segment(segment) for segment in segments]
        prefix = f"{context}/" if context else ""
        found: set[str] = set()
        for path in (*self.files, *self.checkout.uninitialized):
            parts = path[len(prefix) :].split("/")
            if not path.startswith(prefix) or not all(map(re.Pattern.fullmatch, matchers, parts, strict=False)):
                continue
            if len(parts) >= len(matchers):
                found.add(prefix + "/".join(parts[: len(matchers)]))
            elif path in self.checkout.uninitialized or not self._regular(path):
                raise _Unread  # the rest of the pattern may match inside it
        if found and self._may_ignore(context, found):
            raise _Unread
        return sorted(found)

    def _regular(self, rel: str) -> bool:
        """Whether the file ``rel`` is no symbolic link, in git or in the work tree, which BuildKit follows to
        what may be a directory.
        """
        if rel in self.checkout.links:
            return False
        try:
            return not (self.checkout.root / rel).is_symlink()
        except OSError, ValueError:
            return False

    def link_file(self, rel: str) -> str | None:
        """`_link_file` in the build context `cwd` reads; None when there is none."""
        chosen = self._chosen()
        return self._link_file(chosen[0], rel) if isinstance(chosen, tuple) else None

    def _link_file(self, context: str, rel: str) -> str | None:
        """The tracked regular file the file ``rel`` is, or the symbolic link ``rel`` leads to, which ``COPY``
        copies as a file; None for a directory, a target outside the build ``context`` (BuildKit resolves a
        link inside it: an absolute target from its root), or a link init cannot read. A checkout that writes
        links as plain files holds the target as the file's text.
        """
        prefix = f"{context}/" if context else ""
        for _ in range(40):
            path = self.checkout.root / rel
            try:
                if path.is_symlink():
                    target = os.readlink(path)  # noqa: PTH115 -- `Path` would tidy the link's text
                elif rel in self.checkout.links:
                    target = path.read_text(encoding="utf-8")
                else:
                    return rel if rel in self.files else None
            except OSError, UnicodeDecodeError:
                return None
            inner = rel[len(prefix) :]
            joined = posixpath.normpath(
                target.lstrip("/") or "."
                if target.startswith("/")
                else posixpath.join(posixpath.dirname(inner), target)
            )
            if not rel.startswith(prefix) or joined in {".", ".."} or joined.startswith("../"):
                return None
            rel = prefix + joined
        return None

    def _ignore_rules(self, context: str) -> list[re.Pattern[str] | None]:
        """The exclusions of the build's ``.dockerignore`` files: the context's, and the one beside the
        Dockerfile named for it, which BuildKit reads instead. ``[None]`` when one cannot be read, or is a
        Git LFS pointer, whose file the build context holds instead.
        """
        if context not in self._rules:
            self._rules[context] = self._read_ignore_rules(context)
        return self._rules[context]

    def _read_ignore_rules(self, context: str) -> list[re.Pattern[str] | None]:
        rules: list[re.Pattern[str] | None] = []
        for name in (repo_join(context, ".dockerignore"), f"{self.dockerfile}.dockerignore"):
            path = self.checkout.root / name if name is not None else None
            if name is None or path is None or (name not in self.files and not path.exists()):
                continue
            try:
                text = read_regular_file(path, self.checkout.root).decode("utf-8")
            except OSError, UnicodeDecodeError:
                return [None]
            if text.startswith(_LFS_POINTER.decode()):
                return [None]
            rules.extend(_ignore_rules(text))
        return rules

    def _may_ignore(self, context: str, paths: Iterable[str]) -> bool:
        """Whether a ``.dockerignore`` of the build may exclude one of ``paths`` or a directory above it.
        Exceptions (``!``) are not read: they only bring paths back.
        """
        return any(_excluded(self._ignore_rules(context), context, path) for path in paths)

    def _may_drop(self, context: str, placed: list[tuple[str, str, bool]]) -> str | None:
        """Why a ``.dockerignore`` may leave out every file a directory source places in the directory
        ``WORKDIR`` holds, which a reading of ``WORKDIR`` counts on; None when it cannot.
        """
        rules = self._ignore_rules(context)
        for repo, at, file in placed if rules else ():
            held = _held(repo, at, self.workdir) if not file and _under(self.workdir, at) else None
            if held is None:
                continue  # BuildKit fails a COPY of a file the context left out
            under = [path for path in self.files if _in(path, held)]
            if under and all(_excluded(rules, context, path) for path in under):
                return f"a .dockerignore may leave every file of {held or '.'} out of the image"
        return None

    def dropped(self, paths: Sequence[str] | None) -> str | None:
        """Why a ``.dockerignore`` may leave one of the repository files ``paths`` out of the image: the files
        a command's module resolves to from ``WORKDIR``. With None, for a command whose files init cannot
        tell, any module file a directory source places in or under ``WORKDIR``.
        """
        chosen = self._chosen()
        if not isinstance(chosen, tuple) or not (rules := self._ignore_rules(chosen[0])):
            return None
        context, placed = chosen
        found = paths if paths is not None else self._placed_modules(placed)
        dropped = next((p for p in found if _in(p, context) and _excluded(rules, context, p)), None)
        return None if dropped is None else f"a .dockerignore may leave {dropped} out of the image"

    def _placed_modules(self, placed: list[tuple[str, str, bool]]) -> Iterator[str]:
        for repo, at, file in placed:
            if file:
                continue
            if _under(self.workdir, at):
                held = _held(repo, at, self.workdir)
            else:
                held = repo if _under(at, self.workdir) else None
            if held is not None:
                yield from (path for path in self.files if _in(path, held) and path.endswith(_MODULES))

    def _lands(self, package: str) -> bool:
        """Whether a repository ``COPY`` places a ``package/`` or ``package.py`` in the ``WORKDIR``."""
        workdir = self.workdir
        for repo, at, is_file in self._resolved() or ():
            if is_file:
                if at == posixpath.join(workdir, f"{package}.py") or _under(at, posixpath.join(workdir, package)):
                    return True
            elif at != workdir and _under(at, workdir):
                if at[len(workdir.rstrip("/")) + 1 :].split("/")[0] in (package, f"{package}.py"):
                    return True
            elif _under(workdir, at):
                held = _held(repo, at, workdir)
                if held is not None and (
                    self._unchecked(held)
                    or (posixpath.join(held, f"{package}.py") if held else f"{package}.py") in self.files
                    or self._is_dir(posixpath.join(held, package) if held else package)
                ):
                    return True
        return False

    def cwd(self) -> str | None:
        """The repository directory the stage's ``WORKDIR`` holds, when every ``COPY`` that places it agrees.
        An uninitialized submodule copied strictly inside ``WORKDIR`` places it like any directory; one
        copied at or above it fills ``WORKDIR`` with files init cannot see, so the directory is unknown.
        """
        placed = self._resolved()
        if placed is None:
            return None
        for repo, at, file in placed:
            if not file and _under(self.workdir, at) and self._unchecked(_held(repo, at, self.workdir) or ""):
                return None
        if self._unpacks_in_workdir():
            return None
        chosen = self._chosen()
        if isinstance(chosen, tuple) and self._may_drop(*chosen) is not None:
            return None
        pairs = [(posixpath.dirname(at), posixpath.dirname(repo)) if file else (at, repo) for repo, at, file in placed]
        found = {held for pair in pairs if (held := _holds(pair, self.workdir, self._is_dir)) is not None}
        return found.pop() if len(found) == 1 else None

    def _unpacks_in_workdir(self) -> bool:
        return any(_under(dest, self.workdir) or _under(self.workdir, dest) for dest in self.archives)

    def unplaced(self) -> str | None:
        """Why `cwd` is None, for a symbolic link or a remote source, an ``ADD`` that may unpack an archive
        there, or a ``.dockerignore`` that may leave out what ``WORKDIR`` holds; None for every other cause.
        """
        chosen = self._chosen()
        if not isinstance(chosen, tuple):
            return chosen
        return _MAY_UNPACK if self._unpacks_in_workdir() else self._may_drop(*chosen)


def _flat(words: Sequence[str]) -> list[str]:
    return shell_tokens(words[2]) if list(words[:2]) == ["sh", "-c"] and len(words) == 3 else list(words)


def _names_installer(words: Sequence[str]) -> bool:
    """Whether ``words`` run an installer: one named first, after a wrapper or an assignment, or by
    ``python -m``.
    """
    for index, word in enumerate(words):
        before = words[index - 1] if index else ""
        if posixpath.basename(word) in _INSTALLERS and (
            not index
            or posixpath.basename(before) in _WRAPPERS
            or before == "-m"
            or ASSIGNMENT.fullmatch(before) is not None
        ):
            return True
    return False


def _simple_commands(words: Sequence[str]) -> list[list[str]] | None:
    """The simple commands of a ``RUN``; None when one may change its directory or runs under a keyword."""
    commands = [item for item in command_items(_flat(words)) if isinstance(item, list)]
    if any(changes_directory(command) or command[0] in SHELL_KEYWORDS for command in commands):
        return None
    return commands


def _held(repo: str, at: str, workdir: str) -> str | None:
    """The repository directory at ``workdir`` when the directory ``repo`` is copied to ``at`` above it."""
    return repo_join(repo, workdir[len(at.rstrip("/")) + 1 :] if workdir != at else ".")


def _remote(source: str) -> bool:
    """Whether BuildKit fetches ``source`` (a URL or a git repository) rather than read it from the context."""
    return "://" in source or source.startswith("git@")


_MAY_UNPACK = "an ADD may unpack an archive in its WORKDIR"
_UNREAD = "a RUN, ENV or ARG of the image installs or configures in a way init cannot read"
_UNRESOLVED_LINK = (
    "to a directory or to a path init cannot resolve to a tracked file, and COPY copies what it points to"
)
# A Git LFS pointer: the build context holds the blob it names, which init does not read.
_LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"
# The magic numbers moby/go-archive's DecompressStream reads: gzip, bzip2, xz, zstd.
_COMPRESSED = (b"\x1f\x8b\x08", b"BZh", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd")


def _archive_bytes(path: Path) -> bool:
    """Whether the file at ``path`` may be what BuildKit's ``ADD`` unpacks (``isArchivePath``): a compressed
    stream, or a tar header whose checksum holds. True when it cannot be read, or is a Git LFS pointer.
    """
    try:
        with path.open("rb") as file:
            head = file.read(512)
    except OSError:
        return True
    if head.startswith((*_COMPRESSED, _LFS_POINTER)) or (head[1:4] == b"\x2a\x4d\x18" and head[0] & 0xF0 == 0x50):
        return True  # the last: a zstd skippable frame
    if len(head) < 512:
        return False
    field = head[148:156].strip(b" \x00").split(b"\x00")[0]  # Go's parseOctal ends the number at a NUL
    try:
        expected = int(field, 8)
    except ValueError:
        return False
    blank = head[:148] + b" " * 8 + head[156:]
    return expected in (sum(blank), sum(b - 256 if b > 127 else b for b in blank))


def _in(path: str, directory: str) -> bool:
    return not directory or path.startswith(f"{directory}/")


def _excluded(rules: Sequence[re.Pattern[str] | None], context: str, path: str) -> bool:
    """Whether one of the widened ``rules`` may exclude ``path``, or a directory above it, from ``context``."""
    parts = path[len(context) + 1 if context else 0 :].split("/")
    above = ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]
    return any(rule is None or rule.fullmatch(rel) for rule in rules for rel in above)


def _segment(segment: str) -> re.Pattern[str]:
    return re.compile("".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in segment))


def _ignore_rules(text: str) -> Iterator[re.Pattern[str] | None]:
    r"""The exclusions of a ``.dockerignore`` as BuildKit reads it (``moby/patternmatcher``), each widened to a
    pattern that matches at least what it matches: ``**`` as any text. None for one init cannot widen: a
    ``[`` class, a ``\`` escape, or a ``^``, which patternmatcher leaves unescaped in its regular expression
    (it escapes ``.+()|{}$``).
    """
    for written in text.removeprefix("\ufeff").split("\n"):
        line = written.strip() if not written.startswith("#") else ""
        if not line or line.startswith("!"):
            continue
        pattern = posixpath.normpath(line).lstrip("/")
        if any(char in pattern for char in "[]\\^"):
            yield None
            continue
        yield re.compile(
            "".join(
                ".*"
                if part.startswith("**")
                else "[^/]*"
                if part == "*"
                else "[^/]"
                if part == "?"
                else re.escape(part)
                for part in re.findall(r"\*\*/?|\*|\?|[^*?]+", pattern)
            )
        )


def _holds(pair: tuple[str, str], workdir: str, is_dir: Callable[[str], bool]) -> str | None:
    container, repo = pair
    workdir = posixpath.normpath(workdir)
    if container == workdir:
        return repo
    if container.startswith(f"{workdir.rstrip('/')}/"):
        suffix = container[len(workdir.rstrip("/")) + 1 :]
        if repo == suffix:
            return ""
        if repo.endswith(f"/{suffix}"):
            return repo[: -len(suffix) - 1]
        return None
    if workdir.startswith(f"{container.rstrip('/')}/"):
        inside = (
            posixpath.join(repo, workdir[len(container.rstrip("/")) + 1 :])
            if repo
            else workdir[len(container.rstrip("/")) + 1 :]
        )
        return inside if is_dir(inside) else None
    return None


def exec_words(argument: str) -> list[str]:
    """An instruction's exec form as its words, or its shell form as ``sh -c``."""
    if argument.startswith("["):
        try:
            words = json.loads(argument)
        except ValueError:
            return ["sh", "-c", argument]
        if isinstance(words, list) and all(isinstance(word, str) for word in words):
            return words
    return ["sh", "-c", argument]


def stage_command(entry: list[str] | None, cmd: list[str] | None) -> list[str] | None:
    """The one command an ``ENTRYPOINT`` and a ``CMD`` make; a shell-form ``ENTRYPOINT`` ignores ``CMD``."""
    if entry is not None and (cmd is None or entry[:2] == ["sh", "-c"]):
        return entry
    if entry is not None and cmd is not None:
        return [*entry, *cmd]
    return cmd


def dockerfile_stages(
    text: str, contexts: Sequence[str], checkout: Checkout, dockerfile: str
) -> Iterator[tuple[tuple[int, ...], list[str] | None, Image]]:
    """Each ``RUN`` (lines, words, its stage) as it comes, and each finished stage ((), None, the stage), of
    the Dockerfile at ``dockerfile``.
    """
    image = Image(contexts, checkout, dockerfile)
    built: list[Image] = []
    started = False
    for number, line in logical_lines(text):
        keyword, _, argument = line.partition(" ")
        keyword, argument = keyword.upper(), argument.strip()
        read = image.unread()
        if keyword == "FROM":
            yield (), None, image
            if started:
                built.append(image)
            started = True
            words = [word for word in argument.split() if not word.startswith("--")]
            name = words[2] if len(words) == 3 and words[1].lower() == "as" else None
            image = Image(contexts, checkout, dockerfile, name, words[0] if words else None, tuple(built))
        elif keyword == "WORKDIR":
            image.workdir = posixpath.normpath(posixpath.join(image.workdir, argument)) if "$" not in argument else "$"
        elif keyword in ("COPY", "ADD"):
            image.copy(shell_tokens(argument), add=keyword == "ADD")
        elif keyword in ("ENV", "ARG"):
            image.set_env(argument, arg=keyword == "ARG")
        elif keyword == "RUN":
            flags = re.match(r"(?:--\S+\s+)*", argument)
            words = exec_words(argument[flags.end() :] if flags else argument)
            image.run(words, bind=flags is not None and "type=bind" in flags[0])
            yield number, words, image
        elif keyword == "ENTRYPOINT":
            image.entry = (number, exec_words(argument))
        elif keyword == "CMD":
            image.cmd = (number, exec_words(argument))
        if image.unread_at is None and keyword != "FROM" and image.unread() != read:
            image.unread_at = number[0]
    yield (), None, image


def compose_image(checkout: Checkout, compose_dir: str, build: object) -> Image | None:
    """The stage a compose ``build`` makes: its ``target``, else the Dockerfile's last."""
    context, dockerfile, target = build, "Dockerfile", None
    if isinstance(build, dict):
        context, target = build.get("context", "."), build.get("target")
        dockerfile = build.get("dockerfile", "Dockerfile")
    if not isinstance(context, str) or not isinstance(dockerfile, str):
        return None
    base = repo_join(compose_dir, context)
    path = repo_join(base, dockerfile) if base is not None else None
    text = checkout.read(path) if path is not None else None
    if base is None or path is None or text is None:
        return None
    stages = [image for _, words, image in dockerfile_stages(text, (base,), checkout, path) if words is None]
    stages = stages[1:]  # the first is what comes before any FROM
    if not stages:
        return None
    if target is None:
        return stages[-1]
    return next((image for image in stages if image.name == target), None)
