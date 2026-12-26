"""The answer of a navigation question: where a name is used, who calls it, what a rename touches.

An engine (``nav_python`` runs ``ty``, ``nav_ts`` the TypeScript helper) proves sites; this module
holds what every engine's answer has in common:

- ``NavAnswer``: the target, the proven sites, and a ``Residual`` for every other place that
  spells the name, so nothing is dropped;
- ``counts_add_up``: every identifier that spells the name is in exactly one of proven, other
  definition, not proven or not checked. An answer that fails it is replaced by a failure;
- ``failure``: the one shape of every engine failure. Nothing is proven, and every spelled site is
  listed as such.

``stack-intel refs`` is this module's command.
"""

from __future__ import annotations

import argparse
import functools
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from stack_intel.code_paths import in_dot_dir, is_test_path
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.cli import Context
    from stack_intel.problems import Problem

View = Literal["references", "callers"]
VIEWS: tuple[View, ...] = ("references", "callers")
Status = Literal["proven", "not_proven", "not_found", "ambiguous"]
Cause = Literal[
    "engine_unavailable",
    "engine_version",
    "engine_capability",
    "engine_timeout",
    "engine_failed",
    "engine_inconsistent",
    "engine_busy",
    "scan_timeout",
]
Role = Literal["other code", "tests", "imports"]
ROLES: tuple[Role, ...] = ("other code", "tests", "imports")
ResidualStatus = Literal["not_proven", "not_checked", "other_definition"]
# Why a site is not proven. `string` sites are not identifiers and stay out of the count invariant.
Reason = Literal[
    "unknown_receiver",
    "unresolved",
    "several_definitions",
    # Two projects of the engine hold the file, and only one attributes the site to the definition.
    "projects_disagree",
    "unconfirmed",
    # view="callers" only: a proven reference in a file whose calls the engine does not look for.
    "calls_unread",
    "another_definition",
    "possible_override",
    # Another definition in a test file that replaces the definition's module with a mock.
    "module_mock",
    "string",
    "engine",
    "syntax_error",
    "encoding",
    "symlink",
    "notebook",
    # A source file no project of the engine includes, and a file kind the engine does not read.
    "no_project",
    "unsupported_file",
    "engine_error",
    "too_common",
]

DEFAULT_FILES = 12
TEXT_BUDGET: Mapping[View, int] = {"references": 2_000, "callers": 1_500}

_AT_RE = re.compile(r"(?P<path>.+):(?P<line>[1-9][0-9]*)")


@dataclass(frozen=True)
class Candidate:
    """A definition the index holds for the asked name."""

    file: str
    line: int
    kind: str
    scope: str
    container: str | None
    header: str

    def qualified(self, leaf: str) -> str:
        return f"{self.container}.{leaf}" if self.container else leaf


@dataclass(frozen=True)
class Target:
    """The definition asked about, under its own name: ``Other.call`` when ``at`` points there, whatever
    name was asked. ``column`` is 1-based, in code points, at the name.
    """

    name: str
    file: str
    line: int
    column: int
    kind: str
    header: str


@dataclass(frozen=True)
class Site:
    """One place the name is written; ``line`` and ``column`` are 1-based, the column in code points."""

    file: str
    line: int
    column: int
    role: Role = "other code"
    # Inside a string literal, as an annotation written in quotes is.
    in_string: bool = False
    # The name written there when it is another one: the local name of `import { api as accountsApi }`.
    # Every identifier of that name in a file that has the definition under it is a site, proven or not.
    alias: str = ""


@dataclass(frozen=True)
class Enclosing:
    """Where a Python site sits. ``definitions``: the lines of the ``def`` and ``class`` statements
    that hold it, the innermost first, none at module level; ``header``: the site is on a line of the
    innermost one's decorators or signature that holds none of its body; ``binds``: the name a
    module-level ``name = <the site>`` assigns.
    """

    definitions: tuple[int, ...]
    header: bool = False
    binds: str | None = None


