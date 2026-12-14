"""The stages of a Dockerfile, as far as a run reference needs them: the repository directory each stage's
``WORKDIR`` holds through its ``COPY`` instructions, its ``ENV``, what it copies from other stages, and the
``RUN`` instructions that install a project into a venv, so that a stage running a venv another stage built
gets that project's installed root."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from typing import NamedTuple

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


class Install(NamedTuple):
    """A ``RUN`` that installs the project WORKDIR holds (``project``, None when that cannot be told) into the
    venv at ``venv`` (None when that cannot be told)."""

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
    | {"UV_LOCKED", "UV_NO_DEV", "UV_TOOL_BIN_DIR", "UV_SYSTEM_PYTHON", "UV_NO_PROGRESS", "UV_CONCURRENT_DOWNLOADS"}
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


def _under(path: str, directory: str) -> bool:
    return path == directory or path.startswith(f"{directory.rstrip('/')}/")


class Image:
    """One Dockerfile stage: its ``WORKDIR``, the directories its ``COPY`` instructions place, its ``ENV``,
    what it copies from other stages and images, and the ``RUN`` instructions that install a project."""

    def __init__(
        self,
        contexts: Sequence[str],
        files: frozenset[str],
        name: str | None = None,
        base: str | None = None,
        earlier: tuple[Image, ...] = (),
    ) -> None:
        self.files = files
        self.contexts = list(dict.fromkeys(contexts))
        self.name = name
        self.base = base  # the image or stage FROM names
        self.earlier = earlier  # the stages before it, in order
        self.workdir = "/"
        self.entry: tuple[tuple[int, ...], list[str]] | None = None
        self.cmd: tuple[tuple[int, ...], list[str]] | None = None
        self.copies: list[tuple[list[str], str, bool]] = []
        self.stage_copies: list[tuple[str, str, str]] = []  # COPY --from: (stage or image, source, destination)
        self.env: dict[str, str] = {}
        self.env_unread = False  # an ENV or ARG that may set what an install or an import reads
        self.installs: list[Install | None] = []  # None: a RUN that installs in a way init cannot read
        self.archives: list[str] = []  # where an ADD extracts a local archive

    def _is_dir(self, rel: str) -> bool:
        return rel == "" or any(path.startswith(f"{rel}/") for path in self.files)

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
        into = into or posixpath.normpath(dest) == posixpath.normpath(self.workdir)
        if add and any(source.lower().endswith(_ARCHIVES) for source in sources):
            # ADD unpacks a local archive at its destination, with contents init does not read.
            self.archives.append(posixpath.normpath(dest))
        self.copies.append((sources, posixpath.normpath(dest), into))

    def set_env(self, argument: str, *, arg: bool = False) -> None:
        try:
            words = shlex.split(argument)
        except ValueError:
            self.env_unread = True
            return
        if not arg and words and "=" not in words[0]:
            words = [f"{words[0]}={' '.join(words[1:])}"]  # the legacy form, ENV KEY value
        for word in words:
            key = word.partition("=")[0]
            if arg:
                # A build argument is in the environment of every RUN after it, with a value init cannot see.
                self.env_unread = self.env_unread or key.startswith("UV_") or key in ("PATH", "PYTHONPATH")
            else:
                self.env[key] = word.partition("=")[2]

    def run(self, words: list[str], *, bind: bool) -> None:
        commands = _simple_commands(words)
        if commands is None:
            if _names_installer(_flat(words)):
                self.installs.append(None)
            return
        for command in commands:
            env = dict(self.env)
            while command and (assigned := ASSIGNMENT.fullmatch(command[0])):
                env[assigned[1]] = assigned[2]
                command = command[1:]
            found = self._install(command, env) if _names_installer(command) else []
            self.installs.extend(None if bind else install for install in found)

    def _install(self, command: list[str], env: dict[str, str]) -> list[Install | None]:
        """What one simple command that names an installer installs: the project, nothing but packages from
        an index (``[]``), or what init cannot read (``[None]``)."""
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
        ``WORKDIR`` itself) and of packages by name; any other source or option is not read."""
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
        if any(key.startswith("UV_") and key not in _UV_ENV for key in env) or "$" in self.workdir:
            return [None]
        venv = env.get("UV_PROJECT_ENVIRONMENT", ".venv")
        editable = "--no-editable" not in flags and env.get("UV_NO_EDITABLE", "").lower() not in _TRUE
        path = None if "$" in venv else posixpath.normpath(posixpath.join(self.workdir, venv))
        return [Install(self._project(), path, editable)]

    def _project(self) -> str | None:
        """The repository directory of the project a ``RUN`` installs from ``WORKDIR``: the one ``WORKDIR``
        holds, when every repository ``COPY`` at, under or around it maps each path to the same path under
        that directory and no archive is unpacked there."""
        project, workdir, placed = self.cwd(), self.workdir, self._resolved()
        if project is None or placed is None or "$" in workdir:
            return None
        if any(_under(dest, workdir) or _under(workdir, dest) for dest in self.archives):
            return None
        for repo, at, _ in placed:
            if _under(at, workdir):
                expected = repo_join(project, at[len(workdir.rstrip("/")) + 1 :] if at != workdir else ".")
            elif _under(workdir, at):
                expected, repo = project, repo_join(repo, workdir[len(at.rstrip("/")) + 1 :])
            else:
                continue
            if repo != expected:
                return None
        return project

    def _venv_of(self, launcher: str, env: dict[str, str]) -> str | None:
        """The venv a ``pip`` or ``python`` runs from: the one its path names, else the one whose ``bin`` is
        first on ``PATH``."""
        bin_dir = posixpath.dirname(launcher) if "/" in launcher else env.get("PATH", "").split(":")[0]
        if not bin_dir or "$" in bin_dir or posixpath.basename(bin_dir) != "bin":
            return None
        return posixpath.dirname(posixpath.normpath(posixpath.join(self.workdir, bin_dir)))

    def installed(self, checkout: Checkout) -> Env | None:
        """The environment of the venv this stage copies from an earlier stage at the same path, for the
        command it runs from its ``WORKDIR``; None when it copies nothing from an earlier stage. A
        ``PYTHONPATH`` the external base image sets is not seen."""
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
        return replace(env, root=root, why=why)

    def _not_installed(self, stage: Image, venv: str) -> str | None:
        names = {str(index) for index in range(len(self.earlier))} | {s.name.lower() for s in self.earlier if s.name}
        into = [install for install in stage.installs if install is not None and install.venv == venv]
        others = [dest for name, source, dest in self.stage_copies if (source, dest) != (venv, venv)]
        placed = [at for _, at, _ in self._resolved() or ()]
        if (self.base or "").lower() in names or (stage.base or "").lower() in names:
            return "a stage it uses builds on another stage, whose files init does not follow"
        if None in stage.installs or stage.env_unread or self.env_unread:
            return "a RUN, ENV or ARG of the image installs or configures in a way init cannot read"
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
            return "an ADD unpacks an archive in its WORKDIR"
        if "$" in self.workdir or self._resolved() is None:
            return "init cannot tell what the runtime stage's WORKDIR holds"
        if any(_under(dest, self.workdir) or _under(self.workdir, dest) for dest in others):
            return "a COPY --from of something else than the venv places files in its WORKDIR"
        return None

    def _resolved(self) -> list[tuple[str, str, bool]] | None:
        """Each repository ``COPY`` source as (its repository path, where it lands, whether it is a file),
        from the first build context in which every source exists."""
        for context in self.contexts:
            placed: list[tuple[str, str, bool]] = []
            valid = True
            for sources, dest, into in self.copies:
                for source in sources:
                    repo = repo_join(context, source.removesuffix("/") or ".")
                    if repo is None:
                        valid = False
                    elif repo in self.files:
                        placed.append((repo, posixpath.join(dest, posixpath.basename(repo)) if into else dest, True))
                    elif self._is_dir(repo):
                        placed.append((repo, dest, False))  # COPY puts a directory's contents at dest
                    else:
                        valid = False
            if valid:
                return placed
        return None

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
                held = repo_join(repo, workdir[len(at.rstrip("/")) + 1 :] if workdir != at else ".")
                if held is not None and (
                    (posixpath.join(held, f"{package}.py") if held else f"{package}.py") in self.files
                    or self._is_dir(posixpath.join(held, package) if held else package)
                ):
                    return True
        return False

    def cwd(self) -> str | None:
        """The repository directory the stage's ``WORKDIR`` holds, when every ``COPY`` that places it agrees."""
        placed = self._resolved()
        if placed is None:
            return None
        pairs = [(posixpath.dirname(at), posixpath.dirname(repo)) if file else (at, repo) for repo, at, file in placed]
        found = {held for pair in pairs if (held := _holds(pair, self.workdir, self._is_dir)) is not None}
        return found.pop() if len(found) == 1 else None


