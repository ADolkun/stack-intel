"""The ignore rules of a repository's tracked ``.gitignore`` files, matched in-process.

The docs check asks these, not git, whether a file a doc names by a shortened path may be
generated: git also reads an untracked ``.gitignore``, which CI's checkout does not hold, so a
verdict read through it would differ between a local run and CI. Only a specific rule counts
(one that keeps an ASCII letter or digit once its glob syntax is removed): ``*``, ``*.*``,
``.*``, ``*_*`` or ``*~`` say nothing about a file name, and a directory that keeps its
``.gitignore`` with ``*`` and ``!.gitignore`` would otherwise excuse every path. Negated rules
apply in full, so a later ``!name`` re-includes what an earlier rule ignored. A file under an ignored directory is ignored
whatever follows, as git has it.
"""

from __future__ import annotations

import posixpath
import re
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

_GLOB_SYNTAX = re.compile(r"\[[^\]]*\]|[*?/\\.!]")
# A rule is specific when one of these is left once its glob syntax is removed.
_LITERAL = re.compile(r"[A-Za-z0-9]")
_ANY = re.compile(r".*", re.DOTALL)


class IgnoreRule(NamedTuple):
    """One line of a tracked ``.gitignore``: ``pattern`` as written, at ``line`` of ``source``."""

    source: str
    line: int
    pattern: str

    def __str__(self) -> str:
        return f"{self.pattern} ({self.source}:{self.line})"


@dataclass(frozen=True)
class _Rule:
    rule: IgnoreRule
    negated: bool
    directory_only: bool
    # Matched against the path relative to the .gitignore's directory: the whole of it when
    # the pattern has a `/` before its end, else its last component.
    anchored: bool
    regex: re.Pattern[str]


def _translate(glob: str) -> str | None:
    r"""``glob`` as a regular expression, None for what this reading does not take: a POSIX class
    (``[[:digit:]]``), a ``/`` or ``\`` inside brackets, an unclosed ``[`` or a trailing ``\``.
    """
    out: list[str] = []
    at = 0
    while at < len(glob):
        char = glob[at]
        if glob.startswith("**/", at):
            out.append("(?:.*/)?")
            at += 3
            continue
        if glob.startswith("/**", at) and at + 3 == len(glob):
            out.append("/.*")
            at += 3
            continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "\\":
            if at + 1 == len(glob):
                return None
            at += 1
            out.append(re.escape(glob[at]))
        elif char == "[":
            end = glob.find("]", at + 2)
            body = glob[at + 1 : end]
            if end == -1 or any(part in body for part in ("/", "\\", "[:")):
                return None
            negated = body[:1] in ("!", "^")
            members = "".join(ch if ch == "-" else re.escape(ch) for ch in body[1 if negated else 0 :])
            out.append(f"[{'^' if negated else ''}{members}]")
            at = end
        else:
            out.append(re.escape(char))
        at += 1
    return "".join(out)


def _compiled(glob: str) -> re.Pattern[str] | None:
    translated = _translate(glob)
    if translated is None:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        try:
            return re.compile(translated)
        except re.error, Warning:
            return None


def _parse(source: str, text: str) -> list[_Rule]:
    rules: list[_Rule] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip("\r")
        stripped = line.rstrip(" ")
        if line.endswith("\\ ") and len(line) > len(stripped):
            stripped += " "
        if not stripped or stripped.startswith("#"):
            continue
        negated = stripped.startswith("!")
        pattern = stripped[1:] if negated else stripped
        directory_only = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        if not pattern:
            continue
        # A negation always applies: it can only take a file out of the ignored set.
        if not negated and not _LITERAL.search(_GLOB_SYNTAX.sub("", pattern)):
            continue
        anchored = "/" in pattern
        regex = _compiled(pattern.lstrip("/"))
        if regex is None:
            if not negated:
                continue
            # A negation this reading cannot match may re-include any file, so it re-includes all.
            regex, anchored = _ANY, False
        rules.append(_Rule(IgnoreRule(source, number, stripped), negated, directory_only, anchored, regex))
    return rules


@dataclass
class _Placements:
    """Where a shortened path's directory part lands: under an ignored directory (``blocked``),
    else the directories with rules above them, one per distinct set of name-only rules
    (``by_rules``) and every one with a rule that reads the whole path (``anchored``).
    """

    blocked: tuple[str, IgnoreRule] | None = None
    by_rules: dict[tuple[tuple[bool, bool, str], ...], str] = field(default_factory=dict)
    anchored: list[str] = field(default_factory=list)