@dataclass(frozen=True)
class Residual:
    """Sites that spell the name and are not proven references, with why. ``owners``: for sites that
    belong to another definition, each definition and how many of the sites are its.
    """

    status: ResidualStatus
    reason: Reason
    sites: tuple[Site, ...]
    owners: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Caller:
    """A function or method that calls the target, with the lines of its calls."""

    name: str
    file: str
    line: int
    lines: tuple[int, ...]


@dataclass(frozen=True)
class NavAnswer:
    """``sites`` are the proven references, without the definition itself. ``identifier_sites`` counts
    every identifier that spells the name in the files git lists, the definition included, and every
    identifier that spells another name a file has it under (``Site.alias``).
    ``unlisted`` counts engine sites in files git does not list, and ``engine_added`` the proven
    sites the engine's reference list lacked but its definition lookup gave. ``unread`` are the files
    that could not be read, so nobody knows whether they spell the name. ``unchecked`` says what else
    the engine could not look at, where no site can be named.
    """

    name: str
    view: View
    status: Status
    target: Target | None = None
    candidates: tuple[Candidate, ...] = ()
    engine: str = ""
    sites: tuple[Site, ...] = ()
    callers: tuple[Caller, ...] = ()
    # References that are not calls, and callers that are not named (`nav_python._callers`).
    not_calls: int = 0
    unlisted_callers: int = 0
    residuals: tuple[Residual, ...] = ()
    identifier_sites: int = 0
    comments: int = 0
    unlisted: int = 0
    engine_added: int = 0
    unread: tuple[str, ...] = ()
    unchecked: tuple[str, ...] = ()
    cause: Cause | None = None
    detail: str = ""
    fix: str = ""
    # Engine requests after `initialize`: the count CI gates on.
    requests: int = 0
    # What the symbol index could not read while the target was looked up.
    problems: tuple[Problem, ...] = ()

    @property
    def proven_identifiers(self) -> int:
        """Proven sites written as identifiers, the definition included."""
        if self.status != "proven":
            return 0
        return 1 + sum(1 for site in self.sites if not site.in_string)

    def residual_count(self, status: ResidualStatus) -> int:
        return sum(len(r.sites) for r in self.residuals if r.status == status and r.reason != "string")


def counts_add_up(answer: NavAnswer) -> bool:
    """proven + other definition + not proven + not checked = identifier sites."""  # noqa: D403 -- the first word is a command or an identifier
    return (
        answer.proven_identifiers
        + answer.residual_count("other_definition")
        + answer.residual_count("not_proven")
        + answer.residual_count("not_checked")
    ) == answer.identifier_sites


def role_of(file: str, *, on_import: bool) -> Role:
    if on_import:
        return "imports"
    return "tests" if is_test_path(file) else "other code"


def failure(
    name: str,
    view: View,
    cause: Cause,
    detail: str,
    fix: str,
    *,
    target: Target | None,
    engine: str,
    identifiers: Iterable[Site],
    strings: Iterable[Site],
    comments: int,
    unread: Iterable[str] = (),
    unchecked: Iterable[str] = (),
    requests: int = 0,
) -> NavAnswer:
    """The answer when the engine could not be trusted or did not answer: every identifier that
    spells the name, the definition included, is listed as not proven.
    """
    spelled = tuple(identifiers)
    residuals = [Residual("not_proven", "engine", spelled)] if spelled else []
    if mentions := tuple(strings):
        residuals.append(Residual("not_proven", "string", mentions))
    return NavAnswer(
        name=name,
        view=view,
        status="not_proven",
        target=target,
        engine=engine,
        residuals=tuple(residuals),
        identifier_sites=len(spelled),
        comments=comments,
        unread=tuple(unread),
        unchecked=tuple(unchecked),
        cause=cause,
        detail=detail,
        fix=fix,
        requests=requests,
    )


