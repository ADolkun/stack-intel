"""The commands a code span or a shell line runs: ``package.json`` scripts
through npm, pnpm, yarn, bun or ``node --run``, files run by ``node``, ``bun``
or ``uv run``, ``[project.scripts]`` entries through ``uv run``, make targets
and mise tasks.

Each runner's arguments are read the way that runner reads them (from its
sources and documentation: npm 11, pnpm 10-12, yarn 1 and 4, bun 1.4.5,
node 24 and 26, uv 0.13, GNU make 4.4, mise 2026.x) into ``CommandMention``s, one
per script, file, target or task. A form that runs nothing the repository defines
(``npm ci``, a bare ``make``) gives no mention. A form whose outcome the
definition files cannot settle carries the reason, so it ends ``not_checked``
and never ``missing``. ``doc_resolvers.CommandResolver`` resolves the mentions.

The line is split into commands at ``&&``, ``||``, ``;``, ``|``, ``&`` and the
parentheses of a subshell. A ``cd <dir>`` or an ``export`` applies to the commands
after it until the subshell it is in closes; any other directory change (``cd`` in an
``if`` or a loop, ``builtin cd``, ``eval``) leaves them where the reader cannot tell. A
fence is read as a whole (``fence_command_mentions``): continued lines are joined,
heredoc bodies are skipped, a fence with prompts is read only on its prompt lines, and
a ``cd`` or an ``export`` on one line leaves every later line unprovable for what it
changes.

Whatever the reader cannot place is unprovable rather than modeled: a directory
it cannot name, an option it does not know, a variable the command sets.
"""

from __future__ import annotations

import bisect
import posixpath
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from typing import Literal, get_args

from stack_intel.cargo_manifest import is_cargo_file
from stack_intel.code_paths import bytes_digest
from stack_intel.doc_rules import is_placeholder_path
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.go_modules import is_go_file
from stack_intel.just_recipes import is_just_file
from stack_intel.make_targets import MAKEFILE_NAMES
from stack_intel.mise_tasks import config_file
from stack_intel.task_tasks import is_task_file, is_taskfile_name

PACKAGE_MANIFEST = "package.json"

Runner = Literal["npm", "pnpm", "yarn", "bun", "bunx", "node", "uv", "make", "mise", "cargo", "go", "just", "task"]
# What a mention names: a script, target or task (``script``), a file a runtime runs, a cargo
# bin, example, ``cargo run`` package, other ``-p`` package or subcommand (an alias or an
# external ``cargo-X``), or a go package path or tool.
MentionKind = Literal["script", "file", "bin", "example", "package", "dependency", "subcommand", "path", "tool"]
PACKAGE_RUNNERS: tuple[Runner, ...] = ("npm", "pnpm", "yarn", "bun")

# How a mention resolves: `check` is ok or missing; `unproven` is ok when the
# name is defined, else not_checked; `unchecked` is not_checked without a
# lookup; `skipped` (a placeholder or a wildcard) is never looked up.
Verdict = Literal["check", "unproven", "unchecked", "skipped"]


@dataclass(frozen=True)
class CommandMention:
    """One script, target or task a command runs.

    ``text``: the command as written, from the runner to the end of the command.
    ``directory``: the repository-relative directory a ``cd``, ``--prefix``,
    ``-C``, ``--dir``, ``--cwd`` or ``--cd`` names (``""`` for the repository
    root), None when it names none or the name is not a repository path (``..``,
    ``~/x``, ``$APP``). ``overrides``: the variables a make command line sets.
    ``environments``: the mise environments the command selects (``-E`` or
    ``MISE_ENV``). ``kind``: ``file`` when ``name`` is a file the runner runs
    (``node app``, ``bun ./x``, ``uv run x.py``), without a directory part:
    a path with one is the path check's; the cargo and go kinds are
    ``MentionKind``'s. ``selection``: the ``--filter`` patterns of a bun run,
    and ``workspaces`` its ``--workspaces`` flag. ``args``: the words after a
    cargo subcommand, which an alias's expansion runs with, or the words before
    a just recipe word. ``followed``: more just recipe words come after it.
    ``carried``: the directories an earlier shell fence of the doc may have left
    the reader in (``UNKNOWN_DIR`` for one the check cannot follow), where a
    command of a later fence may run instead.
    ``prose_span``: the code span, when it is ``just`` or ``task`` and plain lower-case words only
    (`just works`, `just in time`), which English reads too: it is a command only while its first
    word may be a recipe or task.
    ``bun_built_in``: ``bun lint`` and ``bun compile``, which run a package.json script first and, from Bun 1.5,
    a built-in command when there is none (``optional``); ``bun --no-script`` of either runs the built-in
    from Bun 1.5 on and is the bare command before (``forced``).
    """

    runner: Runner
    name: str
    directory: str | None
    text: str
    verdict: Verdict = "check"
    reason: str | None = None
    overrides: frozenset[str] = field(default=frozenset())
    environments: frozenset[str] = field(default=frozenset())
    kind: MentionKind = "script"
    selection: tuple[str, ...] = ()
    workspaces: bool = False
    args: tuple[str, ...] = ()
    followed: bool = False
    carried: tuple[str, ...] = ()
    prose_span: str | None = None
    bun_built_in: Literal["optional", "forced"] | None = None

    def carried_directories(self) -> tuple[str, ...]:
        """The directories it may run in instead: ``directory`` from each of ``carried``."""
        return tuple(dict.fromkeys(_join_dir(place, self.directory or ".") for place in self.carried))


_QUOTES = "\"'"
_PROMPTS = frozenset({"$", "%"})
# Words that run the command after them (with their own options).
_WRAPPERS = frozenset({"sudo", "time", "exec", "command", "nohup", "env", "nice"})
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT_RE = re.compile(r"\d*(?:>\||&>>?|>>?&?|<<<|<<-?|<>|<&?)")
_PLACEHOLDER_WORD_RE = re.compile(r"<[^<>\s]+>")
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# `$` and `%` only: a `#` line in a doc is far more often a comment than a root prompt.
_PROMPT_RE = re.compile(r"^\s*[$%]\s+")
# `name(` after `just` or `task`: a call in code, not a command line.
_CALL_RE = re.compile(r"[\w)]\(")
# Environment variables that change which makefile or config is read.
_MAKE_ENVIRONMENT = frozenset({"MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKEFILES", "MAKEFILE_LIST"})

# A `cd` to a path that is not a repository path: later relative `cd`s stay unknown.
_LOST = "\0"

_COMPOUND_OPENERS = frozenset({"if", "for", "while", "until", "case", "select"})
_COMPOUND_CLOSERS = frozenset({"fi", "done", "esac"})
_COMPOUND_PREFIXES = frozenset({"then", "do", "else", "elif", "!"})
_DIRECTORY_COMMANDS = frozenset({"cd", "pushd", "popd", "eval"})


def _unquote(token: str) -> str:
    """``token`` as the shell passes it on: quotes removed wherever they sit
    (``te"st"`` is ``test``), and backslash escapes resolved.
    """
    out: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(token):
        char = token[index]
        escaped = token[index + 1 : index + 2]
        if quote == "'":
            if char == "'":
                quote = None
            else:
                out.append(char)
        elif char == quote:
            quote = None
        elif char == "\\" and escaped and (quote is None or escaped in '"\\$`'):
            out.append(escaped)
            index += 1
        elif quote is None and char in _QUOTES:
            quote = char
        else:
            out.append(char)
        index += 1
    return "".join(out)


def continues(line: str) -> bool:
    r"""The line ends in an unescaped backslash, an odd run of them, that no
    comment holds: in `make lint # build \` the backslash is part of the comment.
    """
    if (len(line) - len(line.rstrip("\\"))) % 2 == 0:
        return False
    last = [*_scan(line)][-1:]
    return bool(last) and not isinstance(last[0], str) and last[0][2] == len(line)


def _end_of_input(line: str) -> str:
    """A backslash that ends the input continues nothing, and bash drops it."""
    return line[:-1] if continues(line) else line


def _repo_dir(raw: str) -> str | None:
    """A repository-relative directory, None for one outside the repository or not literal."""
    path = posixpath.normpath(raw)
    if path.startswith(("/", "~", "..")) or is_placeholder_path(path) or any(ch in path for ch in "\"'`$%*?["):
        return None
    return "" if path == "." else path


def _join_dir(cwd: str | None, raw: str, *, climb: bool = False) -> str:
    """The directory ``raw`` names from ``cwd`` (None: wherever the reader is). With ``climb``, a
    ``..`` climbs from a known ``cwd`` (``cd web && cd ..``), never above the repository root: only
    for where a fence ends, since a ``..`` the shell resolves physically (``make -C ..``) or a ``cd
    ..`` that may not run (``cd web || cd ..``) is not back at the start.
    """
    parts = posixpath.normpath(raw).split("/")
    ups = sum(1 for _ in takewhile(lambda part: part == "..", parts))
    if climb and ups and cwd and cwd != _LOST:
        base = cwd.split("/")
        if ups > len(base):
            return _LOST
        cwd, raw = "/".join(base[:-ups]), "/".join(parts[ups:]) or "."
    inner = _repo_dir(raw)
    if inner is None or cwd == _LOST:
        return _LOST
    if not cwd:
        return inner
    joined = posixpath.normpath(posixpath.join(cwd, inner)) if inner else cwd
    return _LOST if joined.startswith("..") else joined


def _final_dir(directory: str | None) -> str | None:
    return None if directory == _LOST else directory


@dataclass
class _Command:
    """One command of a line: its words, where each starts and ends, and where it runs."""

    words: list[str]
    spans: list[tuple[int, int]]
    line: str
    cwd: str | None

    def text_from(self, index: int) -> str:
        return self.line[self.spans[index][0] : self.spans[-1][1]]


def _separator_at(line: str, index: int) -> str | None:
    char = line[index]
    pair = line[index : index + 2]
    if pair in ("&&", "||", "|&"):
        return pair
    if char == "|" and line[index - 1 : index] == ">":
        return None
    if char in ";|()`":
        return char
    if char == "&" and line[index - 1 : index] not in ("<", ">") and line[index + 1 : index + 2] != ">":
        return char
    return None


def _scan(line: str) -> Iterator[tuple[str, int, int] | str]:
    """The words of ``line`` as ``(word, start, end)`` and its separators as
    strings. Quotes, ``$(...)`` and a backslash keep spaces and separators inside one word;
    an unquoted ``#`` that starts a word ends the line.
    """
    index = 0
    start: int | None = None
    quote: str | None = None
    while index < len(line):
        char = line[index]
        if quote is not None:
            if quote == '"' and char == "\\" and line[index + 1 : index + 2] in ('"', "\\", "$", "`"):
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "$" and line[index + 1 : index + 2] in ("(", "{"):
            start = index if start is None else start
            index = _closing(line, index + 1) + 1
            continue
        if char == "\\" and index + 1 < len(line):
            start = index if start is None else start
            index += 2
            continue
        separator = _separator_at(line, index)
        if char.isspace() or separator is not None:
            if start is not None:
                yield line[start:index], start, index
                start = None
            if separator is not None:
                yield separator
                index += len(separator)
            else:
                index += 1
            continue
        if char == "#" and start is None and line[index - 1 : index] != "`":
            return
        if start is None:
            start = index
        if char in _QUOTES:
            quote = char
        index += 1
    if start is not None:
        yield line[start:], start, len(line)


def _closing(line: str, index: int) -> int:
    """The index of the bracket closing the one at ``index``, or the line's last index."""
    opener = line[index]
    closer = ")" if opener == "(" else "}"
    depth = 0
    for position in range(index, len(line)):
        if line[position] == opener:
            depth += 1
        elif line[position] == closer:
            depth -= 1
            if depth == 0:
                return position
    return len(line) - 1


@dataclass
class _LineState:
    """What a line's commands change for the commands after them: the
    directory (None: the reader's own; ``_commands`` leaves the line's last
    one there), the variables exported (with their
    values, None when not set on the line), whether the line changed
    directory at all, and how many ``if``, ``for``, ``while``, ``until``, ``case`` or ``select``
    commands are open, where a ``cd`` may or may not run.
    """

    cwd: str | None = None
    env: dict[str, str | None] = field(default_factory=dict)
    moved: bool = False
    compound: int = 0
    climb: bool = False


_OUTPUT_REDIRECT_RE = re.compile(r"\d*(?:&>>?|>\||>>?)")
# Downloaders: the short and the long option that name the file written.
_DOWNLOADERS = {"curl": ("o", "--output"), "wget": ("O", "--output-document")}
_WRITERS = frozenset({"touch", "tee", "mkdir"})
_COPIERS = frozenset({"cp", "mv", "ln", "install", "rsync"})
# Commands that change files they name in place (`sed -i`, `perl -pi`, `truncate`): only a
# definition file among their words counts, since the rest are scripts, sizes or other files.
_EDITORS = frozenset({"sed", "perl", "truncate"})
# Commands that write files their line does not name.
_BUILDERS = frozenset(
    {"make", "gmake", "tsc", "esbuild", "webpack", "rollup", "tsup", "swc", "babel", "parcel"}
    | {"gcc", "cc", "g++", "clang", "cmake", "ninja", "tar", "unzip"}
)
_PRODUCER_WORD_RE = re.compile(
    r"(?:build|compile|generate|gen|codegen|bundle|scaffold|create|init|new|setup|clone|startproject|startapp)(?:[-:_].*)?"
)
# go commands that write only a binary or test output, which no later command runs as a source:
# their `build` word is no producer.
_COMPILE_ONLY = {"go": frozenset({"build", "test", "vet"})}


def subcommand(head: str, args: Sequence[str]) -> str | None:
    """The subcommand of a cargo or go command: its first word after go's ``-C dir``, cargo's
    ``+toolchain`` and the options.
    """
    index = 0
    while index < len(args):
        word = args[index]
        if head == "go" and word in ("-C", "--C"):
            index += 2
            continue
        if word.startswith("-") or (head == "cargo" and word.startswith("+")):
            index += 1
            continue
        return word
    return None


# The runners whose definition files the tracked program a doc runs may write, from the path as
# the doc writes it and the doc's directory (``LocalPrograms.runners``).
ProgramWrites = Callable[[str], frozenset[Runner]]
ALL_RUNNERS: frozenset[Runner] = frozenset(get_args(Runner))
# Generators that write the make files of the directory they run in and below it, from templates
# whose names do not say so (autoconf's `configure` and `config.status`, Qt's `qmake`).
_CONFIGURERS = frozenset({"configure", "config.status", "qmake"})