def _flat(words: Sequence[str]) -> list[str]:
    return shell_tokens(words[2]) if list(words[:2]) == ["sh", "-c"] and len(words) == 3 else list(words)


def _names_installer(words: Sequence[str]) -> bool:
    """Whether ``words`` run an installer: one named first, after a wrapper or an assignment, or by
    ``python -m``."""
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
    text: str, contexts: Sequence[str], files: frozenset[str]
) -> Iterator[tuple[tuple[int, ...], list[str] | None, Image]]:
    """Each ``RUN`` (lines, words, its stage) as it comes, and each finished stage ((), None, the stage)."""
    image = Image(contexts, files)
    built: list[Image] = []
    started = False
    for number, line in logical_lines(text):
        keyword, _, argument = line.partition(" ")
        keyword, argument = keyword.upper(), argument.strip()
        if keyword == "FROM":
            yield (), None, image
            if started:
                built.append(image)
            started = True
            words = [word for word in argument.split() if not word.startswith("--")]
            name = words[2] if len(words) == 3 and words[1].lower() == "as" else None
            image = Image(contexts, files, name, words[0] if words else None, tuple(built))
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
    if base is None or text is None:
        return None
    stages = [image for _, words, image in dockerfile_stages(text, (base,), checkout.files) if words is None]
    stages = stages[1:]  # the first is what comes before any FROM
    if not stages:
        return None
    if target is None:
        return stages[-1]
    return next((image for image in stages if image.name == target), None)