def split_name(name: str) -> tuple[str | None, str]:
    """``Class.method`` as (``Class``, ``method``); a plain name has no owner."""
    owner, _, leaf = name.rpartition(".")
    return owner or None, leaf


def parse_at(at: str) -> tuple[str, int] | None:
    """``path:line`` as (path, line); None when it is not of that form."""
    match = _AT_RE.fullmatch(at.strip())
    return (match["path"], int(match["line"])) if match else None


def narrow(candidates: Sequence[Candidate], owner: str | None) -> list[Candidate]:
    """The candidates a name can mean. ``Class.method`` means a definition in that class (the last
    part of a nested class's name is enough). A plain name means the one module-level definition when
    there is exactly one, so a method or a nested function of the same name does not make it
    ambiguous; ``at`` reaches those. The caller applies ``file_hint`` before this, so the preference
    is among the files the hint leaves.
    """
    if owner is not None:
        candidates = [
            c
            for c in candidates
            if c.container is not None and (c.container == owner or c.container.endswith(f".{owner}"))
        ]
    # A script in a dot directory answers for no name the application defines.
    candidates = [c for c in candidates if not in_dot_dir(c.file)] or list(candidates)
    if owner is not None:
        return candidates
    top = [c for c in candidates if c.scope == "module"]
    return top if len(top) == 1 else list(candidates)


_NO_LIMIT_GIVEN = object()


def _limit(value: str) -> int | None:
    if value == "all":
        return None
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of files (0 or more) or 'all'")
    return number


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help='a Python or TypeScript name: "current_user", "Store.call", "accounts.list"')
    parser.add_argument("--callers", action="store_true", help="who calls it, instead of where it is used")
    parser.add_argument("--at", metavar="PATH:LINE", help="the line of its definition or of one use; picks the symbol")
    parser.add_argument("--file-hint", metavar="GLOB", help="part of the path of the file that defines it")
    parser.add_argument("--side", choices=("backend", "frontend", "both"), default="both")
    parser.add_argument(
        "--limit", type=_limit, default=_NO_LIMIT_GIVEN, metavar="N|all", help=f"files listed (default {DEFAULT_FILES})"
    )
    parser.add_argument("--json", action="store_true")


def run(args: argparse.Namespace, context: Context) -> int:
    """Exit 0 for an answer, proven or not; 1 when the name is not found or ambiguous; 2 for a usage error."""
    from stack_intel import presenters, provision, queries
    from stack_intel.analysis_runtime import AnalysisFailed, AnalysisRuntime
    from stack_intel.config import ConfigFile

    if args.at is not None and parse_at(args.at) is None:
        print(printable(f"stack-intel: refs: --at {args.at!r} is not PATH:LINE"), file=sys.stderr)
        return 2
    view: View = "callers" if args.callers else "references"
    # A first-use install of TypeScript runs far past the deadline, so `refs` never starts one: without
    # TypeScript a question answers as it does without a runtime, naming `stack-intel setup`.
    environment = {**os.environ, provision.NO_AUTO_ENV: "1"}
    find = functools.partial(provision.find_toolchain, env=environment)
    runtime = AnalysisRuntime(
        context.repo_root, ConfigFile.locate(context.repo_root, args.config), [], find_toolchain=find
    )
    try:
        answer = runtime.symbol_refs(args.name, view=view, at=args.at, file_hint=args.file_hint, side=args.side)
    except AnalysisFailed as exc:
        print(printable(f"stack-intel: refs: {exc.message}"), file=sys.stderr)
        return 2
    explicit = args.limit is not _NO_LIMIT_GIVEN
    result = queries.symbol_refs(answer, limit=args.limit if explicit else DEFAULT_FILES)
    body = presenters.navigation(result, budget=None if explicit else TEXT_BUDGET[view])
    print(presenters.envelope(body, "json" if args.json else "text", stale=False, analysis=result.analysis))
    return 1 if answer.status in ("not_found", "ambiguous") else 0