def _head_index(words: Sequence[str]) -> int | None:
    """The index of the word a command runs, past assignments, wrappers and the keywords that open
    or continue a compound command; None when the command is only those.
    """
    index = 0
    while index < len(words) and (
        _ASSIGNMENT_RE.match(words[index])
        or words[index] in _WRAPPERS
        or words[index] in _COMPOUND_PREFIXES
        or words[index] in ("{", "if", "while", "until")
    ):
        index += 1
    return index if index < len(words) else None


def _configures(head: str, args: Sequence[str]) -> bool:
    return posixpath.basename(_local_program(head, args) or head) in _CONFIGURERS


def _written_as_code(line: str) -> bool:
    """A line written as code, a call (``f(x)``) or an assignment (``x = y``), not a command."""
    words = [item[0] for item in _scan(line) if not isinstance(item, str)]
    return _CALL_RE.search(line) is not None or words[1:2] in (["="], [":="], ["+="], ["=="])


class Creations:
    """What the commands read so far may have made: the paths they write to by
    name, and whether one of them scaffolds, builds or extracts files it does not
    name (``npm init``, ``bun create``, ``npm run build``, ``make``), and whether
    one makes a cargo package (``cargo new``, ``cargo init``, ``cargo generate``).
    A file, go package, or cargo target or package the doc could have made
    before running it is not certain to be missing.

    So is a script, target, task or recipe after a command of a shell fence that
    may write the file defining it (a code span is weak evidence the reader ran
    it, and a line written as code, ``f(x)`` or ``x = y``, is no command): one
    naming the file (``cp``, ``sed -i``, a redirect, ``npm pkg set``, ``just
    --init``), a tree copied where the command runs, a generator that writes a
    Makefile in place (``perl Makefile.PL``, ``cmake .``), a git command that
    brings in other content, a configure-style generator run there (``./configure``, ``qmake``),
    or a tracked program the program rules make a writer (``programs``). A one-word span naming such
    a program (Run `./bootstrap.sh` first.) counts too, up to the end of its section
    (``add_program_span``).
    """

    def __init__(self, programs: ProgramWrites | None = None) -> None:
        self._paths: set[str] = set()
        self._anything = False
        self.cargo_packages = False
        self._programs = programs
        self._defined: set[Runner] = set()
        self._any_definitions = False
        # Directories files were written into without names, with the runner whose files they may
        # be (None: any runner's).
        self._trees: set[tuple[str, Runner | None]] = set()
        # The runners a program named in a span may write files of, until the line its section ends
        # (None: the doc's end).
        self._spans: list[tuple[int | None, frozenset[Runner]]] = []
        self._in_command = False

    def makes_definitions(self, runner: Runner, directory: str | None = None) -> bool:
        """An earlier command may have written a file that defines what ``runner`` runs from
        ``directory`` (None: the reader's own). A justfile or Taskfile also counts wherever the doc
        names it as written, prose too (``Create a `justfile` ``): a just or task name is never
        ``missing``, so nothing is lost there.
        """
        if self._any_definitions or runner in self._defined:
            return True
        if any(runner in runners for _, runners in self._spans):
            return True
        where = directory or ""
        if any(
            (only is None or only == runner) and (tree in ("", where) or where.startswith(tree + "/"))
            for tree, only in self._trees
        ):
            return True
        named = {"just": is_just_file, "task": is_taskfile_name}.get(runner)
        return named is not None and any(named(posixpath.basename(path)) for path in self._paths)

    def covers(self, name: str) -> bool:
        return self._anything or any(
            name in (part, posixpath.splitext(part)[0]) for path in self._paths for part in path.split("/")
        )

    def add(self, line: str, *, command: bool = True) -> None:
        """Read ``line``; ``command``: the doc runs it as a command, so what it writes counts for
        the definition files too, unless it is written as code (a call, an assignment).
        """
        self._in_command = command and not _written_as_code(line)
        words: list[str] = []
        redirected = False
        for item in [*_scan(line), ";"]:
            if isinstance(item, str):
                self._command(words)
                words = []
                redirected = False
                continue
            word = item[0]
            if redirected:
                self._write(_unquote(word).removeprefix("./"))
                redirected = False
                continue
            redirect = _OUTPUT_REDIRECT_RE.match(word)
            if redirect is None:
                words.append(_unquote(word))
                continue
            target = word[redirect.end() :]
            if not target:
                redirected = True
            elif not target.startswith("&"):
                self._write(_unquote(target).removeprefix("./"))
        self._in_command = False

    def add_path(self, path: str) -> None:
        self._write(path.removeprefix("./"))

    def add_program_span(self, program: str, until: int | None) -> None:
        """A one-word span naming a program (``./bootstrap.sh``): a writer, by the program rules, for
        the mentions read before line ``until``. Only a shell script's name counts, since a span
        naming a doc or a source file (``docs/build.md``) is a path, not a step to run.
        """
        if (
            self._programs is not None
            and _local_program(program, ()) is not None
            and posixpath.splitext(program)[1] in _SCRIPT_SUFFIXES
        ):
            runners = self._programs(program)
            if runners:
                self._spans.append((until, runners))

    def reach(self, line: int) -> None:
        """The doc is read up to ``line``: span writers whose section ended before it no longer count."""
        self._spans = [(until, runners) for until, runners in self._spans if until is None or line < until]

    def ran(self, words: Sequence[str], cwd: str | None) -> None:
        """A command the doc runs, in ``cwd`` (as ``_Command.cwd``): a configure-style generator
        writes the make files there and below.
        """
        index = _head_index(words)
        if index is None:
            return
        args = [_unquote(word) for word in words[index + 1 :]]
        if _configures(_unquote(words[index]), args):
            if cwd == _LOST:
                self._defined.add("make")
            else:
                self._trees.add((cwd or "", "make"))

    def _write(self, path: str) -> None:
        self._paths.add(path)
        if self._in_command:
            self._defined.update(_definition_runners(path))

    def _command(self, words: list[str]) -> None:
        index = _head_index(words)
        if index is None:
            return
        head, args = words[index], words[index + 1 :]
        operands = [arg for arg in args if not arg.startswith("-")]
        if head in _WRITERS:
            for operand in operands:
                self._write(operand)
        elif head in _COPIERS:
            self._copy(head, args, operands)
        elif head in _DOWNLOADERS:
            self._download(*_DOWNLOADERS[head], args, operands)
        if self._in_command:
            self._definitions(head, args, operands)
        if head == "cargo" and operands[:1] in (["new"], ["init"], ["generate"]):
            self.cargo_packages = True
        if subcommand(head, args) in _COMPILE_ONLY.get(head, ()):
            return
        if head in _BUILDERS or any(_PRODUCER_WORD_RE.fullmatch(word) for word in words[index:]):
            self._anything = True

    def _definitions(self, head: str, args: list[str], operands: list[str]) -> None:
        """What a command the doc runs may write of the definition files without the plain
        ``>``, ``tee``, copy or download that names them.
        """
        if head == "dd":
            for arg in args:
                if arg.startswith("of="):
                    self._write(arg.removeprefix("of="))
        elif head in _EDITORS and (head == "truncate" or any(_in_place(arg) for arg in args)):
            for operand in operands:
                if _definition_runners(operand):
                    self._write(operand)
        elif head == "patch" or (head == "git" and _git_brings_content(args)):
            self._any_definitions = True
        elif (head == "just" and "--init" in args) or (head == "task" and {"--init", "-i"} & set(args)):
            self._defined.add(head)
        elif head in PACKAGE_RUNNERS and (operands[:2] == ["pkg", "set"] or operands[:1] == ["set-script"]):
            self._defined.update(_definition_runners(PACKAGE_MANIFEST))
        elif (head == "perl" and any(posixpath.basename(op) == "Makefile.PL" for op in operands)) or (
            head == "cmake" and _cmake_generates_here(args)
        ):
            self._defined.add("make")
        program = _local_program(head, args)
        if program is not None and self._programs is not None:
            self._defined.update(self._programs(program))

    def _copy(self, head: str, args: list[str], operands: list[str]) -> None:
        """A copy or link lands at its last operand, or inside it when that is a directory (``cp
        ../x/Makefile .``); ``ln`` with one operand makes a link of the same name here. A tree
        (``rsync``, ``cp -r``, a source ending in ``/``) or a wildcard brings files it does not name.
        """
        sources = operands[:-1] if len(operands) >= 2 else operands
        recursive = head == "rsync" or any(
            arg.startswith("--recursive") or (not arg.startswith("--") and set(arg[1:]) & set("rRa"))
            for arg in args
            if arg.startswith("-")
        )
        tree = recursive or any(source.endswith("/") or any(ch in source for ch in "*?[") for source in sources)
        if self._in_command and tree and len(operands) >= 2:
            target = posixpath.normpath(operands[-1])
            self._trees.add(("" if target == "." else target, None))
        if len(operands) >= 2:
            *sources, target = operands
            self._write(target)
            for source in sources:
                self._write(posixpath.join(target, posixpath.basename(source.rstrip("/"))))
        elif head == "ln" and operands:
            self._write(posixpath.basename(operands[0].rstrip("/")))

    def _download(self, short: str, long: str, args: list[str], operands: list[str]) -> None:
        """A download goes to the name the output option gives, else to the last
        part of its URL.
        """
        for index, arg in enumerate(args):
            following = args[index + 1 : index + 2]
            if arg.startswith("--"):
                option, _, value = arg.partition("=")
                if option == long:
                    self.add_path(value or "".join(following))
            elif arg.startswith("-"):
                flags = arg[1:]
                if flags.endswith(short):
                    self.add_path("".join(following))
                elif short in flags:
                    self.add_path(flags.partition(short)[2])
        for operand in operands:
            if "://" in operand:
                self.add_path(posixpath.basename(operand.partition("?")[0].rstrip("/")))


def written_words(line: str) -> frozenset[int]:
    """Where in ``line`` each word a command writes to by name starts: the target of an output
    redirect written as its own word, and each operand of ``tee``. Such a file need not exist
    before the line runs.
    """
    written: set[int] = set()
    words: list[tuple[str, int]] = []
    redirected = False
    for item in [*_scan(line), ";"]:
        if isinstance(item, str):
            index = _head_index([word for word, _ in words])
            if index is not None and words[index][0] == "tee":
                written.update(start for word, start in words[index + 1 :] if not word.startswith("-"))
            words = []
            redirected = False
            continue
        word, start, _ = item
        if redirected:
            written.add(start)
            redirected = False
        elif (redirect := _OUTPUT_REDIRECT_RE.match(word)) is None:
            words.append((_unquote(word), start))
        elif redirect.end() == len(word):
            redirected = True
    return frozenset(written)


def _definition_runners(path: str) -> tuple[Runner, ...]:
    """The runners whose scripts, targets or tasks the file at ``path`` may define."""
    path = path.rstrip("/")
    name = posixpath.basename(path)
    if name == PACKAGE_MANIFEST:
        return (*PACKAGE_RUNNERS, "node")
    if name == "pyproject.toml":
        return ("uv",)
    if name in MAKEFILE_NAMES:
        return ("make",)
    if is_cargo_file(path):
        return ("cargo",)
    if is_go_file(path):
        return ("go",)
    if is_just_file(path):
        return ("just",)
    if is_task_file(path):
        return ("task",)
    return ("mise",) if "mise" in path and config_file(path) is not None else ()


def _in_place(arg: str) -> bool:
    """A ``sed`` or ``perl`` option that edits its files in place (``-i``, ``-i.bak``, ``-pi``)."""
    return arg.startswith("--in-place") or (arg.startswith("-") and not arg.startswith("--") and "i" in arg)


# cmake options that take the next word as their value when it is not attached (`-G Ninja`).
_CMAKE_VALUED = frozenset(
    {"-S", "-B", "-G", "-T", "-A", "-C", "-D", "-U", "--preset", "--toolchain", "--install-prefix"}
)


def _cmake_generates_here(args: Sequence[str]) -> bool:
    """``cmake`` configures with the directory it runs in as both its source and build directory
    (``cmake .``, ``cmake -S . -B .``), so it writes a Makefile there. Any other mode (``--build``,
    ``-P``, ``-E``, ``--system-information``) or a long option it does not know is not one.
    """
    source: str | None = None
    build = "."
    index = 0
    while index < len(args):
        arg = args[index]
        flag = arg[:2]
        if arg in _CMAKE_VALUED or (flag in _CMAKE_VALUED and len(arg) > 2 and not arg.startswith("--")):
            value = arg[2:] if arg not in _CMAKE_VALUED else "".join(args[index + 1 : index + 2])
            index += 1 if arg not in _CMAKE_VALUED else 2
            if flag == "-S":
                source = value
            elif flag == "-B":
                build = value
                # With a build directory given, the source directory defaults to the current one.
                source = "." if source is None else source
            continue
        if arg.startswith("-"):
            if not arg.startswith(("-W", "--log-", "--fresh")):
                return False
        elif source is None:
            source = arg
        index += 1
    return source is not None and posixpath.normpath(source) == "." and posixpath.normpath(build) == "."


def _git_brings_content(args: Sequence[str]) -> bool:
    """A git command that may put content other than the checked-out version in the work tree: a
    branch switch, a patch or commit applied, a pull, merge or rebase, ``stash pop`` or ``apply``,
    ``reset --hard`` to another commit and ``restore --source``. A return to the checked-out
    version (``git stash``, ``git restore X``, ``git checkout -- X``, ``git reset --hard``) is not.
    """
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in ("-C", "-c") else 1
    if index >= len(args):
        return False
    name, rest = args[index], list(args[index + 1 :])
    before = rest[: rest.index("--")] if "--" in rest else rest
    operands = [arg for arg in before if not arg.startswith("-") or arg == "-"]
    flags = set(before)
    if name in ("checkout", "switch"):
        if {"-b", "-B", "-c", "-C", "--create", "--force-create", "--orphan"} & flags:
            return len(operands) > 1
        return bool(operands)
    if name in ("pull", "merge", "rebase", "am", "cherry-pick", "revert"):
        return not {"--abort", "--quit", "--skip", "--show-current-patch"} & flags
    if name == "apply":
        return not {"--check", "--stat", "--numstat", "--summary"} & flags
    if name == "stash":
        return operands[:1] in (["pop"], ["apply"])
    if name == "reset":
        return bool({"--hard", "--merge", "--keep"} & flags) and any(op not in ("HEAD", "@") for op in operands)
    if name == "restore":
        return any(arg in ("-s", "--source") or arg.startswith(("--source=", "-s")) for arg in before)
    return False


