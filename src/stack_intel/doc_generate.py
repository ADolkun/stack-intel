"""The generators of the ``routes``, ``commands``, ``settings`` and ``env`` region
kinds (``doc_regions``): ``generate(region, sources)`` is the text a region of
one of them holds, or ``Unavailable`` when what it reads is not complete.

The text is a function of the region's arguments and the tracked code, so two
runs on one tree give the same bytes: LF line ends, rows in a documented order,
no timestamps, absolute paths or tool versions, and table cells escaped (a pipe
is ``\\|``, a code span is fenced with more backticks than its text holds, a
newline is a space). A generator never writes a table it knows to be partial:

- ``routes``: the table of the backend routes under ``prefix=`` (all of them
  without it), sorted by path, then method, then handler, so two mounts of one
  method and path stay in a fixed order. It is unavailable while the route
  analysis has a gap that can hide, move or change a route, unless the gap names a
  path (an unresolved include, an ASGI mount) that does not overlap ``prefix=``,
  and when no route is found. ``side=frontend`` lists the frontend's pages and
  files it serves, by path then file.
- ``commands``: one bullet per public command of ``file=``, in definition
  order; unavailable when the file can define commands it does not show.
- ``settings``: the variables of one pydantic-settings class, in field order
  (``settings_class``).
- ``env``: the environment names read through a literal in tracked code, each with
  the files that read it (never lines, which an unrelated edit would move),
  sorted by name (``env_reads``); unavailable while any tracked code in scope
  reads the environment in a way that names no literal.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stack_intel import env_reads, mise_tasks
from stack_intel.definition_files import Target, Unreadable
from stack_intel.doc_regions import Region, Unavailable, options
from stack_intel.doc_report import RouteRow
from stack_intel.doc_rules import NEXT_APP_UNREAD, FrontendPage
from stack_intel.file_reads import read_regular_file
from stack_intel.just_recipes import is_justfile_name, just_file_from_bytes, ordered_recipes_of
from stack_intel.make_targets import MAKEFILE_NAMES, read_make_targets
from stack_intel.package_manifest import ordered_scripts, package_manager_field
from stack_intel.problems import Problem, gap_text, hidden_under, listed, may_hide_routes
from stack_intel.repo_files import RepoFiles
from stack_intel.settings_class import COMPUTED, REQUIRED, SettingsClasses
from stack_intel.task_tasks import OVERRIDE_NAMES, TASKFILE_NAMES, task_file_from_bytes

_LOCKFILES = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}
_PACKAGE_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_CLASS_WITH_BASES = re.compile(rb"^[ \t]*class\s+\w+\s*\(\s*[^)\s]", re.MULTILINE)
_CHARACTER_REFERENCE = re.compile(r"&(?=(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);)")


@dataclass(frozen=True)
class Sources:
    """What the generators read, as one report holds it. ``routes`` are the backend routes of the
    analysis (tracked files only) and ``route_gaps`` the limitations and diagnostics that can hide, move or change
    one, or ``routes_error`` when that analysis raised; ``pages`` are the frontend's pages with the
    ``page_problems`` and ``page_skipped`` that say what the reader could not list, ``pages_kind``
    its ``[frontend.pages] kind`` (None without ``[frontend]``); ``import_roots`` are the directories
    an absolute import resolves from.
    """

    root: Path
    files: RepoFiles
    import_roots: tuple[str, ...]
    backend_configured: bool = True
    routes: tuple[RouteRow, ...] = ()
    route_gaps: tuple[Mapping[str, Any], ...] = ()
    routes_error: str | None = None
    pages: tuple[FrontendPage, ...] = ()
    pages_available: bool = True
    pages_kind: str | None = None
    page_problems: tuple[Problem, ...] = ()
    page_skipped: tuple[str, ...] = ()


def generate(region: Region, sources: Sources) -> str | Unavailable:
    """The body of ``region`` (a region of a kind this module generates), lines joined with ``\\n``,
    with one blank line inside each marker.
    """
    body = _GENERATORS[region.kind](options(region.args), sources)
    if isinstance(body, Unavailable):
        return body
    try:
        body.encode("utf-8")
    except UnicodeEncodeError:
        # A name written as an escape in the code (`"\ud800"`) is a lone surrogate, which no file can hold.
        return Unavailable("the text holds a character that cannot be written as UTF-8; find it in the code it reads")
    return f"\n{body}\n"


# ── Escaping ─────────────────────────────────────────────────────────────


def code_span(text: str) -> str:
    """``text`` as one Markdown code span, whatever backticks it holds."""
    text = " ".join(text.split())
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def cell(text: str) -> str:
    """``text`` as a code span in a table cell: a pipe would end the cell, so it is escaped."""
    return code_span(text).replace("|", "\\|") if text.strip() else ""


def prose(text: str) -> str:
    """A definition's own sentence as one line of Markdown that cannot open a comment or a tag
    or turn an ``&name;`` into a character.
    """
    return _CHARACTER_REFERENCE.sub("&amp;", " ".join(text.split())).replace("<", "&lt;")


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [f"| {' | '.join(header)} |", f"|{'|'.join(' --- ' for _ in header)}|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return "\n".join(lines)


# ── routes ───────────────────────────────────────────────────────────────


def _segments(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def _overlaps(first: str, second: str) -> bool:
    """Whether a route at one path may be under the other: one is a prefix of the other by whole
    segments, and a ``{parameter}`` matches any segment.
    """
    return all(a == b or "{" in a or "{" in b for a, b in zip(_segments(first), _segments(second), strict=False))


def _under(path: str, prefix: str | None) -> bool:
    return prefix is None or path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _blocks(gap: Mapping[str, Any], prefix: str | None) -> bool:
    if not may_hide_routes(gap):
        return False
    named = hidden_under(gap)
    return prefix is None or named is None or _overlaps(prefix, named)


def routes(given: Mapping[str, str], sources: Sources) -> str | Unavailable:
    prefix = given.get("prefix")
    if given.get("side", "backend") == "frontend":
        return _pages(prefix, sources)
    if not sources.backend_configured:
        return Unavailable("the config has no [backend] table, so no routes are analyzed; add [backend]")
    if sources.routes_error is not None:
        return Unavailable(f"the route analysis failed: {sources.routes_error}", failed=True)
    blocking = sorted(
        (gap for gap in sources.route_gaps if _blocks(gap, prefix)),
        key=lambda gap: (str(gap.get("file")), gap.get("line") or 0, str(gap.get("kind"))),
    )
    if blocking:
        scope = f"under {prefix}" if prefix else "in the table"
        return Unavailable(
            f"the route analysis cannot see every route {scope} ({gap_text(blocking)}); "
            "see `stack-intel dump di` for each, and fix them or narrow the region with prefix="
        )
    found = {
        (row.path, row.method, row.handler_id or row.handler) for row in sources.routes if _under(row.path, prefix)
    }
    if not found:
        return Unavailable(f"no route is found {f'under {prefix}' if prefix else 'in the analysis'}; check prefix=")
    return _table(
        ("Method", "Path", "Handler"),
        [(cell(method), cell(path), cell(handler)) for path, method, handler in sorted(found)],
    )


def _problem_text(problem: Problem) -> str:
    where = (
        f" at {problem.file}:{problem.line}"
        if problem.file and problem.line
        else f" at {problem.file}"
        if problem.file
        else ""
    )
    return f"{problem.kind}{where}"


def _pages(prefix: str | None, sources: Sources) -> str | Unavailable:
    if sources.pages_kind is None:
        return Unavailable("the config has no [frontend] table, so there are no pages to list; add [frontend]")
    if sources.pages_kind == "none":
        return Unavailable(
            "[frontend.pages] kind is `none`, so the pages are not read; set it to next-app or react-router"
        )
    unread = [problem.file for problem in sources.page_problems if problem.kind == NEXT_APP_UNREAD]
    if unread:
        return Unavailable(
            f"the Next.js app directory {unread[0]} is a symlink or a submodule, so its pages are not read; "
            "list them by hand outside the region"
        )
    gaps = sorted(_problem_text(problem) for problem in sources.page_problems) + sorted(sources.page_skipped)
    if gaps:
        return Unavailable(
            f"the frontend's pages cannot all be listed ({listed(gaps)}); fix them or narrow the region with prefix="
        )
    if not sources.pages_available:
        return Unavailable("the frontend's pages could not be read (see the limitation doc-check prints)")
    found = {(page.display, page.file) for page in sources.pages if _under(page.display, prefix)}
    if not found:
        return Unavailable(f"no page is found {f'under {prefix}' if prefix else 'in the frontend'}; check prefix=")
    return _table(("Path", "File"), [(cell(path), cell(file)) for path, file in sorted(found)])


# ── commands ─────────────────────────────────────────────────────────────


def commands(given: Mapping[str, str], sources: Sources) -> str | Unavailable:
    rel = posixpath.normpath(given["file"])
    if rel not in sources.files.tracked or rel not in sources.files.files:
        return Unavailable(
            f"{rel} is not a tracked file; name a Makefile, package.json, mise config, justfile or Taskfile that git"
            " tracks"
        )
    try:
        data = read_regular_file(sources.root / rel, sources.root)
    except OSError as exc:
        return Unavailable(f"{rel} could not be read ({exc.strerror or type(exc).__name__})")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return Unavailable(f"{rel} is not UTF-8")
    name = posixpath.basename(rel)
    if name in MAKEFILE_NAMES:
        result = _make(rel, text)
    elif name == "package.json":
        result = _package(rel, data, sources)
    elif mise_tasks.config_file(rel) is not None:
        result = _mise(rel, data, sources)
    elif is_justfile_name(name):
        result = _just(rel, data)
    elif name in TASKFILE_NAMES:
        result = _task(rel, data, sources)
    else:
        return Unavailable(
            f"{rel} is not a Makefile, a package.json, a mise config, a justfile or a Taskfile, the files this kind reads"
        )
    if isinstance(result, Unavailable):
        return result
    prefix, targets = result
    directory = posixpath.dirname(rel)
    lead = f"cd {shlex.quote(directory)} && " if directory else ""
    lines = [
        f"- {code_span(lead + prefix + target.name)}" + (f": {prose(target.description)}" if target.description else "")
        for target in targets
        if not target.private
    ]
    return "\n".join(lines) if lines else Unavailable(f"{rel} defines no public commands")


def _make(rel: str, text: str) -> tuple[str, list[Target]] | Unavailable:
    read = read_make_targets(text)
    if read.opaque is not None:
        return Unavailable(f"{rel} {read.opaque}, so its targets may not all be listed")
    return "make ", list(read.ordered)


def _just(rel: str, data: bytes) -> tuple[str, list[Target]] | Unavailable:
    read = just_file_from_bytes(rel, data)
    if isinstance(read, Unreadable):
        return Unavailable(read.reason)
    if read.opaque is not None:
        return Unavailable(f"{rel}: {read.opaque}, so its recipes may not all be listed")
    if read.imports or read.modules:
        return Unavailable(f"{rel} imports files or declares modules, so its recipes may not all be listed")
    if read.unread_docs:
        return Unavailable(f"{rel} has a [doc] attribute whose text is not a plain string")
    return "just ", ordered_recipes_of(read)


def _task(rel: str, data: bytes, sources: Sources) -> tuple[str, list[Target]] | Unavailable:
    read = task_file_from_bytes(rel, data)
    if isinstance(read, Unreadable):
        return Unavailable(read.reason)
    if read.opaque is not None:
        return Unavailable(f"{rel}: {read.opaque}, so its tasks may not all be listed")
    if read.includes:
        return Unavailable(f"{rel} includes other Taskfiles, so its tasks may not all be listed")
    directory = posixpath.dirname(rel)
    if override := next((n for n in OVERRIDE_NAMES if posixpath.join(directory, n) in sources.files.files), None):
        return Unavailable(f"{posixpath.join(directory, override)} overrides {rel}, so its tasks may not all be listed")
    return "task ", [Target(task.name, task.description, task.internal) for task in read.tasks]


def _package(rel: str, data: bytes, sources: Sources) -> tuple[str, list[Target]] | Unavailable:
    scripts = ordered_scripts(rel, data)
    declared = package_manager_field(rel, data)
    if isinstance(scripts, Unreadable):
        return Unavailable(scripts.reason)
    if isinstance(declared, Unreadable):
        return Unavailable(declared.reason)
    manager = _manager(rel, declared, sources)
    return manager if isinstance(manager, Unavailable) else (f"{manager} run ", scripts)


def _manager(rel: str, declared: str | None, sources: Sources) -> str | Unavailable:
    """The package manager of ``rel``: the ``packageManager`` field or the one lockfile of its own
    directory, else of the nearest directory above it (a workspace package) that has either.
    """
    start = directory = posixpath.dirname(rel)
    while True:
        field = declared
        if directory != start:
            manifest = posixpath.join(directory, "package.json")
            field = None
            if manifest in sources.files.tracked and manifest in sources.files.files:
                try:
                    field = package_manager_field(manifest, read_regular_file(sources.root / manifest, sources.root))
                except OSError as exc:
                    return Unavailable(f"{manifest} could not be read ({exc.strerror or type(exc).__name__})")
                if isinstance(field, Unreadable):
                    return Unavailable(field.reason)
        if field is not None:
            return field if field in _PACKAGE_MANAGERS else _no_manager(rel)
        locks = {
            _LOCKFILES[posixpath.basename(path)]
            for path in sources.files.tracked
            if posixpath.dirname(path) == directory and posixpath.basename(path) in _LOCKFILES
        }
        if len(locks) > 1:
            where = directory or "the repository root"
            return Unavailable(f"{where} holds lockfiles of {' and '.join(sorted(locks))}, so {rel} may run on either")
        if locks:
            return next(iter(locks))
        if not directory:
            return _no_manager(rel)
        directory = posixpath.dirname(directory)


def _no_manager(rel: str) -> Unavailable:
    return Unavailable(
        f'{rel} does not say which package manager runs its scripts; set "packageManager" in it or in a package.json '
        "above it (`bun@1.4.5`, `npm@11`, `pnpm@10`, `yarn@4`), or keep one lockfile beside it"
    )


def _mise(rel: str, data: bytes, sources: Sources) -> tuple[str, list[Target]] | Unavailable:
    read = mise_tasks.mise_file_from_bytes(rel, data)
    if isinstance(read, Unreadable):
        return Unavailable(read.reason)
    if read.opaque is not None:
        return Unavailable(f"{read.opaque}, so its tasks may not all be listed")
    if read.declares_includes:
        return Unavailable(f"{rel} sets [task_config] includes, so its tasks come from other files")
    owner = mise_tasks.config_owner(rel)
    if any(
        (entry := mise_tasks.task_dir_entry(path)) is not None and entry[0] == owner for path in sources.files.tracked
    ):
        return Unavailable(f"the directory of {rel} also holds file tasks, which this list would leave out")
    return "mise run ", list(read.ordered)


# ── settings ─────────────────────────────────────────────────────────────


def settings(given: Mapping[str, str], sources: Sources) -> str | Unavailable:
    found = SettingsClasses(sources.root, sources.files.tracked, sources.import_roots).read(given["class"])
    if isinstance(found, Unavailable):
        return found
    return _table(
        ("Variable", "Type", "Default"),
        [
            (
                cell(setting.variable),
                cell(setting.type),
                setting.default if setting.default in (REQUIRED, COMPUTED) else cell(setting.default),
            )
            for setting in found
        ],
    )


# ── env ──────────────────────────────────────────────────────────────────


def env(given: Mapping[str, str], sources: Sources) -> str | Unavailable:
    under = given.get("under")
    prefix = None if under is None else posixpath.normpath(under).rstrip("/") + "/"
    read_in: dict[str, set[str]] = {}
    unseen: list[str] = []
    scanned = [
        rel
        for rel in sorted(sources.files.tracked & sources.files.files)
        if env_reads.is_scanned(rel) and (prefix is None or rel.startswith(prefix))
    ]
    contents: dict[str, bytes] = {}
    for rel in scanned:
        try:
            data = read_regular_file(sources.root / rel, sources.root)
        except OSError as exc:
            unseen.append(f"{rel} could not be read ({exc.strerror or type(exc).__name__})")
            continue
        contents[rel] = data
        reads = env_reads.env_reads(rel, data)
        for name in reads.names:
            read_in.setdefault(name, set()).add(rel)
        unseen.extend(f"{rel}:{line} {why}" for line, why in reads.unseen)
    unseen.extend(_settings_reads(sources, contents, read_in))
    unseen = list(dict.fromkeys(unseen))
    if unseen:
        return Unavailable(
            f"the table would leave out reads it cannot name ({listed(unseen)}); "
            "narrow the region with under=<directory>, or name the variable in a literal"
        )
    if not read_in:
        return Unavailable(f"no environment variable is read through a literal{f' under {under}' if under else ''}")
    return _table(
        ("Variable", "Read in"),
        [(cell(name), ", ".join(cell(rel) for rel in sorted(read_in[name]))) for name in sorted(read_in)],
    )


def _settings_reads(sources: Sources, contents: Mapping[str, bytes], read_in: dict[str, set[str]]) -> list[str]:
    """Adds the variables of the pydantic-settings classes of the Python files in ``contents`` to
    ``read_in``, with the file that defines each; what stops a class from being read is returned.
    """
    classes = SettingsClasses(sources.root, sources.files.tracked, sources.import_roots)
    problems: list[str] = []
    for rel, data in contents.items():
        if not rel.endswith(".py") or not _CLASS_WITH_BASES.search(data):
            continue
        found = classes.scan(rel)
        problems.extend(found.problems)
        module = classes.module_of(rel)
        for name, line in found.settings:
            if module is None:
                problems.append(f"{rel}:{line} {name} is not under an import root, so its variables cannot be read")
                continue
            read = classes.read(f"{module}:{name}")
            if isinstance(read, Unavailable):
                problems.append(f"{rel}:{line} {read.reason}")
                continue
            for setting in read:
                read_in.setdefault(setting.variable, set()).add(rel)
    return problems


_GENERATORS: Mapping[str, Callable[[Mapping[str, str], Sources], str | Unavailable]] = {
    "routes": routes,
    "commands": commands,
    "settings": settings,
    "env": env,
}
KINDS = frozenset(_GENERATORS)
