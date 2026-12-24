"""Go's module files as go 1.27 reads them, for the docs check's ``go``
commands and the ``status`` pins: ``go.mod`` (``module``, ``go``,
``toolchain``, ``tool`` and ``ignore``) and ``go.work`` (``use``, ``go`` and
``toolchain``).

Both are line-based: a directive and its arguments, or a directive with a
parenthesized block of argument lines, with ``//`` comments. A directive go
does not know makes the file ``Unreadable``, as go itself refuses it.
``GoProject`` puts a repository's files together the way go does from a
working directory.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from typing import Any

from stack_intel.definition_files import Unreadable, unreadable

GO_MOD = "go.mod"
GO_WORK = "go.work"
_MOD_DIRECTIVES = frozenset(
    {"module", "go", "toolchain", "godebug", "require", "exclude", "replace", "retract", "tool", "ignore"}
)
_WORK_DIRECTIVES = frozenset({"go", "toolchain", "godebug", "use", "replace"})
# `go tool` with no tool directive: the tools of go 1.27.4 (`go tool` lists those built
# ahead; the rest are built when first run).
BUILT_IN_TOOLS = frozenset(
    """addr2line asm buildid cgo compile covdata cover dist doc fix link nm objdump pack pprof preprofile
    test2json trace vet""".split()
)


@dataclass(frozen=True)
class GoMod:
    module: str | None
    go: str | None
    toolchain: str | None
    tools: tuple[str, ...]
    ignore: tuple[str, ...]


@dataclass(frozen=True)
class GoWork:
    go: str | None
    toolchain: str | None
    uses: tuple[str, ...]


GoFile = GoMod | GoWork
GoReader = Callable[[str], "GoFile | Unreadable"]


def is_go_file(rel: str) -> bool:
    return posixpath.basename(rel) in (GO_MOD, GO_WORK)


def _strip_comment(line: str) -> str:
    quote: str | None = None
    for index, char in enumerate(line):
        if quote is not None:
            if char == quote:
                quote = None
        elif char in '"`':
            quote = char
        elif line.startswith("//", index):
            return line[:index]
    return line


def _words(line: str) -> list[str]:
    return [word.strip('"`') for word in line.split()]


def _entries(text: str) -> Iterator[tuple[str, list[str], int]]:
    """``(directive, arguments, line number)`` per directive line and per line of a block."""
    block: str | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        words = _words(_strip_comment(raw))
        if not words:
            continue
        if block is not None:
            if words == [")"]:
                block = None
            else:
                yield block, words, number
        elif words[1:] == ["("]:
            block = words[0]
        else:
            yield words[0], words[1:], number


def go_file_from_bytes(rel: str, data: bytes) -> GoFile | Unreadable:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return unreadable(rel, exc)
    work = posixpath.basename(rel) == GO_WORK
    known = _WORK_DIRECTIVES if work else _MOD_DIRECTIVES
    values: dict[str, Any] = {}
    lists: dict[str, list[str]] = {"tool": [], "ignore": [], "use": []}
    for directive, args, number in _entries(text):
        if directive not in known:
            return Unreadable(rel, f"line {number}: unknown directive {directive!r}")
        if directive in lists and args:
            lists[directive].append(args[0])
        elif directive in ("module", "go", "toolchain") and args:
            values[directive] = args[0]
    if work:
        return GoWork(values.get("go"), values.get("toolchain"), tuple(lists["use"]))
    return GoMod(
        values.get("module"), values.get("go"), values.get("toolchain"), tuple(lists["tool"]), tuple(lists["ignore"])
    )


@dataclass(frozen=True)
class GoContext:
    """What go selects from a working directory: ``module``, the directory of
    the nearest ``go.mod`` (None in a workspace outside every module), and
    ``work``, the ``go.work`` in effect with its modules' directories.
    """

    module: str | None
    work: str | None
    uses: tuple[str, ...]

    def selects(self, module: str) -> bool:
        return module in self.uses if self.work is not None else module == self.module


class GoProject:
    """A repository's tracked ``go.mod`` and ``go.work`` files, read through
    ``read``. A method returns a reason string where go's answer depends on
    something this reading cannot settle.
    """

    def __init__(self, tracked: Collection[str], read: GoReader) -> None:
        self._read = read
        self.mods: dict[str, str] = {}
        self.works: dict[str, str] = {}
        for rel in sorted(tracked):
            directory, name = posixpath.split(rel)
            if name == GO_MOD:
                self.mods[directory] = rel
            elif name == GO_WORK:
                self.works[directory] = rel

    def module_dir(self, directory: str) -> str | None:
        """The directory of the module ``directory`` belongs to: the nearest ``go.mod`` at or above it."""
        return next((d for d in (directory, *_parents(directory)) if d in self.mods), None)

    def context(self, cwd: str) -> GoContext | str | None:
        """What go selects from ``cwd``, None when it finds no ``go.mod`` or ``go.work`` there."""
        module = self.module_dir(cwd)
        work = next((d for d in (cwd, *_parents(cwd)) if d in self.works), None)
        if module is not None and isinstance(reason := self.read(self.mods[module]), str):
            return reason
        if work is None:
            return None if module is None else GoContext(module, None, ())
        found = self.read(self.works[work])
        if not isinstance(found, GoWork):
            return found if isinstance(found, str) else f"{self.works[work]} is not a go.work file"
        uses: list[str] = []
        for use in found.uses:
            directory = posixpath.normpath(posixpath.join(work, use))
            directory = "" if directory == "." else directory
            if directory.startswith(("..", "/")):
                return f"{self.works[work]} uses {use}, outside the repository"
            if directory not in self.mods:
                return f"{self.works[work]} uses {use}, which has no tracked go.mod, so go fails every command"
            uses.append(directory)
        # Outside every module go.work uses, go refuses a relative package path it cannot place.
        return GoContext(module if module in uses else None, self.works[work], tuple(uses))

    def read(self, rel: str) -> GoFile | str:
        found = self._read(rel)
        return found.reason if isinstance(found, Unreadable) else found

    def tools(self, context: GoContext) -> dict[str, str] | str:
        """The names ``go tool`` runs from the selected modules' ``tool``
        directives (the full package path, and its last element), name → go.mod.
        """
        out: dict[str, str] = {}
        modules = context.uses if context.work is not None else (context.module,)
        for module in modules:
            if module is None:
                continue
            found = self.read(self.mods[module])
            if isinstance(found, str):
                return found
            if isinstance(found, GoMod):
                for tool in found.tools:
                    out.setdefault(tool, self.mods[module])
                    out.setdefault(tool.rsplit("/", 1)[-1], self.mods[module])
        return out

    def status(self) -> dict[str, Any] | None:
        """``status``'s Go block: the modules, the root ``go.work`` and the ``go``/``toolchain`` pins."""
        if not self.mods and not self.works:
            return None
        modules: list[dict[str, str | None]] = []
        pins: list[dict[str, str]] = []
        for rel in sorted([*self.mods.values(), *self.works.values()]):
            found = self.read(rel)
            if isinstance(found, str):
                continue
            if isinstance(found, GoMod):
                modules.append({"directory": posixpath.dirname(rel), "module": found.module})
            pins += [
                {"file": rel, "kind": kind, "value": value}
                for kind, value in (("go", found.go), ("toolchain", found.toolchain))
                if value is not None
            ]
        return {"modules": modules, "workspace": self.works.get(""), "pins": pins}


def _parents(path: str) -> list[str]:
    """``a/b/c`` → ``["a/b", "a", ""]``; ``""`` has none."""
    out: list[str] = []
    while path:
        path = posixpath.dirname(path)
        out.append(path)
    return out