# Interpreters that run a script given as their first operand.
_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "source", "."})


def _local_program(head: str, args: Sequence[str]) -> str | None:
    """The path of the program a command runs when it may be one of the repository: a head with a
    ``/`` (``./setup.sh``, ``bin/setup``, ``../x``) or a script an interpreter is given (``sh
    setup.sh``, ``source scripts/env``). None for a script read from stdin, ``-c`` code, or a
    path under ``~``, ``/`` or a variable (``curl … | sh``, ``source ~/.bashrc``).
    """
    if "/" in head:
        program: str | None = head
    elif head in _INTERPRETERS and "-c" not in args:
        program = next((arg for arg in args if not arg.startswith(("-", "+"))), None)
    else:
        return None
    if program is None or program.startswith(("/", "~", "$", "<")):
        return None
    return program


# What a program's text may be read as: a path, a file name or a word.
_PROGRAM_WORD_RE = re.compile(r"[\w.@+-][\w./@+-]*")
_SCRIPT_SUFFIXES = frozenset({"", ".sh", ".bash", ".zsh", ".ksh"})
# How deep and how many local scripts one program's reading follows.
_PROGRAM_DEPTH = 4
_PROGRAM_FILES = 64


_EXPANSION_CHARS = "$`*?["
_GLOB_CHARS = "*?["
_TREE_COPIERS = frozenset({"cp", "mv", "rsync", "ln", "install", "ditto"})
_TARS = frozenset({"tar", "bsdtar"})
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def _last_part(path: str) -> str:
    """What follows the last ``/`` of ``path`` outside a ``$(…)``, ``${…}`` or backticks, after
    trailing slashes: the name a write lands at, or the directory it lands in.
    """
    path = path.rstrip("/")
    depth = 0
    cut = 0
    ticked = False
    for index, char in enumerate(path):
        if char == "`":
            ticked = not ticked
        elif char in "({" and path[index - 1 : index] == "$":
            depth += 1
        elif char in ")}" and depth:
            depth -= 1
        elif char == "/" and not depth and not ticked:
            cut = index + 1
    return path[cut:]


def _expands(part: str) -> bool:
    return any(char in part for char in _EXPANSION_CHARS)


_SUBSTITUTION_RE = re.compile(r"\$(?:\{[^}]*\}|\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])|`[^`]*`")


def _glued_expansion(target: str) -> bool:
    """The file name a redirect or ``tee`` writes to has an expansion glued to literal text (``${f}file``,
    ``"$(echo Make)file"``, ``Make*``), so it may spell a definition file; a bare variable (``"$tmp"``)
    names the temporary or log file it holds.
    """
    part = _last_part(target)
    if not _expands(part):
        return False
    literal = _SUBSTITUTION_RE.sub("", part).replace('"', "").replace("'", "")
    return any(char not in _GLOB_CHARS for char in literal)


def _lands_here(destination: str) -> bool:
    """A write into ``destination`` may land in the directory the program runs in, or one it climbed
    to: its last part is ``.``, ``..`` or an expansion. ``build/`` or ``/usr/local/bin`` is another
    named directory.
    """
    last = _last_part(destination)
    return last in ("", ".", "..") or _expands(last)


def _option(args: Sequence[str], short: str, long: str | None = None) -> str | None:
    """The value of a ``-X value``, ``-Xvalue``, ``--long value`` or ``--long=value`` option."""
    for index, arg in enumerate(args):
        following = "".join(args[index + 1 : index + 2])
        if arg == short or (long is not None and arg == long):
            return following
        if long is not None and arg.startswith(long + "="):
            return arg[len(long) + 1 :]
        if arg.startswith(short) and len(arg) > len(short) and not arg.startswith("--"):
            return arg[len(short) :]
    return None


def _extracts_here(head: str, args: Sequence[str]) -> bool:
    """An archive extraction (``tar x``, ``unzip``, ``bsdtar -x``, ``cpio -i``, ``7z x``) whose
    files may land where the program runs: no output directory, or one ``_lands_here`` accepts.
    """
    clusters = [arg[1:] for arg in args if arg.startswith("-") and not arg.startswith("--")]
    if head in _TARS:
        old_style = head == "tar" and bool(args) and not args[0].startswith("-") and "x" in args[0]
        if not (old_style or any("x" in cluster for cluster in clusters) or {"--extract", "--get"} & set(args)):
            return False
        into = _option(args, "-C", "--directory")
    elif head == "unzip":
        into = _option(args, "-d")
    elif head == "cpio":
        if not (any("i" in cluster for cluster in clusters) or "--extract" in args):
            return False
        into = _option(args, "-D", "--directory")
    elif head == "7z":
        if [arg for arg in args if not arg.startswith("-")][:1] != ["x"]:
            return False
        into = _option(args, "-o")
    else:
        return False
    return into is None or _lands_here(into)


def _copies_tree_here(head: str, args: Sequence[str]) -> bool:
    """A copy, move or link that brings files it does not name (a glob, a source ending in ``/.``,
    a recursive copy) into a directory ``_lands_here`` accepts.
    """
    operands = [arg for arg in args if not arg.startswith("-")]
    if not operands:
        return False
    sources, destination = (operands[:-1], operands[-1]) if len(operands) >= 2 else (operands, ".")
    recursive = head == "ditto" or any(
        arg in ("--recursive", "--archive") or (not arg.startswith("--") and set(arg[1:]) & set("rRa"))
        for arg in args
        if arg.startswith("-")
    )
    unnamed = recursive or any(
        any(char in source for char in _GLOB_CHARS) or source.rstrip("/").endswith("/.") for source in sources
    )
    return unnamed and _lands_here(destination)


def _script_writes(text: str) -> frozenset[Runner]:
    """The runners whose definition files a shell script's commands may write without naming them:
    every runner's for a write that may land where it runs (``_extracts_here``,
    ``_copies_tree_here``, a redirect or ``tee`` to a ``_glued_expansion``, ``find -exec``,
    ``xargs``, ``eval``), make's for a configure-style generator.
    """
    out: set[Runner] = set()
    for _, line, _ in _joined(text.splitlines()):
        words: list[str] = []
        redirected = False
        for item in [*_scan(line), ";"]:
            if isinstance(item, str):
                out |= _command_writes(words)
                if out >= ALL_RUNNERS:
                    return ALL_RUNNERS
                words = []
                redirected = False
                continue
            word = item[0]
            if redirected:
                if _glued_expansion(word):
                    return ALL_RUNNERS
                redirected = False
                continue
            redirect = _OUTPUT_REDIRECT_RE.match(word)
            if redirect is None:
                words.append(word)
                continue
            target = word[redirect.end() :]
            if not target:
                redirected = True
            elif not target.startswith("&") and _glued_expansion(target):
                return ALL_RUNNERS
    return frozenset(out)


def _command_writes(words: Sequence[str]) -> frozenset[Runner]:
    index = _head_index(words)
    if index is None:
        return frozenset()
    head, args = _unquote(words[index]), [_unquote(word) for word in words[index + 1 :]]
    if _configures(head, args):
        return frozenset({"make"})
    if (
        head in ("eval", "xargs")
        or (head == "find" and _FIND_RUNS & set(args))
        or (head == "tee" and any(_glued_expansion(word) for word in words[index + 1 :] if not word.startswith("-")))
        or _extracts_here(head, args)
        or (head in _TREE_COPIERS and _copies_tree_here(head, args))
    ):
        return ALL_RUNNERS
    return frozenset()


@dataclass(frozen=True)
class ProgramText:
    """What ``LocalPrograms`` reads of one program's text, a function of the text alone: the runners
    its commands and the definition files it names may write (``runners``), and the words that may
    name another script to follow (``scripts``), in order.
    """

    runners: frozenset[Runner]
    scripts: tuple[str, ...]


# Kept under the digest of the text's UTF-8 bytes; the store's key holds the package's code digest
# and the Python version, the only other inputs.
PROGRAM_TEXT = Fact("doc_commands.program_text", ProgramText)


def program_text(text: str, store: FactStore = NO_STORE) -> ProgramText:
    if store is NO_STORE:
        return _program_text(text)
    digest = bytes_digest(text.encode("utf-8", "surrogatepass"))
    stored = PROGRAM_TEXT.load(store, digest)
    if stored is not None:
        return stored
    found = _program_text(text)
    PROGRAM_TEXT.save(store, digest, found)
    return found


def _program_text(text: str) -> ProgramText:
    runners = set(_script_writes(text))
    scripts: list[str] = []
    for word in dict.fromkeys(_PROGRAM_WORD_RE.findall(text)):
        runners.update(_definition_runners(word))
        if posixpath.splitext(word)[1] in _SCRIPT_SUFFIXES and ("/" in word or "." in word):
            scripts.append(word)
    return ProgramText(frozenset(runners), tuple(scripts))


class LocalPrograms:
    """Which runners' definition files a tracked program of the repository may write: those whose
    file its text names (``Makefile``, ``package.json``), every runner's when its commands write
    files without naming them (``_script_writes``), and make's for a configure-style generator, in
    it or in the tracked shell scripts it names, followed ``_PROGRAM_DEPTH`` deep. An untracked
    program (a built binary, a generated script) is no writer: what it writes is untracked too,
    where a name is already unproven. ``read`` gives a tracked file's text, None when it is not
    text; ``store`` keeps what each text gives (``program_text``) between processes.
    """

    def __init__(
        self, tracked: Collection[str], read: Callable[[str], str | None], store: FactStore = NO_STORE
    ) -> None:
        self._tracked = frozenset(tracked)
        self._read = read
        self._store = store
        self._by_name: dict[str, list[str]] | None = None
        self._found: dict[str, frozenset[Runner]] = {}

    def runners(self, program: str, directory: str = "") -> frozenset[Runner]:
        """The runners ``program``, as a doc in ``directory`` writes it, may write files of."""
        out: set[Runner] = set()
        for path in self._places(program, directory):
            if path not in self._found:
                self._found[path] = self._follow(path)
            out |= self._found[path]
        return frozenset(out)

    def _places(self, written: str, directory: str) -> list[str]:
        """The tracked files ``written`` may name: from the repository root, from ``directory``, or
        below any directory a ``cd`` may have moved to.
        """
        if written.startswith(("/", "~")) or any(ch in written for ch in "$`*?[{"):
            return []
        found = [
            path
            for path in (posixpath.normpath(written), posixpath.normpath(posixpath.join(directory, written)))
            if not path.startswith("..") and path in self._tracked
        ]
        if self._by_name is None:
            self._by_name = {}
            for path in sorted(self._tracked):
                self._by_name.setdefault(posixpath.basename(path), []).append(path)
        relative = posixpath.normpath(written)
        while relative.startswith("../"):
            relative = relative[3:]
        tail = "/" + relative
        found.extend(path for path in self._by_name.get(posixpath.basename(written), ()) if ("/" + path).endswith(tail))
        return list(dict.fromkeys(found))

    def _follow(self, start: str) -> frozenset[Runner]:
        out: set[Runner] = {"make"} if posixpath.basename(start) in _CONFIGURERS else set()
        seen = {start}
        queue = [(start, 0)]
        while queue and len(seen) <= _PROGRAM_FILES:
            path, depth = queue.pop(0)
            text = self._read(path)
            if text is None:
                continue
            read = program_text(text, self._store)
            out |= read.runners
            if depth + 1 >= _PROGRAM_DEPTH:
                continue
            for word in read.scripts:
                for script in self._places(word, posixpath.dirname(path)):
                    if script not in seen:
                        seen.add(script)
                        queue.append((script, depth + 1))
        return frozenset(out)


def _attached_redirect(word: str) -> int:
    """Where a redirect attached to ``word`` starts (``gone>log.txt``, ``gone<in.txt``): its first
    unquoted ``<`` or ``>``, or ``len(word)`` for none. A word that ends with ``>`` is kept whole as
    the end of a ``<placeholder with spaces>`` (``name>``).
    """
    if word.endswith(">"):
        return len(word)
    quote: str | None = None
    index = 0
    while index < len(word):
        char = word[index]
        if quote is not None:
            if char == quote:
                quote = None
            elif char == "\\" and quote == '"':
                index += 1
        elif char in "'\"":
            quote = char
        elif char == "\\":
            index += 1
        elif char in "<>":
            return index
        index += 1
    return len(word)


def _commands(line: str, state: _LineState) -> Iterator[_Command]:
    cwd = state.cwd
    stack: list[tuple[str | None, dict[str, str | None]]] = []
    moved_in: list[bool] = []
    words: list[str] = []
    spans: list[tuple[int, int]] = []
    redirect_target = False
    for item in [*_scan(line), ";"]:
        if not isinstance(item, str):
            word = item[0]
            redirect = _REDIRECT_RE.match(word) if _PLACEHOLDER_WORD_RE.fullmatch(word) is None else None
            if redirect_target or redirect is not None:
                redirect_target = redirect is not None and redirect.end() == len(word)
                continue
            if word != "\\":
                at = _attached_redirect(word)
                words.append(word[:at])
                spans.append((item[1], item[1] + at))
                if at < len(word) and (attached := _REDIRECT_RE.match(word, at)) is not None:
                    redirect_target = attached.end() == len(word)
            continue
        redirect_target = False
        while words and words[0] == "{":
            del words[0], spans[0]
        keywords = list(takewhile(lambda word: word in _COMPOUND_PREFIXES, words))
        head = words[len(keywords) : len(keywords) + 1]
        if head and head[0] in _COMPOUND_CLOSERS:
            state.compound = max(state.compound - 1, 0)
        elif head and head[0] in _COMPOUND_OPENERS:
            state.compound += 1
            keywords.append(head[0])
        change = _directory_change(words[len(keywords) :])
        if change is not None:
            plain = change == "plain" and not keywords and not state.compound
            cwd = _join_dir(cwd, _unquote(words[1]), climb=state.climb) if plain else _LOST
            if stack:
                moved_in[-1] = True
            else:
                state.moved = True
        elif words and words[0] == "export":
            state.env.update(_assignment(word) for word in words[1:] if not word.startswith("-"))
        elif words:
            yield _Command(words, spans, line, cwd)
        words = []
        spans = []
        if item == "(":
            stack.append((cwd, dict(state.env)))
            moved_in.append(False)
        elif item == ")" and stack:
            cwd, env = stack.pop()
            moved_in.pop()
            state.env.clear()
            state.env.update(env)
    # A subshell still open at the end of the line (`(cd web &&`, the rest on
    # the next line) leaves the later lines where they cannot be told.
    state.moved = state.moved or any(moved_in)
    state.cwd = _LOST if any(moved_in) else cwd