class TrackedIgnores:
    """The specific rules of every tracked ``.gitignore``, each parsed on first use. ``read``
    gives a tracked file's text, None when it cannot be read.
    """

    def __init__(self, tracked: Iterable[str], read: Callable[[str], str | None]) -> None:
        self._sources = {posixpath.dirname(path): path for path in tracked if posixpath.basename(path) == ".gitignore"}
        self._read = read
        self._parsed: dict[str, list[_Rule]] = {}
        self._directories: dict[str, IgnoreRule | None] = {}
        self._chains: dict[str, tuple[tuple[str, list[_Rule]], ...]] = {}
        self._placements: dict[tuple[tuple[str, ...], str], _Placements] = {}

    def _rules_in(self, directory: str) -> list[_Rule]:
        source = self._sources.get(directory)
        if source is None:
            return []
        if source not in self._parsed:
            text = self._read(source)
            self._parsed[source] = _parse(source, text) if text is not None else []
        return self._parsed[source]

    def rule_for(self, path: str) -> IgnoreRule | None:
        """The rule that ignores the file ``path``, or a directory above it, None when none
        does. A rule of ``X/.gitignore`` applies only under ``X/``.
        """
        parent = posixpath.dirname(path)
        if parent and (above := self._directory_rule(parent)) is not None:
            return above
        return self._decided(path, directory=False)

    def first_ignored(self, directories: tuple[str, ...], shortened: str) -> tuple[str, IgnoreRule] | None:
        """A path ``shortened`` may stand for, under one of ``directories`` (``""``: the root), that
        a rule ignores, with that rule. The directories' own verdicts are kept for the next path
        with the same directory part, and directories whose rules above them read the same and
        only read the file name are asked once, so a name thousands of directories hold costs
        about what one does.
        """
        part, name = posixpath.split(shortened)
        key = (directories, part)
        if key not in self._placements:
            self._placements[key] = self._place(directories, part)
        placed = self._placements[key]
        if placed.blocked is not None:
            return placed.blocked
        for where in (*placed.by_rules.values(), *placed.anchored):
            path = f"{where}/{name}" if where else name
            if (rule := self._decided(path, directory=False)) is not None:
                return path, rule
        return None

    def _place(self, directories: tuple[str, ...], part: str) -> _Placements:
        placed = _Placements()
        for directory in directories:
            where = f"{directory}/{part}" if directory and part else directory or part
            if where and (rule := self._directory_rule(where)) is not None:
                placed.blocked = (where, rule)
                return placed
            chain = self._chain(where)
            if not chain:
                continue
            rules = [rule for _, rules in chain for rule in rules]
            if any(rule.anchored for rule in rules):
                placed.anchored.append(where)
            else:
                signature = tuple((r.negated, r.directory_only, r.regex.pattern) for r in rules)
                placed.by_rules.setdefault(signature, where)
        return placed

    def _directory_rule(self, directory: str) -> IgnoreRule | None:
        if directory not in self._directories:
            parent = posixpath.dirname(directory)
            above = self._directory_rule(parent) if parent else None
            self._directories[directory] = above or self._decided(directory, directory=True)
        return self._directories[directory]

    def _decided(self, path: str, *, directory: bool) -> IgnoreRule | None:
        """The last rule that matches ``path`` itself, the deepest ``.gitignore`` last, when it
        ignores rather than re-includes.
        """
        name = posixpath.basename(path)
        decided: _Rule | None = None
        for base, rules in self._chain(posixpath.dirname(path)):
            relative = path[len(base) + 1 :] if base else path
            for rule in rules:
                if rule.directory_only and not directory:
                    continue
                if rule.regex.fullmatch(relative if rule.anchored else name):
                    decided = rule
        return decided.rule if decided is not None and not decided.negated else None

    def _chain(self, directory: str) -> tuple[tuple[str, list[_Rule]], ...]:
        """The rules of ``directory``'s ``.gitignore`` and of those above it, the root's first,
        leaving out the files with none.
        """
        if directory not in self._chains:
            above = self._chain(posixpath.dirname(directory)) if directory else ()
            rules = self._rules_in(directory)
            self._chains[directory] = (*above, (directory, rules)) if rules else above
        return self._chains[directory]