def _directory_change(words: Sequence[str]) -> Literal["plain", "other"] | None:
    """How a command changes the shell's directory: ``plain`` for ``cd <word>`` or ``pushd <word>``,
    ``other`` for any other form that may (``cd -``, ``popd``, ``builtin cd``, ``X= cd``, ``eval``),
    None when it cannot.
    """
    if not words:
        return None
    if _unquote(words[0]) in ("cd", "pushd"):
        return "plain" if len(words) == 2 and not words[1].startswith(("-", "+")) else "other"
    index = 0
    while index < len(words) and (
        _ASSIGNMENT_RE.match(words[index]) or words[index] in _WRAPPERS or words[index] == "builtin"
    ):
        index += 1
        while index < len(words) and words[index].startswith("-"):
            index += 1
    return "other" if words[index : index + 1] and words[index] in _DIRECTORY_COMMANDS else None


def _assignment(word: str) -> tuple[str, str | None]:
    name, equals, value = word.partition("=")
    return name, _unquote(value) if equals else None


def _runner_at(words: Sequence[str]) -> tuple[int, dict[str, str | None]] | None:
    """The index of the runner word, when the command runs one (after a prompt,
    variable assignments and wrappers such as ``sudo``), and the variables
    those assignments set.
    """
    index = 1 if words and words[0] in _PROMPTS else 0
    wrapped = False
    assigned: dict[str, str | None] = {}
    while index < len(words):
        word = words[index]
        if word in _PARSERS:
            return index, assigned
        if word in _WRAPPERS:
            wrapped = True
        elif _ASSIGNMENT_RE.match(word):
            assigned.update([_assignment(word)])
        elif not (wrapped and word.startswith("-")):
            return None
        index += 1
    return None


_WILDCARD_CHARS = "*?[{"


def _placeholder(name: str) -> bool:
    """A placeholder, or a name the shell expands: any ``$`` form, ANSI-C
    ``$'…'`` and locale ``$"…"`` quoting included, which the reader does not
    model. A name that ends with ``>`` is the end of a ``<placeholder with
    spaces>`` the shell split (``name>``).
    """
    return is_placeholder_path(name) or "$" in name or name.endswith(">") or name in ("-", "--")


def _named(
    runner: Runner,
    name: str,
    directory: str | None,
    text: str,
    verdict: Verdict = "check",
    reason: str | None = None,
    overrides: frozenset[str] = frozenset(),
) -> CommandMention:
    if verdict != "unchecked" and (_placeholder(name) or any(ch in name for ch in _WILDCARD_CHARS)):
        verdict, reason = "skipped", "a placeholder or a wildcard, not a name"
    elif directory == _LOST and verdict == "check":
        verdict, reason = "unproven", "runs in a directory outside the repository or not written literally"
    return CommandMention(runner, name, _final_dir(directory), text, verdict, reason, overrides)


def _option_value(words: Sequence[str], index: int, flag: str) -> tuple[str | None, int]:
    """The value of ``flag`` at ``words[index]`` (``--flag=v`` or ``--flag v``) and the next index."""
    word = words[index]
    if word.startswith(flag + "="):
        return word[len(flag) + 1 :], index + 1
    if index + 1 < len(words):
        return words[index + 1], index + 2
    return None, index + 1


_NPM_RUN = frozenset({"run", "run-script", "rum", "urn"})
_NPM_LIFECYCLE = {"test": "test", "t": "test", "tst": "test", "start": "start", "stop": "stop"}
# npm defines these itself when package.json does not.
_NPM_BUILT_IN_SCRIPTS = frozenset({"restart", "env"})
_NPM_WORKSPACE_VALUED = frozenset({"-w", "--workspace"})
_NPM_WORKSPACE_FLAGS = frozenset({"--workspaces", "-ws", "--include-workspace-root"})
_NPM_FLAGS = frozenset({"-s", "--silent", "-q", "--quiet", "-d", "-dd", "-ddd", "--verbose", "--foreground-scripts"})
# npm reads `-C` as `--prefix`.
_NPM_PREFIX = frozenset({"--prefix", "-C"})
# Options that change which package.json runs or whether a missing script
# fails; npm expands any unambiguous abbreviation of them (`--if-pres`).
_NPM_RESOLUTION = (
    "if-present",
    "prefix",
    "workspace",
    "workspaces",
    "include-workspace-root",
    "global",
    "location",
    "ws",
)
_PNPM_FLAGS = frozenset({"-s", "--silent", "--stream", "--parallel", "--sequential", "--aggregate-output"})


def _option_reason(option: str) -> str:
    return f"{option} is an option the docs check does not know, so the name after it is not certain"


def _unknown_option(word: str, known: frozenset[str]) -> bool:
    """An option that may take the next word as its value: one this reader
    does not know, written without ``=``.
    """
    return word.startswith("-") and "=" not in word and word not in known


def _long_option_reason(option: str) -> str:
    return f"{option} may abbreviate an npm option that changes which script runs or whether a missing one fails"


def _npm_resolution_option(flag: str) -> bool:
    name = flag.removeprefix("--")
    return bool(name) and any(option.startswith(name) for option in _NPM_RESOLUTION)


def _npm(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    command = name = unknown = unknown_long = bundled = None
    directory = cwd
    workspace = if_present = False
    index = 0
    while index < len(words):
        word = words[index]
        flag = word.split("=", 1)[0]
        if word == "--":
            break
        if flag in _NPM_WORKSPACE_VALUED:
            workspace = True
            index += 1 if "=" in word else 2
            continue
        if flag in _NPM_WORKSPACE_FLAGS:
            workspace = True
        elif flag == "--if-present":
            if_present = True
        elif flag in _NPM_PREFIX:
            value, index = _option_value(words, index, flag)
            if value is not None:
                directory = _join_dir(cwd, value)
            continue
        elif word.startswith("--") and flag not in _NPM_FLAGS:
            # After the name an option is npm config, which matters only when
            # it may abbreviate an option that changes resolution.
            if unknown_long is None and name is None:
                unknown_long = _option_reason(flag)
            elif unknown_long is None and _npm_resolution_option(flag):
                unknown_long = _long_option_reason(flag)
        elif word.startswith("-") and not word.startswith("--") and "C" in word[1:]:
            # A bundle of short flags (`-sC web`): its -C is --prefix.
            if not word.endswith("C"):
                bundled = bundled or word
            else:
                value = words[index + 1] if index + 1 < len(words) else None
                if value is not None:
                    directory = _join_dir(cwd, value)
                index += 2
                continue
        elif word.startswith("-"):
            if name is None and unknown is None and _unknown_option(word, _NPM_FLAGS):
                unknown = word
        elif command is None:
            command = word
            if word in _NPM_LIFECYCLE:
                name = _NPM_LIFECYCLE[word]
            elif word not in _NPM_RUN:
                return []
        elif name is None:
            name = word
        index += 1
    if name is None or name in _NPM_BUILT_IN_SCRIPTS:
        return []
    if workspace:
        return [_named("npm", name, directory, text, "unchecked", "runs in the workspaces' own package.json files")]
    if unknown_long is not None:
        return [_named("npm", name, directory, text, "unchecked", unknown_long)]
    if bundled is not None:
        reason = f"{bundled} bundles -C with flags after it, so the directory is not certain"
        return [_named("npm", name, directory, text, "unchecked", reason)]
    if if_present:
        return [_named("npm", name, directory, text, "unproven", "--if-present passes when the script is missing")]
    if unknown is not None:
        return [_named("npm", name, directory, text, "unproven", _option_reason(unknown))]
    return [_named("npm", name, directory, text)]


_PNPM_RUN = frozenset({"run", "run-script"})
_PNPM_TEST = frozenset({"test", "t", "tst"})
_PNPM_SELECTORS = frozenset({"-r", "--recursive", "-w", "--workspace-root", "--filter", "-F", "--filter-prod"})
_PNPM_VALUED_SELECTORS = frozenset({"--filter", "-F", "--filter-prod"})
_PNPM_COMMANDS = frozenset(
    """add install i update up upgrade remove rm uninstall un link ln unlink import rebuild rb prune fetch
    install-test it patch patch-commit patch-remove dedupe audit list ls ll la outdated why licenses exec dlx
    create store root bin setup init deploy pack publish server env config c get set doctor self-update
    approve-builds ignored-builds cat-file cat-index find-hash help recursive multi m sbom cache completion
    login logout whoami version view info owner dist-tag docs bugs search ping star unstar stars token
    access profile unpublish deprecate undeprecate adduser fund restart catalog runtime with""".split()
)


def _pnpm(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    directory = cwd
    selected = if_present = False
    command = unknown = unknown_long = None
    index = 0
    while index < len(words):
        word = words[index]
        flag = word.split("=", 1)[0]
        if word == "--":
            break
        if flag in ("-C", "--dir"):
            value, index = _option_value(words, index, flag)
            if value is not None:
                directory = _join_dir(cwd, value)
            continue
        if flag in _PNPM_SELECTORS:
            selected = True
            index += 2 if flag in _PNPM_VALUED_SELECTORS and "=" not in word else 1
            continue
        if flag == "--if-present":
            if_present = True
        elif word.startswith("--") and flag not in _PNPM_FLAGS:
            if unknown_long is None:
                unknown_long = flag
        elif word.startswith("-"):
            if unknown is None and _unknown_option(word, _PNPM_FLAGS):
                unknown = word
        elif command is None:
            command = word
            if word not in _PNPM_RUN:
                break
        else:
            later = words[index + 1 :]
            selected = selected or any(w.split("=", 1)[0] in _PNPM_SELECTORS for w in later)
            mention = _pnpm_mention(word, directory, text, selected=selected, if_present=if_present)
            if unknown_long is not None and mention.verdict != "skipped":
                return [replace(mention, verdict="unchecked", reason=_option_reason(unknown_long))]
            if unknown is not None and mention.verdict == "check":
                return [replace(mention, verdict="unproven", reason=_option_reason(unknown))]
            return [mention]
        index += 1
    if command is None or command in _PNPM_RUN:
        return []
    if command in _PNPM_COMMANDS:
        return []
    if selected:
        return [_named("pnpm", command, directory, text, "unchecked", "runs in the selected workspace projects")]
    if unknown_long is not None:
        return [_named("pnpm", command, directory, text, "unchecked", _option_reason(unknown_long))]
    if command in _PNPM_TEST:
        return [_named("pnpm", "test", directory, text, "unproven", "pnpm test does not report a missing script")]
    if unknown is not None:
        return [_named("pnpm", command, directory, text, "unproven", _option_reason(unknown))]
    if command == "start":
        return [_named("pnpm", "start", directory, text)]
    return [_named("pnpm", command, directory, text, "unproven", "pnpm runs `pnpm exec` when no script has that name")]


def _pnpm_mention(name: str, directory: str | None, text: str, *, selected: bool, if_present: bool) -> CommandMention:
    if selected:
        return _named("pnpm", name, directory, text, "unchecked", "runs in the selected workspace projects")
    if len(name) > 1 and name.startswith("/") and name.endswith("/"):
        return _named("pnpm", name, directory, text, "unchecked", "a /regex/ selects scripts by pattern")
    if if_present:
        return _named("pnpm", name, directory, text, "unproven", "--if-present passes when the script is missing")
    return _named("pnpm", name, directory, text)


_YARN_COMMANDS = frozenset(
    """add audit autoclean bin cache check config constraints create dedupe dlx exec explain generate-lock-entry
    global help import info init install licenses link list login logout node npm outdated owner pack patch
    patch-commit plugin policies publish rebuild remove search set stage tag team unlink unplug up upgrade
    upgrade-interactive version versions why""".split()
)
_YARN_REASON = "yarn runs a dependency's binary of that name too"
_BUN_COMMANDS = frozenset(
    """test check fmt x exec repl install i add a remove rm update outdated audit dedupe prune link unlink publish
    patch pm info why build init create c upgrade help completions ci getcompletes discord whoami login \
logout""".split()
)
# Built-in commands Bun 1.5 added that a package.json script of the same name still wins over.
_BUN_LATE_BUILT_INS = frozenset({"lint", "compile"})
_BUN_FORCED_REASON = "Bun before 1.5 ignores --no-script and runs a script, file or package binary of that name"
_BUN_REASON = (
    "bun runs a script, then a source file (also X.ts or X/index.ts), then a package binary, "
    "then (for bun run) a system command"
)


def _first_name(words: Sequence[str], start: int) -> str | None:
    for word in words[start:]:
        if word == "--":
            return None
        if not word.startswith("-"):
            return word
    return None


def _yarn(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    directory = cwd
    index = 0
    while index < len(words):
        word = words[index]
        if word.split("=", 1)[0] == "--cwd":
            value, index = _option_value(words, index, "--cwd")
            if value is not None:
                directory = _join_dir(cwd, value)
            continue
        if word == "--":
            return []
        if not word.startswith("-"):
            break
        index += 1
    else:
        return []
    command = words[index]
    if command in ("workspace", "workspaces"):
        if command == "workspace":
            rest = list(words[index + 2 :])
            name = _first_name(rest[1:] if rest[:1] == ["run"] else rest, 0)
        else:
            name = _first_name(words, words.index("run", index) + 1) if "run" in words[index:] else None
        if name is None:
            return []
        return [_named("yarn", name, directory, text, "unchecked", "runs in another workspace's package.json")]
    if command in _YARN_COMMANDS:
        return []
    name = _first_name(words, index + 1) if command == "run" else command
    if name is None:
        return []
    return [_named("yarn", name, directory, text, "unproven", _YARN_REASON)]


# Options of `bun run --help` (1.4.5 and 1.5.0; 1.5.0 adds `--aot`, `--aot-allow-code-from-disk` and
# `--runExternalCode`, which stay unknown). A valued one reads the next word as its
# value; `--name=value` never does.
_BUN_VALUED = frozenset(
    """--elide-lines --shell --watch-kill-signal --preload -r --require --import --install --port --conditions
    --fetch-preconnect --max-http-header-size --dns-result-order --redirect-warnings --disable-warning --title
    --unhandled-rejections --console-depth --user-agent --cron-title --cron-period --main-fields --extension-order
    --tsconfig-override --define -d --drop --feature --loader -l --jsx-factory --jsx-fragment --jsx-import-source
    --jsx-runtime --cpu-prof-name --cpu-prof-dir --cpu-prof-interval --heap-prof-name --heap-prof-dir
    --heap-prof-interval --env-file""".split()
)
_BUN_FLAGS = frozenset(
    """--silent --bun -b --no-orphans --no-exit-on-error --watch --hot --no-clear-screen --smol --no-install -i
    --prefer-offline --prefer-latest --cpu-prof --cpu-prof-md --heap-prof --heap-prof-md --expose-gc
    --no-deprecation --throw-deprecation --no-warnings --trace-warnings --trace-deprecation
    --pending-deprecation --zero-fill-buffers --use-system-ca --use-openssl-ca --use-bundled-ca --no-addons
    --no-ffi-cc --preserve-symlinks --preserve-symlinks-main --no-macros --jsx-side-effects
    --ignore-dce-annotations --no-env-file --insecure-http-parser --experimental-http2-fetch
    --experimental-http3-fetch --experimental-stream-iter --redis-preconnect --sql-preconnect --check
    --tls-min-v1.0 --tls-min-v1.1 --tls-min-v1.2 --tls-min-v1.3 --tls-max-v1.2 --tls-max-v1.3""".split()
)
# `--inspect*` takes a value only as `--inspect=addr`.
_BUN_OPTIONAL_VALUE = frozenset({"--inspect", "--inspect-wait", "--inspect-brk"})
# Options after which no script runs: version, help, a REPL, an eval string.
_BUN_NO_SCRIPT = frozenset({"-v", "--version", "--revision", "-h", "--help", "--interactive"})
_BUN_EVAL = frozenset({"-e", "--eval", "-p", "--print"})
# Bun reads a name with one of these as a file, not a script.
_BUN_EXTENSIONS = (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx", ".mts", ".cts")
_FILTER_NAME_RE = re.compile(r"(?:@[\w.-]+/)?(?!\.+$)[\w.-]+")
_FILTER_SCOPE_RE = re.compile(r"@[\w.-]+/\*")
_FILTER_DIR_RE = re.compile(r"[\w-][\w.-]*(?:/[\w-][\w.-]*)*")


def _filter_supported(pattern: str) -> bool:
    """The ``--filter`` forms checked against bun 1.4.5 and 1.5.0: an exact name, ``*``,
    ``@scope/*``, ``./dir`` and ``./dir/*``. Everything else (``{dir}``,
    ``...`` and ``^`` relations, ``!``, a partial glob, a path without ``./``)
    selects in ways the checker does not model.
    """
    if "..." in pattern:
        return False
    if pattern.startswith("./"):
        rest = pattern[2:].rstrip("/")
        return _FILTER_DIR_RE.fullmatch(rest.removesuffix("/*")) is not None
    return (
        pattern == "*"
        or _FILTER_SCOPE_RE.fullmatch(pattern) is not None
        or _FILTER_NAME_RE.fullmatch(pattern) is not None
    )


class _BunArgs:
    """The options of a bun command: where it runs, what it selects
    (``--filter``, ``--workspaces``), and the first option it does not know.
    """

    def __init__(self, cwd: str | None) -> None:
        self.directory = cwd
        self.filters: list[str] = []
        self.workspaces = False
        self.parallel = False
        self.if_present = False
        self.spaced = False
        self.no_script = False
        self.forced_built_in = False
        self.unknown: str | None = None
        self.builtin_value: str | None = None

    @property
    def selected(self) -> bool:
        return self.workspaces or bool(self.filters)

    def option_at(self, words: Sequence[str], index: int) -> int | None:
        """The index after the option at ``index``, None when it is not an option."""
        after = self._option_at(words, index)
        if after is not None and after - index == 2 and words[index + 1] in _BUN_COMMANDS:
            self.builtin_value = self.builtin_value or words[index]
        return after

    def _option_at(self, words: Sequence[str], index: int) -> int | None:
        word = words[index]
        if not word.startswith("-") or word == "-":
            return None
        flag = word.split("=", 1)[0]
        written = "=" in word
        if flag == "--cwd":
            value, after = _option_value(words, index, flag)
            if value is not None:
                self.directory = _join_dir(self.directory, value)
            self.spaced = self.spaced or not written
            return after
        if flag in ("--filter", "-F"):
            value, after = _option_value(words, index, flag)
            if value is None:
                self.unknown = self.unknown or flag
            else:
                self.filters.append(value)
            return after
        if flag in _BUN_EVAL or flag in _BUN_NO_SCRIPT:
            self.no_script = True
            return index + 1 if flag in _BUN_NO_SCRIPT else _option_value(words, index, flag)[1]
        if flag == "--no-script" and not written:
            self.forced_built_in = True
        elif flag == "--workspaces":
            self.workspaces = True
        elif flag in ("--parallel", "--sequential"):
            self.parallel = True
        elif flag == "--if-present":
            self.if_present = True
        elif flag in _BUN_VALUED:
            self.spaced = self.spaced or not written
            return _option_value(words, index, flag)[1]
        elif flag in _BUN_FLAGS or (flag in _BUN_OPTIONAL_VALUE and written):
            pass
        else:
            self.unknown = self.unknown or flag
        return index + 1

    def scan(self, words: Sequence[str], index: int) -> int:
        """The index of the first word that is not an option (or of ``--``)."""
        while index < len(words) and words[index] != "--":
            after = self.option_at(words, index)
            if after is None:
                break
            index = after
        return index


def _bunx(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    name = _first_name(words, 0)
    if name is None:
        return []
    reason = "bunx runs a local package binary, else installs the package from the registry"
    return [_named("bunx", name, cwd, text, "unchecked", reason)]


def _bun(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    args = _BunArgs(cwd)
    index = args.scan(words, 0)
    if index >= len(words) or words[index] == "--" or args.no_script:
        return []
    command = words[index]
    if command == "x":
        return _bunx(words[index + 1 :], args.directory, text)
    if command in _BUN_COMMANDS:
        return []
    selected_before = args.selected
    spaced_before_run = command == "run" and args.spaced
    if command == "run":
        builtin_before_run = args.builtin_value
        index = args.scan(words, index + 1)
        args.builtin_value = builtin_before_run
        if index >= len(words) or words[index] == "--" or args.no_script:
            return []
    if args.forced_built_in:
        if (
            command == "run"
            or command not in _BUN_LATE_BUILT_INS
            or args.selected
            or args.unknown
            or args.builtin_value
        ):
            args.unknown = args.unknown or "--no-script"
        else:
            mention = _named("bun", command, args.directory, text, "unproven", _BUN_FORCED_REASON)
            return [replace(mention, bun_built_in="forced")]
    if args.parallel:
        names = [word for word in takewhile(lambda word: word != "--", words[index:]) if not word.startswith("-")]
    else:
        names = [words[index]]
    out: list[CommandMention] = []
    for name in names:
        mention = _bun_mention(
            args,
            name,
            text,
            run_after_selection=command == "run" and selected_before,
            spaced_before_run=spaced_before_run,
        )
        if mention is not None:
            if name == command and name in _BUN_LATE_BUILT_INS and not args.parallel and mention.verdict == "unproven":
                mention = replace(mention, bun_built_in="optional")
            out.append(mention)
    return out


def _bun_mention(
    args: _BunArgs, name: str, text: str, *, run_after_selection: bool, spaced_before_run: bool
) -> CommandMention | None:
    bare = name.removeprefix("./")
    if "/" in bare or (not name.startswith("./") and posixpath.splitext(name)[1] not in ("", *_BUN_EXTENSIONS)):
        return None
    is_file = name.startswith("./") or posixpath.splitext(name)[1] in _BUN_EXTENSIONS
    directory = args.directory
    if args.unknown is not None:
        return _named("bun", bare, directory, text, "unchecked", _option_reason(args.unknown))
    if args.builtin_value is not None:
        reason = f"bun reads the value of {args.builtin_value} as a built-in command when it names one"
        return _named("bun", bare, directory, text, "unchecked", reason)
    if spaced_before_run:
        reason = (
            "bun reads `run` as the script name after an option value written with a space; only `--option=value` works"
        )
        return _named("bun", bare, directory, text, "unchecked", reason)
    if is_file:
        if args.selected:
            return _named("bun", bare, directory, text, "unchecked", "--filter and --workspaces run scripts, not files")
        if args.if_present:
            return _named(
                "bun", bare, directory, text, "unchecked", "--if-present makes bun skip a file it does not find"
            )
        return replace(_named("bun", bare, directory, text), kind="file")
    if not args.selected:
        return _named("bun", name, directory, text, "unproven", _BUN_REASON)
    if run_after_selection:
        return _named(
            "bun",
            name,
            directory,
            text,
            "unchecked",
            "bun reads `run` as the script name when it follows --filter or --workspaces",
        )
    if args.workspaces and args.filters:
        return _named("bun", name, directory, text, "unchecked", "--workspaces with --filter is not modelled")
    if args.parallel or args.if_present or args.spaced:
        reason = "--parallel, --sequential, --if-present and a valued option are not modelled with a selection"
        return _named("bun", name, directory, text, "unchecked", reason)
    if (bad := next((p for p in args.filters if not _filter_supported(p)), None)) is not None:
        return _named(
            "bun", name, directory, text, "unchecked", f"the filter pattern {bad!r} is not one the docs check models"
        )
    mention = _named("bun", name, directory, text)
    return replace(mention, selection=tuple(args.filters), workspaces=args.workspaces)


_NODE_NO_SCRIPT = frozenset(
    """-e --eval -p --print -pe --test --test-only -v --version -h --help -c --check -i --interactive
    --completion-bash --v8-options""".split()
)
_NODE_VALUED = frozenset(
    (
        "-r --require --import --loader --experimental-loader --conditions -C --input-type --title --stack-trace-limit"
    ).split()
)
_NODE_ENV_FILE = frozenset({"--env-file", "--env-file-if-exists"})
_NODE_FLAGS = frozenset(
    """--watch --enable-source-maps --no-warnings --trace-warnings --trace-deprecation --no-deprecation
    --throw-deprecation --experimental-strip-types --no-experimental-strip-types --experimental-transform-types
    --experimental-vm-modules --expose-gc --preserve-symlinks --preserve-symlinks-main --inspect --inspect-brk
    --abort-on-uncaught-exception --harmony""".split()
)


def _node(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    other: str | None = None
    unknown: str | None = None
    run = False
    index = 0
    while index < len(words):
        word = words[index]
        flag = word.split("=", 1)[0]
        written = "=" in word
        if word == "--":
            index += 1
            break
        if not word.startswith("-") or word == "-":
            break
        if flag in _NODE_NO_SCRIPT:
            return []
        if word == "--run":
            run = True
            index += 1
            break
        if flag in _NODE_ENV_FILE:
            index += 1 if written else 2
            continue
        other = other or flag
        if flag in _NODE_VALUED:
            index += 1 if written else 2
        else:
            unknown = unknown or (None if written or flag in _NODE_FLAGS else flag)
            index += 1
    if index >= len(words):
        return []
    name = words[index]
    if run:
        if other is not None or unknown is not None:
            reason = f"{other} before --run may change which package.json node reads or what it runs"
            return [_named("node", name, cwd, text, "unchecked", reason)]
        return [_named("node", name, cwd, text)]
    bare = name.removeprefix("./")
    if "/" in bare or name in ("-", ".", "..", "inspect") or name.startswith("~"):
        return []
    if unknown is not None:
        return [_named("node", bare, cwd, text, "unchecked", _option_reason(unknown))]
    return [replace(_named("node", bare, cwd, text), kind="file")]


# Options of `uv run --help` (uv 0.13) that read the next word as a value.
_UV_VALUED = frozenset(
    """--extra --group --no-group --only-group --no-extra --env-file --no-editable-package --python-platform --index
    --default-index --index-url -i --extra-index-url --find-links -f --index-strategy --keyring-provider
    --upgrade-package -P --upgrade-group --resolution --prerelease --prerelease-package --fork-strategy
    --exclude-newer --exclude-newer-package --no-sources-package --reinstall-package --link-mode --config-setting -C
    --config-settings-package --no-build-isolation-package --no-build-package --no-binary-package --cache-dir
    --refresh-package --python -p --color --allow-insecure-host --config-file""".split()
)
_UV_FLAGS = frozenset(
    """--all-extras --no-dev --only-dev --no-default-groups --all-groups --no-editable --exact --no-env-file --active
    --no-sync --locked --frozen --no-index --upgrade -U --reinstall --compile-bytecode --no-build-isolation
    --no-build --no-binary --require-build-hashes --no-require-build-hashes --no-cache -n --refresh
    --managed-python --no-managed-python --no-python-downloads --quiet -q --verbose -v --system-certs --offline
    --no-progress --no-config --no-sources""".split()
)
# Options that change the environment the command runs in, or which project it belongs to.
_UV_ENVIRONMENT_VALUED = frozenset("--with -w --with-editable --with-requirements --from --package --project".split())
_UV_ENVIRONMENT_FLAGS = frozenset("--script -s --isolated --gui-script --no-project --all-packages".split())
_UV_NO_SCRIPT = frozenset({"-m", "--module", "-h", "--help", "-V", "--version"})


def _uv(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    directory = cwd
    environment: str | None = None
    unknown: str | None = None
    running = False
    index = 0
    while index < len(words):
        word = words[index]
        flag = word.split("=", 1)[0]
        written = "=" in word
        if word == "--":
            return []
        if not word.startswith("-"):
            if running:
                break
            if word != "run":
                return []
            running = True
        elif flag in _UV_NO_SCRIPT:
            return []
        elif flag == "--directory":
            value, index = _option_value(words, index, flag)
            if value is not None:
                directory = _join_dir(cwd, value)
            continue
        elif flag in _UV_ENVIRONMENT_VALUED or flag in _UV_ENVIRONMENT_FLAGS:
            environment = environment or flag
            index += 1 if written or flag in _UV_ENVIRONMENT_FLAGS else 2
            continue
        elif flag in _UV_VALUED:
            index += 1 if written else 2
            continue
        elif flag not in _UV_FLAGS:
            unknown = unknown or flag
        index += 1
    if not running or index >= len(words):
        return []
    name = words[index]
    bare = name.removeprefix("./")
    if "/" in bare:
        return []
    if environment is not None:
        reason = f"{environment} changes the environment or project the command runs in"
        return [_named("uv", bare, directory, text, "unchecked", reason)]
    if unknown is not None:
        return [_named("uv", bare, directory, text, "unchecked", _option_reason(unknown))]
    is_file = name.startswith("./") or name.endswith((".py", ".pyw"))
    mention = _named("uv", bare, directory, text)
    return [replace(mention, kind="file") if is_file else mention]


def _uvx(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    name = _first_name(words, 0)
    if name is None:
        return []
    reason = "uvx runs an installed tool, else installs it from the package index"
    return [_named("uv", name, cwd, text, "unchecked", reason)]


_MAKE_FLAGS = frozenset("BdeiknpqrRsStwL")
_MAKE_LONG_FLAGS = frozenset(
    """--always-make --environment-overrides --ignore-errors --keep-going --just-print --dry-run --recon
    --print-data-base --question --no-builtin-rules --no-builtin-variables --silent --quiet --no-silent --stop
    --no-keep-going --touch --trace --print-directory --no-print-directory --warn-undefined-variables
    --check-symlink-times --debug --output-sync --jobserver-style --shuffle""".split()
)
_MAKE_COUNTED = frozenset({"--jobs", "--load-average", "--max-load"})
_MAKE_OPAQUE = frozenset(
    """--file --makefile --include-dir --eval --old-file --assume-old --what-if --new-file --assume-new""".split()
)
_MAKE_OPAQUE_SHORT = frozenset("fIoWE")
_MAKE_INFO = frozenset({"--help", "--version", "-h", "-v"})
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


class _MakeArgs:
    """``make``'s arguments: goals, the ``-C`` directory, the variables set,
    and the first option that makes its makefile unknowable.
    """

    def __init__(self, words: Sequence[str], cwd: str | None) -> None:
        self.goals: list[str] = []
        self.directory = cwd
        self.overrides: set[str] = set()
        self.opaque: str | None = None
        self.info = False
        self._read(words)

    def _set_dir(self, value: str) -> None:
        self.directory = _join_dir(self.directory, value)

    def _unknowable(self, option: str, reason: str) -> None:
        if self.opaque is None:
            self.opaque = f"{option} {reason}"

    def _read(self, words: Sequence[str]) -> None:
        index = 0
        options = True
        while index < len(words):
            word = words[index]
            index += 1
            if options and word == "--":
                options = False
            elif options and word.startswith("--"):
                index = self._long(word, words, index)
            elif options and word.startswith("-") and len(word) > 1:
                index = self._short(word, words, index)
            elif "=" in word:
                self.overrides.add(word.split("=", 1)[0].rstrip(":+?!"))
            else:
                self.goals.append(word)

    def _long(self, word: str, words: Sequence[str], index: int) -> int:
        flag = word.split("=", 1)[0]
        if flag in _MAKE_INFO:
            self.info = True
        elif flag == "--environment-overrides":
            self.overrides.add(flag)
        elif flag == "--directory":
            value, index = _option_value(words, index - 1, flag)
            if value is not None:
                self._set_dir(value)
        elif flag in _MAKE_OPAQUE:
            self._unknowable(flag, "names makefiles or files the docs check cannot read")
            if "=" not in word:
                index += 1
        elif flag in _MAKE_COUNTED:
            if "=" not in word and index < len(words) and _NUMBER_RE.fullmatch(words[index]):
                index += 1
        elif flag not in _MAKE_LONG_FLAGS:
            self._unknowable(flag, "is an option the docs check does not know")
        return index

    def _short(self, word: str, words: Sequence[str], index: int) -> int:
        for position, char in enumerate(word[1:], start=1):
            rest = word[position + 1 :]
            if char in "hv":
                self.info = True
            elif char in _MAKE_FLAGS:
                if char == "e":
                    self.overrides.add("-e")
                continue
            elif char in "jl":
                if not rest and index < len(words) and _NUMBER_RE.fullmatch(words[index]):
                    index += 1
                elif rest and not _NUMBER_RE.fullmatch(rest):
                    continue
                return index
            elif char == "O":
                return index
            elif char == "C":
                value = rest or (words[index] if index < len(words) else None)
                if not rest:
                    index += 1
                if value is not None:
                    self._set_dir(value)
                return index
            elif char in _MAKE_OPAQUE_SHORT:
                self._unknowable(f"-{char}", "names makefiles or files the docs check cannot read")
                return index if rest else index + 1
            else:
                self._unknowable(f"-{char}", "is an option the docs check does not know")
                return index
        return index


def _make(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    args = _MakeArgs(words, cwd)
    if args.info:
        return []
    overrides = frozenset(args.overrides)
    if args.opaque is not None:
        return [_named("make", goal, args.directory, text, "unchecked", args.opaque) for goal in args.goals]
    return [_named("make", goal, args.directory, text, overrides=overrides) for goal in args.goals]


_MISE_RUN = frozenset({"run", "r"})
_MISE_QUIET = frozenset({"-q", "--quiet", "-v", "--verbose", "-y", "--yes"})
_MISE_SHORT_QUIET = frozenset("qvy")


class _MiseArgs:
    def __init__(self, cwd: str | None) -> None:
        self.directory = cwd
        self.option: str | None = None
        self.environments: frozenset[str] = frozenset()

    def _environments(self, value: str | None) -> None:
        envs = _mise_environments(value)
        if envs is None:
            self.option = self.option or "-E"
        else:
            self.environments = envs

    def option_at(self, words: Sequence[str], index: int) -> int | None:
        """The index after the option at ``index``, None when it is not an option."""
        word = words[index]
        if not word.startswith("-") or word == "-":
            return None
        flag = word.split("=", 1)[0]
        if flag in ("-C", "--cd"):
            value, after = _option_value(words, index, flag)
            if value is not None:
                self.directory = _join_dir(self.directory, value)
            return after
        if flag.startswith("-C") and not flag.startswith("--"):
            self.directory = _join_dir(self.directory, word[2:])
            return index + 1
        if flag in ("-E", "--env"):
            value, after = _option_value(words, index, flag)
            self._environments(value)
            return after
        if flag.startswith("-E") and not flag.startswith("--"):
            self._environments(word[2:])
            return index + 1
        if flag in _MISE_QUIET or (not flag.startswith("--") and set(flag[1:]) <= _MISE_SHORT_QUIET):
            return index + 1
        if self.option is None:
            self.option = flag
        return index + 1


def _mise_environments(value: str | None) -> frozenset[str] | None:
    """The environments a ``MISE_ENV`` or ``-E`` value names, None when it is not literal."""
    if value is None:
        return None
    if any(ch in value for ch in "$`*?"):
        return None
    return frozenset(env for env in value.split(",") if env)


def _is_task_shorthand(word: str) -> bool:
    return ":" in word or word.startswith("//")


def _mise_task(name: str, args: _MiseArgs, text: str) -> CommandMention:
    if "..." in name or _placeholder(name) or any(ch in name for ch in _WILDCARD_CHARS):
        return CommandMention("mise", name, _final_dir(args.directory), text, "skipped", "a wildcard or a placeholder")
    if name.startswith("node:"):
        return _named("mise", name, args.directory, text, "unchecked", "a workspace-graph task from a package.json")
    if name.startswith(("./", "../")) or (name.startswith("/") and not name.startswith("//")):
        return _named("mise", name, args.directory, text, "unchecked", "runs a file, not a task")
    if args.option is not None:
        return _named(
            "mise", name, args.directory, text, "unchecked", f"{args.option} is an option the docs check does not know"
        )
    return replace(_named("mise", name, args.directory, text), environments=args.environments)


def _mise(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    args = _MiseArgs(cwd)
    index = 0
    while index < len(words) and (after := args.option_at(words, index)) is not None:
        index = after
    if index >= len(words):
        return []
    command = words[index]
    if command in _MISE_RUN:
        start = index + 1
    elif command in ("tasks", "task") and index + 1 < len(words) and words[index + 1] in _MISE_RUN:
        start = index + 2
    elif _is_task_shorthand(command):
        start = index
    else:
        return []
    out: list[CommandMention] = []
    expecting = True
    index = start
    while index < len(words):
        word = words[index]
        if word == ":::":
            expecting = True
            index += 1
        elif word == "--":
            expecting = False
            index += 1
        elif expecting and (after := args.option_at(words, index)) is not None:
            index = after
        elif expecting:
            out.append(_mise_task(word, args, text))
            expecting = False
            index += 1
        else:
            index += 1
    return out


# `cargo --list` of cargo 1.100.1, without the external commands it lists beside them.
_CARGO_COMMANDS = frozenset(
    """add bench build check clean config doc fetch fix generate-lockfile git-checkout help info init install
    locate-project login logout metadata new owner package pkgid publish read-manifest remove report run rustc
    rustdoc search test tree uninstall update vendor verify-project version yank""".split()
)
# Cargo's built-in aliases; a repository's own alias of the same name replaces one.
CARGO_BUILT_IN_ALIASES: Mapping[str, str] = {
    "b": "build",
    "c": "check",
    "d": "doc",
    "t": "test",
    "r": "run",
    "rm": "remove",
}
# The commands whose `-p` the checker reads besides `run`'s.
_CARGO_SELECTING = frozenset({"build", "check", "test", "doc", "bench"})
_CARGO_NO_COMMAND = frozenset({"--list", "-V", "--version", "-h", "--help", "--explain"})
# Options under which cargo reads another manifest, config, lockfile or toolchain.
_CARGO_OPAQUE = frozenset({"--config", "-Z", "-C", "--manifest-path", "--lockfile-path"})
_CARGO_FLAGS = frozenset(
    """-v -vv -vvv --verbose -q --quiet --locked --offline --frozen --release -r --all-features
    --no-default-features --ignore-rust-version --keep-going --timings --unit-graph --future-incompat-report
    --workspace --all --lib --bins --examples --tests --benches --all-targets --doc --no-run --no-fail-fast
    --open --no-deps --document-private-items""".split()
)
_CARGO_VALUED = frozenset(
    """--color --profile --features -F --target --target-dir -j --jobs --message-format --exclude --test
    --bench --artifact-dir""".split()
)
# Short options whose value may be written attached (`-pworker`).
_CARGO_SHORT_VALUED = frozenset({"-p", "-F", "-j", "-Z", "-C"})
_CARGO_NAMING = {"-p": "package", "--package": "package", "--bin": "bin", "--example": "example"}
_CARGO_SUBCOMMAND_RE = re.compile(r"[\w][\w-]*")


def _cargo_option(word: str) -> tuple[str, str | None]:
    """A cargo option's name and its value when the word holds one (``--x=v``, ``-pv``)."""
    if word.startswith("--"):
        flag, equals, value = word.partition("=")
        return flag, value if equals else None
    if len(word) > 2 and word[:2] in _CARGO_SHORT_VALUED:
        return word[:2], word[2:].removeprefix("=")
    return word, None


def _cargo(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    opaque: str | None = None
    index = 0
    if words and words[0].startswith("+"):
        opaque, index = words[0], 1
    while index < len(words) and words[index].startswith("-"):
        flag, value = _cargo_option(words[index])
        if flag in _CARGO_NO_COMMAND or words[index] == "--":
            return []
        if flag in _CARGO_OPAQUE:
            opaque = opaque or flag
        elif flag not in _CARGO_FLAGS and flag != "--color":
            # Whether it takes the next word, and so which word is the command, is unknown.
            return []
        index += 1 if value is not None or flag not in (*_CARGO_OPAQUE, "--color") else 2
    if index >= len(words):
        return []
    command, rest = words[index], words[index + 1 :]
    if command == "run" or command in _CARGO_SELECTING:
        mentions = _cargo_named(command, rest, cwd, text)
    elif command in _CARGO_COMMANDS or not _CARGO_SUBCOMMAND_RE.fullmatch(command):
        return []
    else:
        mentions = [replace(_named("cargo", command, cwd, text), kind="subcommand", args=tuple(rest))]
    if opaque is None:
        return mentions
    reason = f"{opaque} changes the manifest, config or toolchain cargo reads"
    return [replace(m, verdict="unchecked", reason=reason) if m.verdict != "skipped" else m for m in mentions]


def cargo_mentions(words: Sequence[str], text: str) -> list[CommandMention]:
    """The mentions of ``cargo`` run with ``words``: what an alias expands to."""
    return _cargo(words, None, text)


def _cargo_named(command: str, rest: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    """The packages, bins and examples ``cargo run`` names, or the packages another command's ``-p`` names."""
    named: dict[str, list[str]] = {"package": [], "bin": [], "example": []}
    unknown: str | None = None
    index = 0
    while index < len(rest) and rest[index] != "--":
        word = rest[index]
        index += 1
        if not word.startswith("-") or word == "-":
            # cargo run passes everything from its first positional word on to the program.
            if command == "run":
                break
            continue
        flag, value = _cargo_option(word)
        if flag in _CARGO_NAMING:
            if value is None and index < len(rest) and not rest[index].startswith("-"):
                value = rest[index]
                index += 1
            if value is not None:
                named[_CARGO_NAMING[flag]].append(value)
        elif flag in _CARGO_OPAQUE:
            unknown = unknown or flag
            index += 0 if value is not None else 1
        elif flag in _CARGO_VALUED or flag in _CARGO_SHORT_VALUED:
            index += 0 if value is not None else 1
        elif flag not in _CARGO_FLAGS:
            unknown = unknown or flag
    reason = None
    if unknown in _CARGO_OPAQUE:
        reason = f"{unknown} changes the manifest, config or toolchain cargo reads"
    elif unknown is not None:
        reason = _option_reason(unknown)
    if command != "run":
        return [_cargo_package(spec, "dependency", cwd, text, reason) for spec in named["package"]]
    out = [_cargo_package(spec, "package", cwd, text, reason) for spec in named["package"]]
    for kind in ("bin", "example"):
        for name in named[kind]:
            verdict: Verdict = "unchecked" if reason or named["package"] else "check"
            why = reason or (f"--{kind} with -p searches the packages -p names" if named["package"] else None)
            out.append(replace(_named("cargo", name, cwd, text, verdict, why), kind=kind))
    return out


def _cargo_package(spec: str, kind: MentionKind, cwd: str | None, text: str, reason: str | None) -> CommandMention:
    """A ``-p`` value: a name, or ``name@version`` (the name is checked)."""
    if any(ch in spec for ch in "*?["):
        reason = reason or f"-p {spec} is a pattern, which cargo run rejects and other commands match"
    elif any(ch in spec for ch in ":/#"):
        reason = reason or f"-p {spec} is a package ID spec the docs check does not model"
    name = spec.split("@", 1)[0] if reason is None else spec
    return replace(_named("cargo", name, cwd, text, "unchecked" if reason else "check", reason), kind=kind)


_GO_PACKAGE_COMMANDS = frozenset({"run", "build", "test", "vet", "generate"})
_GO_FLAGS = frozenset(
    """-a -n -race -msan -asan -cover -v -work -x -trimpath -linkshared -modcacherw -json -buildvcs -c -short
    -failfast -benchmem""".split()
)
_GO_VALUED = frozenset(
    """-p -covermode -coverpkg -asmflags -buildmode -compiler -gccgoflags -gcflags -installsuffix -ldflags -mod
    -modfile -overlay -pgo -pkgdir -tags -toolexec -o -exec -run -skip -bench -benchtime -count -cpu -parallel
    -timeout -coverprofile -cpuprofile -memprofile -memprofilerate -blockprofile -blockprofilerate
    -mutexprofile -mutexprofilefraction -trace -outputdir -fuzz -fuzztime -fuzzminimizetime -list -shuffle
    -vet""".split()
)


def _go_flag(word: str) -> tuple[str, bool]:
    """A go flag's name (``--x`` is ``-x``) and whether the word holds its value."""
    flag, equals, _ = word.removeprefix("-").partition("=")
    return "-" + flag.removeprefix("-"), bool(equals)


def _go_directory(words: Sequence[str], index: int, cwd: str | None) -> tuple[str | None, int]:
    """The directory a ``-C`` at ``index`` sets (go reads it only as the first flag), and the next index."""
    if index >= len(words) or _go_flag(words[index])[0] != "-C":
        return cwd, index
    word = words[index]
    if "=" in word:
        return _join_dir(cwd, word.split("=", 1)[1]), index + 1
    if index + 1 < len(words):
        return _join_dir(cwd, words[index + 1]), index + 2
    return cwd, index + 1


def _go(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    directory, index = _go_directory(words, 0, cwd)
    if index >= len(words) or words[index].startswith("-"):
        return []
    command = words[index]
    if command == "tool":
        name = next((word for word in words[index + 1 :] if not word.startswith("-")), None)
        if name is None:
            return []
        if words[index + 1].startswith("-"):
            return [_named("go", name, directory, text, "unchecked", _option_reason(words[index + 1]))]
        return [replace(_named("go", name, directory, text), kind="tool")]
    if command == "install":
        reason = "go install builds a package by import path or version, which the docs check does not model"
        return [
            _named("go", word, directory, text, "unchecked", reason)
            for word in words[index + 1 :]
            if not word.startswith("-")
        ]
    if command not in _GO_PACKAGE_COMMANDS:
        return []
    directory, index = _go_directory(words, index + 1, directory)
    out: list[CommandMention] = []
    unknown: str | None = None
    overlay = False
    while index < len(words):
        word = words[index]
        index += 1
        if word.startswith("-") and word != "-":
            # After the packages, go test passes the words on to the test binary.
            if out:
                break
            flag, written = _go_flag(word)
            if command == "test" and flag == "-args":
                break
            overlay = overlay or flag == "-overlay"
            if flag in _GO_VALUED and not written:
                index += 1
            elif flag not in _GO_FLAGS and flag not in _GO_VALUED:
                unknown = None if written else flag
            continue
        if overlay:
            reason = "-overlay replaces files with ones the overlay file names, which the docs check does not read"
            out.append(_named("go", word, directory, text, "unchecked", reason))
        else:
            out.append(_go_package(word, directory, text, unknown))
        unknown = None
        if command == "run" and not (word.endswith(".go") and index < len(words) and words[index].endswith(".go")):
            break
    return out


def _go_package(word: str, directory: str | None, text: str, unknown: str | None) -> CommandMention:
    """A package argument: a relative path (``./x``, ``./x/...``) or a ``.go``
    file is checked; an import path may resolve through the module cache or
    the network, and ``cmd/x`` is read as a standard-library path.
    """
    if unknown is not None:
        reason = f"{unknown} is an option the docs check does not know, so {word} may be its value"
        return _named("go", word, directory, text, "unchecked", reason)
    if word in (".", "..") or word.startswith(("./", "../")) or word.endswith(".go"):
        # `/...` is go's pattern for a directory and everything under it, not a placeholder:
        # the directory before it is what may be missing.
        base = word.removesuffix("/...") if word.endswith("/...") else word
        if "..." in base.replace("../", "").removeprefix(".."):
            return _named(
                "go", word, directory, text, "skipped", "a package pattern, which go matches against package paths"
            )
        return replace(_named("go", base or ".", directory, text), name=word, kind="path")
    reason = "an import path, which go may resolve through the module cache, the network or the standard library"
    return _named("go", word, directory, text, "unchecked", reason)


def _short_option(cluster: str, *, attached: bool, flags: str, valued: frozenset[str]) -> tuple[str | None, bool]:
    """A cluster of short options (``-nv``, ``-fjustfile``) as its first option that is not one of
    ``flags``, None when every one is, and whether that option's value is attached to it.
    """
    for position, char in enumerate(cluster[1:], start=2):
        if char in flags:
            continue
        option = f"-{char}"
        return option, attached or (option in valued and position < len(cluster))
    return None, attached


# The options of just 1.59's --help. A flag here leaves the recipe lookup and its error as they are
# (each checked with the real just); any other option makes the command's names unchecked.
_JUST_FLAGS = frozenset(
    """-n --dry-run -q --quiet -v --verbose -u --unsorted --yes --time --timestamp --highlight --no-highlight
    --explain --no-deps --clear-shell-args --complete-aliases --default-list --list-submodules --no-aliases
    --no-cache --no-dotenv""".split()
)
_JUST_SHORT_FLAGS = "nqvu"
_JUST_INFO = frozenset(
    """-h --help -V --version --changelog --choose --clean -c --command --completions --dump -e --edit --evaluate
    --fmt --groups --init --json -l --list --man -s --show --summary --usage --variables""".split()
)
_JUST_COLOR = "--color"
_JUST_OPAQUE_REASON = "names the justfile, its directory or its variables, which the docs check does not follow"
_JUST_OPAQUE = frozenset(
    "-f --justfile -d --working-directory --set -g --global-justfile --justfile-name --ceiling --allow-missing".split()
)
_JUST_VALUED = frozenset(
    """-f --justfile -d --working-directory --justfile-name --ceiling --shell --shell-arg --tempdir --chooser
    --dotenv-command -F --dotenv-filename -E --dotenv-path --command-color --list-heading --list-prefix
    --timestamp-format --indentation --cygpath --alias-style --dump-format --evaluate-format --jobs --group""".split()
)
_JUST_OVERRIDE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*=")
_JUST_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*(?:::[A-Za-z_][A-Za-z0-9_-]*)*(?:::)?")


def _just(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    """``just [OPTIONS] [NAME=VALUE...] [DIR/][RECIPE...]``: options only before the first
    positional word (clap's trailing var arg), then overrides, an optional search directory,
    and the recipe words, one mention each. Which words are recipes, modules or arguments is
    the justfile's to say, so each mention carries the words before it.
    """
    index = 0
    opaque: str | None = None
    while index < len(words) and words[index].startswith("-") and words[index] != "-":
        word = words[index]
        index += 1
        if word == "--":
            break
        flag, attached = word.split("=", 1)[0], "=" in word
        if not flag.startswith("--"):
            flag, attached = _short_option(flag, attached=attached, flags=_JUST_SHORT_FLAGS, valued=_JUST_VALUED)
            if flag is None:
                continue
        if flag in _JUST_INFO:
            return []
        if flag == "--set":
            index += 1 if attached else 2
        elif flag in _JUST_VALUED or flag == _JUST_COLOR:
            index += not attached
        if flag in _JUST_FLAGS or flag == _JUST_COLOR or opaque is not None:
            continue
        opaque = f"{flag} {_JUST_OPAQUE_REASON}" if flag in _JUST_OPAQUE else _option_reason(flag)
    overrides: set[str] = set()
    directory = cwd
    while index < len(words) and "=" in words[index]:
        if not _JUST_OVERRIDE_RE.match(words[index]):
            return []
        overrides.add(words[index].split("=", 1)[0])
        index += 1
    recipes = [(word, at) for at, word in enumerate(words[index:], start=index)]
    if recipes and (recipes[0][0] in (".", "..") or "/" in recipes[0][0]):
        first = recipes.pop(0)[0]
        search, _, tail = (first, "", "") if first in (".", "..") else first.rpartition("/")
        if first.startswith(("/", "~")) or ".." in search.split("/"):
            opaque = opaque or f"{search or '/'}/ starts the justfile search outside the repository"
        elif search != ".":
            directory = _join_dir(cwd, search)
        if tail:
            recipes.insert(0, (tail, index))
    if recipes and not _just_name(recipes[0][0]):
        return []
    # Every later word is a recipe word to just (an option or `NAME=VALUE` too); which ones are
    # arguments is the justfile's to say, so each mention carries the words around it.
    out: list[CommandMention] = []
    for position, (word, at) in enumerate(recipes):
        shown = text if position == len(recipes) - 1 else " ".join(["just", *words[: at + 1]])
        if opaque is not None:
            mention = _named("just", word, directory, shown, "unchecked", opaque)
        else:
            mention = _named("just", word, directory, shown, overrides=frozenset(overrides))
        words_before = tuple(word for word, _ in recipes[:position])
        out.append(replace(mention, args=words_before, followed=position < len(recipes) - 1))
    return out


# The options of task 3.54's and 3.55's --help, as for _JUST_FLAGS.
_TASK_FLAGS = frozenset(
    """-v --verbose -s --silent -n --dry -y --yes -p --parallel -x --exit-code -f --force -F --failfast -c --color
    --disable-fuzzy --interactive -w --watch --insecure --offline --download""".split()
)
_TASK_SHORT_FLAGS = "vsnypxfFcw"
_TASK_INFO = frozenset(
    """--version -h --help -i --init -l --list -a --list-all -j --json --summary --status --completion --experiments
    --clear-cache""".split()
)
_TASK_VALUED = frozenset(
    """-d --dir -t --taskfile -o --output -C --concurrency -I --interval --sort --temp-dir --output-group-begin
    --output-group-end --trusted-hosts --timeout --expiry --remote-cache-dir --cacert --cert --cert-key""".split()
)
_TASK_OPAQUE_REASON = "names the Taskfile or its directory, which the docs check does not follow"
_TASK_VARIABLE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_TASK_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+-]*")


_PROSE_WORD_RE = re.compile(r"[a-z]+")


def _reads_as_english(text: str) -> bool:
    """A span of ``just`` or ``task`` and nothing but plain lower-case words (`just in time`): no flag,
    override, path, number or other character gives it a command's shape.
    """
    words = text.split()
    return len(words) >= 2 and words[0] in ("just", "task") and all(_PROSE_WORD_RE.fullmatch(w) for w in words[1:])


def _just_name(word: str) -> bool:
    """A first word just may read as a recipe or module: an identifier or a ``::`` path of them.
    Anything else (``=``, ``f(x)``, ``1:``) makes the line code or prose, not a command.
    """
    return _JUST_NAME_RE.fullmatch(word) is not None or _placeholder(word) or any(c in word for c in _WILDCARD_CHARS)


def _task_name(word: str) -> bool:
    """A word that may be a task name as a command line writes one, as for ``_just_name``."""
    if _placeholder(word) or any(c in word for c in _WILDCARD_CHARS):
        return True
    return _TASK_NAME_RE.fullmatch(word) is not None and not word.endswith(":")


def _task(words: Sequence[str], cwd: str | None, text: str) -> list[CommandMention]:
    """``task [OPTIONS] [TASK...] [VAR=VALUE...] [-- CLI_ARGS]``: options anywhere before ``--``;
    a word with ``=`` sets a variable; every other word is a task name. No name runs ``default``.
    A first name that cannot be a task's makes the line code, not a command.
    """
    names: list[tuple[str, int]] = []
    opaque: str | None = None
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            break
        if word.startswith("-") and word != "-":
            flag, attached = word.split("=", 1)[0], "=" in word
            if not flag.startswith("--"):
                flag, attached = _short_option(flag, attached=attached, flags=_TASK_SHORT_FLAGS, valued=_TASK_VALUED)
                if flag is None:
                    continue
            if flag in _TASK_INFO:
                return []
            if flag in _TASK_VALUED:
                index += not attached
            if flag in _TASK_FLAGS or opaque is not None:
                continue
            if flag in ("-d", "--dir", "-t", "--taskfile"):
                opaque = f"{flag} {_TASK_OPAQUE_REASON}"
            elif flag in _TASK_VALUED:
                opaque = f"{flag} takes a value, which the docs check does not follow"
            elif flag in ("-g", "--global"):
                opaque = f"{flag} runs the Taskfile in the home directory"
            else:
                opaque = _option_reason(flag)
        elif "=" in word:
            if not names and not _TASK_VARIABLE_RE.match(word):
                return []
        elif names or _task_name(word):
            names.append((word, index))
        else:
            return []
    out: list[CommandMention] = []
    for position, (name, after) in enumerate(names):
        shown = text if position == len(names) - 1 else " ".join(["task", *words[:after]])
        if opaque is not None:
            out.append(_named("task", name, cwd, shown, "unchecked", opaque))
        else:
            out.append(_named("task", name, cwd, shown))
    return out


_PARSERS: dict[str, Callable[[Sequence[str], str | None, str], list[CommandMention]]] = {
    "npm": _npm,
    "pnpm": _pnpm,
    "yarn": _yarn,
    "bun": _bun,
    "bunx": _bunx,
    "node": _node,
    "uv": _uv,
    "uvx": _uvx,
    "make": _make,
    "gmake": _make,
    "mise": _mise,
    "cargo": _cargo,
    "go": _go,
    "just": _just,
    "task": _task,
}
# Variables under which cargo or go reads another config, alias, workspace or flag set.
_CARGO_ENVIRONMENT = ("CARGO_", "RUSTUP_")
_GO_ENVIRONMENT = frozenset({"GOFLAGS", "GOWORK", "GO111MODULE"})


def _in_environment(mention: CommandMention, env: Mapping[str, str | None], *, listing: bool) -> CommandMention:
    """``mention`` once the variables the command line exports are known, and
    whether its line may be a listing (an unprompted fence line).
    """
    if mention.verdict in ("unchecked", "skipped"):
        return mention
    if mention.runner == "make":
        overrides = mention.overrides | env.keys()
        if set_here := sorted(overrides & _MAKE_ENVIRONMENT):
            return replace(mention, verdict="unchecked", reason=f"the command sets {set_here[0]}")
        mention = replace(mention, overrides=frozenset(overrides))
    elif mention.runner == "mise":
        if set_here := sorted(name for name in env if name.startswith("MISE_") and name != "MISE_ENV"):
            return replace(mention, verdict="unchecked", reason=f"the command sets {set_here[0]}")
        # `-E` takes precedence over MISE_ENV.
        if "MISE_ENV" in env and not mention.environments:
            envs = _mise_environments(env["MISE_ENV"])
            if envs is None:
                return replace(
                    mention, verdict="unchecked", reason="the command sets MISE_ENV to a value it cannot read"
                )
            mention = replace(mention, environments=envs)
    elif mention.runner in PACKAGE_RUNNERS and (
        set_here := sorted(name for name in env if name.lower().startswith("npm_config_"))
    ):
        return replace(mention, verdict="unproven", reason=f"the command sets {set_here[0]}")
    elif (
        (
            mention.runner in ("just", "task")
            and (set_here := sorted(name for name in env if name.startswith(f"{mention.runner.upper()}_")))
        )
        or (mention.runner == "cargo" and (set_here := sorted(n for n in env if n.startswith(_CARGO_ENVIRONMENT))))
        or (mention.runner == "go" and (set_here := sorted(env.keys() & _GO_ENVIRONMENT)))
    ):
        return replace(mention, verdict="unchecked", reason=f"the command sets {set_here[0]}")
    if listing and mention.verdict == "check":
        reason = "an unprompted fence line naming several goals may be a listing, not a command"
        return replace(mention, verdict="unproven", reason=reason)
    return mention


def _line_mentions(
    line: str, state: _LineState, *, fence: bool, created: Creations | None = None, runs: bool = True
) -> list[tuple[int, CommandMention]]:
    """Each mention with the position in ``line`` where its command word starts. ``runs``: the doc
    runs the line as a command (``Creations.add``).
    """
    out: list[tuple[int, CommandMention]] = []
    runs = runs and not _written_as_code(line)
    if created is not None:
        created.add(line, command=runs)
    for command in _commands(line, state):
        if created is not None and runs:
            created.ran(command.words, command.cwd)
        found = _runner_at(command.words)
        if found is None:
            continue
        index, assigned = found
        if command.words[index] in ("just", "task") and _CALL_RE.search(
            line, command.spans[index][1], command.spans[-1][1] + 1
        ):
            continue
        parse = _PARSERS[command.words[index]]
        # Unquoted once here, as the shell passes them: `'-bb'` is an option.
        arguments = [_unquote(word) for word in command.words[index + 1 :]]
        mentions = parse(arguments, command.cwd, command.text_from(index))
        listing = fence and command.words[index] in ("make", "gmake") and len(mentions) > 1
        out.extend(
            (
                command.spans[index][0],
                _after_creation(_in_environment(mention, {**state.env, **assigned}, listing=listing), created),
            )
            for mention in mentions
        )
    return out


def _after_creation(mention: CommandMention, created: Creations | None) -> CommandMention:
    if created is None or mention.verdict != "check":
        return mention
    if mention.kind != "file" and created.makes_definitions(mention.runner, mention.directory):
        return replace(
            mention, verdict="unproven", reason="an earlier command of the doc may change the file that defines it"
        )
    if mention.runner in ("just", "task"):
        return mention
    if mention.runner == "cargo" and mention.kind in ("bin", "example", "package", "subcommand"):
        if not created.cargo_packages and not created.covers(mention.name):
            return mention
    elif mention.kind not in ("file", "path") or not created.covers(
        posixpath.basename(mention.name.removesuffix("...").rstrip("/"))
    ):
        return mention
    return replace(mention, verdict="unproven", reason="an earlier command of the doc may create it")


UNKNOWN_DIR = _LOST


def command_directories(line: str) -> list[tuple[int, str | None]]:
    """Where each command of ``line`` starts, with the directory a ``cd``
    earlier on the line moved it to: None for none, a repository-relative
    directory (``""`` for the root), or ``UNKNOWN_DIR`` for one that is not a
    literal repository path (``cd ..``, ``cd $APP``).
    """
    return [(command.spans[0][0], command.cwd) for command in _commands(_end_of_input(line), _LineState())]


def name_words(line: str) -> frozenset[str]:
    """The words of ``line`` a ``just`` or ``task`` command reads as a recipe or task name, with
    just's ``dir/`` search directory, and the script name of an ``npm run``, ``pnpm run``,
    ``yarn run`` or ``node --run`` (``npm run test/installation``): names, not paths.
    """
    out: set[str] = set()
    for command in _commands(_end_of_input(line), _LineState()):
        found = _runner_at(command.words)
        if found is None:
            continue
        arguments = [_unquote(word) for word in command.words[found[0] + 1 :]]
        runner = command.words[found[0]]
        if runner in _SCRIPT_RUN_WORDS:
            out.update(_script_names(runner, arguments))
            continue
        if runner not in ("just", "task"):
            continue
        # A just word that cannot be a recipe may be an argument naming a file.
        names = {m.name for m in _PARSERS[runner](arguments, None, "") if runner == "task" or _just_name(m.name)}
        out.update(word for word in arguments if word in names or word.rpartition("/")[2] in names)
    return frozenset(out)


# The word that makes a runner read the next name as a package.json script and never as a file;
# `bun run` is left out, since it runs a source file of that path too.
_SCRIPT_RUN_WORDS: dict[str, frozenset[str]] = {
    "npm": _NPM_RUN,
    "pnpm": _PNPM_RUN,
    "yarn": frozenset({"run"}),
    "node": frozenset({"--run"}),
}


def _script_names(runner: str, arguments: Sequence[str]) -> set[str]:
    lead = next((word for word in arguments if not word.startswith("-") or word == "--run"), None)
    if lead not in _SCRIPT_RUN_WORDS[runner]:
        return set()
    return {m.name for m in _PARSERS[runner](arguments, None, "") if m.kind == "script" and m.name in arguments}


def command_mentions(text: str, created: Creations | None = None, *, span: bool = False) -> list[CommandMention]:
    """Every script, target or task a code span runs. ``created`` holds what the
    commands before it may have made, and takes what this one may make. ``span``:
    ``text`` is a code span of a doc's prose, which may be English (``prose_lead``).
    """
    found = _line_mentions(_end_of_input(text), _LineState(), fence=False, created=created, runs=False)
    prose = span and _reads_as_english(text)
    return [replace(mention, prose_span=text) if prose else mention for _, mention in found]


def _joined(lines: Sequence[str], *, prompted: bool = False) -> Iterator[tuple[int, str, list[int]]]:
    """``(offset of the first line, line, breaks)`` with backslash-continued lines
    joined; ``breaks`` holds the position in ``line`` where each continuation
    line starts. With ``prompted``, a prompt line is never joined to the line
    before it: that one is output, and its backslash continues nothing.
    """
    index = 0
    while index < len(lines):
        start = index
        line = lines[index]
        breaks: list[int] = []
        while continues(line) and index + 1 < len(lines) and not (prompted and _PROMPT_RE.match(lines[index + 1])):
            index += 1
            line = line[:-1].rstrip() + " "
            breaks.append(len(line))
            line += lines[index].lstrip()
        index += 1
        yield start, _end_of_input(line), breaks


# git clone options that take the next word as their value.
_CLONE_VALUED = frozenset(
    "-b --branch -o --origin -c --config -u --upload-pack -j --jobs --depth --reference --reference-if-able "
    "--separate-git-dir --template --shallow-since --shallow-exclude --filter --server-option --bundle-uri".split()
)


def _cloned(command: _Command) -> str | None:
    """The directory a ``git clone`` makes, from where the doc runs it; None for another command or
    a directory the check cannot place.
    """
    words = [_unquote(word) for word in command.words]
    index = _head_index(words)
    if index is None or words[index] != "git":
        return None
    args = words[index + 1 :]
    at = 0
    while at < len(args) and args[at].startswith("-"):
        at += 2 if args[at] in ("-C", "-c") else 1
    if args[at : at + 1] != ["clone"]:
        return None
    rest = args[at + 1 :]
    operands: list[str] = []
    at = 0
    while at < len(rest):
        if rest[at] in _CLONE_VALUED:
            at += 2
            continue
        if not rest[at].startswith("-"):
            operands.append(rest[at])
        at += 1
    if not operands:
        return None
    name = operands[1] if len(operands) > 1 else re.split(r"[/:]", operands[0].rstrip("/"))[-1].removesuffix(".git")
    directory = _join_dir(command.cwd, name) if name else _LOST
    return None if directory == _LOST else directory


class FenceDirectories:
    """Where the shell fences of a doc read so far may leave the reader: every directory one of them
    ended in other than the one it started in (``places``, ``UNKNOWN_DIR`` for one the check
    cannot follow, after which it adds none), read in order from the doc's start. A ``cd`` into
    the directory a ``git clone`` of the doc made is the repository root again: the clone is the
    repository the doc describes.
    """

    def __init__(self) -> None:
        self.places: tuple[str, ...] = ()
        self.where: str | None = None
        self._clones: set[str] = set()
        self._seen: set[str] = set()

    def leave(self, end: str | None, clones: Collection[str]) -> None:
        """A fence that started at ``where`` ended at ``end``, after cloning into ``clones``."""
        self._clones.update(clones)
        if end not in (None, _LOST):
            for clone in sorted(self._clones, key=len, reverse=True):
                if end == clone or end.startswith(clone + "/"):
                    end = end[len(clone) + 1 :]
                    break
        end = end or None
        if end != self.where and end is not None and end not in self._seen and _LOST not in self._seen:
            self._seen.add(end)
            self.places = (*self.places, end)
        self.where = end

    def carry(self, mention: CommandMention) -> CommandMention:
        """``mention`` with the directories it may have been left in (``CommandMention.carried``)."""
        return replace(mention, carried=self.places) if self.places else mention


def fence_command_mentions(
    lines: Sequence[str],
    created: Creations | None = None,
    *,
    labeled: bool = True,
    directories: FenceDirectories | None = None,
) -> list[tuple[int, CommandMention]]:
    """Every script, target or task the lines of a shell fence run, as
    ``(line offset, mention)``. Where any line starts with a ``$`` or ``%``
    prompt, only the prompt lines are commands;
    the rest are output. A line after one that changed directory runs where
    the reader cannot tell. ``created`` is as for ``command_mentions``.
    ``labeled``: the fence names a shell; an unlabeled one may hold prose, so
    there a ``just`` or ``task`` line is unproven unless the fence reads as a
    list of commands. ``directories``: where the doc's earlier fences may have
    left the reader, which each mention carries, and which takes where this
    fence ends.
    """
    prompt = _PROMPT_RE
    prompted = any(prompt.match(line) for line in lines)
    prose = not labeled and not prompted and not _command_list(lines)
    joined = list(_joined(lines, prompted=prompted))
    out: list[tuple[int, CommandMention]] = []
    env: dict[str, str | None] = {}
    moved = False
    compound = 0
    heredocs: list[str] = []
    where = directories.where if directories is not None else None
    clones: list[str] = []
    for offset, row, cuts in joined:
        if heredocs:
            if row.strip() == heredocs[0]:
                heredocs.pop(0)
            continue
        line, breaks = row, cuts
        if prompted:
            match = prompt.match(line)
            if match is None:
                continue
            line = line[match.end() :]
            breaks = [position - match.end() for position in breaks]
        heredocs = [match.group(2) for match in _HEREDOC_RE.finditer(line)]
        state = _LineState(cwd=_LOST if moved else None, env=env, compound=compound)
        out.extend(
            (offset + bisect.bisect_right(breaks, position), _in_prose(mention) if prose else mention)
            for position, mention in _line_mentions(line, state, fence=not prompted, created=created, runs=not prose)
        )
        if directories is not None and not prose and (state.moved or "clone" in line):
            # Read again from where the doc's reader is, which the line's mentions do not use.
            track = _LineState(cwd=where, compound=compound, climb=True)
            clones.extend(clone for command in _commands(line, track) if (clone := _cloned(command)) is not None)
            where = track.cwd
        moved = moved or state.moved
        compound = state.compound
    if directories is not None:
        out = [(offset, directories.carry(mention)) for offset, mention in out]
        directories.leave(where, clones)
    return out


# Commands a fence of setup steps holds besides the runners: with them it reads as a list of commands.
_COMMAND_WORDS = frozenset(
    """cd git export source . cp mv rm mkdir echo printf cat ls ln chmod touch curl wget brew apt apt-get dnf yum
    pacman pip pip3 pipx python python3 docker podman kubectl helm sh bash zsh gh rustup asdf direnv npx pnpx
    deno""".split()
)


def _command_list(lines: Sequence[str]) -> bool:
    """Whether an unprompted fence reads as a list of commands: two or more lines, every one that is
    not blank or a comment a command, run by a runner or a common shell command.
    """
    commands = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return len(commands) > 1 and all(_command_line(line) for line in commands)


def _command_line(line: str) -> bool:
    for command in _commands(_end_of_input(line), _LineState()):
        found = _runner_at(command.words)
        if found is not None or (command.words and command.words[0] in _COMMAND_WORDS):
            continue
        if command.words and command.words[0].startswith(("./", "/")):
            continue
        return False
    return True


def _in_prose(mention: CommandMention) -> CommandMention:
    if mention.runner not in ("just", "task") or mention.verdict != "check":
        return mention
    return replace(mention, verdict="unproven", reason="an unlabeled fence line may be prose, not a command")
