"""How the docs check resolves one reference: a link and its anchor, a
repository path, a backend route or a code symbol.

Everything a resolver needs is in an immutable ``ResolutionContext``, built
once per report from the injected inputs (git-visible files, routes, symbol
rows, the config), plus two accessors the report passes in: a doc's Markdown
facts (for anchors) and the identifier words of tracked code (for symbols),
both read and cached by ``doc_refs``. A resolver reads no file, runs no git and
keeps no state between references, so the same context and inputs always give
the same verdict. ``doc_refs`` walks the docs, dispatches each reference here,
settles the git-ignored paths, applies the ignore entries and builds the report.
"""

from __future__ import annotations

import bisect
import contextlib
import functools
import json
import posixpath
import re
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from types import MappingProxyType
from typing import Any, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

from stack_intel.agent_globs import MAX_GLOB_LENGTH, GlobMatcher, literal_directory, path_glob
from stack_intel.agent_names import NO_NAMES, AgentNames
from stack_intel.bun_declared import BUN_VERSION_FILES, BunDeclaration, era_of
from stack_intel.cargo_manifest import CargoProject, CargoReader
from stack_intel.code_paths import (
    PY_SUFFIXES,
    TS_SUFFIXES,
    directories_of,
    holds_word,
    in_dot_dir,
    is_claim_file,
    is_under,
)
from stack_intel.code_words import (
    BUILTIN_WORDS,
    EMPTY,
    CodeWords,
    LenientWords,
    ModuleBindings,
    bound_by_module,
    named_owner,
    open_module,
    union,
)
from stack_intel.definition_files import Unreadable
from stack_intel.doc_claims import (
    STRONG_FORMS,
    calls_at_import,
    history_doc,
    implicit_member,
    last_identifier,
    opens_names,
    qualifier_open,
    qualifiers,
    sentence_alternatives,
    sentence_doubt,
)
from stack_intel.doc_commands import (
    CARGO_BUILT_IN_ALIASES,
    PACKAGE_MANIFEST,
    PACKAGE_RUNNERS,
    UNKNOWN_DIR,
    CommandMention,
    cargo_mentions,
    command_directories,
    command_mentions,
    name_words,
    written_words,
)
from stack_intel.doc_context import (
    creation_cue,
    denial_cue,
    other_repository,
    relatively_imported,
    removal_cue,
    span_doubt,
)
from stack_intel.doc_history import history_context, is_adr
from stack_intel.doc_report import Reference, RouteRow
from stack_intel.doc_rules import (
    BROKEN_STATUSES,
    CATCH,
    CATCH_OPT,
    CLASS_KINDS,
    FRAMEWORK_PATHS,
    GO_EXTENSIONS,
    GO_FILE_NAMES,
    HOME_OTHER_USER,
    HOME_UNMAPPED,
    KNOWN_EXTENSIONS,
    KNOWN_FILE_NAMES,
    NO_BINDINGS,
    NO_PAGES,
    OPTIONAL_MANIFESTS,
    PARAM,
    RUST_EXTENSIONS,
    RUST_FILE_NAMES,
    STAGE,
    VERSION_FILE_NAMES,
    WILD,
    DocRefsConfig,
    FrontendPage,
    PageSet,
    PathForm,
    RouteMention,
    SymbolMention,
    added_prefix_variants,
    agent_kinds,
    agent_name,
    declared_names,
    expand_braces,
    glob_could_fit,
    go_import_name,
    go_qualified,
    has_glob,
    has_known_extension,
    has_route_placeholder,
    has_segment_glob,
    has_skip_dir,
    is_camel_case,
    is_dunder,
    is_example_path,
    is_example_symbol,
    is_external_href,
    is_id_like,
    is_markdown,
    is_placeholder_path,
    is_root_catch_all,
    is_upper_fragment,
    is_written_pattern,
    match_segments,
    match_suffix,
    mention_segments,
    methods_compatible,
    normalize_repo_path,
    omitted_prefix_variants,
    path_tokens,
    path_variants,
    qualifiers_match,
    route_path_variants,
    route_root,
    route_tail,
    run_on_literal,
    serves_whole,
    shell_words,
    slash_command,
    split_path_token,
    strict_prefix,
    strict_suffix,
    strict_window,
    symbol_tier,
)
from stack_intel.doc_sites import STARLIGHT_ANCHORS, Site, SiteHit
from stack_intel.doc_universe import PlainWords
from stack_intel.file_reads import read_regular_file
from stack_intel.git_history import repository_slug
from stack_intel.go_modules import BUILT_IN_TOOLS, GoProject, GoReader
from stack_intel.just_recipes import JUSTFILE_LOWER_NAMES, JustProject, JustReader, Step
from stack_intel.just_recipes import Unsettled as JustUnsettled
from stack_intel.make_targets import MAKEFILE_NAMES, MakeTargets, strip_dot_slash
from stack_intel.markdown_facts import CodeSpan, DocFacts, Fence, FileClaim, Link, match_anchor
from stack_intel.mise_tasks import MiseFile, config_file, config_owner, file_task_names, task_dir_entry
from stack_intel.native_symbols import (
    NATIVE_LANGUAGES,
    NO_NATIVE,
    RUST_PATH_ANCHORS,
    NativeIndex,
    go_package_dirs,
    tracks_go,
    tracks_rust,
)
from stack_intel.package_manifest import Workspaces
from stack_intel.platform_classes import BROWSER_CLASSES, PYTHON_CLASSES, PYTHON_DOTTED
from stack_intel.platform_names import JS_GLOBALS, NODE_MODULES, OPEN_NAMESPACES
from stack_intel.problems import Problem, diagnostic, gap_text, hidden_under
from stack_intel.repo_files import RepoFiles, Unfollowed
from stack_intel.route_matching import LeadingSegments
from stack_intel.symbol_row import SymbolRow
from stack_intel.task_tasks import TASK_LOWER_NAMES, TaskProject, TaskReader
from stack_intel.task_tasks import Unsettled as TaskUnsettled
from stack_intel.tracked_ignores import TrackedIgnores

PYPROJECT = "pyproject.toml"
_INDEX_NAMES: tuple[str, ...] = ("readme.md", "index.md")
# A bracket may be a glob class, as `fnmatch` reads it (`_class_reading`); the literal reading comes first.
# A bracket holds no `[`, so a run of `[` is scanned once, not once per bracket.
_OTHER_USER_HOME_RE = re.compile(r"~[A-Za-z_][A-Za-z0-9_.-]*/")
# The folders Claude Code fills into a path, written only this way.
_AGENT_FOLDER = re.compile(r"\A\$\{(CLAUDE_SKILL_DIR|CLAUDE_PLUGIN_ROOT)\}(?=/|\Z)")
_PLUGIN_PARTS = ("commands", "skills", "agents", "hooks")
_GLOB_CHARS = re.compile(r"\[[^\]/\[]+\]|[*?]")
_CLASS_RE = re.compile(r"\[[^\]/\[]+\]")
MAY_BE_GENERATED = "so it may be generated"
NO_FIRST_DIRECTORY = "its first directory is not in the repository"
_SAID_REMOVED = "the sentence says it was removed, and git history shows it"
_PATTERN_NAME = "it reads as a pattern, and the repository never had it"
_DENIED = "its sentence says there is no such thing"
_LINK_NAME = "it names the target of the link it is the text of"
_IMPORTED = "an import in its sentence names it, relative to the importing module rather than the doc"
_QUOTED_RE = re.compile(r"""(['"])([^'"\n]*)\1""")
_INNER_SPACE_RE = re.compile(r"\S\s")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=\S*")
_PROMPT_LINE_RE = re.compile(r"\s*[$%]\s")
_HEREDOC_LINE_RE = re.compile(r"(?<!<)<<(?!<)")
_CD_LINE_RE = re.compile(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])")
# `Path.exists` raises ValueError for a NUL byte in the name.
_EXISTS_ERRORS: tuple[type[Exception], ...] = (OSError, ValueError)

FactsReader = Callable[[str], "DocFacts | None"]
SiteReader = Callable[[str], "Site | None"]
WordsReader = Callable[[], CodeWords]
ModulesReader = Callable[[], ModuleBindings]
LenientReader = Callable[[], LenientWords]
# Each git-visible untracked code file → its identifier words.
UntrackedWordsReader = Callable[[], Mapping[str, CodeWords | PlainWords]]
NO_LENIENT = LenientWords(EMPTY)
AgentNamesReader = Callable[[], AgentNames]
ScriptsReader = Callable[[str], "frozenset[str] | Unreadable"]
MakeReader = Callable[[str], "MakeTargets | Unreadable"]
MiseReader = Callable[[str], "MiseFile | Unreadable"]
# Whether a directory's tracked .npmrc sets if-present.
NpmrcReader = Callable[[str], "bool | Unreadable"]
WorkspacesReader = Callable[[str], "Workspaces | Unreadable"]
# The Bun versions a tracked file declares (`bun_declared`).
BunReader = Callable[[str], "tuple[BunDeclaration, ...] | Unreadable"]
# The `[project.scripts]` and `[project.gui-scripts]` names of a pyproject.toml.
PyprojectReader = Callable[[str], "frozenset[str] | Unreadable"]
# The text of a tracked file, None when it cannot be read as text.
TextReader = Callable[[str], "str | None"]
# The slugs of the repository's own remotes (`git_history.remote_slugs`).
RemotesReader = Callable[[], Collection[str]]
# The paths this repository deleted, committed or not, None where the history may be cut off.
RemovedReader = Callable[[], "PathHistory | None"]


class PathHistory:
    """The file paths deleted by commits reachable from HEAD or not yet committed, sorted, so a
    path, a directory, a path's tail or a glob is looked up without another git call.
    """

    def __init__(self, removed: Iterable[str]) -> None:
        self._paths = sorted(removed)
        by_name: dict[str, set[str]] = {}
        for path in self._paths:
            parts = path.split("/")
            for end in range(1, len(parts) + 1):
                by_name.setdefault(parts[end - 1], set()).add("/".join(parts[:end]))
        self._by_name = by_name
        self._folded: PathHistory | None = None

    def folded(self) -> PathHistory:
        """The same history with every path in lower case, built on first use."""
        if self._folded is None:
            self._folded = PathHistory(path.lower() for path in self._paths)
        return self._folded

    def had(self, path: str) -> bool:
        """Whether history deleted the file ``path``, or a file under the directory ``path``."""
        target = path.rstrip("/")
        index = bisect.bisect_left(self._paths, target)
        if index < len(self._paths) and self._paths[index] == target:
            return True
        under = target + "/"
        index = bisect.bisect_left(self._paths, under, index)
        return index < len(self._paths) and self._paths[index].startswith(under)

    def ended(self, tail: str) -> bool:
        """Whether history deleted a file that is ``tail`` or ends with ``/tail``, or one under such a directory."""
        tail = tail.rstrip("/")
        return any(
            path == tail or path.endswith("/" + tail) for path in self._by_name.get(posixpath.basename(tail), ())
        )

    def matched(self, pattern: str) -> bool:
        """Whether history deleted a file the glob ``pattern`` matches, a bracket read as a class or literally.
        Only the paths starting with its literal head are read.
        """
        head = _GLOB_CHARS.split(pattern, 1)[0]
        start = bisect.bisect_left(self._paths, head)
        for matcher in _glob_readings(pattern):
            for index in range(start, len(self._paths)):
                path = self._paths[index]
                if not path.startswith(head):
                    break
                if matcher.matches(path):
                    return True
        return False


def _anchored(pattern: str) -> bool:
    """A glob whose matches all sit under its literal first directory: no ``**``, and no wildcard in the
    first segment.
    """
    return "**" not in pattern and not _is_pattern(pattern.split("/", 1)[0])


def _class_reading(path: str) -> bool:
    """Whether ``path``'s brackets may also be read as glob classes: the path has ``*`` or ``?``, or a
    bracket holds a range or a negation, and no bracket is a whole segment. A Next.js dynamic segment
    (``app/[id]/page.tsx``, ``[...slug]``, ``[[...x]]``) is a name, never a class.
    """
    brackets = [match.group(0)[1:-1] for match in _CLASS_RE.finditer(path)]
    if not brackets:
        return False
    if any(segment.startswith("[") and segment.endswith("]") for segment in path.split("/")):
        return False
    return has_glob(path) or any(_class_syntax(inner) for inner in brackets)


def _class_syntax(inner: str) -> bool:
    """A bracket holding ``inner`` is a negation (``[!x]``, ``[^x]``) or a range (``[1-9]``); ``[id]`` or
    ``[locale]`` alone reads as a name.
    """
    return inner[0] in "!^" or "-" in inner[1:-1]


def _is_pattern(path: str) -> bool:
    return has_glob(path) or _class_reading(path)


def _glob_readings(pattern: str) -> list[GlobMatcher]:
    """``pattern`` with brackets literal, then, where ``_class_reading`` allows it, read as classes."""
    readings = [path_glob(pattern)]
    if _class_reading(pattern):
        with contextlib.suppress(re.error):
            readings.append(path_glob(pattern, classes=True))
    return readings


_UNTRACKED_SHOWN = 3


def untracked_files_text(files: Iterable[str], verb: str) -> str:
    """Why a finding that git-visible untracked ``files`` may overturn is ``not_checked``."""
    names = sorted(set(files))
    shown = ", ".join(names[:_UNTRACKED_SHOWN])
    if len(names) > _UNTRACKED_SHOWN:
        shown += f" and {len(names) - _UNTRACKED_SHOWN} more"
    one = len(names) == 1
    return (
        f"{shown} may {verb} it but {'is' if one else 'are'} not tracked by git; "
        f"run git add on {'it' if one else 'them'} to check it"
    )


def untracked_path(repo: RepoFiles, file: str | None) -> bool:
    """``file`` names a repository path git does not track: CI's checkout has
    no such file, so a problem, route or page that comes from it would make a
    local report differ from CI's.

    A real path is one that exists under the repository root, or a
    path-shaped name (one with a ``/``) in a directory git lists. Anything
    else (no file, a tracked file or directory, a module name such as
    ``service_backend.main``, a path outside the repository) is not one, so
    a problem that names it is kept.
    """
    if not file or file in repo.tracked or file in repo.dirs:
        return False
    if file.startswith("/") or ".." in file.split("/"):
        return False
    if "/" in file and posixpath.dirname(file) in repo.dirs:
        return True
    try:
        return repo.on_disk(file)
    except _EXISTS_ERRORS:
        return False


@dataclass
class Draft:
    """A reference while it is being resolved; ``freeze`` makes the
    ``Reference`` the report keeps.
    """

    doc: str
    line: int
    kind: str
    text: str
    context: str
    target: str | None = None
    status: str = "ok"
    detail: str | None = None
    checked: bool = True
    defined_in: tuple[str, ...] = ()
    route: tuple[str | None, str] | None = None
    # A link's href as written, when percent-decoding changed it: an ignore
    # entry may name either form.
    raw_text: str | None = None
    # Paths to ask `git check-ignore` about before a `missing` verdict stands.
    pending: tuple[str, ...] = field(default=())
    # Every path a `missing` path or link was looked for at, in the order tried.
    tried: tuple[str, ...] = field(default=())
    fix: str | None = None
    # An `ambiguous` tail among literal live routes: a route that is not visible only adds a candidate.
    literal: bool = False
    # A verdict that a frontend page decided: a route that is not visible could still outrank the page.
    page_decided: bool = False
    # A command of a code span that English reads too (`CommandMention.prose_span`): the span.
    prose_span: str | None = None
    # The untracked files a `not_checked` verdict says may satisfy the reference (`untracked_files_text`).
    untracked: tuple[str, ...] = ()
    # The `[docs.home_paths]` entry (key, directory) a `~/` path was read through.
    home: tuple[str, str] | None = None
    # What the analysis could not read that may serve a `not_checked` route.
    unread: tuple[str, ...] = ()
    # Fails but for its doc being a record of past work.
    recorded: bool = False
    # False for a failing reference that no rename, removal or similar name was found for (``doc_fixes``).
    evidence: bool = True
    # A missing name that no line of code holds or held (``doc_fixes``).
    absent: bool = False

    def set_untracked(self, files: Iterable[str], verb: str) -> Draft:
        self.untracked = tuple(sorted(set(files)))
        self.target, self.defined_in = None, ()
        return self.set("not_checked", untracked_files_text(self.untracked, verb), checked=False)

    def set(self, status: str, detail: str | None = None, *, checked: bool | None = None) -> Draft:
        self.status = status
        self.detail = detail
        if checked is not None:
            self.checked = checked
        return self

    def freeze(self) -> Reference:
        return Reference(
            doc=self.doc,
            line=self.line,
            kind=self.kind,
            text=self.text,
            context=self.context,
            target=self.target,
            status=self.status,
            detail=self.detail,
            checked=self.checked,
            defined_in=self.defined_in,
            route=self.route,
            fix=self.fix,
            unread=self.unread,
            in_record=self.recorded,
            evidence=self.evidence,
            absent=self.absent,
        )


def class_heads(rows: Sequence[SymbolRow], backend_prefix: str | None) -> frozenset[str]:
    """The class names whose ``Class.attr`` mentions are tier A, so one that
    resolves nowhere is ``missing``: with ``[backend]`` (``backend_prefix``:
    ``""`` is the whole repository) every Python class under the backend root.
    Without it there are none. The index does not see every way a class gets
    attributes (``obj = cls(); obj.x = 1``, ``setattr``, ``__dict__`` writes,
    ``exec``, argparse namespaces), so without a backend to vouch for a class a
    miss is never proven.
    """
    if backend_prefix is None:
        return frozenset()
    return frozenset(
        row.name
        for row in rows
        if row.kind in CLASS_KINDS
        and row.language == "python"
        and row.file.startswith(backend_prefix)
        and not in_dot_dir(row.file)
    )


@dataclass(frozen=True)
class ResolutionContext:
    """One report's inputs and the indexes derived from them. Routes, pages
    and symbols of untracked files are already dropped (``untracked_path``),
    as are symbols of the checker's own files. Those of git-visible untracked
    files are kept apart (``untracked_routes`` and the like): a finding they
    could overturn is ``not_checked`` (``untracked_files_text``).
    """

    repo: RepoFiles
    config: DocRefsConfig
    routes: tuple[RouteRow, ...]
    unmounted: tuple[RouteRow, ...]
    symbols: tuple[SymbolRow, ...]
    # First path segments of every git-visible path, and of the paths under
    # each of the config's `path_roots`.
    top: frozenset[str]
    # Every git-visible file and directory, sorted.
    paths: tuple[str, ...]
    children: Mapping[str, frozenset[str]]
    dir_names: frozenset[str]
    by_basename: Mapping[str, tuple[str, ...]]
    # Directory → {lowercased README.md/index.md name → path}.
    markdown_in_dir: Mapping[str, Mapping[str, str]]
    pages: tuple[FrontendPage, ...]
    # False when the pages could not be read: a path only a page could satisfy is then not checked.
    pages_available: bool
    backend_roots: frozenset[str]
    gate_roots: frozenset[str]
    by_name: Mapping[str, tuple[SymbolRow, ...]]
    python_classes: frozenset[str]
    # Every class ``Class.attr`` may name a member of: the heads with ``[backend]``, every Python class without it.
    member_classes: frozenset[str]
    # Package directory → the names its `__init__.py` binds (`qualifiers_match`).
    package_bindings: Mapping[str, frozenset[str]]
    # Directories holding a tracked package.json.
    manifest_dirs: frozenset[str]
    # Directory → the tracked makefile GNU make reads there.
    makefiles: Mapping[str, str]
    # Directory → the tracked mise config files that configure it.
    mise_configs: Mapping[str, tuple[str, ...]]
    # Directory → the tracked files under its default mise task directories.
    mise_task_files: Mapping[str, tuple[str, ...]]
    # Directory → the names of the git-visible files directly in it.
    files_by_dir: Mapping[str, tuple[str, ...]]
    # Directory → the tracked pyproject.toml in it.
    pyprojects: Mapping[str, str]
    # A tracked file a makefile may be generated from (configure, CMakeLists.txt, Makefile.in).
    makefile_source: str | None
    # The names a bare mention of is checked as a file, and the extensions that make a path
    # (`KNOWN_FILE_NAMES` and `KNOWN_EXTENSIONS`, with Rust's or Go's in a repository that tracks
    # code of that language).
    file_names: frozenset[str]
    extensions: frozenset[str]
    native: NativeIndex
    # The repository tracks Rust or Go, whose macros and generated code define names no file shows.
    native_code: bool
    # The directories of its Go files: `internal/server.NewServer` names a Go package, not a file.
    go_dirs: frozenset[str]
    # Last segment → the tracked directories of that name.
    dirs_by_name: Mapping[str, tuple[str, ...]]
    untracked_routes: tuple[RouteRow, ...] = ()
    untracked_unmounted: tuple[RouteRow, ...] = ()
    untracked_pages: tuple[FrontendPage, ...] = ()
    untracked_symbols: tuple[SymbolRow, ...] = ()
    # What the resolvers could not do, for the report to say.
    problems: list[Problem] = field(default_factory=list)
    # What `listed` and `members` have answered.
    _listed: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict, init=False, repr=False)
    _members: dict[tuple[str, bool], tuple[SymbolRow, ...]] = field(default_factory=dict, init=False, repr=False)

    def listed(self, rule: str, name: str, rows: Callable[[], Iterable[SymbolRow]]) -> tuple[str, ...]:
        """``file:line`` of ``rows()``, by file and line, each once. ``rows`` follows from ``rule``, ``name``
        and this context alone, so it is read once for them: once per mention, the time grows with mentions
        times definitions.
        """
        if (found := self._listed.get((rule, name))) is None:
            ordered = sorted(rows(), key=lambda row: (row.file, row.line))
            found = self._listed[rule, name] = tuple(dict.fromkeys(row.location for row in ordered))
        return found

    def members(self, name: str, *, call: bool) -> tuple[SymbolRow, ...]:
        """The members of ``name`` a value may have (`SymbolResolver._members`), by file and line, read once."""
        if (found := self._members.get((name, call))) is None:
            rows = [
                row
                for row in self.by_name.get(name, ())
                if row.container and row.scope in ("class", "object") and (row.kind == "method" or not call)
            ]
            # A definition in a dot directory may make a mention resolve and never make one fail: a second
            # attribute of the name there does not make the application's one ambiguous.
            rows = [row for row in rows if not in_dot_dir(row.file)] or rows
            ordered = sorted(rows, key=lambda row: (row.file, row.line))
            found = self._members[name, call] = tuple(ordered) if call or len(rows) == 1 else ()
        return found

    def unread_link(self, doc: str, exc: Exception) -> None:
        """A diagnostic for a link of ``doc`` that the site's reading failed on, once per error."""
        problem = diagnostic("analysis_failed", stage=STAGE, step="resolve link", file=doc, exc=exc)
        if problem not in self.problems:
            self.problems.append(problem)

    @classmethod
    def build(
        cls,
        repo: RepoFiles,
        config: DocRefsConfig,
        routes: Sequence[RouteRow],
        unmounted: Sequence[RouteRow],
        symbols: Sequence[SymbolRow],
        package_bindings: Mapping[str, frozenset[str]] = NO_BINDINGS,
        page_set: PageSet = NO_PAGES,
        native: NativeIndex = NO_NATIVE,
        untracked_pages: Sequence[FrontendPage] = (),
    ) -> ResolutionContext:
        # Routes of untracked files are dropped as their symbol rows are.
        kept_routes = tuple(row for row in routes if not untracked_path(repo, row.file))
        kept_unmounted = tuple(row for row in unmounted if not untracked_path(repo, row.file))
        kept_symbols = tuple(
            row for row in (*symbols, *native.rows) if row.file in repo.tracked and not config.is_config_file(row.file)
        )
        untracked = repo.files - repo.tracked
        file_names, extensions = KNOWN_FILE_NAMES, KNOWN_EXTENSIONS
        if tracks_rust(repo.tracked):
            file_names, extensions = file_names | RUST_FILE_NAMES, extensions | RUST_EXTENSIONS
        if tracks_go(repo.tracked):
            file_names, extensions = file_names | GO_FILE_NAMES, extensions | GO_EXTENSIONS

        everything = repo.files | repo.dirs
        children = {
            prefix: frozenset(path[len(prefix) :].split("/", 1)[0] for path in everything if path.startswith(prefix))
            for prefix in (root.prefix for root in config.path_roots)
        }
        by_basename: dict[str, list[str]] = {}
        for path in everything:
            by_basename.setdefault(posixpath.basename(path), []).append(path)
        markdown_in_dir: dict[str, dict[str, str]] = {}
        for path in repo.files:
            name = posixpath.basename(path).lower()
            if name in _INDEX_NAMES:
                markdown_in_dir.setdefault(posixpath.dirname(path), {})[name] = path

        pages = page_set.pages
        prefixes = config.route_prefixes
        backend_roots = _roots((row.segments for row in (*kept_routes, *kept_unmounted)), prefixes)
        # FastAPI serves its own pages (`match` knows them), whatever the app mounts.
        framework_roots = _roots((mention_segments(path) for path in FRAMEWORK_PATHS), prefixes)
        gate_roots = backend_roots | framework_roots | _roots((page.segments for page in pages), prefixes)

        by_name, python_classes, member_classes = _symbol_indexes(kept_symbols, config)
        definitions = _definition_files(repo)
        dirs_by_name: dict[str, list[str]] = {}
        for directory in sorted(directories_of(repo.tracked)):
            dirs_by_name.setdefault(posixpath.basename(directory), []).append(directory)
        return cls(
            repo=repo,
            config=config,
            routes=kept_routes,
            unmounted=kept_unmounted,
            symbols=kept_symbols,
            top=frozenset(path.split("/", 1)[0] for path in everything),
            paths=tuple(sorted(everything)),
            # Read-only: one context is shared by every resolver of a report.
            children=MappingProxyType(children),
            dir_names=frozenset(posixpath.basename(path) for path in repo.dirs),
            by_basename=MappingProxyType({name: tuple(paths) for name, paths in by_basename.items()}),
            markdown_in_dir=MappingProxyType(
                {directory: MappingProxyType(names) for directory, names in markdown_in_dir.items()}
            ),
            pages=pages,
            pages_available=page_set.available,
            backend_roots=backend_roots,
            gate_roots=gate_roots,
            by_name=by_name,
            python_classes=python_classes,
            member_classes=member_classes,
            package_bindings=MappingProxyType(dict(package_bindings)),
            manifest_dirs=frozenset(
                posixpath.dirname(path) for path in repo.tracked if posixpath.basename(path) == PACKAGE_MANIFEST
            ),
            makefiles=definitions.makefiles,
            mise_configs=definitions.mise_configs,
            mise_task_files=definitions.mise_task_files,
            files_by_dir=definitions.files_by_dir,
            makefile_source=definitions.makefile_source,
            pyprojects=MappingProxyType(
                {
                    posixpath.dirname(path): path
                    for path in sorted(repo.tracked)
                    if posixpath.basename(path) == PYPROJECT
                }
            ),
            file_names=file_names,
            extensions=extensions,
            native_code=tracks_rust(repo.tracked) or tracks_go(repo.tracked),
            go_dirs=go_package_dirs(repo.tracked),
            dirs_by_name=MappingProxyType({name: tuple(dirs) for name, dirs in dirs_by_name.items()}),
            native=native,
            untracked_routes=tuple(row for row in routes if row.file in untracked),
            untracked_unmounted=tuple(row for row in unmounted if row.file in untracked),
            untracked_pages=tuple(page for page in untracked_pages if page.file in untracked),
            untracked_symbols=tuple(
                row for row in symbols if row.file in untracked and not config.is_config_file(row.file)
            ),
        )

    def with_untracked_symbols(self) -> ResolutionContext:
        """This context with the symbol rows of the untracked files added, and none kept apart."""
        symbols = (*self.symbols, *self.untracked_symbols)
        by_name, python_classes, member_classes = _symbol_indexes(symbols, self.config)
        return replace(
            self,
            symbols=symbols,
            by_name=by_name,
            python_classes=python_classes,
            member_classes=member_classes,
            untracked_symbols=(),
        )

    def with_untracked_routes(self) -> ResolutionContext:
        """This context with the routes and pages of the untracked files added, and none kept apart."""
        routes = (*self.routes, *self.untracked_routes)
        unmounted = (*self.unmounted, *self.untracked_unmounted)
        pages = (*self.pages, *self.untracked_pages)
        prefixes = self.config.route_prefixes
        backend_roots = _roots((row.segments for row in (*routes, *unmounted)), prefixes)
        return replace(
            self,
            routes=routes,
            unmounted=unmounted,
            pages=pages,
            backend_roots=backend_roots,
            gate_roots=self.gate_roots | backend_roots | _roots((page.segments for page in pages), prefixes),
            untracked_routes=(),
            untracked_unmounted=(),
            untracked_pages=(),
        )

    def dir_landing(self, directory: str) -> str | None:
        """A directory's README.md, else its index.md (case-insensitive)."""
        names = self.markdown_in_dir.get(directory, {})
        for name in _INDEX_NAMES:
            if name in names:
                return names[name]
        return None


def _symbol_indexes(
    symbols: Sequence[SymbolRow], config: DocRefsConfig
) -> tuple[Mapping[str, tuple[SymbolRow, ...]], frozenset[str], frozenset[str]]:
    """``ResolutionContext``'s ``by_name``, ``python_classes`` and ``member_classes`` of ``symbols``."""
    by_name: dict[str, list[SymbolRow]] = {}
    for row in symbols:
        by_name.setdefault(row.name, []).append(row)
    backend_prefix = next(
        (root.prefix for root in config.path_roots if root.name == "backend-rel"),
        "" if config.backend_configured else None,
    )
    python_classes = class_heads(symbols, backend_prefix)
    member_classes = (
        python_classes
        if backend_prefix is not None
        else frozenset(row.name for row in symbols if row.kind in CLASS_KINDS and row.language == "python")
    )
    return MappingProxyType({name: tuple(rows) for name, rows in by_name.items()}), python_classes, member_classes


class _DefinitionFiles(NamedTuple):
    makefiles: Mapping[str, str]
    mise_configs: Mapping[str, tuple[str, ...]]
    mise_task_files: Mapping[str, tuple[str, ...]]
    files_by_dir: Mapping[str, tuple[str, ...]]
    makefile_source: str | None


_MAKEFILE_SOURCE_NAMES = frozenset(
    {
        "configure",
        "Makevars",
        "configure.ac",
        "configure.in",
        "configure.sh",
        "autogen.sh",
        "bootstrap",
        "bootstrap.sh",
        "CMakeLists.txt",
        "meson.build",
        "Build.PL",
        "extconf.rb",
        "premake4.lua",
        "premake5.lua",
    }
)
_MAKEFILE_SOURCE_PREFIXES = ("Makefile.", "makefile.", "GNUmakefile.", "Makevars.")
_MAKEFILE_SOURCE_SUFFIXES = (".mk", ".pro", ".cmake")


def _makefile_source(name: str) -> bool:
    return (
        name in _MAKEFILE_SOURCE_NAMES
        or name.startswith(_MAKEFILE_SOURCE_PREFIXES)
        or name.endswith(_MAKEFILE_SOURCE_SUFFIXES)
    )


def _definition_files(repo: RepoFiles) -> _DefinitionFiles:
    """The makefile and mise indexes of a ``ResolutionContext``."""
    makefiles: dict[str, str] = {}
    configs: dict[str, list[str]] = {}
    task_files: dict[str, list[str]] = {}
    by_dir: dict[str, list[str]] = {}
    for path in sorted(repo.files):
        directory, name = posixpath.split(path)
        by_dir.setdefault(directory, []).append(name)
    source: str | None = None
    # Tracked files count wherever they are: a SKIP_DIRS name such as `dist` is
    # local-only only when git does not track it.
    for path in sorted(repo.tracked):
        directory, name = posixpath.split(path)
        if source is None and _makefile_source(name):
            source = path
        if name in MAKEFILE_NAMES:
            current = makefiles.get(directory)
            if current is None or MAKEFILE_NAMES.index(name) < MAKEFILE_NAMES.index(posixpath.basename(current)):
                makefiles[directory] = path
        if (owner := config_owner(path)) is not None:
            configs.setdefault(owner, []).append(path)
        elif (entry := task_dir_entry(path)) is not None:
            task_files.setdefault(entry[0], []).append(path)
    return _DefinitionFiles(
        MappingProxyType(makefiles),
        MappingProxyType({key: tuple(value) for key, value in configs.items()}),
        MappingProxyType({key: tuple(value) for key, value in task_files.items()}),
        MappingProxyType({key: tuple(value) for key, value in by_dir.items()}),
        source,
    )


def _roots(segment_lists: Iterable[Sequence[str]], prefixes: Sequence[str]) -> frozenset[str]:
    return frozenset(root for segments in segment_lists if (root := route_root(segments, prefixes)) is not None)


def drop_english(drafts: Sequence[Draft]) -> list[Draft]:
    """``drafts`` without the commands of a span that reads as English (`just works`) whose first
    word, settled, is ``unresolved``: no recipe or task has it, so the span is prose, not a command.
    The first draft of a span is its first word's.
    """
    leads: dict[tuple[str, int, str], Draft] = {}
    for draft in drafts:
        if draft.prose_span is not None:
            leads.setdefault((draft.doc, draft.line, draft.prose_span), draft)
    english = {key for key, lead in leads.items() if lead.status == "unresolved"}
    if not english:
        return list(drafts)
    return [d for d in drafts if d.prose_span is None or (d.doc, d.line, d.prose_span) not in english]


def mark_missing(
    ctx: ResolutionContext, draft: Draft, tries: Sequence[str], detail: str, *, example_of: str | None = None
) -> Draft:
    """A path that is not git-visible: inside an uninitialized submodule
    (``not_checked``), through a tracked symlink the check does not follow
    (``not_checked``), local-only (a SKIP_DIRS segment, or ignored by git,
    settled in one batch by the report, also at the path a tracked symlink
    leads to), an example name, or ``missing``.
    """
    for path in tries:
        sub = ctx.repo.uninitialized_submodule_of(path)
        if sub is not None:
            return draft.set("not_checked", f"submodule {sub} is not checked out", checked=False)
    followed: list[str] = []
    for path in tries:
        reached = ctx.repo.through_symlink(path)
        if isinstance(reached, Unfollowed):
            return draft.set("not_checked", reached.why, checked=False)
        if reached is not None:
            followed.append(reached)
    if any(has_skip_dir(path) for path in tries):
        return draft.set("local_only", "local-only directory, never in git")
    if example_of is not None and is_example_path(example_of):
        return draft.set("skipped", "example name", checked=False)
    draft.tried = tuple(tries)
    draft.pending = (*tries, *followed)
    return draft.set("missing", detail)


def through_directory_link(repo: RepoFiles, target: str, *, directory: bool) -> tuple[str, str] | None:
    """``(symlink, path)`` when ``target`` (a directory when ``directory``) reaches an existing
    file or directory ``path`` through the tracked symlink to a directory ``symlink``.
    """
    reached = repo.through_symlink(target + "/" if directory else target)
    if not isinstance(reached, str):
        return None
    found = reached.rstrip("/")
    if found in repo.dirs or (not directory and found in repo.files):
        link = repo.tracked_symlink_in(target + "/" if directory else target)
        return (link, found) if link is not None else None
    return None


def _repo_path(path: str) -> str | None:
    """``normalize_repo_path``, except the repository root is ``""`` rather than an escape."""
    return "" if posixpath.normpath(path) == "." else normalize_repo_path(path)


def _tracked_text(repo: RepoFiles) -> Callable[[str], str | None]:
    def read(rel: str) -> str | None:
        if rel not in repo.files:
            return None
        try:
            return read_regular_file(repo.repo_root / rel, repo.repo_root).decode("utf-8", "replace")
        except OSError:
            return None

    return read


def link_target(
    doc: str, path_part: str, exists: Callable[[str], bool], read: Callable[[str], str | None]
) -> str | None:
    """The repository path a link in ``doc`` reaches: ``""`` the root, None when it escapes it, or starts
    with a folder the agent fills in that cannot be told. ``exists``: whether the tree holds a path; ``read``:
    the text of a file it holds, None for any other path.
    """
    if (variable := _AGENT_FOLDER.match(path_part)) is None:
        base = "" if path_part.startswith("/") else posixpath.dirname(doc)
    else:
        # Claude Code fills them into skills, the plugin's folder into its commands and agents too.
        skill = posixpath.basename(doc) == "SKILL.md"
        if variable[1] == "CLAUDE_SKILL_DIR":
            found = posixpath.dirname(doc) if skill else None
        else:
            found = _plugin_root(doc, exists, read)
            if found is not None and not skill:
                below = posixpath.relpath(doc, found or ".").split("/")[0]
                found = found if below in ("commands", "agents") else None
        if found is None:
            return None
        base, path_part = found, path_part[variable.end() :]
    return _repo_path(posixpath.join(base, path_part.lstrip("/")))


def _plugin_root(doc: str, exists: Callable[[str], bool], read: Callable[[str], str | None]) -> str | None:
    """The nearest folder above ``doc`` with a plugin manifest or that a marketplace lists as a plugin's; None
    past a folder laid out as a plugin without either, which may be the plugin's own, or a project's ``.claude``.
    """
    folder = posixpath.dirname(doc)
    # A skill's own folder may hold `agents/` or `hooks/` without being laid out as a plugin.
    own = folder if posixpath.basename(doc) == "SKILL.md" else None
    while not (exists(posixpath.join(folder, ".claude-plugin/plugin.json")) or _listed_plugin(folder, read)):
        if not folder or (folder != own and any(exists(posixpath.join(folder, part)) for part in _PLUGIN_PARTS)):
            return None
        folder = posixpath.dirname(folder)
    return folder


def _listed_plugin(folder: str, read: Callable[[str], str | None]) -> bool:
    """Whether a ``.claude-plugin/marketplace.json`` at or above ``folder`` gives it as a plugin's source."""
    root = folder
    while True:
        text = read(posixpath.join(root, ".claude-plugin/marketplace.json"))
        if text is not None and posixpath.relpath(folder or ".", root or ".") in _plugin_sources(text):
            return True
        if not root:
            return False
        root = posixpath.dirname(root)


@functools.lru_cache(maxsize=16)
def _plugin_sources(text: str) -> frozenset[str]:
    """The folders a marketplace gives its plugins by path, from its own root: ``./folder``, ``.``, or a bare
    name under ``metadata.pluginRoot``.
    """
    try:
        data = json.loads(text)
    except ValueError, RecursionError:
        return frozenset()
    if not isinstance(data, dict) or not isinstance(plugins := data.get("plugins"), list):
        return frozenset()
    metadata = data.get("metadata")
    under = metadata.get("pluginRoot") if isinstance(metadata, dict) else None
    folders = set()
    for plugin in plugins:
        source = plugin.get("source") if isinstance(plugin, dict) else None
        if not isinstance(source, str):
            continue
        if source == "." or source.startswith("./"):
            folders.add(posixpath.normpath(source))
        elif "/" not in source and isinstance(under, str):
            folders.add(posixpath.normpath(posixpath.join(under, source)))
    return frozenset(folders)


_LINE_FRAGMENT = re.compile(r"L(\d+)(?:C\d+)?(?:-L(\d+)(?:C\d+)?)?")
_WORD_BOOKMARK = re.compile(r"_(?:Toc|Ref)\d+")


def _no_anchor(draft: Draft, fragment: str, detail: str) -> Draft:
    # A converter keeps Word's generated bookmarks, which were never headings of the text.
    if _WORD_BOOKMARK.fullmatch(fragment):
        return draft.set("not_checked", "a Word bookmark kept by a converter", checked=False)
    return draft.set("anchor_missing", detail)


def _is_plain_view(href_path: str) -> bool:
    """Whether the link's query asks GitHub for the source view of a Markdown
    file (``?plain=1``), where ``#L3`` and ``#L3-L4`` are line links.
    """
    return "plain=1" in href_path.partition("?")[2].split("&")


def _no_site(_doc: str) -> Site | None:
    return None


class LinkResolver:
    """Links and anchors, and the Markdown file a link reaches (for
    reachability and inbound links). A link is read as GitHub renders it; one
    that misses there, on a page a docs site renders (``doc_sites``), is read
    again as the site renders it.
    """

    def __init__(self, ctx: ResolutionContext, facts: FactsReader, sites: SiteReader = _no_site) -> None:
        self.ctx = ctx
        self.facts = facts
        self.sites = sites

    def _resolve_href(self, doc: str, path_part: str) -> str | None:
        """The repository path a link reaches; ``""`` is the repository root
        (``/``, or ``../`` from a top-level directory), None when it escapes.
        """
        return link_target(
            doc, path_part, lambda rel: rel in self.ctx.repo.files or self._is_dir(rel), _tracked_text(self.ctx.repo)
        )

    def _is_dir(self, target: str) -> bool:
        return target == "" or target in self.ctx.repo.dirs

    def link(self, doc: str, link: Link) -> Draft:
        draft = self._on_github(doc, link)
        if draft.status not in ("missing", "anchor_missing"):
            return draft
        site = self.sites(doc)
        if site is None:
            return draft
        try:
            return self._on_site(site, doc, link, draft)
        except Exception as exc:  # noqa: BLE001 - a site the check misreads leaves one link unchecked
            why = f"missing on GitHub, and the check could not read it as {site.name} does ({type(exc).__name__})"
            return Draft(doc, link.line, "link", draft.text, link.context, raw_text=draft.raw_text).set(
                "not_checked", why, checked=False
            )

    def _on_github(self, doc: str, link: Link) -> Draft:
        href = link.href
        text = unquote(href)
        draft = Draft(doc, link.line, "link", text, link.context, raw_text=href if href != text else None)
        if not href:
            # `![alt]()` / `[x]()`: GitHub renders it against the page itself;
            # imported vendor pages use it for images that were never copied.
            return draft.set("skipped", "empty link target", checked=False)
        if is_external_href(href):
            return draft.set("skipped", "external link", checked=False)
        raw_path, has_fragment, fragment = href.partition("#")
        path_part = unquote(raw_path.split("?", 1)[0])
        if not path_part:
            # `#heading` or `?plain=1`: the page itself, which exists; only a
            # fragment, if written, needs checking.
            draft.target = doc
            return self.anchor(draft, doc, fragment, plain=_is_plain_view(raw_path)) if has_fragment else draft
        target = self._resolve_href(doc, path_part)
        if target is None and _AGENT_FOLDER.match(path_part):
            why = "a folder the agent fills in, which could not be told from the files here"
            return draft.set("not_checked", why, checked=False)
        if target is None:
            # GitHub resolves a README's links against /<owner>/<repo>/blob/<branch>/, so a climb above
            # the root reaches the repository's own pages (`../../actions`, `../../issues`).
            return draft.set("not_checked", "climbs above the repository root, to a GitHub page", checked=False)
        draft.target = target
        is_dir = self._is_dir(target)
        if not (is_dir or (target in self.ctx.repo.files and not path_part.endswith("/"))):
            missed = mark_missing(self.ctx, draft, [target], f"{target} does not exist")
            if missed.status == "missing" and path_part.startswith("~/"):
                missed.set("missing", f"a ~/ link points outside the repository; GitHub reads this one as {target}")
                # ``~`` ends in ``~``, so the usual ``*~`` rule of a .gitignore would excuse every such link.
                missed.pending = ()
            linked = through_directory_link(self.ctx.repo, target, directory=path_part.endswith("/"))
            if missed.status == "missing" and linked is not None:
                symlink, found = linked
                missed.set(
                    "missing",
                    (
                        f"GitHub does not follow a directory symlink in a link ({symlink} -> "
                        f"{self.ctx.repo.symlinks[symlink]});"
                        f" the file is at {found}"
                    ),
                )
            return missed
        if has_fragment and is_dir:
            # A directory link lands on its README (as reachability reads it),
            # so its fragment must be a heading there.
            landing = self.ctx.dir_landing(target)
            if landing is None:
                return draft.set("not_checked", "no README.md or index.md to check the anchor against", checked=False)
            return self.anchor(draft, landing, fragment)
        if has_fragment and is_markdown(target):
            return self.anchor(draft, target, fragment, plain=_is_plain_view(raw_path))
        return draft

    def _on_site(self, site: Site, doc: str, link: Link, github: Draft) -> Draft:
        """A link that misses on GitHub, read as the docs site ``site`` renders the page ``doc``."""
        draft = Draft(doc, link.line, "link", github.text, link.context, raw_text=github.raw_text)
        if not site.modeled:
            why = site.link_doubt or f"{site.name} renders {doc}, and the check does not model its links"
            return draft.set("not_checked", why, checked=False)
        raw_path, has_fragment, fragment = link.href.partition("#")
        path_part = unquote(raw_path.split("?", 1)[0])
        hit = site.resolve(doc, path_part, self.ctx.repo.files) if path_part else SiteHit(doc, page=True)
        if hit is None:
            if site.link_doubt is not None:
                return draft.set(
                    "not_checked", f"missing on GitHub and on the site, but {site.link_doubt}", checked=False
                )
            return github
        draft.target = hit.path
        if not (has_fragment and hit.page):
            return draft
        if not fragment:
            return draft.set("anchor_missing", "empty anchor")
        if self.sites(hit.path) is not site:
            return github
        facts = self.facts(hit.path)
        if facts is None:
            return draft.set("not_checked", f"{hit.path} could not be read", checked=False)
        site_anchors = facts.vitepress_anchors if site.generator == "vitepress" else STARLIGHT_ANCHORS
        if match_anchor(fragment, facts.anchors) or match_anchor(fragment, site_anchors):
            return draft
        if site.anchor_doubt is not None:
            return draft.set("not_checked", f"no heading or id in {hit.path}, but {site.anchor_doubt}", checked=False)
        if site.generator == "vitepress" and facts.vitepress_doubt is not None:
            detail = f"no heading or id in {hit.path}, but {facts.vitepress_doubt}"
            return draft.set("not_checked", detail, checked=False)
        if facts.components:
            return draft.set(
                "not_checked", f"{hit.path} renders components, whose ids the check does not read", checked=False
            )
        return _no_anchor(draft, fragment, f"no heading or id in {hit.path}")

    def anchor(self, draft: Draft, target: str, fragment: str, *, plain: bool = False) -> Draft:
        if not fragment:
            return draft.set("anchor_missing", "empty anchor")
        facts = self.facts(target)
        if facts is None:
            return draft.set("not_checked", f"{target} could not be read", checked=False)
        if plain and (lines := _LINE_FRAGMENT.fullmatch(fragment)) is not None:
            first, last = sorted(int(n) for n in (lines[1], lines[2] or lines[1]))
            if first < 1 or last > facts.line_count:
                return draft.set("anchor_missing", f"{target} has no line {first if first < 1 else last}")
            return draft
        if not match_anchor(fragment, facts.anchors):
            return _no_anchor(draft, fragment, f"no heading or id in {target}")
        return draft

    def markdown_target(self, doc: str, link: Link) -> str | None:
        """The Markdown file a link reaches: the file itself, or a linked
        directory's README.md, else its index.md (case-insensitive).
        """
        href = link.href
        if not href or is_external_href(href):
            return None
        path_part = unquote(href.partition("#")[0].split("?", 1)[0])
        if not path_part:
            return None
        target = self._resolve_href(doc, path_part)
        if target is not None and target in self.ctx.repo.files:
            return target if is_markdown(target) else None
        if target is not None and self._is_dir(target):
            return self.ctx.dir_landing(target)
        site = self.sites(doc)
        if site is None or not site.modeled:
            return None
        try:
            hit = site.resolve(doc, path_part, self.ctx.repo.files)
        except Exception as exc:  # noqa: BLE001 - a link the site's reading cannot follow reaches no doc
            self.ctx.unread_link(doc, exc)
            return None
        return hit.path if hit is not None and hit.page and is_markdown(hit.path) else None


# An instruction file quotes sample comments (`// Lock order: ...`) as examples of its advice.
_COMMENT_SPAN = re.compile(r"\s*(?://|#)\s")


# The names protoc and its plugins give the output for `<stem>.proto`, by the suffix after the stem:
# protoc's --cpp_out, --python_out, --pyi_out, --objc_out and --ruby_out; protoc-gen-go, protoc-gen-go-grpc,
# grpc-gateway, protoc-gen-validate; grpcio-tools; grpc's C++, Node.js and Ruby plugins; protoc-gen-js,
# ts-protoc-gen, protobuf-es; swift-protobuf, grpc-swift; Dart's protoc_plugin. Longest first, so a gRPC
# name takes its whole suffix.
_PROTOC_OUTPUTS = tuple(
    sorted(
        (
            *(".pb.go", "_grpc.pb.go", ".pb.gw.go", ".pb.validate.go"),
            *("_pb2.py", "_pb2.pyi", "_pb2_grpc.py"),
            *(".pb.cc", ".pb.h", ".grpc.pb.cc", ".grpc.pb.h", ".pbobjc.h", ".pbobjc.m"),
            *("_pb.js", "_pb.d.ts", "_grpc_pb.js", "_grpc_pb.d.ts", "_pb.ts"),
            *("_pb.rb", "_services_pb.rb", ".pb.swift", ".grpc.swift"),
            *(".pb.dart", ".pbenum.dart", ".pbgrpc.dart", ".pbjson.dart"),
        ),
        key=len,
        reverse=True,
    )
)

# The language of a protoc output, by its file extension: committing one output of a language commits them all.
_PROTOC_LANGUAGES = {".pyi": ".py", ".cc": ".h", ".m": ".h", ".ts": ".js"}


def _protoc_language(suffix: str) -> str:
    extension = posixpath.splitext(suffix)[1]
    return _PROTOC_LANGUAGES.get(extension, extension)


def command_parts(text: str) -> list[list[Any]]:
    """What the path check reads from ``text`` alone, a command span or a fence line, in lists a fact store can
    hold. The text is cut where a ``cd`` earlier on the line moves the commands after it, and each part is
    ``[part, directory or None, the words that are names there, [[start, word]]]``.
    """
    cuts = command_directories(text)
    parts: list[tuple[str, str | None]] = [(text, None)]
    if any(cwd is not None for _, cwd in cuts):
        ends = [start for start, _ in cuts[1:]] + [len(text)]
        parts = [
            (text[: cuts[0][0]], None),
            *((text[start:end], cwd) for (start, cwd), end in zip(cuts, ends, strict=True)),
        ]
    return [
        [part, cwd, sorted(name_words(part)), [[start, word] for start, word in shell_words(part)]]
        for part, cwd in parts
    ]


class PathResolver:
    """Repository paths in a code span, a span with spaces (a command) or a
    fence line. A file inside a skill directory may also name a path relative
    to that directory (``scripts/run.py``), as the Agent Skills format reads it.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        remotes: RemotesReader = frozenset,
        history: RemovedReader = lambda: None,
        moved: Callable[[str, int, str, str], str | None] = lambda _doc, _line, _old, _new: None,
    ) -> None:
        """``moved``: whether history moved the file ``old`` to ``new`` since a doc's line named it."""
        self.ctx = ctx
        self.remotes = remotes
        self.history = history
        self.moved = moved
        self._ignores: TrackedIgnores | None = None
        self._parents: dict[str, tuple[str, ...]] = {}
        # `(doc, line, path)` of each token that reads as a Go name (`go_import_name`) but stays a
        # path, because the path check settles it: the symbols check leaves those alone.
        self.kept: set[tuple[str, int, str]] = set()

    def paths(
        self,
        doc: str,
        text: str,
        form: PathForm,
        line: int,
        context: str,
        span: CodeSpan | None = None,
        *,
        command: bool = True,
        doubt: str | None = None,
        payload: Callable[[], Sequence[range]] = tuple,
        read_command: Callable[[str], list[list[Any]]] = command_parts,
    ) -> list[Draft]:
        """The paths in ``text``: a code ``span`` (its prose is read for a cue
        that the path is another repository's, an example, conditional, generated
        or removed) or one line of a fence. ``command``: ``text``'s first word is a
        command that runs where the doc's reader is (``command_lines``). ``doubt``:
        why the fence may show another project's file rather than this one's.
        ``payload``: the columns of ``text`` that are data (``json_payloads``). ``read_command``:
        ``command_parts``, or what was kept of it.
        """
        if span is not None and doc in self.ctx.config.agent_files and _COMMENT_SPAN.match(text):
            return []
        out: list[Draft] = []
        # Most lines name no path, and most paths exist: what only a path token or a failing draft
        # needs is read when the first one does.
        written: frozenset[int] | None = None
        doubted = False
        offset = 0
        parts = [(text, None, (), ())] if form == "span" else read_command(text)
        for part, cwd, names, part_words in parts:
            spaced, read = self._spaced(doc, part, form, line, context, cwd)
            out += spaced
            words = [(0, read)] if form == "span" else part_words if read == part else shell_words(read)
            tokens = [(start, word, token) for start, word in words for token in path_tokens(word, form)]
            head = self._command_word(part) if tokens and command else None
            for start, word, token in tokens:
                if token in names:
                    continue
                draft = self.path(doc, token, form, line, context, cwd, command_word=token == head)
                if draft is None:
                    continue
                name, draft = self._literal_alone(draft, token, word, form, cwd)
                out.append(draft)
                if draft.status not in BROKEN_STATUSES:
                    continue
                if any(offset + start + max(word.find(token), 0) in r for r in payload()):
                    draft.pending = ()
                    draft.set("not_checked", "a value in a JSON payload", checked=False)
                    continue
                if written is None:
                    written = self._written_to(text, form, command=command)
                if offset + start in written:
                    draft.set("skipped", "the command writes it", checked=False)
                elif self._reads_as_pattern(draft, name):
                    draft.pending = ()
                    draft.set("not_checked", _PATTERN_NAME, checked=False)
                else:
                    if span is not None and not doubted:
                        doubt, doubted = self._span_doubt(span), True
                    self._explain_away(draft, name, doubt, span, form)
            offset += len(part)
        return out

    @staticmethod
    def _written_to(text: str, form: PathForm, *, command: bool) -> frozenset[int]:
        """``written_words`` of ``text`` where it is a command. A span is read as one only when it runs
        one the check knows: `a.py > b.py` may be a rename.
        """
        commands = (form == "fence" and command) or (
            form == "command" and any(m.prose_span is None for m in command_mentions(text, span=True))
        )
        return written_words(text) if commands else frozenset()

    def _span_doubt(self, span: CodeSpan) -> str | None:
        if other_repository(span.lead, span.links_before, self.remotes):
            return "the sentence places it in another repository"
        return span_doubt(span.text, span.lead, span.trail, span.sentence)

    def _explain_away(self, draft: Draft, name: str, doubt: str | None, span: CodeSpan | None, form: PathForm) -> None:
        """``not_checked`` for a failing path that the prose around it keeps from being a claim."""
        imported = doubt is None and span is not None and relatively_imported(name, span.sentence)
        self._doubt(draft, name, _IMPORTED if imported else doubt, span)
        # After the removal cue, whose reason covers the line's other mentions too.
        if draft.status in BROKEN_STATUSES and span is not None and denial_cue(span.sentence, span.text):
            draft.pending = ()
            draft.set("not_checked", _DENIED, checked=False)
        if (
            draft.status in BROKEN_STATUSES
            and span is not None
            and creation_cue(span.sentence, span.text)
            and self._marker_file(draft, name)
        ):
            draft.pending = ()
            draft.set("not_checked", "its sentence has the reader create it", checked=False)
        if (
            form == "span"
            and draft.status in BROKEN_STATUSES
            and span is not None
            and self._names_its_link(draft, name, span.link)
        ):
            draft.pending = ()
            draft.set("not_checked", _LINK_NAME, checked=False)

    def _reads_as_pattern(self, draft: Draft, token: str) -> bool:
        """``token``'s path is written as a pattern for the reader: nothing here has the name of its pattern part,
        and history, which must be readable, deleted no file the path may stand for.
        """
        parsed = split_path_token(token, self.ctx.extensions, self.ctx.file_names)
        # Not ``_written``: it drops ``[feature-name]``, which reads as a character class too.
        written = posixpath.normpath(parsed.path if parsed is not None else token)
        patterns = {part for part in written.split("/") if is_written_pattern(part)}
        if not patterns or any(part in self.ctx.by_basename for part in patterns):
            return False
        history = self.history()
        return (
            history is not None
            and not self._removed_here(draft, token)
            and not any(
                history.ended(variant)
                for path in (written, *draft.tried)
                for variant in path_variants(path, self.ctx.extensions)
            )
        )

    def _literal_alone(self, draft: Draft, token: str, word: str, form: PathForm, cwd: str | None) -> tuple[str, Draft]:
        """``token`` and ``draft``, or, where the draft is a finding under a name that ran on past a literal's
        closing quote, the literal and its own draft. Only a finding is read again.
        """
        literal = run_on_literal(token, word) if draft.status in BROKEN_STATUSES else None
        if literal and (again := self.path(draft.doc, literal, form, draft.line, draft.context, cwd)):
            return literal, again
        return token, draft

    def _spaced(
        self, doc: str, text: str, form: PathForm, line: int, context: str, cwd: str | None
    ) -> tuple[list[Draft], str]:
        """The paths with a space in them that ``text`` names and that exist: a quoted word, or a
        span with spaces as a whole (``test/fast/Unit tests/``), and ``text`` without them. A
        quoted word with a space that names no existing path is read word by word, as before.
        """
        found: list[Draft] = []
        candidates = [
            (match.group(0), match.group(2))
            for match in _QUOTED_RE.finditer(text)
            if _INNER_SPACE_RE.search(match.group(2).strip())
        ]
        if form == "command":
            candidates.append((text, text.strip()))
        for outer, inner in candidates:
            draft = self.path(doc, inner, "span" if form == "command" else form, line, context, cwd)
            if draft is not None and draft.status == "ok":
                found.append(draft)
                text = text.replace(outer, " " * len(outer), 1)
        return found, text

    def _doubt(self, draft: Draft, token: str, doubt: str | None, span: CodeSpan | None) -> None:
        """``not_checked`` for a failing path the prose or its fence casts doubt on, unless the path is,
        or once was, this repository's. A sentence saying it was removed counts only when history shows it.
        """
        if doubt is not None and not self._belongs_here(draft, token):
            draft.pending = ()
            draft.set("not_checked", doubt, checked=False)
        elif (
            span is not None
            and (span.removal_listed or removal_cue(span.sentence, span.text))
            and self._removed_here(draft, token)
        ):
            draft.pending = ()
            draft.set("not_checked", _SAID_REMOVED, checked=False)

    def _names_its_link(self, draft: Draft, name: str, link: str | None) -> bool:
        """``name`` is a short name for the file or folder that the relative link ``link``, whose text holds it,
        leads to, and never was a path of its own here: a moved file's old path stays a finding, as does every
        such path where history cannot be read.
        """
        if link is None or is_external_href(link):
            return False
        target = unquote(link.partition("#")[0].partition("?")[0])
        if not target:
            return False
        base = "" if target.startswith("/") else posixpath.dirname(draft.doc)
        landed = normalize_repo_path(posixpath.join(base, target.lstrip("/")))
        return (
            landed is not None
            and posixpath.basename(landed) == posixpath.basename(name.rstrip("/"))
            and self.ctx.repo.exists(landed)
            and self.history() is not None
            and not self._removed_here(draft, name)
        )

    @staticmethod
    def spread_removals(drafts: Sequence[Draft]) -> None:
        """A path one sentence says was removed is not checked in the other sentences of its line
        (a paragraph or list item) either: "… which were `x`. Both were removed.".
        """
        said = {
            (draft.line, draft.target) for draft in drafts if draft.kind == "path" and draft.detail == _SAID_REMOVED
        }
        for draft in drafts:
            if draft.kind == "path" and draft.status == "missing" and (draft.line, draft.target) in said:
                draft.pending = ()
                draft.set("not_checked", "its line says it was removed, and git history shows it", checked=False)

    def project_path(self, doc: str, token: str, line: int) -> Draft | None:
        """A script named through a project-directory variable (``token`` is
        ``$CLAUDE_PROJECT_DIR/tools/x.py`` as written): a repository path from
        the root, so it exists or it is ``missing``. None when it leaves the
        repository.
        """
        path = _repo_path(token.partition("/")[2])
        if not path:
            return None
        draft = Draft(doc, line, "path", token, "project", target=path)
        if (found := self._existing(path)) is not None:
            draft.target = found
            return draft
        return mark_missing(self.ctx, draft, [path], f"{path} does not exist")

    def _home_path(self, doc: str, token: str, form: PathForm, line: int, context: str) -> Draft | None:
        """A ``~/`` path a ``[docs.home_paths]`` key maps: the repository path under the key's directory,
        read from the root alone (the shell's directory, the doc's and a skill's play no part, and no
        tail matches). One no key maps, or ``~name/``, is ``not_checked``: nothing reads ``HOME``. None when
        what follows is not path-shaped, or the token is a bare key.
        """
        entry = self.ctx.config.home_key(token)
        if entry is None:
            return self._unmapped_home_path(doc, token, line, context)
        key, value = entry
        parsed = split_path_token(token[len(key) + 1 :], self.ctx.extensions, self.ctx.file_names)
        if parsed is None:
            return None
        rest = parsed.path
        joined = rest if value == "." else f"{value}/{rest}"
        path = posixpath.normpath(joined) + ("/" if joined.endswith("/") else "")
        draft = Draft(doc, line, "path", token, context, target=path, home=entry)
        if form != "span" and (unread := self._home_unread(form, rest, value)) is not None:
            if unread == "none":
                return None
            return draft.set("skipped", NO_FIRST_DIRECTORY, checked=False)
        if is_placeholder_path(rest):
            return draft.set("skipped", "placeholder", checked=False)
        if ".." in rest.split("/"):
            return draft.set(
                "not_checked",
                "the shell reads .. after a home path from the real home directory, not from this repository",
                checked=False,
            )
        if "|" in rest:
            return draft.set("not_checked", "a | may join alternatives, which the check does not read", checked=False)
        expansions = expand_braces(path)
        if expansions is None:
            return draft.set("skipped", "a brace pattern with too many alternatives", checked=False)
        if len(expansions) > 1 or _is_pattern(path):
            return self._home_pattern(draft, expansions)
        if (found := self._exact(path)) is not None:
            draft.target = found
            return draft
        if (why := self._built_output(path)) is not None and not self._belongs_here(draft, token):
            return draft.set("not_checked", why, checked=False)
        return mark_missing(self.ctx, draft, [path], f"{path} does not exist", example_of=rest)

    def _home_unread(self, form: PathForm, rest: str, value: str) -> Literal["none", "skip"] | None:
        """What ``classify`` does with the same path written from the root, in a fence or a command, whose
        lines also name files they write: nothing unless the path lies under a directory the repository
        has (``"none"``: no reference; ``"skip"``: skipped). None: the path is checked.
        """
        first = rest.partition("/")[0]
        if "/" not in rest or (form == "fence" and first == ".."):
            return "none"
        if first == ".." or ("" if value == "." else value + "/") + first in self.ctx.repo.dirs:
            return None
        return "skip" if form == "command" and has_known_extension(rest, self.ctx.extensions) else "none"

    def _unmapped_home_path(self, doc: str, token: str, line: int, context: str) -> Draft | None:
        if token.startswith("~/"):
            rest, why = token[2:], HOME_UNMAPPED
            if any(token.rstrip("/") == key for key, _ in self.ctx.config.home_paths):
                return None
        elif (other := _OTHER_USER_HOME_RE.match(token)) is not None:
            rest, why = token[other.end() :], HOME_OTHER_USER
        else:
            return None
        if split_path_token(rest, self.ctx.extensions, self.ctx.file_names) is None:
            return None
        return Draft(doc, line, "path", token, context).set("not_checked", why, checked=False)

    def _home_pattern(self, draft: Draft, expansions: Sequence[str]) -> Draft:
        """``ok`` when every brace alternative exists and a glob matches a file; else ``not_checked``, as a
        pattern the check cannot enumerate is never proof that a file is missing.
        """
        literal = [e for e in expansions if not _is_pattern(e)]
        patterns = [e for e in expansions if _is_pattern(e)]
        groups = [[e] for e in literal] + ([patterns] if patterns else [])
        for group in groups:
            if any(len(e) > MAX_GLOB_LENGTH for e in group):
                break
            found = next(
                (hit for e in group if (hit := self._first_match(e) if _is_pattern(e) else self._exact(e))), None
            )
            if found is None:
                break
            if len(groups) == 1:
                draft.target = found
        else:
            return draft
        return draft.set("not_checked", "a pattern after a home path is not resolved", checked=False)

    def _written(self, draft: Draft, token: str) -> set[str]:
        parsed = split_path_token(token, self.ctx.extensions, self.ctx.file_names)
        written = posixpath.normpath(parsed.path) if parsed is not None else None
        return {path for path in (draft.target, written) if path and not _is_pattern(path)}

    def mapped_here(self, draft: Draft) -> bool:
        """A ``[docs.home_paths]`` path to a file this repository has or once had: it is about this repository."""
        return draft.home is not None and self._belongs_here(draft, draft.text)

    def _belongs_here(self, draft: Draft, token: str, *, any_case: bool = False) -> bool:
        """The path is, or once was, a file or directory of this repository, so a sentence about another
        repository does not explain it away. A brace path or a glob counts only through history, for an
        alternative the tree lacks: one that exists says nothing of the missing one. An unanchored glob
        (``**`` or a wildcard in its first segment) may match a deleted file anywhere, so it never counts.
        ``any_case``: history counts in any letter case (``src/Utils.py`` for ``src/utils.py``).
        """
        history = self.history()
        if history is not None and any_case:
            history = history.folded()

        def had(path: str) -> bool:
            return history is not None and history.had(path.lower() if any_case else path)

        parsed = split_path_token(token, self.ctx.extensions, self.ctx.file_names)
        written = posixpath.normpath(parsed.path) if parsed is not None else None
        for path in {path for path in (draft.target, written) if path}:
            alternatives = expand_braces(path) or [path]
            if alternatives == [path] and not _is_pattern(path):
                if self.ctx.repo.exists(path) or had(path):
                    return True
                continue
            if history is None:
                continue
            for alternative in alternatives:
                if not _is_pattern(alternative):
                    if not self.ctx.repo.exists(alternative) and had(alternative):
                        return True
                elif (
                    _anchored(alternative)
                    and self._first_match(alternative) is None
                    and history.matched(alternative.lower() if any_case else alternative)
                ):
                    return True
        return False

    def never_here(self, draft: Draft) -> str | None:
        """The path as written, without a leading ``./``, a trailing ``/`` or a line, ref or node-id
        suffix, when it is not and never was a file or directory of this repository, history read in
        any letter case (``_belongs_here``).
        """
        parsed = split_path_token(draft.text, self.ctx.extensions, self.ctx.file_names)
        if draft.home is not None or parsed is None or self._belongs_here(draft, draft.text, any_case=True):
            return None
        return parsed.path.rstrip("/") or None

    def unheard_of(self, draft: Draft) -> bool:
        """Whether the path is ``never_here`` and history, which could be read, also deleted no path that
        ends with the one written or one it was looked for at.
        """
        history = self.history()
        if history is None or self.never_here(draft) is None:
            return False
        return not self.deleted_by_tail(draft, history)

    def deleted_by_tail(self, draft: Draft, history: PathHistory, *also: str) -> bool:
        """Whether history deleted a path that ends with the one written, one it was looked for at, or ``also``."""
        folded = history.folded()
        return any(
            folded.ended(variant.lower())
            for path in (*also, *self._written(draft, draft.text), *draft.tried)
            for variant in path_variants(path, self.ctx.extensions)
        )

    def _marker_file(self, draft: Draft, token: str) -> bool:
        """A file without an extension that history never had here: one a reader makes, not source."""
        base = posixpath.basename(token)
        if not base or posixpath.splitext(base)[1] or self.history() is None:
            return False
        return not self._removed_here(draft, token)

    def _removed_here(self, draft: Draft, token: str) -> bool:
        """History deleted the path as written, at a place it was looked for, or, for a path found
        by its tail, at a path ending with it.
        """
        history = self.history()
        if history is None:
            return False
        if any(history.had(path) for path in (*self._written(draft, token), *draft.tried)):
            return True
        return draft.target is not None and not draft.tried and history.ended(draft.target)

    @staticmethod
    def command_lines(lines: Sequence[str]) -> list[bool]:
        """Which lines of a shell fence start a command that runs where the
        reader is: not output below a ``$`` prompt, not the body of a heredoc,
        not a continuation line, and not anything after a line that changed
        directory (the reader cannot tell where it runs).
        """
        prompted = any(_PROMPT_LINE_RE.match(line) for line in lines)
        out: list[bool] = []
        moved = heredoc = continued = False
        for line in lines:
            command = not (moved or heredoc or continued or (prompted and not _PROMPT_LINE_RE.match(line)))
            out.append(command)
            heredoc = heredoc or _HEREDOC_LINE_RE.search(line) is not None
            continued = line.rstrip().endswith("\\")
            moved = moved or _CD_LINE_RE.search(line) is not None
        return out

    @staticmethod
    def _command_word(part: str) -> str | None:
        """The first word of a command line, past a prompt and ``NAME=value`` assignments."""
        for word in part.split():
            if word in ("$", "%") or _ASSIGNMENT_RE.fullmatch(word):
                continue
            return None if word.startswith("#") else word
        return None

    def classify(self, doc: str, path: str, *, relative: bool, form: PathForm) -> tuple[str | None, list[str]]:
        """``(class, base directories)``; class None means "not a path to check here".

        A doc's own directory is the last base for the relative classes: a
        README describing its tool names ``tests/x.py`` relative to itself.
        """
        doc_dir = posixpath.dirname(doc)
        first = path.split("/", 1)[0]
        if first == "..":
            if form == "fence":
                return None, []
            # A command runs from a directory the doc does not name: the
            # repository root or the doc's own (`_anchored` settles which may fail).
            return ("doc-rel", [doc_dir]) if form == "span" else ("shell-rel", ["", doc_dir])
        if relative:
            # `./x` in a whole span is the doc's sibling; failing that, it is
            # usually written from the repository or a code root (`./infra/…`).
            # Only a whole span is relative: in a command or a fence `./x` is
            # relative to the shell's directory, so `path` never asks.
            _, fallback = self.classify(doc, path, relative=False, form=form) if "/" in path else (None, [])
            return "doc-rel", [doc_dir, *(base for base in fallback if base != doc_dir)]
        if "/" not in path:
            # Wherever the repository has such a file: a Makefile or .nvmrc may sit in any project directory.
            return ("other", [doc_dir]) if form == "span" and path in self.ctx.file_names else (None, [])
        bases: list[str] = []
        cls: str | None = None
        if first in self.ctx.top:
            cls = "root"
            bases.append("")
        for path_root in self.ctx.config.path_roots:
            if first in self.ctx.children[path_root.prefix]:
                bases.append(path_root.prefix)
                cls = cls or path_root.name
        if cls == "root":
            return cls, bases
        if form == "fence":
            return None, []
        if cls is not None:
            return cls, [*bases, doc_dir]
        if not has_known_extension(path, self.ctx.extensions):
            return None, []
        return ("other" if first in self.ctx.dir_names else "unknown"), [doc_dir]

    @staticmethod
    def _script_bases(doc: str, path: str, cls: str | None, bases: list[str]) -> tuple[str | None, list[str]]:
        """``./x`` as a command's first word runs from a directory the doc
        does not name: its own, a ``cd`` target, or the repository root
        (commands are usually run from there). A class other than a
        doc-relative one keeps its bases.
        """
        if cls not in (None, "doc-rel"):
            return cls, bases
        if cls is None and "/" in path:
            return None, []
        return "doc-rel", list(dict.fromkeys([*(bases or [posixpath.dirname(doc)]), ""]))

    def _cd_dirs(self, doc: str, cwd: str) -> list[str]:
        """The repository directories a ``cd`` may have reached, taken from
        the repository root and from the doc's directory, as the command
        check takes them; none when it named no literal repository directory.
        """
        if cwd == UNKNOWN_DIR:
            return []
        doc_dir = posixpath.dirname(doc)
        found = [cwd, posixpath.normpath(posixpath.join(doc_dir, cwd)) if cwd else doc_dir]
        return [d for d in dict.fromkeys(found) if d == "" or d in self.ctx.repo.dirs]

    def path(
        self,
        doc: str,
        token: str,
        form: PathForm,
        line: int,
        context: str,
        cwd: str | None = None,
        *,
        command_word: bool = False,
    ) -> Draft | None:
        """The verdict on one path token. One that also reads as a Go name qualified by an import
        path is that name, a symbol, only where the path would be ``missing`` or no reference.
        """
        draft = self._path(doc, token, form, line, context, cwd, command_word=command_word)
        parsed = split_path_token(token, self.ctx.extensions, self.ctx.file_names)
        if parsed is None or go_import_name(parsed.path, self.ctx.go_dirs) is None:
            return draft
        if draft is None or draft.status == "missing":
            return None
        self.kept.add((doc, line, parsed.text.strip().removesuffix("()")))
        return draft

    def names_existing_path(self, doc: str, token: str, line: int, context: str) -> bool:
        """Whether a code span that reads as a Go name qualified by an import path names an existing
        file or directory, as the path check would read it: a doc whose rule checks no paths still takes
        the span for that path, not for a Go name.
        """
        draft = self._path(doc, token, "span", line, context, None, command_word=False)
        return draft is not None and draft.status == "ok" and draft.checked

    def _path(
        self,
        doc: str,
        token: str,
        form: PathForm,
        line: int,
        context: str,
        cwd: str | None,
        *,
        command_word: bool,
    ) -> Draft | None:
        if token.startswith("~"):
            return self._home_path(doc, token, form, line, context)
        # In a command, `./x` is relative to the shell's directory, not the doc.
        relative = form == "span" and token.lstrip("\"'`([").startswith("./")
        script = command_word and token.startswith("./")
        parsed = split_path_token(token, self.ctx.extensions, self.ctx.file_names)
        if parsed is None or go_qualified(parsed.path, self.ctx.go_dirs) is not None:
            return None
        path = parsed.path
        cls, bases = self.classify(doc, path, relative=relative, form=form)
        unchecked_before = script and cls is None
        if script:
            cls, bases = self._script_bases(doc, path, cls, bases)
        if cls is None:
            return None
        draft = Draft(doc, line, "path", parsed.text, context, target=path)
        if is_placeholder_path(path):
            return draft.set("skipped", "placeholder", checked=False)
        if cwd is not None:
            dirs = self._cd_dirs(doc, cwd)
            if not dirs:
                return draft.set("not_checked", "runs after a cd the docs check cannot follow", checked=False)
            if script:
                bases = list(dict.fromkeys([*dirs, *bases]))
            else:
                bases = self._anchored(dirs, path)
                if not bases:
                    return draft.set(
                        "skipped", "its first directory is not in the directory the command runs in", checked=False
                    )
            cls = "cd-rel"
        if cls == "unknown":
            return draft.set("skipped", NO_FIRST_DIRECTORY, checked=False)
        if cwd is None and cls != "shell-rel" and (skill := self.ctx.config.skill_dir(doc)) is not None:
            bases = list(dict.fromkeys([skill, *bases]))
        # `*.py|pyi` may mean `*.py` or `*.pyi`, or alternatives of any other extent; in a fence a `|` may
        # also be a pipe, a `case` pattern's or a comment's, which tokens do not tell apart.
        if "|" in path:
            return draft.set("not_checked", "a | may join alternatives, which the check does not read", checked=False)
        expansions = expand_braces(path)
        if expansions is None:
            return draft.set("skipped", "a brace pattern with too many alternatives", checked=False)
        if any(_is_pattern(expansion) and len(expansion) > MAX_GLOB_LENGTH for expansion in expansions):
            return draft.set("not_checked", f"a glob longer than {MAX_GLOB_LENGTH} characters", checked=False)
        # Braces enumerate files (`src/{a,b}.py`), each of which must exist;
        # the alternatives with a wildcard are one glob, which one match satisfies.
        literal = [expansion for expansion in expansions if not _is_pattern(expansion)]
        patterns = [expansion for expansion in expansions if _is_pattern(expansion)]
        groups = [[expansion] for expansion in literal] + ([patterns] if patterns else [])
        for group in groups:
            found, tries = self._find(cls, bases, group)
            expansion = group[0] if len(group) == 1 else path
            if found is None:
                missed = self._miss(draft, cls, bases, path, expansion, tries)
                if (
                    missed.status == "missing"
                    and (why := self._built_output(expansion)) is not None
                    and not self._belongs_here(missed, token)
                ):
                    missed.set("not_checked", why, checked=False)
                # An earlier command may have made the file (a download, a build output).
                return None if unchecked_before and missed.status == "missing" else missed
            if why := self._moved_under(draft, bases, expansion, found):
                draft.target = expansion
                return mark_missing(self.ctx, draft, [expansion], why)
            if draft.target == path:
                draft.target = found
        return draft

    def _moved_under(self, draft: Draft, bases: Sequence[str], path: str, found: str) -> str | None:
        """What to say where ``found`` is only a tail match of ``path`` and ``path`` itself moved:
        the path as written no longer names it, but for a doc inside the new parent folder, which may write it
        from there. Another file with that tail may be the one the doc means.
        """
        if _is_pattern(path) or not found.endswith("/" + path) or self.resolve_in(bases, path)[0] is not None:
            return None
        ending = [p for p in self.ctx.by_basename.get(posixpath.basename(path), ()) if p.endswith("/" + path)]
        inside = draft.doc.startswith(found[: -len(path)])
        return self.moved(draft.doc, draft.line, path, found) if ending == [found] and not inside else None

    def _find(self, cls: str, bases: Sequence[str], alternatives: Sequence[str]) -> tuple[str | None, list[str]]:
        """The first of ``alternatives`` found by ``resolve_in``, else, for a
        root or other path, the first that ends a repository path:
        ``skills/builder.py`` may be written relative to ``app/`` although
        ``skills/`` is also a top-level directory. Also every path tried.
        """
        tries: list[str] = []
        for alternative in alternatives:
            found, tried = self.resolve_in(bases, alternative)
            tries += tried
            if found is not None:
                return found, tries
        if cls in ("root", "other") and tries:
            for alternative in alternatives:
                if (found := self._ending_with(alternative)) is not None:
                    return found, tries
        return None, tries

    def _ending_with(self, path: str) -> str | None:
        """The first git-visible path that is ``path`` or ends with ``/path``,
        trying ``path_variants`` in turn.
        """
        if has_glob(path):
            return self._first_match("**/" + path)
        if (found := self._ending_literally(path)) is not None or not _is_pattern(path):
            return found
        return self._first_match("**/" + path)

    def _ending_literally(self, path: str) -> str | None:
        want_dir = path.endswith("/")
        for variant in path_variants(path, self.ctx.extensions):
            tail = variant.rstrip("/")
            hits = [
                p
                for p in self.ctx.by_basename.get(posixpath.basename(tail), ())
                if (p == tail or p.endswith("/" + tail)) and (not want_dir or p in self.ctx.repo.dirs)
            ]
            if hits:
                return min(hits)
        return None

    def _miss(self, draft: Draft, cls: str, bases: Sequence[str], path: str, expansion: str, tries: list[str]) -> Draft:
        """The verdict on ``expansion`` of ``path``, found under none of ``bases``."""
        if not tries:
            return draft.set("not_checked", "points outside the repository", checked=False)
        if cls == "shell-rel":
            tries = [
                full
                for base in self._anchored(bases, expansion)
                if (full := _repo_path(posixpath.join(base, expansion))) is not None
            ]
            if not tries:
                return draft.set(
                    "not_checked", "may point outside the repository from where the command runs", checked=False
                )
        if cls == "other":
            for sub in sorted(self.ctx.repo.uninitialized_submodules):
                if _ends_inside(expansion, sub):
                    return draft.set("not_checked", f"submodule {sub} is not checked out", checked=False)
            draft.target = expansion
            bare = path in self.ctx.file_names
            if bare and path in MAKEFILE_NAMES and (source := self.ctx.makefile_source) is not None:
                return draft.set("not_checked", f"{source} may generate it", checked=False)
            if bare and path in OPTIONAL_MANIFESTS and not self._once_tracked_version_file(path):
                return draft.set("not_checked", f"a project may have no {path}", checked=False)
            asked = [*tries, expansion] if bare else []
            missed = mark_missing(
                self.ctx, draft, asked, f"no repository file path ends with {expansion}", example_of=path
            )
            if (
                missed.status == "missing"
                and not bare
                and not has_glob(expansion)
                and (why := self._may_be_generated(expansion)) is not None
            ):
                return missed.set("not_checked", why, checked=False)
            return self._never_here(missed, cls, [expansion])
        draft.target = tries[0]
        where = (
            f"{tries[0]} does not exist"
            if cls in ("doc-rel", "shell-rel", "cd-rel") and len(tries) == 1
            else "not found under " + _join_or([b + "/" if b else "the repository root" for b in _bases(bases)])
        )
        if _is_pattern(expansion):
            where = "the pattern matches no file"
        return self._never_here(mark_missing(self.ctx, draft, tries, where, example_of=path), cls, tries)

    def _never_here(self, draft: Draft, cls: str, tries: Sequence[str]) -> Draft:
        """``unresolved`` for a ``missing`` path that git history never had, under a directory that is
        neither in the repository nor in its history: most likely a path in the reader's own project,
        as a tool's manual writes them. A path tried by its tail (class ``other``) has its directory
        wherever a repository directory ends with it.
        """
        history = self.history()
        if draft.status != "missing" or history is None:
            return draft
        parents: list[str] = []
        for path in tries:
            pattern = _is_pattern(path)
            if pattern:
                had = history.matched("**/" + path if cls == "other" else path)
            else:
                had = history.ended(path) if cls == "other" else history.had(path)
            if had:
                return draft
            parents.append(literal_directory(path) if pattern else posixpath.dirname(path.rstrip("/")))
        if (tool := self._tool_named(draft.text)) is not None:
            return draft.set(
                "unresolved",
                f"git history never had it, and it is where {tool} keeps its files in the reader's own project",
                checked=False,
            )
        for parent in parents:
            if not parent or parent in self.ctx.repo.dirs or history.had(parent) or self._under_symlink(parent):
                return draft
            if cls == "other" and (self._ends_directory(parent) or history.ended(parent)):
                return draft
        return draft.set(
            "unresolved",
            f"git history never had it, nor {parents[0]}/: it may be a path in the reader's own project",
            checked=False,
        )

    def _under_symlink(self, directory: str) -> bool:
        """``directory`` is, or is under, a tracked symlink: this repository's, though a checkout without
        symlink support holds it as a file.
        """
        parts = directory.split("/")
        return any("/".join(parts[:end]) in self.ctx.repo.symlinks for end in range(1, len(parts) + 1))

    def _once_tracked_version_file(self, name: str) -> bool:
        """A version file history deleted at the root was this repository's, so a doc that still names it is
        stale. One deleted deeper (a test fixture's) says nothing about the root.
        """
        history = self.history()
        return name in VERSION_FILE_NAMES and history is not None and history.had(name)

    def _tool_named(self, written: str) -> str | None:
        """The repository's name (from its remotes), when the path as written starts with a file or
        directory named after it that the repository root does not have: ``.config/mise.toml``,
        ``.mise/``, ``mise-tasks/x.sh`` or ``.config/miserc.toml`` in the repository ``mise``.
        """
        parts = written.removeprefix("./").split("/")
        if parts[0] == ".config" and len(parts) > 1:
            parts = parts[1:]
        head = parts[0]
        stem = head.lstrip(".").split(".", 1)[0].lower()
        at = written.removeprefix("./")[: written.removeprefix("./").index(head) + len(head)]
        if self.ctx.repo.exists(at) or at in self.ctx.repo.dirs:
            return None
        for slug in self.remotes():
            name = slug.rsplit("/", 1)[-1]
            if name in self.ctx.dirs_by_name:
                # `web/src/indx.ts` may be a typo under `packages/web/`, not the tool's convention.
                continue
            if stem == name or stem == name + "rc" or stem.startswith((name + "-", name + "_")):
                return name
        return None

    def _ends_directory(self, tail: str) -> bool:
        return any(
            directory == tail or directory.endswith("/" + tail)
            for directory in self.ctx.dirs_by_name.get(posixpath.basename(tail), ())
        )

    def _built_output(self, path: str) -> str | None:
        """Why the file may be one the build writes: protoc names the output of a tracked ``.proto`` file in
        the same directory so (``api/hello.proto`` → ``api/hello_grpc.pb.go``, as ``paths=source_relative``
        and ``--python_out`` place it), and the repository tracks no protoc output in that language, so it
        commits none of it.
        """
        suffix = next((suffix for suffix in _PROTOC_OUTPUTS if path.endswith(suffix)), None)
        if suffix is None or _protoc_language(suffix) in self._protoc_committed:
            return None
        source = path[: -len(suffix)] + ".proto"
        if source not in self.ctx.repo.tracked:
            return None
        return f"protoc writes it from {source}, and the repository commits no protoc output in its language"

    @functools.cached_property
    def _protoc_committed(self) -> frozenset[str]:
        """The languages of the tracked protoc output files."""
        return frozenset(
            _protoc_language(next(suffix for suffix in _PROTOC_OUTPUTS if rel.endswith(suffix)))
            for rel in self.ctx.repo.tracked
            if rel.endswith(_PROTOC_OUTPUTS)
        )

    def _may_be_generated(self, shortened: str) -> str | None:
        """Why a shortened path's file may exist once code is generated: a specific rule of a
        tracked ``.gitignore`` ignores it, or a directory on its way, where it would be. It would
        be at the path as written, or under the parent of each directory named like its first one.
        """
        if self._ignores is None:
            self._ignores = TrackedIgnores(self.ctx.repo.tracked, self.ctx.repo.tracked_text)
        head = shortened.split("/", 1)[0]
        if head not in self._parents:
            named = self.ctx.dirs_by_name.get(head, ())
            self._parents[head] = ("", *dict.fromkeys(posixpath.dirname(d) for d in named if "/" in d))
        if (found := self._ignores.first_ignored(self._parents[head], shortened)) is not None:
            where, rule = found
            return f"{rule.source} ignores {where} ({rule.pattern}, line {rule.line}), {MAY_BE_GENERATED}"
        return None

    def _anchored(self, bases: Sequence[str], path: str) -> list[str]:
        """The ``bases`` under which the first directory ``path`` names (after
        its leading ``..``) is there. Under another base a command's path may
        name output it writes (``> out/data.json``), or a sibling checkout
        outside the repository (``uv pip install -e ../sibling``).
        """
        parts = path.split("/")
        ups = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
        anchor = "/".join(parts[: ups + 1])
        dirs = self.ctx.repo.dirs
        return [base for base in bases if _repo_path(posixpath.join(base, anchor)) in dirs]

    def _first_match(self, pattern: str) -> str | None:
        """The first git-visible path, in sorted order, that glob ``pattern``
        matches. Only the paths starting with its literal head are read, and
        the regex runs only on those holding its longest literal piece (less
        its edge slashes, which ``**/`` may consume).
        """
        paths = self.ctx.paths
        head = _GLOB_CHARS.split(pattern, 1)[0]
        piece = max((part.strip("/") for part in _GLOB_CHARS.split(pattern)), key=len)
        start = bisect.bisect_left(paths, head)
        for matcher in _glob_readings(pattern):
            for index in range(start, len(paths)):
                candidate = paths[index]
                if not candidate.startswith(head):
                    break
                if piece in candidate and matcher.matches(candidate):
                    return candidate
        return None

    def resolve_in(self, bases: Sequence[str], path: str) -> tuple[str | None, list[str]]:
        """The repository path ``path`` resolves to under one of ``bases``, and every path tried."""
        tries: list[str] = []
        want_dir = path.endswith("/")
        for base in bases:
            full = _repo_path(posixpath.join(base, path))
            if full is None:
                continue
            tries.append(full)
            if full == "":
                return full, tries
            if not has_glob(full) and (found := self._existing(full + "/" if want_dir else full)) is not None:
                return found, tries
            if _is_pattern(full) and (hit := self._first_match(full)) is not None:
                return hit, tries
        return None, tries

    def _exact(self, path: str) -> str | None:
        """``path`` when git sees it as written (a trailing ``/``: a directory), read through a tracked
        symlink it looks into; no ``path_variants``, so ``scripts/run`` is not ``scripts/run.py``.
        """
        repo = self.ctx.repo
        if (path.rstrip("/") in repo.dirs) if path.endswith("/") else repo.exists(path):
            return path.rstrip("/")
        reached = repo.through_symlink(path)
        return self._exact(reached) if isinstance(reached, str) else None

    def _existing(self, path: str) -> str | None:
        """The git-visible path ``path`` names (a trailing ``/``: a directory), the first of its
        ``path_variants`` for a file, read through a tracked symlink it looks into.
        """
        repo = self.ctx.repo
        if path.endswith("/"):
            if path.rstrip("/") in repo.dirs:
                return path.rstrip("/")
        else:
            for variant in path_variants(path, self.ctx.extensions):
                if repo.exists(variant):
                    return variant
        reached = repo.through_symlink(path)
        return self._existing(reached) if isinstance(reached, str) else None


def _ends_inside(path: str, sub: str) -> bool:
    """Whether a file under ``sub`` could end with ``path``: ``path`` starts
    with a trailing part of ``sub`` (``core_security/x.py`` or
    ``packages/core_security`` for ``backend/packages/core_security``), whole
    segments only.
    """
    parts = sub.split("/")
    return any(is_under(path, "/".join(parts[start:])) for start in range(len(parts)))


def _bases(bases: Sequence[str]) -> list[str]:
    return [base.rstrip("/") for base in dict.fromkeys(bases)]


def _join_or(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " or " + items[-1]


_SHOWN_DEFINITIONS = 3


class FileClaimResolver:
    """A doc saying a name is in a file (``FileClaim``). Only the strong wordings can fail, and
    only on a proof: the path names one tracked Python, TypeScript or JavaScript file, the
    name's last identifier does not occur in it as a whole word, and the file is closed
    (``doc_claims.opens_names`` and the rules next to it list what can expose a name the file does
    not spell). A sentence that denies the claim, puts it in the past or in a condition, offers
    other files, or speaks of another repository, a decision record's context or a history
    section is ``not_checked``, as is a path that is not exactly one file. Where the name is
    defined elsewhere, the finding says where.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        texts: TextReader,
        facts: Callable[[str], DocFacts | None],
        remotes: RemotesReader = frozenset,
    ) -> None:
        self.ctx = ctx
        self.texts = texts
        self.facts = facts
        self.remotes = remotes

    def claim(self, doc: str, claim: FileClaim, external_host: str | None = None) -> Draft:
        last = last_identifier(claim.name)
        draft = Draft(doc, claim.line, "file_claim", claim.text, claim.context, target=f"{claim.path}::{last}")

        def unchecked(reason: str) -> Draft:
            return draft.set("not_checked", reason, checked=False)

        if claim.form not in STRONG_FORMS:
            return unchecked(
                'only a node id (path::name) or "lives in" / "defined in" / "declared in" says where a name is'
            )
        mention = SymbolMention(claim.name, claim.name.replace("::", "."), call=False, jsx=False)
        if is_placeholder_path(claim.path) or has_glob(claim.path):
            return draft.set("skipped", "placeholder", checked=False)
        if is_example_path(claim.path) or is_example_symbol(mention):
            return draft.set("skipped", "example name", checked=False)
        if external_host is not None:
            return unchecked(f"the section shows requests to {external_host}")
        if claim.links_before and other_repository("", claim.links_before, self.remotes):
            return unchecked("the sentence links to another repository")
        if (word := sentence_doubt(claim.sentence)) is not None:
            return unchecked(f"the sentence says {word!r}: it may not state where the name is now")
        if (why := sentence_alternatives(claim.sentence, claim.path)) is not None:
            return unchecked(f"{why}: it may not mean this file alone")
        if (why := self._history(doc, claim)) is not None:
            return unchecked(f"{why}: it may describe what was or what is planned")
        found, why_not = self._locate(doc, claim.path)
        if found is None:
            return unchecked(why_not)
        if last in {posixpath.splitext(part)[0] for part in found.split("/")}:
            return unchecked(f"{last} is a module or package name, which its file need not spell out")
        if not is_claim_file(found):
            return unchecked("only the names in a Python, TypeScript or JavaScript file are checked")
        if found not in self.ctx.repo.tracked:
            return unchecked(f"{found} is not tracked")
        text = self.texts(found)
        if text is None:
            return unchecked(f"{found} cannot be read as text")
        draft.target = f"{found}::{last}"
        if holds_word(text, last):
            return draft.set("ok", f"{found} mentions {last}")
        detail = f"{found} does not contain {last}"
        closed_by = (
            opens_names(found, text),
            calls_at_import(found, text) if claim.form == "node_id" and found.endswith((".py", ".pyi")) else None,
            f"every class or module has {last} without spelling it" if implicit_member(claim.name) else None,
            qualifier_open(found, text, qualifiers(claim.name)),
        )
        if (why := next((reason for reason in closed_by if reason is not None), None)) is not None:
            return unchecked(why)
        elsewhere = sorted(
            {row.location for row in self.ctx.by_name.get(last, ()) if row.scope != "local" and row.file != found}
        )
        draft.defined_in = tuple(elsewhere)
        return draft.set("wrong_file", detail)

    def _history(self, doc: str, claim: FileClaim) -> str | None:
        """Why the doc or the section of the claim may describe what was, what is planned or an option: an
        ADR, whatever its status, or a section ``doc_history`` gives a history or proposal role (neither
        applies to an agent file or a doc a ``[[docs.rules]]`` entry covers, as for the other kinds), else
        ``history_doc``'s directories and headings, which apply to every doc.
        """
        config = self.ctx.config
        facts = self.facts(doc) if doc not in config.agent_files and config.user_rule(doc) is None else None
        if facts is not None:
            if is_adr(doc, facts.adr):
                return "an ADR"
            if (context := history_context(doc, facts, claim.line)) is not None:
                return context.reason
        return history_doc(doc, claim.headings)

    def _locate(self, doc: str, path: str) -> tuple[str | None, str]:
        """The one tracked file ``path`` names, read from the repository root, the doc's directory, a
        path root or the doc's skill, or as the end of a longer path, and the same for each path a
        tracked directory symlink leads to; else None and why. Two files that fit are no file.
        """
        repo = self.ctx.repo
        config = self.ctx.config
        skill = config.skill_dir(doc)
        bases = ["", posixpath.dirname(doc), *(root.prefix for root in config.path_roots), *([skill] if skill else [])]
        wanted = path.rstrip("/")
        base = posixpath.basename(wanted)
        found = {full for start in dict.fromkeys(bases) if (full := _repo_path(posixpath.join(start, wanted)))}
        found.update(
            candidate
            for candidate in self.ctx.by_basename.get(base, ())
            if candidate == wanted or candidate.endswith("/" + wanted)
        )
        for reached in {r for path in list(found) if isinstance(r := repo.through_symlink(path), str)}:
            found.add(reached)
            found.update(
                candidate
                for candidate in self.ctx.by_basename.get(base, ())
                if candidate.endswith("/" + reached.rstrip("/"))
            )
        files = found & repo.files
        dirs = found & repo.dirs
        if path.endswith("/") or (dirs and not files):
            return None, f"{path} is a directory"
        if len(files) > 1:
            shown = ", ".join(sorted(files)[:2])
            return None, f"{len(files)} files fit {path} ({shown} …)"
        if not files:
            return None, f"no file {path} (the path check reports it)"
        return next(iter(files)), ""


def _by_opening(rows: Iterable[RouteRow]) -> LeadingSegments[RouteRow]:
    def opening(row: RouteRow) -> tuple[RouteRow, list[str | None], bool]:
        before = list(takewhile(lambda s: s not in (CATCH, CATCH_OPT), row.segments))
        return row, [None if s == PARAM else s for s in before], len(before) < len(row.segments)

    return LeadingSegments(map(opening, rows))


def _leading_literals(path: Sequence[str]) -> list[str]:
    """The first segments of a mention's path that a route has too when it fits it, whole or as its start."""
    leading = list(takewhile(lambda s: not s.startswith("\0"), path))
    # The start of a route leaves a trailing slash out.
    if len(leading) == len(path) and leading[-1:] == [""]:
        leading.pop()
    return leading


class _RouteStage(NamedTuple):
    """One step of route matching: whether it applies to this mention, the
    rows it searches for one path variant, the test a row must pass against it,
    and the status it gives with its detail (from the rows that fit).
    """

    applies: bool
    rows: Callable[[tuple[str, ...]], Sequence[RouteRow]]
    fits: Callable[[tuple[str, ...], RouteRow], bool]
    status: str
    detail: Callable[[Sequence[RouteRow]], str | None]


def _route_hit(draft: Draft, rows: Sequence[RouteRow], status: str, detail: str | None) -> Draft:
    ordered = sorted(rows, key=lambda r: (r.path, r.method, r.file, r.line))
    draft.target = ordered[0].display
    draft.defined_in = tuple(dict.fromkeys(f"{r.file}:{r.line}" for r in ordered))
    return draft.set(status, detail)


def _route_stages(draft: Draft, variants: Sequence[tuple[str, ...]], stages: Sequence[_RouteStage]) -> Draft | None:
    """The first stage, in order, with rows that fit one of the path's
    variants, tried in order; None when no stage applies.
    """
    for stage in stages:
        if not stage.applies:
            continue
        for variant in variants:
            rows = [row for row in stage.rows(variant) if stage.fits(variant, row)]
            if rows:
                return _route_hit(draft, rows, stage.status, stage.detail(rows))
    return None


def _no_detail(_rows: Sequence[RouteRow]) -> None:
    return None


# The detail of a mention that is only the start of routes, which `doc-impact` reads.
START_OF_ROUTE = "the start of a live route"


def _start_of_route(_rows: Sequence[RouteRow]) -> str:
    return START_OF_ROUTE


def _fits_by_word(rows: Sequence[RouteRow]) -> str:
    return f"only {' or '.join(sorted({r.path for r in rows}))} fits, by a word in a parameter"


def _ends_by_word(rows: Sequence[RouteRow]) -> str:
    return f"only {' or '.join(sorted({r.path for r in rows}))} ends that way, by a word in a parameter"


def _served(rows: Sequence[RouteRow]) -> str:
    return "served: " + ", ".join(sorted({r.method for r in rows}))


_AMBIGUOUS_SHOWN = 5


def _ambiguous_tail(
    draft: Draft, tail: str, noun: str, names: Sequence[str], locations: Sequence[str], *, literal: bool = False
) -> Draft:
    """A ``.../tail`` several routes or pages end with: it fails, naming the
    first few, because it cannot say which one the doc means. ``literal``: the routes end with it
    in literal segments, which a catch-all or a page never outranks.
    """
    draft.literal = literal
    draft.defined_in = tuple(dict.fromkeys(locations))
    shown = ", ".join(names[:_AMBIGUOUS_SHOWN])
    if len(names) > _AMBIGUOUS_SHOWN:
        shown += f" and {len(names) - _AMBIGUOUS_SHOWN} more"
    return draft.set("ambiguous", f"{len(names)} {noun} end with {tail}: {shown}; write the full path")


def _unmounted(rows: Sequence[RouteRow]) -> str:
    first = min(rows, key=lambda r: (r.file, r.line))
    return f"{first.handler} at {first.file}:{first.line} is not mounted on the app"


def _page_hit(
    draft: Draft,
    pages: Sequence[FrontendPage],
    status: str = "frontend",
    detail: str = "a frontend page, route handler or public file",
) -> Draft:
    page = min(pages, key=lambda p: (p.file, p.line))
    draft.page_decided = True
    draft.target = page.display
    draft.defined_in = (f"{page.file}:{page.line}",)
    return draft.set(status, detail)


# A mention failed with one of these passes where a second app serves it. `ambiguous` does not: two of
# the configured app's routes end with that tail, whatever another app has.
_SECOND_APP_EXCUSES = frozenset({"missing", "unmounted", "method_differs", "weak_param"})
# A hidden route at the mention's path with its method would turn each of these into a pass, and a
# hidden include could mount the router `unmounted` names. `ambiguous` joins them unless it is among
# literal routes (`Draft.literal`). `method_differs` joins them unless a route serves the mention's path
# as written (`_served_as_written`): that path is known, and `_ROUTER_REGISTRATIONS` leave it failing.
_HIDDEN_ROUTE_OVERTURNS = frozenset({"missing", "weak_param", "unmounted"})
# The gaps that, without `may_mount`, hide router registrations. Any other may hide a mount, which
# takes a request that a route matches with another method only.
_ROUTER_REGISTRATIONS = frozenset({"opaque_router_call", "unresolved_include"})
# What a catch-all that answers `GET` would turn into a pass (`_defer_to_catch_all`), and `missing`.
_STATIC_FILES_SERVES = frozenset({"missing", "method_differs", "weak_param"})
# A route hidden outside the mention's path or its prefix can only win at the last stages of `match`
# (the start or the end of a route), so only these verdicts can be overturned by one; a visible route
# decided `weak_param` and `method_differs` at an earlier stage. A page decides `weak_param` after them.
_OUTSIDE_PREFIX_OVERTURNS = frozenset({"missing", "unmounted", "ambiguous"})


@dataclass(frozen=True)
class _Reach:
    """What of a route mention decides whether a scope could serve it. ``suffix_stage``: `match` would
    try the mention as the end of a longer route. ``above``: it would try it as the start of one.
    """

    tail: bool = False
    variants: tuple[tuple[str, ...], ...] = ()
    segments: tuple[str, ...] = ()
    glob: bool = False
    above: bool = False
    suffix_stage: bool = False
    root: str | None = None


def _is_under_prefix(mention: Sequence[str], prefix: Sequence[str], *, glob: bool, above: bool = False) -> bool:
    """Whether a mention's path could lie at or under ``prefix``, by whole segments: a parameter
    on either side matches any segment, a catch-all in the prefix covers the rest, and a wildcard or
    catch-all in the mention leaves the rest open. A mention above the prefix is under it only with
    ``above`` (a route below the prefix could start with it). ``glob``: the mention ends in a word with
    a wildcard glued to it, which may be the start of the prefix's segment.
    """
    stem = mention[:-1] if above and mention[-1:] == ("",) else mention
    for index, wanted in enumerate(prefix):
        if wanted == CATCH_OPT:
            return True
        if index >= len(stem):
            return above
        written = stem[index]
        if written == WILD or written in (CATCH, CATCH_OPT) or wanted == CATCH:
            return True
        if wanted == written or PARAM in (wanted, written):
            continue
        return glob and stem[index + 1 : index + 2] == (WILD,) and wanted.startswith(written)
    return True


class RouteResolver:
    """Route mentions against the live routes, the unmounted ones and the
    frontend pages. ``declared_roots`` are the roots
    the route-checked docs name with an un-gated ``METHOD /path``
    (``declared_root``): they pass the bare-path gate with the context's own,
    so a root keeps being checked after its last live route is deleted.

    Without ``[backend]`` (``DocRefsConfig.backend_configured``) the routes
    are unknown, so only a page match resolves; every other verdict, failing
    or not, would be a guess about a backend that lives elsewhere and becomes
    ``not_checked``. ``unknown`` says the same of a configured backend whose
    routes are not known (a stale or missing route capture), with its reason.
    ``mounts``: the exact path prefix of each application a captured app mounts
    that is neither a FastAPI app nor StaticFiles: a mention under one that no route matches is
    ``not_checked``, since that application may serve it.

    ``gaps``: the route gaps of a static analysis that may hide a route (`problems.may_hide_routes`).
    A failing verdict that a hidden route at the mention's path could overturn is ``not_checked``
    when a gap could serve that path: one whose prefix the path is under, or one with no known prefix.

    ``static_mounts``: a ``(prefix, where)`` pair for each mount proven to be StaticFiles, in either
    mode (``where`` names it in a detail). It adds no route, but serves any file in its directory to
    ``GET`` and ``HEAD``, which no mode can list: a ``missing``, ``method_differs`` or ``weak_param``
    mention with such a method (or none) that one covers is ``not_checked``. A mount covers a path
    under its prefix, any path when its prefix is None, and every ``.../tail``. Any other method keeps
    its failing status, since the mount answers 405 to it.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        declared_roots: frozenset[str] = frozenset(),
        unknown: str | None = None,
        mounts: Sequence[str] = (),
        gaps: Sequence[Mapping[str, Any]] = (),
        static_mounts: Sequence[tuple[str | None, str]] = (),
    ) -> None:
        self.ctx = ctx
        self.mounts = mounts
        self.gaps = tuple((hidden_under(gap), gap) for gap in gaps)
        self.static_mounts = tuple(static_mounts)
        self.unknown = unknown if ctx.config.backend_configured else "no [backend] table"
        self.declared_roots = declared_roots
        self.gate_roots = ctx.gate_roots | declared_roots
        self._with_untracked: RouteResolver | None = None
        prefixes = ctx.config.route_prefixes
        self.live_routes = tuple(row for row in ctx.routes if not is_root_catch_all(row.segments, prefixes))
        # The roots of the routes that are served whatever a hidden include mounts: an unmounted router a
        # hidden include may mount under a prefix no longer holds its own root there.
        self.live_roots = _roots((row.segments for row in ctx.routes), prefixes)
        self.catch_alls = tuple(row for row in ctx.routes if is_root_catch_all(row.segments, prefixes))
        self._live = _by_opening(self.live_routes)
        self._unmounted = _by_opening(ctx.unmounted)

    def _live_at(self, path: tuple[str, ...]) -> list[RouteRow]:
        """The live routes that may fit ``path``, whole or as their start."""
        return self._live.fitting(_leading_literals(path))

    def _unmounted_at(self, path: tuple[str, ...]) -> list[RouteRow]:
        return self._unmounted.fitting(_leading_literals(path))

    def _every_live(self, _path: tuple[str, ...]) -> Sequence[RouteRow]:
        """For a ``.../tail``, which may end any route."""
        return self.live_routes

    def _every_unmounted(self, _path: tuple[str, ...]) -> Sequence[RouteRow]:
        return self.ctx.unmounted

    def _root(self, path: str) -> str | None:
        return route_root(mention_segments(path), self.ctx.config.route_prefixes)

    def foreign_root(self, path: str) -> bool:
        """``path`` starts where no route or page of this repository does. A ``.../tail`` and a path that
        starts with a parameter say nothing of where they start.
        """
        root = None if route_tail(path) is not None else self._root(path)
        return root is not None and root not in self.ctx.gate_roots

    def _missing(self, draft: Draft, method: str | None, detail: str) -> Draft:
        """``missing``, unless the frontend pages could not be read and a page
        might be what the doc names (only a mention without a method can be one).
        """
        if method is None and not self.ctx.pages_available:
            draft.unread = ("frontend pages that could not be read",)
            return draft.set("not_checked", "frontend pages could not be read", checked=False)
        return draft.set("missing", detail)

    def route(
        self,
        doc: str,
        mention: RouteMention,
        line: int,
        context: str,
        *,
        bare: bool,
        external_host: str | None = None,
    ) -> Draft:
        """``external_host``: the host of another service the mention's section
        shows requests to; a ``METHOD /path`` there is that service's route.

        A failing verdict that the routes and pages of git-visible untracked
        files would make pass is ``not_checked``: the work tree may serve the
        route, and CI's checkout lacks those files only until they are added.
        One that still fails with them keeps its verdict.
        """
        draft = self._of_any_app(doc, mention, line, context, bare=bare, external_host=external_host)
        if mention.also:
            each = [(mention.method, draft)]
            for method in mention.also:
                shared = replace(mention, method=method, also=())
                found = self._of_any_app(doc, shared, line, context, bare=bare, external_host=external_host)
                each.append((method, found))
            served = [(method, found) for method, found in each if found.status not in BROKEN_STATUSES]
            if served and any(found.status == "method_differs" for _, found in each):
                names = " and ".join(str(method) for method, _ in served)
                detail = f"of its shorthand only {names} {'is' if len(served) == 1 else 'are'} served"
                return served[0][1].set("not_checked", detail, checked=False)
        ctx = self.ctx
        if mention.gone and draft.status in BROKEN_STATUSES:
            return draft.set("not_checked", "the sentence says the route is gone", checked=False)
        if draft.status not in BROKEN_STATUSES or not (
            ctx.untracked_routes or ctx.untracked_unmounted or ctx.untracked_pages
        ):
            return draft
        if self._with_untracked is None:
            self._with_untracked = RouteResolver(
                ctx.with_untracked_routes(),
                self.declared_roots,
                self.unknown,
                self.mounts,
                [gap for _, gap in self.gaps],
                self.static_mounts,
            )
        seen = self._with_untracked._of_any_app(doc, mention, line, context, bare=bare, external_host=external_host)
        if (seen.status, seen.detail, seen.target) == (draft.status, draft.detail, draft.target):
            return draft
        untracked = {row.file for row in (*ctx.untracked_routes, *ctx.untracked_unmounted)} | {
            page.file for page in ctx.untracked_pages
        }
        named = {file for where in seen.defined_in if (file := where.rpartition(":")[0]) in untracked} or untracked
        if seen.status not in BROKEN_STATUSES:
            return draft.set_untracked(named, "serve")
        # Still failing, but not as tracked code alone says: the detail is what the work tree gives.
        draft.untracked = tuple(sorted(named))
        read = f"once the untracked {', '.join(draft.untracked)} {'is' if len(draft.untracked) == 1 else 'are'} read"
        if seen.status == "method_differs" and seen.detail is not None:
            return draft.set(draft.status, f"served with {seen.detail.removeprefix('served: ')} {read}")
        return draft.set(draft.status, f"{seen.detail or seen.status.replace('_', ' ')} {read}")

    def _route(
        self,
        doc: str,
        mention: RouteMention,
        line: int,
        context: str,
        *,
        bare: bool,
        external_host: str | None,
    ) -> Draft:
        draft = Draft(doc, line, "route", mention.text, context, route=(mention.method, mention.path))
        tail = route_tail(mention.path)
        if has_route_placeholder(mention.path if tail is None else tail):
            return draft.set("skipped", "placeholder", checked=False)
        # A tail has no route root, so a gated one never passes the gate.
        if (bare or mention.gated) and (tail is not None or self._root(mention.path) not in self.gate_roots):
            return draft.set("skipped", "not under a backend or frontend route root", checked=False)
        if external_host is not None and mention.method is not None:
            return draft.set("not_checked", f"this section documents the API of {external_host}", checked=False)
        if tail is not None:
            draft = self.match_tail(draft, mention.method, tail)
        else:
            draft = self.match(draft, mention.method, mention.path)
        reach = None
        if (self.mounts or self.gaps) and (
            draft.status in _HIDDEN_ROUTE_OVERTURNS
            or draft.status == "method_differs"
            or (draft.status == "ambiguous" and not draft.literal)
        ):
            reach = self._reach(mention, tail, draft)
            gaps = self.gaps
            if draft.status == "method_differs" and tail is None and self._served_as_written(mention.path):
                gaps = tuple(
                    (prefix, gap)
                    for prefix, gap in gaps
                    if gap.get("kind") not in _ROUTER_REGISTRATIONS or gap.get("may_mount")
                )
            if mounts := self._covering([(prefix, prefix) for prefix in self.mounts], reach, hidden=True):
                draft.target, draft.defined_in = None, ()
                draft.set(
                    "not_checked",
                    f"under {mounts[0] or '/'}, where the app mounts an application that is not a FastAPI app, "
                    "whose routes are not captured",
                    checked=False,
                )
                draft.unread = tuple(f"an application mounted at {prefix or '/'}" for prefix in mounts)
            elif serving := self._covering(gaps, reach, hidden=True):
                draft.target, draft.defined_in = None, ()
                draft.set(
                    "not_checked",
                    f"a route the analysis cannot see may serve it ({gap_text(serving)}); "
                    '`[backend] source = "capture"` in .stack-intel/config.toml reads the routes from the running app',
                    checked=False,
                )
                draft.unread = tuple(gap_text([gap]) for gap in serving)
        if draft.status == "missing" and has_segment_glob(mention.path) and self._glob_could_fit(mention, tail):
            # `/item*` may name `/items`, which is no route under `/item`.
            draft.set("not_checked", "a route could start with the text before the wildcard", checked=False)
        draft = self._defer_to_catch_all(draft, mention.method, mention.path)
        if self.static_mounts and draft.status in _STATIC_FILES_SERVES and methods_compatible(mention.method, "GET"):
            reach = reach or self._reach(mention, tail, draft)
            if files := self._covering(self.static_mounts, reach, hidden=False):
                draft.target, draft.defined_in = None, ()
                draft.set(
                    "not_checked",
                    f"the StaticFiles mount at {files[0]} serves any file in its directory to GET and HEAD, "
                    "and its files are not checked",
                    checked=False,
                )
        if self.unknown is not None and draft.status != "frontend":
            draft.target, draft.defined_in = None, ()
            if self.ctx.config.backend_configured:
                draft.unread = (self.unknown,)
            return draft.set("not_checked", self.unknown, checked=False)
        return draft

    def _of_any_app(
        self,
        doc: str,
        mention: RouteMention,
        line: int,
        context: str,
        *,
        bare: bool,
        external_host: str | None,
    ) -> Draft:
        """``_route``, and a mention it fails, or leaves unchecked for what was not read, that a second app
        serves passes.
        """
        draft = self._route(doc, mention, line, context, bare=bare, external_host=external_host)
        unread = draft.status == "not_checked" and bool(draft.unread)
        if (unread or draft.status in _SECOND_APP_EXCUSES) and (rows := self._in_a_second_app(mention)):
            draft.unread = ()
            return _route_hit(draft, rows, "ok", None)
        return draft

    def _in_a_second_app(self, mention: RouteMention) -> list[RouteRow]:
        """The routes of a second app that serve the mention's whole path with its method, as written or
        with a configured prefix left out or added, or end with its ``.../tail``.
        """
        rows = [r for r in self.ctx.unmounted if r.other_app and methods_compatible(mention.method, r.method)]
        tail = route_tail(mention.path)
        if tail is not None:
            segments = mention_segments(tail)
            return [r for r in rows if match_suffix(segments, r.segments, in_catch_all=False) == "exact"]
        prefixes = self.ctx.config.route_prefixes
        variants = [variant for group in self._variants(mention.path) for variant in group]
        return [r for r in rows if serves_whole(variants, r.segments, prefixes)]

    @staticmethod
    def declared_root(mention: RouteMention, *, bare: bool, prefixes: Sequence[str]) -> str | None:
        """The root a mention declares an API root: one checked without the
        gate (a ``METHOD /path`` with an upper-case or canonical method, not
        a ``.../tail`` and not a placeholder), else None.
        """
        if bare or mention.gated or route_tail(mention.path) is not None or has_route_placeholder(mention.path):
            return None
        return route_root(mention_segments(mention.path), prefixes)

    def _served_as_written(self, path: str) -> bool:
        """Whether a live route serves ``path`` as the doc writes it, segment for segment. A fit through a
        catch-all or a configured prefix does not say what else is served at the path.
        """
        written = mention_segments(path)
        catches = {CATCH, CATCH_OPT}
        return any(
            written == row.segments
            or (not catches & {*written, *row.segments} and match_segments(written, row.segments) == "exact")
            for row in self._live_at(written)
        )

    def _reach(self, mention: RouteMention, tail: str | None, draft: Draft) -> _Reach:
        if tail is not None:
            return _Reach(tail=True)
        prefixes = self.ctx.config.route_prefixes
        segments = mention_segments(mention.path)
        root = route_root(segments, prefixes)
        outside = draft.status in _OUTSIDE_PREFIX_OVERTURNS or (draft.status == "weak_param" and draft.page_decided)
        # A mention decided `unmounted` names a router a hidden include may mount under its prefix: its route
        # then starts there, and the mention may be the end of it.
        roots = self.live_roots if draft.status == "unmounted" else self.ctx.backend_roots
        return _Reach(
            variants=tuple(mention_segments(variant) for variant in route_path_variants(mention.path, prefixes)),
            segments=segments,
            glob=has_segment_glob(mention.path),
            above=outside and (mention.method is None or segments[-1:] == (WILD,)),
            suffix_stage=outside and WILD not in segments and root not in roots,
            root=root,
        )

    def _covering[Served](
        self, scopes: Sequence[tuple[str | None, Served]], reach: _Reach, *, hidden: bool
    ) -> list[Served]:
        """What of ``scopes`` (a path prefix or None, and what it holds) could serve the mention. A tail
        has no known root, so every scope could. ``hidden``: the scope holds routes that are not visible
        (a gap, a captured app's mount), which could also continue a mention that is the start of a
        route, or be the longer route a mention is the end of. A StaticFiles mount (not ``hidden``)
        serves what a route ``<prefix>/{path:path}`` would. A scope whose prefix has the mention's own
        known root is no cover for the end of a route: a route under it would make that root a backend
        root, and the suffix stage does not run for one.
        """
        prefixes = self.ctx.config.route_prefixes
        found = []
        for prefix, served in scopes:
            if prefix is None or reach.tail:
                found.append(served)
                continue
            wanted = mention_segments(prefix.rstrip("/"))
            if hidden and reach.suffix_stage and (reach.root is None or route_root(wanted, prefixes) != reach.root):
                found.append(served)
                continue
            if (not hidden and reach.suffix_stage and strict_suffix(reach.segments, (*wanted, CATCH))) or any(
                _is_under_prefix(variant, wanted, glob=reach.glob, above=hidden and reach.above)
                for variant in reach.variants
            ):
                found.append(served)
        return found

    def _glob_could_fit(self, mention: RouteMention, tail: str | None) -> bool:
        variants = (
            [mention_segments(tail)] if tail is not None else [v for vs in self._variants(mention.path) for v in vs]
        )
        return any(
            methods_compatible(mention.method, row.method)
            and glob_could_fit(variant, row.segments, anywhere=tail is not None)
            for row in self.ctx.routes
            for variant in variants
        )

    def _variants(self, path: str) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
        """``path`` as written and without a configured prefix it starts with,
        then under the prefixes it lacks, as segments.
        """
        prefixes = self.ctx.config.route_prefixes
        written = [mention_segments(variant) for variant in (path, *omitted_prefix_variants(path, prefixes))]
        added = [mention_segments(variant) for variant in added_prefix_variants(path, prefixes)]
        return written, added

    def _catching(self, variants: Sequence[tuple[str, ...]]) -> list[RouteRow]:
        rows = [
            row
            for row in self.catch_alls
            if any(match_segments(variant, row.segments) is not None for variant in variants)
        ]
        return sorted(rows, key=lambda r: (r.path, r.method, r.file, r.line))

    def catching(self, path: str) -> list[RouteRow]:
        """The root catch-all routes that take a mention's path."""
        tail = route_tail(path)
        if tail is not None:
            return self._catching([mention_segments(tail)])
        written, added = self._variants(path)
        return self._catching([*written, *added])

    def _defer_to_catch_all(self, draft: Draft, method: str | None, path: str) -> Draft:
        """A route that fits only with another method or a word in a parameter
        is no failure when a catch-all with the mention's method takes the
        path: the server answers it, and the doc may mean that.
        """
        if draft.status not in ("method_differs", "weak_param"):
            return draft
        compatible = [row for row in self.catching(path) if methods_compatible(method, row.method)]
        if not compatible:
            return draft
        draft.target, draft.defined_in = None, ()
        return draft.set(
            "not_checked", f"served by the catch-all {compatible[0].display}, which serves any path", checked=False
        )

    def _catch_all(self, draft: Draft, method: str | None, variants: Sequence[tuple[str, ...]]) -> Draft | None:
        """The last stage, when no other route fits: a route that starts with a
        catch-all takes the path, so the server answers it, but no route proves
        what the doc says. With a compatible method it is ``not_checked``; with
        another one the server answers 405, which is ``missing``.
        """
        ordered = self._catching(variants)
        if not ordered:
            return None
        compatible = [row for row in ordered if methods_compatible(method, row.method)]
        if compatible:
            named = compatible[0].display
            return draft.set(
                "not_checked", f"served only by the catch-all {named}, which serves any path", checked=False
            )
        served = ", ".join(sorted({row.method for row in ordered}))
        named = ordered[0].display
        return draft.set("missing", f"no route but the catch-all {named} takes this path, and it serves only {served}")

    def match(self, draft: Draft, method: str | None, path: str) -> Draft:
        ctx = self.ctx
        segments = mention_segments(path)
        prefixes = ctx.config.route_prefixes
        written, added = self._variants(path)

        def fits(variant: tuple[str, ...], row: RouteRow) -> bool:
            return methods_compatible(method, row.method) and match_segments(variant, row.segments) == "exact"

        def any_method(variant: tuple[str, ...], row: RouteRow) -> bool:
            return match_segments(variant, row.segments) == "exact"

        def weak(variant: tuple[str, ...], row: RouteRow) -> bool:
            return match_segments(variant, row.segments) == "weak"

        def prefix(variant: tuple[str, ...], row: RouteRow) -> bool:
            return methods_compatible(method, row.method) and strict_prefix(variant, row.segments)

        # A bare path may name the start of routes; a trailing wildcard says
        # so explicitly, also with a method (`GET /appointments/*`).
        wild = bool(segments) and segments[-1] == WILD
        exact_stages = (
            _RouteStage(applies=True, rows=self._live_at, fits=fits, status="ok", detail=_no_detail),
            _RouteStage(method is not None, self._live_at, any_method, "method_differs", _served),
        )
        found = _route_stages(draft, written, exact_stages)
        if found is not None:
            return found
        # A page named exactly beats a backend parameter filled with a word:
        # `/articles/compare` with its own page.tsx is not `/articles/{article_id}`.
        # It also beats a route that only fits once a prefix is added: with a
        # `/api` prefix, the page `/assets` is not the route `/api/assets`.
        if method is None:
            pages = [p for p in ctx.pages if match_segments(segments, p.segments) == "exact"]
            if pages:
                return _page_hit(draft, pages)
        # Before the weak stage: FastAPI serves `/docs` itself even when a
        # top-level `/{id}` route would take the word.
        if "/" + "/".join(segments) in FRAMEWORK_PATHS:
            return draft.set("framework", "served by FastAPI itself")
        found = _route_stages(draft, added, exact_stages)
        if found is not None:
            return found
        variants = [*written, *added]
        starts = _RouteStage(method is None or wild, self._live_at, prefix, "prefix", _start_of_route)
        hidden = bool(self.gaps or self.mounts)
        found = _route_stages(
            draft,
            variants,
            (
                _RouteStage(
                    applies=True,
                    rows=self._live_at,
                    fits=weak,
                    status="weak_param",
                    detail=_fits_by_word,
                ),
                # A hidden include may mount the unmounted router elsewhere, after which a mention that starts a
                # live route is that start: the live routes decide first then.
                *((starts,) if hidden else ()),
                _RouteStage(applies=True, rows=self._unmounted_at, fits=fits, status="unmounted", detail=_unmounted),
                starts,
            ),
        )
        if found is not None:
            return found
        if route_root(segments, prefixes) not in ctx.backend_roots:
            rows = [
                r
                for r in self.live_routes
                if methods_compatible(method, r.method) and strict_suffix(segments, r.segments)
            ]
            if rows:
                return _route_hit(draft, rows, "suffix", "the end of a live route")
        if method is None:
            pages = [p for p in ctx.pages if strict_prefix(segments, p.segments)]
            if pages:
                return _page_hit(draft, pages)
            # Still a failure, as for a backend route, but one that names the
            # page whose parameter took the word.
            pages = [p for p in ctx.pages if match_segments(segments, p.segments) == "weak"]
            if pages:
                displays = " or ".join(sorted({p.display for p in pages}))
                return _page_hit(draft, pages, "weak_param", f"only the page {displays} fits, by a word in a parameter")
        found = self._catch_all(draft, method, variants)
        if found is not None:
            return found
        return self._missing(draft, method, "not in the analyzed backend routes")

    def match_tail(self, draft: Draft, method: str | None, tail: str) -> Draft:
        """A ``.../tail`` mention: the stages of ``match`` that a tail can
        meet, each fitting the end of a route instead of the whole of it.
        """
        ctx = self.ctx
        segments = mention_segments(tail)

        def fits(variant: tuple[str, ...], row: RouteRow) -> bool:
            return methods_compatible(method, row.method) and match_suffix(variant, row.segments) == "exact"

        def any_method(variant: tuple[str, ...], row: RouteRow) -> bool:
            return match_suffix(variant, row.segments) == "exact"

        # Unlike a whole path, a weak fit keeps the method: nearly every tail
        # would otherwise end some route of another method in a parameter.
        def weak(variant: tuple[str, ...], row: RouteRow) -> bool:
            return methods_compatible(method, row.method) and match_suffix(variant, row.segments) == "weak"

        if segments and segments[-1] == WILD:
            rows = [
                r
                for r in self.live_routes
                if methods_compatible(method, r.method) and strict_window(segments, r.segments)
            ]
            if rows:
                return _route_hit(draft, rows, "suffix", "a part of a live route")
            return self._missing(draft, method, f"no live route holds {tail}")
        # A tail names one route only while one path ends with it: once two
        # do (`.../approve`), it would keep passing after either is removed.
        # A catch-all under a prefix (`/files/{path:path}`) ends with every
        # tail, so it counts only when no route ends with the tail's segments.
        rows = [row for row in self.live_routes if fits(segments, row)]
        literal = [row for row in rows if match_suffix(segments, row.segments, in_catch_all=False) == "exact"]
        rows = literal or rows
        if len({row.path for row in rows}) > 1:
            ordered = sorted(rows, key=lambda r: (r.path, r.method, r.file, r.line))
            names = list(dict.fromkeys(r.display for r in ordered))
            return _ambiguous_tail(
                draft, tail, "live routes", names, [f"{r.file}:{r.line}" for r in ordered], literal=bool(literal)
            )
        if rows:
            return _route_hit(draft, rows, "suffix", "the end of a live route")
        found = _route_stages(
            draft,
            [segments],
            (_RouteStage(method is not None, self._every_live, any_method, "method_differs", _served),),
        )
        if found is not None:
            return found
        if method is None:
            pages = [p for p in ctx.pages if match_suffix(segments, p.segments) == "exact"]
            displays = sorted({p.display for p in pages})
            if len(displays) > 1:
                locations = sorted(f"{p.file}:1" for p in pages)
                return _ambiguous_tail(draft, tail, "frontend pages", displays, locations)
            if pages:
                return _page_hit(draft, pages, detail="the end of a frontend page, route handler or public file")
        found = _route_stages(
            draft,
            [segments],
            (
                _RouteStage(
                    applies=True,
                    rows=self._every_live,
                    fits=weak,
                    status="weak_param",
                    detail=_ends_by_word,
                ),
                _RouteStage(applies=True, rows=self._every_unmounted, fits=fits, status="unmounted", detail=_unmounted),
            ),
        )
        if found is not None:
            return found
        if method is None:
            pages = [p for p in ctx.pages if match_suffix(segments, p.segments) == "weak"]
            if pages:
                displays = " or ".join(sorted({p.display for p in pages}))
                return _page_hit(
                    draft, pages, "weak_param", f"only the page {displays} ends that way, by a word in a parameter"
                )
        found = self._catch_all(draft, method, [segments])
        if found is not None:
            return found
        return self._missing(draft, method, f"no live route ends with {tail}")


# What every class has without defining it, the same on 3.13 to 3.15: the members of `type` and `object`
# (`mro`, `__name__`, `__init__`) and what class creation adds to the class namespace.
_EVERY_CLASS_HAS = frozenset(
    {
        *dir(type),
        *dir(object),
        "__annotate__",
        "__annotations__",
        "__dict__",
        "__doc__",
        "__firstlineno__",
        "__module__",
        "__qualname__",
        "__static_attributes__",
        "__type_params__",
        "__weakref__",
    }
)


NO_DEFINITION = "no definition in the symbol index and no use in tracked code"


# Rust macros, derives and outside traits, and Go generated code, define names no file shows.
_NATIVE_UNPROVEN = (
    "no definition in the symbol index and no use in tracked code; in a repository with Rust or Go,"
    " macros and generated code may define it"
)


_PLATFORM = "a JavaScript, Web or Node.js global, or a Node.js core module: the platform's, not this repository's"
_LINKED_DOC_SUFFIXES = (".md", ".markdown", ".mdx")
_PAGE_SUFFIXES = (".html", *_LINKED_DOC_SUFFIXES)


def _page_stem(path: str) -> str:
    """A docs page's path as a docs site serves it: without its extension, and a directory index as the directory."""
    if path.lower().endswith(_PAGE_SUFFIXES):
        path = posixpath.splitext(path)[0]
    return "" if path == "index" else path.removesuffix("/index")


def _package_name(manifest: str, text: str | None) -> str | None:
    """The package name a ``package.json``, ``pyproject.toml`` or ``Cargo.toml`` text declares, if it parses."""
    if text is None:
        return None
    try:
        data = json.loads(text) if manifest == "package.json" else tomllib.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    table = data if manifest == "package.json" else data.get("project" if manifest == "pyproject.toml" else "package")
    name = table.get("name") if isinstance(table, dict) else None
    return name if isinstance(name, str) else None


# `module path` or the block form `module (` newline path newline `)`; each part matches its own characters.
_GO_MODULE_RE = re.compile(r"""^[ \t]*module(?:[ \t]*\([ \t]*\r?\n[ \t]*|[ \t]+)"?([^\s"()]+)""", re.MULTILINE)
_FENCE_LABEL_RE = re.compile(r"\s*(?://|#)\s*([\w.-]+)\s*")


def _fence_label(fence: Fence) -> str | None:
    """The lower-case word a code block's first line is a comment of, alone: ``// zx``, ``# bash``."""
    match = _FENCE_LABEL_RE.fullmatch(fence.lines[0]) if fence.lines else None
    return match.group(1).lower() if match else None


class SymbolResolver:
    """Symbol mentions against the symbol index, then what tracked code binds
    and uses: the top-level names of each Python module (``modules``) and the
    identifier words of every code file (``words``), both read only when the
    index has no answer. In an agent file, a name that sits beside the word
    ``agent``, ``skill``, ``command`` or ``prompt``, or is written ``/name``,
    also resolves to the subagent, skill or command of that name the
    repository defines (``agents``); that only ever turns ``unresolved`` or
    ``missing`` into ``ok``.

    ``words`` also holds the words of the code files that could not be parsed or
    decoded (``lenient``), which are read as plain text and whose definitions the
    index does not see. A mention ``ok`` only with their words is ``not_checked``,
    and so is a ``missing`` one that such a file may define or bind.

    A name nothing in the repository defines or uses is no finding when its
    code span places it elsewhere (``_elsewhere``): a link to another site, or a
    code block of the doc (or of the doc the span links to) that declares it.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        words: WordsReader,
        modules: ModulesReader,
        agents: AgentNamesReader = lambda: NO_NAMES,
        lenient: LenientReader = lambda: NO_LENIENT,
        facts: FactsReader = lambda _rel: None,
        remotes: RemotesReader = frozenset,
        sites: SiteReader = _no_site,
        untracked_words: UntrackedWordsReader = lambda: MappingProxyType({}),
        once_defined: Callable[[str], bool] = lambda _name: False,
        member_file: Callable[[str, str], str | None] = lambda _owner, _member: None,
    ) -> None:
        self.ctx = ctx
        self.once_defined = once_defined
        self.member_file = member_file
        self.untracked_words = untracked_words
        self._with_untracked: SymbolResolver | None = None
        self.words = words
        self.modules = modules
        self.agents = agents
        self.lenient = lenient
        self.facts = facts
        self.remotes = remotes
        self.sites = sites
        self._declared: dict[str, frozenset[str]] = {}

    def symbol(
        self,
        doc: str,
        mention: SymbolMention,
        line: int,
        context: str,
        lead: str = "",
        trail: str = "",
        span: CodeSpan | None = None,
    ) -> Draft:
        draft = self._symbol(doc, mention, line, context, lead, trail, span)
        if draft.status == "missing" and (
            files := self._untracked_pass(doc, mention, line, context, lead, trail, span)
        ):
            return draft.set_untracked(files, "define or use")
        lenient = self.lenient()
        if not lenient.files:
            return draft
        if draft.status == "ok":
            strict = SymbolResolver(self.ctx, lambda: lenient.strict, self.modules, self.agents)
            if strict._symbol(doc, mention, line, context, lead, trail).status != "ok":
                return draft.set("not_checked", lenient.only_support(mention.parts), checked=False)
        elif draft.status == "missing" and (why := lenient.may_hold(mention.parts, self.modules())) is not None:
            return draft.set("not_checked", why, checked=False)
        return draft

    def _untracked_pass(
        self,
        doc: str,
        mention: SymbolMention,
        line: int,
        context: str,
        lead: str,
        trail: str,
        span: CodeSpan | None,
    ) -> set[str]:
        """The git-visible untracked code files, when the mention resolves with their symbol rows and
        words added to the tracked ones (each check of `_symbol` applies, its qualifier rules too):
        those that define a part of the name or use its last part, else all of them. Empty when it
        still fails.
        """
        untracked = self.untracked_words()
        if not untracked and not self.ctx.untracked_symbols:
            return set()
        if self._with_untracked is None:
            merged = union([self.words(), *untracked.values()])
            self._with_untracked = SymbolResolver(
                self.ctx.with_untracked_symbols(),
                lambda: merged,
                self.modules,
                self.agents,
                facts=self.facts,
                remotes=self.remotes,
                sites=self.sites,
                once_defined=self.once_defined,
                member_file=lambda owner, member: (
                    self.member_file(owner, member)
                    or next(
                        (rel for rel, got in untracked.items() if named_owner(rel) == owner and member in got.words),
                        None,
                    )
                ),
            )
        seen = self._with_untracked._symbol(doc, mention, line, context, lead, trail, span)
        if seen.status in BROKEN_STATUSES:
            return set()
        parts = mention.parts
        files = {row.file for row in self.ctx.untracked_symbols if row.name in parts}
        files.update(rel for rel, words in untracked.items() if parts[-1] in words.words)
        return files or set(untracked) | {row.file for row in self.ctx.untracked_symbols}

    def _symbol(
        self,
        doc: str,
        mention: SymbolMention,
        line: int,
        context: str,
        lead: str,
        trail: str,
        span: CodeSpan | None = None,
    ) -> Draft:
        draft = self._lookup(doc, mention, line, context)
        if draft.status == "missing" and span is not None:
            draft = self._elsewhere(draft, doc, mention, span)
        if draft.status == "missing" and span is not None and denial_cue(span.sentence, span.text):
            return draft.set("not_checked", _DENIED, checked=False)
        if draft.status in ("unresolved", "missing") and doc in self.ctx.config.agent_files:
            if kinds := agent_kinds(lead, trail):
                draft = self._defined(draft, mention.name, kinds)
            if draft.status == "missing" and not (
                len(mention.parts) > 1 and mention.parts[0] in self.ctx.python_classes
            ):
                # Outside `Class.attr` of a project class, an instruction file names the tools and
                # hooks of its harness and the APIs of other projects (`WebFetch`, `Intl.NumberFormat`).
                return draft.set("unresolved", NO_DEFINITION, checked=False)
        return draft

    def agent_name(self, doc: str, text: str, line: int, context: str, lead: str = "", trail: str = "") -> Draft | None:
        """A span no symbol mention takes (``/deploy``, ``code-review``): a reference
        only when it names a subagent, skill or command of the repository.
        """
        if doc not in self.ctx.config.agent_files:
            return None
        if (name := slash_command(text)) is not None:
            kinds: tuple[str, ...] = ("command", "skill")
        elif (name := agent_name(text)) is not None:
            kinds = agent_kinds(lead, trail)
        else:
            return None
        draft = Draft(doc, line, "symbol", text.strip(), context, target=name, status="missing")
        draft = self._defined(draft, name, kinds)
        return draft if draft.status == "ok" else None

    def _python_defined(self, name: str) -> bool:
        return any(row.language == "python" for row in self.ctx.by_name.get(name, ()))

    def _elsewhere(self, draft: Draft, doc: str, mention: SymbolMention, span: CodeSpan) -> Draft:
        if (host := self._other_site(span.link)) is not None:
            return draft.set("not_checked", f"the span links to {host}, which documents it", checked=False)
        head = mention.parts[0]
        if self._repository_names(mention.parts):
            return draft
        linked = self._linked_docs(doc, span.link)
        for where in (doc, *linked):
            if head in self._declared_in(where):
                owner = "the doc" if where == doc else where
                return draft.set("not_checked", f"{owner} declares {head} in its own example", checked=False)
        if span.link is not None and (
            other := self._shown_as_other(doc, linked, span.link, mention.name, call=mention.call)
        ):
            label, slug = other
            why = (
                f"the section it links to uses it only in code blocks labelled {label}, which the page links to "
                f"({slug})"
            )
            return draft.set("not_checked", why, checked=False)
        return draft

    def _shown_as_other(
        self, doc: str, linked: Sequence[str], link: str, name: str, *, call: bool
    ) -> tuple[str, str] | None:
        """``(label, repository)`` when the section the span links to shows ``name`` as another repository's
        code: a code block of that section uses it, and each one that does opens with a comment that is
        only the name of a repository the page links to (``// zx`` beside ``[zx](https://github.com/google/zx)``),
        not one of this repository's remotes. A repository without a remote cannot tell another repository
        from itself, and a label that is this repository's own name never counts (``_own_names``).
        """
        if not self.remotes():
            return None
        path, _, fragment = link.partition("#")
        target = linked[0] if linked else doc if not path else None
        facts = self.facts(target) if target is not None and fragment else None
        if facts is None:
            return None
        heading = next((h for h in facts.headings if h.slug == unquote(fragment).lower()), None)
        section = next((s for s in facts.sections if heading is not None and s.start_line == heading.line), None)
        if section is None:
            return None
        others = {
            slug.rsplit("/", 1)[-1]: slug
            for found in facts.links
            if (slug := repository_slug(found.href)) is not None and slug not in self.remotes()
        }
        # A call mention is used where the code calls it, not where a comment or a package name spells it.
        used = re.compile(rf"(?<![\w$.\-]){re.escape(name)}" + (r"\s*\(" if call else r"(?![\w$])"))
        labels: set[str | None] = set()
        for fence in facts.fences:
            if section.start_line < fence.line <= section.end_line:
                label = _fence_label(fence)
                if used.search("\n".join(fence.lines[1:] if label else fence.lines)):
                    labels.add(label)
        if len(labels) != 1 or (label := labels.pop()) is None or label not in others:
            return None
        if label in self._own_names or others[label] in self._own_names:
            return None
        return label, others[label]

    @functools.cached_property
    def _own_names(self) -> frozenset[str]:
        """This repository's own names, lower case: the name part of each remote, the checkout directory's
        name, the package name of each tracked ``package.json`` (its scope dropped), ``pyproject.toml``
        ``[project]`` and ``Cargo.toml`` ``[package]``, and each tracked ``go.mod``'s module path, both its
        last segment (before a ``/vN``) and, on a repository host, its ``repository_slug``. A renamed fork
        keeps its upstream's name only in what it tracks.
        """
        names = {slug.rsplit("/", 1)[-1] for slug in self.remotes()}
        names.add(self.ctx.repo.repo_root.name)
        for rel in self.ctx.repo.tracked:
            base = posixpath.basename(rel)
            if base == "go.mod":
                module = _GO_MODULE_RE.search(self.ctx.repo.tracked_text(rel) or "")
                if module is not None:
                    path = module.group(1)
                    names.add(re.sub(r"/v\d+$", "", path).rsplit("/", 1)[-1])
                    if (slug := repository_slug(f"https://{path}")) is not None:
                        names.add(slug)
            elif base in ("package.json", "pyproject.toml", "Cargo.toml") and (
                name := _package_name(base, self.ctx.repo.tracked_text(rel))
            ):
                names.add(name.rsplit("/", 1)[-1])
        return frozenset(name.lower() for name in names)

    def _repository_names(self, parts: Sequence[str]) -> bool:
        """Whether the repository defines the name or its head, in any language the index reads, or has a
        module of the head's name: a doc's excerpt of that code does not excuse a misspelled member.
        """
        head = parts[0]
        defined = any(not in_dot_dir(row.file) for name in (head, parts[-1]) for row in self.ctx.by_name.get(name, ()))
        return defined or bool(self.modules().get((head,)))

    def _other_site(self, link: str | None) -> str | None:
        """The host of a web link that is not to one of the repository's own remotes."""
        if link is None or not is_external_href(link):
            return None
        parts = urlsplit(link)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        slug = repository_slug(link)
        return None if slug is not None and slug in self.remotes() else parts.hostname

    def _declared_in(self, doc: str) -> frozenset[str]:
        if doc not in self._declared:
            facts = self.facts(doc)
            self._declared[doc] = (
                declared_names(line for fence in facts.fences for line in fence.lines) if facts else frozenset()
            )
        return self._declared[doc]

    @functools.cached_property
    def _scope_pages(self) -> Mapping[str, tuple[str, ...]]:
        """Every trailing run of the path segments of each scope doc's ``_page_stem`` → those docs."""
        index: dict[str, list[str]] = {}
        for rel in sorted(self.ctx.repo.files):
            if not self.ctx.config.in_scope(rel) or not rel.lower().endswith(_LINKED_DOC_SUFFIXES):
                continue
            segments = _page_stem(rel).split("/")
            for start in range(len(segments)):
                index.setdefault("/".join(segments[start:]), []).append(rel)
        return MappingProxyType({key: tuple(docs) for key, docs in index.items()})

    def _linked_docs(self, doc: str, link: str | None) -> list[str]:
        """The doc a link reaches: a relative link from the doc's directory, to the file or, as a docs site
        serves it, to the page without its extension or a directory's index; a site-root link
        (``/reference/configuration/#badgeconfig``) to the page the doc's docs site serves there (``doc_sites``),
        in or out of scope, else to the one scope doc whose path ends with it. A relative link that misses on
        GitHub also reaches the page the site serves.
        """
        if not link or is_external_href(link):
            return []
        path = unquote(link.partition("#")[0].split("?", 1)[0])
        if not path:
            return []
        if path.startswith("/"):
            if served := self._site_page(doc, path):
                return served
            found = self._scope_pages.get(_page_stem(path.strip("/")), ())
            return list(found) if len(found) == 1 else []
        target = link_target(
            doc,
            path,
            lambda rel: rel in self.ctx.repo.files or rel in self.ctx.repo.dirs,
            _tracked_text(self.ctx.repo),
        )
        if not target:
            return self._site_page(doc, path)
        files = self.ctx.repo.files
        if target in files:
            return [target] if target.lower().endswith(_LINKED_DOC_SUFFIXES) else []
        stem = _page_stem(target)
        candidates = [stem + suffix for suffix in _LINKED_DOC_SUFFIXES]
        candidates += [f"{stem}/{name}{suffix}" for name in ("index", "README") for suffix in _LINKED_DOC_SUFFIXES]
        return [c for c in candidates if c in files][:1] or self._site_page(doc, path)

    def _site_page(self, doc: str, path: str) -> list[str]:
        site = self.sites(doc)
        if site is None or not site.modeled:
            return []
        try:
            hit = site.resolve(doc, path, self.ctx.repo.files)
        except Exception as exc:  # noqa: BLE001 - a link the site's reading cannot follow reaches no page
            self.ctx.unread_link(doc, exc)
            return []
        return [hit.path] if hit is not None and hit.page else []

    @functools.cached_property
    def _javascript(self) -> bool:
        return bool(self.ctx.manifest_dirs) or any(rel.endswith(TS_SUFFIXES) for rel in self.ctx.repo.tracked)

    @functools.cached_property
    def _python(self) -> bool:
        return any(rel.endswith(PY_SUFFIXES) for rel in self.ctx.repo.tracked)

    def _platform_class(self, mention: SymbolMention) -> bool:
        """A class Python's standard library or a browser has, bare or, for Python, under its module, that
        is not this repository's own.
        """
        parts = mention.parts
        if mention.jsx:
            return False
        if len(parts) == 1:
            found = (self._python and parts[0] in PYTHON_CLASSES) or (self._javascript and parts[0] in BROWSER_CLASSES)
            return found and not self.once_defined(parts[0])
        if not (self._python and ".".join(parts) in PYTHON_DOTTED):
            return False
        # The full name means Python's class, unless the repository has a module of its own by that name.
        return parts[0] not in self._python_names or not self.once_defined(parts[-1])

    @functools.cached_property
    def _python_names(self) -> set[str]:
        """The names an import could find a module or package of this repository under."""
        paths = (
            rel.removesuffix(".py").removesuffix(".pyi") for rel in self.ctx.repo.tracked if rel.endswith(PY_SUFFIXES)
        )
        return {part for path in paths for part in path.split("/")}

    def _platform(self, mention: SymbolMention) -> bool:
        """A JavaScript global, or a member of a global or Node.js core module whose members the
        platform fixes (``URL.createObjectURL``, ``https.ServerOptions``); never a member of an open
        namespace (``window.AppConfig``).
        """
        parts = mention.parts
        head = parts[0]
        if mention.jsx or not self._javascript or self._other_language_head(parts):
            return False
        if len(parts) == 1:
            return head in JS_GLOBALS
        return head not in OPEN_NAMESPACES and (head in JS_GLOBALS or head in NODE_MODULES)

    def _defined(self, draft: Draft, name: str, kinds: tuple[str, ...]) -> Draft:
        found = self.agents().find(name, kinds)
        if found is None:
            return draft
        kind, rel = found
        draft.defined_in = (f"{rel}:1",)
        return draft.set("ok", f"the {kind} defined in {rel}", checked=True)

    def _members(self, mention: SymbolMention) -> Sequence[SymbolRow]:
        """For ``value.member`` whose head is a lower-case value (neither a
        module nor a class), the index's members of that last name: every
        method for a call (``ctx.require_admin()``), else the one attribute
        when only one class defines it, since a name many classes share says
        nothing about which one the value is. Never for a CamelCase last part
        or a JSX tag: a nested class, an object property or any class's method
        of that name says nothing about ``oldorder.LineItem`` or
        ``<oldicons.ArrowLeft />``.
        """
        parts = mention.parts
        head = parts[0]
        if len(parts) < 2 or not head[:1].islower() or self.modules().get((head,)):
            return []
        if mention.jsx or is_camel_case(parts[-1]):
            return []
        if any(row.kind in CLASS_KINDS and not in_dot_dir(row.file) for row in self.ctx.by_name.get(head, ())):
            return []
        return self.ctx.members(parts[-1], call=mention.call)

    def _rust_path(self, doc: str, mention: SymbolMention, line: int, context: str) -> Draft:
        """A Rust path or macro (``AppState::new``, ``crate::config::load()``, ``make!``): ``ok``
        when a definition has that container or module, or tracked code uses its last part, and
        otherwise ``unresolved``, never ``missing``. A crate, a trait from outside the repository,
        a derive or a macro may give any path a definition no file shows, and a path's head may be
        another language's (``Widget::resizeTo``) or a crate named like a directory.
        """
        draft = Draft(doc, line, "symbol", mention.text, context, target=mention.name, checked=False)
        parts = list(mention.parts)
        while len(parts) > 1 and parts[0] in RUST_PATH_ANCHORS:
            parts.pop(0)

        def definitions() -> list[SymbolRow]:
            return [
                row
                for row in self.ctx.by_name.get(parts[-1], ())
                if len(parts) == 1
                or row.container == parts[-2]
                or qualifiers_match(
                    row.container,
                    row.file,
                    parts[:-1],
                    name=row.name,
                    scope=row.scope,
                    bindings=self.ctx.package_bindings,
                )
            ]

        if defined_in := self.ctx.listed("rust path", mention.name, definitions):
            draft.defined_in = defined_in
            return draft.set("ok", "defined in the symbol index")
        if parts[-1] in self.words().words:
            return draft.set("ok", "used in tracked code")
        if is_example_symbol(mention):
            return draft.set("skipped", "placeholder or example name")
        if any(is_id_like(part) for part in parts):
            return draft.set("skipped", "looks like an identifier value")
        return draft.set("unresolved", NO_DEFINITION)

    def _native_dotted(self, draft: Draft, parts: Sequence[str]) -> Draft | None:
        """``pkg.Name``, ``Type.Member`` or a longer chain whose head is no Python or TypeScript
        name: ``ok`` when a Go package (its clause or directory) or a Go type defines the last
        name, the head is a Rust or Go type or Go package and code uses the last name, or the head
        is a package path (``net/http``) and code uses the name qualified by its last element
        (``http.Client``); else None.
        A Go definition counts whatever else the head names (a Python module ``foo`` beside a Go
        ``package foo``); the use of the last name does not when the head is a Python or TypeScript name.
        """
        if defined_in := self.ctx.listed(
            "go",
            ".".join(parts),
            lambda: [row for row in self.ctx.by_name.get(parts[-1], ()) if self._in_go_package(row, parts[:-1])],
        ):
            draft.defined_in = defined_in
            return draft.set("ok", "defined in the symbol index")
        if self._other_language_head(parts):
            return None
        native = self.ctx.native
        head = parts[0]
        if (head in native.types or head in native.go_packages) and parts[-1] in self.words().words:
            return draft.set("ok", "used in tracked code")
        # Go code names an imported package by the last element of its path: `sql.DB` for `database/sql.DB`.
        if "/" in head and self.words().has_dotted(".".join([head.rsplit("/", 1)[-1], *parts[1:]])):
            return draft.set("ok", "used in tracked code")
        return None

    def _other_language_head(self, parts: Sequence[str]) -> bool:
        """A dotted name whose head the Python or TypeScript index has, or a Python module."""
        head = parts[0]
        return len(parts) > 1 and (
            head in self.ctx.python_classes
            or bool(self.modules().get((head,)))
            or any(
                row.language not in NATIVE_LANGUAGES and not in_dot_dir(row.file)
                for row in self.ctx.by_name.get(head, ())
            )
        )

    def _in_go_package(self, row: SymbolRow, qualifier: Sequence[str]) -> bool:
        """``pkg.Name``, ``pkg.Type.Member`` or ``Type.Member``, with ``pkg`` the package clause
        or the directory of the Go file that defines the name, or a directory path that ends with
        its directory (``internal/server.NewServer``).
        """
        if row.language != "go":
            return False
        packages = self.ctx.native.go_file_packages.get(row.file, frozenset())
        directory = posixpath.dirname(row.file)
        package = qualifier[0]
        if "/" in package:
            in_package = directory == package or directory.endswith("/" + package)
        else:
            in_package = package in packages
        if len(qualifier) == 1:
            return row.container == package or (row.container is None and in_package)
        return len(qualifier) == 2 and in_package and row.container == qualifier[1]

    def _definitions(self, parts: Sequence[str]) -> Iterable[SymbolRow]:
        rows = self.ctx.by_name.get(parts[-1], ())
        if len(parts) == 1:
            return rows
        return [
            row
            for row in rows
            if qualifiers_match(
                row.container,
                row.file,
                parts[:-1],
                name=row.name,
                scope=row.scope,
                bindings=self.ctx.package_bindings,
            )
        ]

    def _lookup(self, doc: str, mention: SymbolMention, line: int, context: str) -> Draft:
        if mention.rust_path:
            return self._rust_path(doc, mention, line, context)
        tier = symbol_tier(mention, self.ctx.python_classes)
        draft = Draft(doc, line, "symbol", mention.text, context, target=mention.name, checked=tier == "A")
        parts = mention.parts
        if defined_in := self.ctx.listed("name", mention.name, lambda: self._definitions(parts)):
            draft.defined_in = defined_in
            return draft.set("ok", "defined in the symbol index")
        if len(parts) > 1 and (module := bound_by_module(parts, self.modules())) is not None:
            return draft.set("ok", f"bound at the top level of {module}")
        words = self.words()
        used = (
            mention.name in words.words or mention.name in BUILTIN_WORDS
            if len(parts) == 1
            else words.has_dotted(mention.name)
        )
        if used:
            return draft.set("ok", "used in tracked code")
        if len(parts) == 1 and is_upper_fragment(mention.name) and any(w.endswith(mention.name) for w in words.words):
            return draft.set("ok", "the end of a name used in tracked code")
        if len(parts) > 1 and (found := self._native_dotted(draft, parts)) is not None:
            return found
        if is_example_symbol(mention):
            return draft.set("skipped", "placeholder or example name", checked=False)
        if any(is_id_like(part) for part in parts):
            return draft.set("skipped", "looks like an identifier value", checked=False)
        if len(parts) == 2 and parts[0] in self.ctx.member_classes and parts[1] in _EVERY_CLASS_HAS:
            return draft.set("ok", "a member every class has")
        if len(parts) == 2 and parts[0] in self.ctx.python_classes and is_dunder(parts[1]):
            return draft.set("unresolved", "a dunder a class has only when something defines it", checked=False)
        if len(parts) > 1 and (module := open_module(parts, self.modules())) is not None:
            return draft.set(
                "unresolved",
                f"{module} may bind it at run time (a module __getattr__, or a star import that cannot be followed)",
            )
        if members := self._members(mention):
            if is_dunder(parts[-1]) and not any((m.container or "").split(".")[-1] == parts[-2] for m in members):
                return draft.set("unresolved", "a dunder, which a value before it gives no one class", checked=False)
            if len(members) == 1:
                draft.defined_in = (members[0].location,)
            where = members[0].location if len(members) == 1 else f"{len(members)} places"
            return draft.set("ok", f"a {members[0].kind} {parts[-1]} is defined in {where}", checked=False)
        if tier == "B":
            return draft.set("unresolved", NO_DEFINITION)
        if not self.ctx.config.backend_configured and any(self._python_defined(part) for part in parts[:-1]):
            # `Box.Attr`, `pkg.m.Box.Attr`, `Alias.Attr`: tier A by the CamelCase end, but without a
            # backend no definition's attributes are proven, only a module's top-level bindings.
            return draft.set(
                "unresolved", "an attribute of a definition whose attributes the index does not all see", checked=False
            )
        if self._platform(mention):
            return draft.set("unresolved", _PLATFORM, checked=False)
        if self._platform_class(mention):
            return draft.set("unresolved", "a class of Python's standard library or of the browser", checked=False)
        if self.ctx.native_code and not mention.jsx and not self._other_language_head(parts):
            return draft.set("unresolved", _NATIVE_UNPROVEN, checked=False)
        if (
            len(parts) > 1
            and not mention.jsx
            and not (self._other_language_head(parts) or self._other_language_head(parts[-2:]))
            and (rel := self.member_file(parts[-2], parts[-1]))
        ):
            why = f"{rel} spells {parts[-1]}, in a language whose definitions are not read"
            return draft.set("unresolved", why, checked=False)
        # No submodule exemption: backend code imports and names what it uses
        # from a submodule, so a name the docs share with it resolves through
        # tracked code whether or not the submodule is checked out.
        return draft.set("missing", NO_DEFINITION)


_NO_DIRECTORY = "the doc names no directory"
# Names docs write for "your script here"; checked only after the lookup, so a
# defined one still resolves.
_PLACEHOLDER_NAMES = frozenset({"target", "task", "script", "script-name", "task-name", "target-name"})
_NEEDS_MONOREPO = "a {form} name needs a monorepo root (monorepo_root = true in the root mise config)"


def _where(directory: str) -> str:
    return directory or "the repository root"


def _chain(directory: str) -> list[str]:
    """``a/b`` → ``["", "a", "a/b"]``: the directories mise reads config from."""
    parts = directory.split("/") if directory else []
    return ["", *("/".join(parts[: end + 1]) for end in range(len(parts)))]


@dataclass
class _Tasks:
    """The mise tasks some directories' files define. ``maybe``: names a file
    task may answer to; ``env_only``: names only an environment config the
    command does not select defines; ``unreadable`` and ``opaque``: why the
    set may be incomplete.
    """

    names: dict[str, str] = field(default_factory=dict)
    maybe: dict[str, str] = field(default_factory=dict)
    env_only: dict[str, str] = field(default_factory=dict)
    configs: list[str] = field(default_factory=list)
    unreadable: list[Unreadable] = field(default_factory=list)
    opaque: list[str] = field(default_factory=list)

    def add(self, names: Iterable[str], rel: str) -> None:
        for name in names:
            self.names.setdefault(name, rel)

    def merge(self, other: _Tasks) -> None:
        for mine, theirs in ((self.names, other.names), (self.maybe, other.maybe), (self.env_only, other.env_only)):
            for name, rel in theirs.items():
                mine.setdefault(name, rel)
        self.configs += other.configs
        self.unreadable += other.unreadable
        self.opaque += other.opaque


@dataclass(frozen=True)
class _Monorepo:
    """A root mise config with ``monorepo_root``: ``config_roots`` are its
    patterns, None when mise finds the roots itself (every directory with mise
    files); ``aliases`` its ``[monorepo.path_aliases]``.
    """

    config_roots: tuple[str, ...] | None
    aliases: Mapping[str, str]


@dataclass(frozen=True)
class _Lookup:
    """One way mise may read a task name: ``task`` in ``tasks``; ``missing``
    says where it was looked for.
    """

    tasks: _Tasks
    task: str
    missing: str


_FILE_EXTENSIONS: Mapping[str, tuple[str, ...]] = {
    "node": (".js", ".json", ".node"),
    "bun": (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx", ".mts", ".cts", ".json"),
    "uv": (),
}
# What makes a directory runnable as a name: how to say it, and its files besides `index` with an extension.
_DIRECTORY_ENTRIES: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "node": ("an index file or package.json", (PACKAGE_MANIFEST,)),
    "bun": ("an index file or package.json", (PACKAGE_MANIFEST,)),
    "uv": ("a __main__.py", ("__main__.py",)),
}
_WORKSPACE_SEGMENT = r"[\w@.-]*[\w@-][\w@.-]*"
# The workspace globs bun 1.4.5 and 1.5.0 were checked on: a path, `dir/*` or `*`.
_WORKSPACE_GLOB_RE = re.compile(rf"\*|{_WORKSPACE_SEGMENT}(?:/{_WORKSPACE_SEGMENT})*(?:/\*)?")


class _Selection(NamedTuple):
    """What a command does run from one directory: ``ok`` (for a bun run,
    ``detail`` is the package.json defining the script; for cargo and go, it
    says what defines the name and ``target`` is that file), ``fail``
    (``detail`` says why) or ``unknown`` (``detail`` says why not).
    """

    state: Literal["ok", "fail", "unknown"]
    detail: str
    target: str | None = None


@dataclass(frozen=True)
class _Member:
    directory: str
    manifest: str
    name: str | None
    scripts: frozenset[str]


@dataclass(frozen=True)
class _Root:
    root: str
    members: tuple[_Member, ...]


def _manifest(directory: str) -> str:
    return posixpath.join(directory, PACKAGE_MANIFEST)


def _relative(directory: str, root: str) -> str | None:
    if not root:
        return directory
    if directory == root:
        return ""
    return directory[len(root) + 1 :] if directory.startswith(root + "/") else None


def _workspace_glob_matches(glob: str, relative: str) -> bool:
    glob = glob.removeprefix("./").rstrip("/")
    if glob == "*":
        return "/" not in relative
    if glob.endswith("/*"):
        return posixpath.dirname(relative) == glob[:-2]
    return relative == glob


def _filter_matches(pattern: str, member: _Member, cwd: str) -> bool:
    """Whether bun's ``--filter pattern`` selects ``member`` when run from ``cwd``:
    a path form (``./dir``, ``./dir/*``, relative to ``cwd``) takes any workspace
    package, a name form only those with a name.
    """
    if pattern.startswith("./"):
        rest = pattern[2:].rstrip("/")
        target = posixpath.normpath(posixpath.join(cwd, rest.removesuffix("/*")))
        return (posixpath.dirname(member.directory) if rest.endswith("/*") else member.directory) == target
    if member.name is None:
        return False
    if pattern == "*":
        return True
    if pattern.endswith("/*"):
        return member.name.startswith(pattern[:-1])
    return member.name == pattern


class CommandResolver:
    """A script, make target or mise task a doc runs, against the definition
    files of its runner, read through ``scripts`` (a directory's package.json
    scripts), ``make`` (a makefile's targets) and ``mise`` (a mise file's tasks);
    each returns ``Unreadable`` when the file cannot be read or parsed, which
    makes the mentions that depend on it ``not_checked``.

    A named directory is taken both from the repository root and from the doc's
    directory, and checked in its own definition files. Without one the name may
    be defined in the repository root's, the doc's own directory's or (scripts
    only) any package.json under the frontend root: ``ok`` when one of those
    defines it, ``not_checked`` when only another file does, and ``missing``
    only when no tracked file of the runner defines it and every one of them
    could be read and holds a provable set, and the runner has a file where the
    doc runs it. Nothing outside the repository and no environment variable
    counts. A repository with no file of the runner gives a ``not_checked``
    reference. An ``unproven`` mention and a placeholder name never end
    ``missing``.

    A file a runner runs by a bare name (``node app``) is looked for, with the
    runtime's own extensions and index files, in the same places and anywhere
    else in the repository, which makes it ``not_checked``. ``bun --workspaces``
    and ``bun --filter`` are settled from the static workspace lists, once per
    directory the command may run from.

    mise names follow mise 2026.11: without a monorepo root a name is looked up
    in the configs from the root down to where it runs; with one, a name is
    looked up in the nearest directory with a mise config only, ``//p:t`` in
    config root ``p``'s own files, and ``p:t`` also as ``//p:t`` from the
    repository root.
    """

    def __init__(
        self,
        ctx: ResolutionContext,
        scripts: ScriptsReader,
        make: MakeReader,
        mise: MiseReader,
        npmrc: NpmrcReader,
        bun: BunReader,
        workspaces: WorkspacesReader,
        pyproject: PyprojectReader,
        cargo: CargoReader,
        go: GoReader,
        just: JustReader,
        task: TaskReader,
    ) -> None:
        self.ctx = ctx
        self.cargo = cargo
        self.go = go
        self.just = just
        self.task = task
        self._cargo_project: CargoProject | None = None
        self._go_project: GoProject | None = None
        self._just_project: JustProject | None = None
        self._task_project: TaskProject | None = None
        self._hidden: frozenset[str] | None = None
        self.scripts = scripts
        self.make = make
        self.mise = mise
        self.npmrc = npmrc
        self.bun = bun
        self.workspaces = workspaces
        self.pyproject = pyproject
        self._roots: dict[str, _Root | _Selection | None] = {}
        self._trees: dict[str, _Root | _Selection] = {}
        self._tasks: dict[tuple[str, frozenset[str]], _Tasks] = {}
        self._folded: dict[str, str] | None = None

    def command(self, doc: str, mention: CommandMention, line: int, context: str) -> Draft | None:
        """The verdict on one mention. One of a span that reads as English (``prose_span``) is no
        reference where the repository has no file of its runner; where it has one, the report drops
        the span once its first word is ``unresolved`` (``drop_english``).
        """
        if mention.prose_span is not None:
            if not (self._just_repo().justfiles if mention.runner == "just" else self._task_repo().taskfiles):
                return None
            found = self._command(doc, mention, line, context)
            if found is not None:
                found.prose_span = mention.prose_span
            return found
        return self._command(doc, mention, line, context)

    def _command(self, doc: str, mention: CommandMention, line: int, context: str) -> Draft | None:
        draft = Draft(doc, line, "command", mention.text, context)
        if mention.verdict == "skipped":
            return draft.set("skipped", mention.reason, checked=False)
        if mention.verdict == "unchecked":
            return draft.set("not_checked", mention.reason, checked=False)
        if mention.runner == "cargo":
            return self._cargo(draft, mention)
        if mention.runner == "go":
            return self._go(draft, mention)
        if mention.runner == "just":
            return self._just(draft, mention)
        if mention.runner == "task":
            return self._taskfile(draft, mention)
        if mention.kind == "file":
            return self._file(draft, mention)
        if mention.runner == "uv":
            return self._uv_script(draft, mention)
        if mention.bun_built_in is not None:
            return self._bun_built_in(draft, mention)
        if mention.runner in PACKAGE_RUNNERS or mention.runner == "node":
            return self._package_command(draft, mention)
        if mention.runner == "make":
            if not self.ctx.makefiles:
                return draft.set("not_checked", "the repository has no makefile", checked=False)
            return self._target(draft, mention)
        if not self.ctx.mise_configs and not self.ctx.mise_task_files:
            return draft.set("not_checked", "the repository has no mise config", checked=False)
        return self._task(draft, mention)

    def definitions(self, doc: str, mention: CommandMention) -> tuple[dict[str, str], str | None]:
        """Every name the mention's runner defines in a readable tracked file
        (name → file), and the file a new one would go in: the nearest
        definition file to where the doc runs the command.
        """
        ctx = self.ctx
        near = self._named_dirs(doc, mention.directory) if mention.directory is not None else self._near(doc)
        names: dict[str, str] = {}
        place: str | None = None
        if mention.runner in PACKAGE_RUNNERS or mention.runner == "node":
            for directory in sorted(ctx.manifest_dirs):
                scripts = self.scripts(directory)
                if not isinstance(scripts, Unreadable):
                    for script in sorted(scripts):
                        names.setdefault(script, posixpath.join(directory, PACKAGE_MANIFEST))
            place = next((posixpath.join(d, PACKAGE_MANIFEST) for d in near if d in ctx.manifest_dirs), None)
        elif mention.runner == "make":
            for rel in (ctx.makefiles[d] for d in sorted(ctx.makefiles)):
                targets = self.make(rel)
                if not isinstance(targets, Unreadable):
                    for target in sorted(targets.targets):
                        names.setdefault(target, rel)
            place = next((ctx.makefiles[d] for d in near if d in ctx.makefiles), None)
        elif mention.runner == "mise":
            for owner in sorted({*ctx.mise_configs, *ctx.mise_task_files}):
                for task, rel in self._owner_tasks(owner, mention.environments).names.items():
                    names.setdefault(task, rel)
            place = next((ctx.mise_configs[d][0] for d in near if ctx.mise_configs.get(d)), None)
        elif mention.runner == "cargo" and not isinstance(packages := self._cargo_repo().packages(), str):
            for package in packages:
                pool = {"bin": package.sure_bins, "example": package.sure_examples}.get(mention.kind, {package.name})
                for name in sorted(pool):
                    names.setdefault(name, package.manifest)
        elif mention.runner == "just":
            project = self._just_repo()
            for _, files in sorted(project.justfiles.items()):
                for rel in files:
                    reached = project.names(rel)
                    for name, file in (reached or dict.fromkeys(self._just_names(rel), rel)).items():
                        names.setdefault(name, file)
            place = next((project.justfiles[d][0] for d in near if project.justfiles.get(d)), None)
        elif mention.runner == "task":
            tasks = self._task_repo()
            for _, files in sorted(tasks.taskfiles.items()):
                for rel in files:
                    reached = tasks.names(rel)
                    if reached is None:
                        found = self.task(rel)
                        own = () if isinstance(found, Unreadable) else found.tasks
                        reached = {name: rel for task in own for name in (task.name, *task.aliases)}
                    for name, file in reached.items():
                        names.setdefault(name, file)
            place = next((tasks.taskfiles[d][0] for d in near if tasks.taskfiles.get(d)), None)
        elif mention.runner == "go" and mention.kind == "path":
            for directory, files in sorted(ctx.files_by_dir.items()):
                if directory and any(name.endswith(".go") for name in files):
                    names.setdefault(f"./{directory}", directory)
        return names, place

    def _near(self, doc: str) -> list[str]:
        """Where an unqualified command may run: the repository root and the doc's directory."""
        directory = posixpath.dirname(doc)
        return ["", directory] if directory else [""]

    def _named_dirs(self, doc: str, directory: str) -> list[str]:
        """Where a named directory may be: under the repository root, or under
        the doc's directory when the doc's commands run from there.
        """
        out = [directory]
        base = posixpath.dirname(doc)
        if base:
            joined = posixpath.normpath(posixpath.join(base, directory)) if directory else base
            if joined not in out:
                out.append(joined)
        return out

    def _unproven(self, draft: Draft, mention: CommandMention, name: str, missing: str) -> Draft:
        if mention.verdict == "unproven":
            return draft.set("not_checked", mention.reason, checked=False)
        if any(ch.isalpha() for ch in name) and name.upper() == name:
            return draft.set("skipped", "an ALL-CAPS placeholder", checked=False)
        if name in _PLACEHOLDER_NAMES or name.startswith("your-") or is_example_path(name):
            return draft.set("skipped", "an example name", checked=False)
        return draft.set("missing", missing)

    def _script(self, draft: Draft, mention: CommandMention) -> Draft:
        dirs = self.ctx.manifest_dirs
        name = mention.name
        if mention.directory is not None:
            candidates = searched = self._manifests(self._named_dirs(draft.doc, mention.directory), mention.runner)
            if not candidates:
                return draft.set("skipped", f"no package.json in {_where(mention.directory)}", checked=False)
        else:
            root = self.ctx.config.frontend_root
            near = self._manifests(self._near(draft.doc), mention.runner)
            # A package.json vendored under the frontend (node_modules) is not
            # one the doc runs, though a doc may still name its directory.
            candidates = sorted(
                d
                for d in dirs
                if d in near or (root is not None and (root == "." or is_under(d, root)) and not has_skip_dir(d))
            )
            searched = sorted(dirs)
        found = {d: self.scripts(d) for d in searched}
        defining = [d for d in searched if not isinstance(names := found[d], Unreadable) and name in names]
        if defining:
            near_defining = [d for d in defining if d in candidates]
            draft.target = posixpath.join((near_defining or defining)[0], PACKAGE_MANIFEST)
            if near_defining:
                return draft.set("ok", f"defined in {draft.target}")
            files = [posixpath.join(d, PACKAGE_MANIFEST) for d in defining]
            return draft.set("not_checked", f"defined only in {_join_or(files)}; {_NO_DIRECTORY}", checked=False)
        if (failed := next((v for v in found.values() if isinstance(v, Unreadable)), None)) is not None:
            return draft.set("not_checked", failed.reason, checked=False)
        if not candidates:
            return draft.set("not_checked", "no package.json where the doc runs it", checked=False)
        if (
            mention.verdict != "unproven"
            and mention.runner != "node"
            and (default := self._default_script(mention, searched)) is not None
        ):
            return draft.set("not_checked", default, checked=False)
        files = [posixpath.join(d, PACKAGE_MANIFEST) for d in searched]
        return self._unproven(draft, mention, name, f"{_join_or(files)} defines no script {name!r}")

    def _package_command(self, draft: Draft, mention: CommandMention) -> Draft:
        if not self.ctx.manifest_dirs:
            return draft.set("not_checked", "the repository has no package.json", checked=False)
        if mention.selection or mention.workspaces:
            return self._selected_script(draft, mention)
        return self._script(draft, mention)

    def _bun_built_in(self, draft: Draft, mention: CommandMention) -> Draft:
        """``bun lint`` and ``bun compile``: the script when there is one, else the built-in Bun 1.5 added,
        which only a declared Bun of 1.5 or later runs. Before 1.5 ``--no-script`` is an ignored flag, so
        the forced form reads as the bare one there.
        """
        draft = self._package_command(draft, mention)
        if draft.status in ("ok", "skipped"):
            return draft
        name = mention.name
        era, source = self._declared_bun(draft.doc, mention)
        forced = mention.bun_built_in == "forced"
        if era == "new":
            return draft.set("ok", f"{source}, which has the built-in `bun {name}`", checked=True)
        if forced and era == "unknown":
            return draft.set("ok", f"`bun --no-script {name}` runs the built-in of Bun 1.5 and later", checked=True)
        if era == "old":
            return draft
        return draft.set(
            "not_checked",
            f"`bun {name}` runs the script of that name and, from Bun 1.5 on, the built-in; {source}",
            checked=False,
        )

    def _declared_bun(self, doc: str, mention: CommandMention) -> tuple[str, str]:
        """``new``, ``old`` or ``unknown`` for the Bun the repository declares where the command runs, and the
        sentence that says why: a file's declaration, or what leaves the Bun open.
        """
        directories: dict[str, None] = {}
        for start in self._working_directories(doc, mention):
            for directory in (start, *_parents(start), ""):
                directories[directory] = None
        found: list[tuple[str, str]] = []
        for directory in directories:
            names = dict.fromkeys(
                (
                    *(posixpath.join(directory, file) for file in BUN_VERSION_FILES),
                    *(rel for rel in self.ctx.mise_configs.get(directory, ()) if _applies_without_environment(rel)),
                )
            )
            for rel in names:
                if rel not in self.ctx.repo.tracked:
                    continue
                declared = self.bun(rel)
                if isinstance(declared, Unreadable):
                    return "unknown", declared.reason
                found.extend((era_of(item.spec), f"{item.where} says Bun {item.spec}") for item in declared)
        eras = {era for era, _ in found}
        if not found:
            return "unknown", "no tracked file declares which Bun runs it"
        if len(eras) > 1 or eras == {"span"}:
            why = "; ".join(text for _, text in found)
            return "unknown", f"{why}, which does not settle whether it is 1.5 or later"
        return ("new" if eras == {"new"} else "old"), found[0][1]

    def _manifests(self, directories: Sequence[str], runner: str) -> list[str]:
        """The package.json directories a command run in ``directories`` reads:
        theirs, or for ``node --run`` the nearest one at or above each.
        """
        dirs = self.ctx.manifest_dirs
        if runner != "node":
            return [d for d in directories if d in dirs]
        existing = (d for d in directories if d == "" or d in self.ctx.repo.dirs)
        nearest = (
            next((d for d in (directory, *_parents(directory), "") if d in dirs), None) for directory in existing
        )
        return list(dict.fromkeys(d for d in nearest if d is not None))

    def _default_script(self, mention: CommandMention, dirs: Sequence[str]) -> str | None:
        """Why the run may pass without the script: npm supplies ``start``
        beside a ``server.js`` and ``install`` beside a ``*.gyp`` file, and a
        tracked ``.npmrc`` may set ``if-present``.
        """
        for directory in dirs:
            names = self.ctx.files_by_dir.get(directory, ())
            if mention.name == "start" and "server.js" in names:
                return f"runs node server.js from {_where(directory)} when package.json has no start script"
            if mention.name == "install" and (gyp := next((n for n in names if n.endswith(".gyp")), None)):
                path = posixpath.join(directory, gyp)
                return f"runs node-gyp rebuild for {path} when package.json has no install script"
        if mention.runner in ("npm", "pnpm"):
            for directory in sorted({"", *dirs}):
                rc = posixpath.join(directory, ".npmrc")
                if rc not in self.ctx.repo.tracked:
                    continue
                sets = self.npmrc(directory)
                if isinstance(sets, Unreadable):
                    return sets.reason
                if sets:
                    return f"{rc} sets if-present, so a missing script passes"
        return None

    def _working_directories(self, doc: str, mention: CommandMention) -> tuple[str, ...]:
        """Where the doc's command may run: the directory it names (from the
        repository root or the doc's directory), else the repository root, the
        doc's directory and the frontend root. Directories the repository does
        not have are dropped. A runner's definition files elsewhere are the
        places it may *also* be defined, which the caller reports as
        ``not_checked``.
        """
        if mention.directory is not None:
            candidates = self._named_dirs(doc, mention.directory)
        else:
            candidates = self._near(doc)
            root = self.ctx.config.frontend_root
            if root is not None and root not in (".", *candidates):
                candidates.append(root)
        dirs = self.ctx.repo.dirs
        return tuple(d for d in candidates if d == "" or d in dirs)

    def _file(self, draft: Draft, mention: CommandMention) -> Draft:
        runner = mention.runner
        extensions = _FILE_EXTENSIONS[runner]
        entry_text, entry_files = _DIRECTORY_ENTRIES[runner]
        entries = (*entry_files, *(f"index{e}" for e in extensions))
        sites = self._file_sites(mention.name, extensions, entries)
        places = self._working_directories(draft.doc, mention)
        if mention.directory is not None and not places:
            return draft.set("skipped", f"no directory {mention.directory} in the repository", checked=False)
        here = [sites[d] for d in places if d in sites]
        if here:
            draft.target = here[0]
            return draft.set("ok", f"{here[0]} exists")
        if mention.directory is None and sites:
            found = _join_or(sorted(sites.values()))
            return draft.set("not_checked", f"found only at {found}; {_NO_DIRECTORY}", checked=False)
        where = "the repository" if mention.directory is None else _where(mention.directory)
        tried = f"no file {mention.name}"
        if extensions and not mention.name.endswith(extensions):
            tried += f" (also with {', '.join(extensions)})"
        tried += f" and no directory of that name with {entry_text}"
        missed = self._unproven(draft, mention, mention.name, f"{tried} in {where}")
        if missed.status != "missing":
            return missed
        spellings = (mention.name, *(mention.name + e for e in extensions))
        settled = mark_missing(
            self.ctx, missed, [posixpath.join(d, name) for d in places for name in spellings], missed.detail or ""
        )
        if settled.status == "missing" and not mention.directory:
            return settled.set(
                "not_checked", f"{missed.detail}; the doc may create it before it runs it", checked=False
            )
        return settled

    def _file_sites(self, name: str, extensions: Sequence[str], entries: Sequence[str]) -> dict[str, str]:
        """Directory → the path of a file ``name`` may run as there: the name
        itself, the name with one of ``extensions``, or a directory of that name
        holding one of ``entries``.
        """
        repo = self.ctx.repo
        sites: dict[str, str] = {}
        for leaf in (name, *(name + e for e in extensions)):
            for path in self.ctx.by_basename.get(leaf, ()):
                if path in repo.files:
                    sites.setdefault(posixpath.dirname(path), path)
        for path in self.ctx.by_basename.get(name, ()):
            if path in repo.dirs and any(posixpath.join(path, entry) in repo.files for entry in entries):
                sites.setdefault(posixpath.dirname(path), path)
        return sites

    def _uv_script(self, draft: Draft, mention: CommandMention) -> Draft:
        pyprojects = self.ctx.pyprojects
        if not pyprojects:
            return draft.set("not_checked", "the repository has no pyproject.toml", checked=False)
        places = self._working_directories(draft.doc, mention)
        if mention.directory is not None and not places:
            return draft.set("skipped", f"no directory {mention.directory} in the repository", checked=False)
        searched = [d for d in places if d in pyprojects] if mention.directory is not None else sorted(pyprojects)
        defining = [
            d
            for d in searched
            if not isinstance(names := self.pyproject(pyprojects[d]), Unreadable) and mention.name in names
        ]
        near = [d for d in defining if d in places]
        if near:
            draft.target = pyprojects[near[0]]
            return draft.set("ok", f"defined in {draft.target}")
        if defining:
            files = [pyprojects[d] for d in defining]
            return draft.set("not_checked", f"defined only in {_join_or(files)}; {_NO_DIRECTORY}", checked=False)
        return draft.set("not_checked", "uv run also runs any command installed in the environment", checked=False)

    def _selected_script(self, draft: Draft, mention: CommandMention) -> Draft:
        """``bun run --workspaces X`` and ``--filter P X``, from every
        directory the command may run from (the filter's ``./dir`` forms depend
        on it). ``ok`` where a near directory runs it, ``not_checked`` where
        only another directory does or one cannot be settled, ``missing`` when
        every near directory fails.
        """
        places = self._working_directories(draft.doc, mention)
        if mention.directory is not None and not places:
            return draft.set("skipped", f"no directory {mention.directory} in the repository", checked=False)
        near = [(d, self._selection(d, mention)) for d in places]
        if (hit := next((found for _, found in near if found.state == "ok"), None)) is not None:
            draft.target = hit.detail
            return draft.set("ok", f"defined in {hit.detail}")
        if mention.directory is None:
            for directory in sorted(self.ctx.manifest_dirs - set(places)):
                found = self._selection(directory, mention)
                if found.state == "ok":
                    draft.target = found.detail
                    where = _where(directory)
                    return draft.set(
                        "not_checked", f"selected only when run from {where}; {_NO_DIRECTORY}", checked=False
                    )
        if (unknown := next((found for _, found in near if found.state == "unknown"), None)) is not None:
            return draft.set("not_checked", unknown.detail, checked=False)
        return self._unproven(draft, mention, mention.name, near[0][1].detail)

    def _selection(self, cwd: str, mention: CommandMention) -> _Selection:
        """What ``mention`` selects when run from ``cwd``: ``ok`` (``detail``
        is the package.json defining the script), ``fail`` (``detail`` says why)
        or ``unknown``.
        """
        found = self._root(cwd)
        if found is None:
            detail = (
                f"no package.json at or above {_where(cwd)} declares workspaces, "
                "and bun then runs every package.json below the directory"
            )
            return _Selection("unknown", detail)
        if isinstance(found, _Selection):
            return found
        name = mention.name
        if mention.workspaces:
            named = [m for m in found.members if m.name]
            if not named:
                return _Selection(
                    "unknown", f"{found.root or 'the root'} package.json lists no named workspace package"
                )
            scripted = [m for m in named if m.scripts]
            if (lacking := next((m for m in scripted if name not in m.scripts), None)) is not None:
                missing = (
                    f"{lacking.manifest} defines no script {name!r}; bun run --workspaces fails on the first "
                    "package without it"
                )
                return _Selection("fail", missing)
            if not scripted:
                return _Selection("unknown", f"no workspace package of {found.root or 'the root'} has scripts")
            return _Selection("ok", scripted[0].manifest)
        selected: dict[str, _Member] = {}
        for pattern in mention.selection:
            matched = [m for m in found.members if _filter_matches(pattern, m, cwd)]
            if not matched:
                return _Selection(
                    "unknown", f"the filter {pattern!r} selects no workspace package when run from {_where(cwd)}"
                )
            selected.update((m.directory, m) for m in matched)
        if (hit := next((m for m in selected.values() if name in m.scripts), None)) is not None:
            return _Selection("ok", hit.manifest)
        patterns = " and ".join(repr(p) for p in mention.selection)
        return _Selection("fail", f"no package selected by {patterns} defines script {name!r}")

    def _root(self, cwd: str) -> _Root | _Selection | None:
        """The workspace root bun finds from ``cwd`` (the nearest package.json
        at or above it that declares workspaces) with its members, why they
        cannot be told, or None when no root exists.
        """
        if cwd not in self._roots:
            self._roots[cwd] = self._find_root(cwd)
        return self._roots[cwd]

    def _find_root(self, cwd: str) -> _Root | _Selection | None:
        dirs = self.ctx.manifest_dirs
        declaring: list[tuple[str, Workspaces]] = []
        for directory in (cwd, *_parents(cwd), ""):
            if directory not in dirs or any(directory == d for d, _ in declaring):
                continue
            read = self.workspaces(posixpath.join(directory, PACKAGE_MANIFEST))
            if isinstance(read, Unreadable):
                return _Selection("unknown", read.reason)
            if read.globs is not None:
                declaring.append((directory, read))
        if not declaring:
            return None
        if len(declaring) > 1:
            return _Selection("unknown", "several package.json files above the directory declare workspaces")
        root, declared = declaring[0]
        if root not in self._trees:
            self._trees[root] = self._members(root, declared)
        return self._trees[root]

    def _members(self, root: str, declared: Workspaces) -> _Root | _Selection:
        dirs = self.ctx.manifest_dirs
        patterns = [*(declared.globs or ()), *declared.negated]
        if (
            bad := next(
                (p for p in patterns if not _WORKSPACE_GLOB_RE.fullmatch(p.removeprefix("./").rstrip("/"))), None
            )
        ) is not None:
            return _Selection(
                "unknown", f"the workspace pattern {bad!r} in {_manifest(root)} is not one the docs check models"
            )
        members: list[_Member] = []
        for directory in sorted(dirs):
            relative = _relative(directory, root)
            if relative is None or not relative:
                continue
            positive = any(_workspace_glob_matches(g, relative) for g in declared.globs or ())
            if not positive or any(_workspace_glob_matches(g, relative) for g in declared.negated):
                continue
            manifest = posixpath.join(directory, PACKAGE_MANIFEST)
            info = self.workspaces(manifest)
            if isinstance(info, Unreadable):
                return _Selection("unknown", info.reason)
            scripts = self.scripts(directory)
            if isinstance(scripts, Unreadable):
                return _Selection("unknown", scripts.reason)
            members.append(_Member(directory, manifest, info.name, scripts))
        return _Root(root, tuple(members))

    def _target(self, draft: Draft, mention: CommandMention) -> Draft:
        makefiles = self.ctx.makefiles
        name = strip_dot_slash(mention.name)
        if not name.strip("/"):
            return draft.set("not_checked", "an empty goal names no target", checked=False)
        if mention.directory is not None:
            candidates = searched = [d for d in self._named_dirs(draft.doc, mention.directory) if d in makefiles]
            if not candidates:
                return draft.set("skipped", f"no makefile in {_where(mention.directory)}", checked=False)
            places = candidates
        else:
            near = self._near(draft.doc)
            candidates = [d for d in near if d in makefiles]
            searched = sorted(makefiles)
            places = sorted({*searched, *near})
        found = {d: self.make(makefiles[d]) for d in searched}
        defining = [d for d in searched if not isinstance(targets := found[d], Unreadable) and name in targets.targets]
        if defining:
            near_defining = [d for d in defining if d in candidates]
            draft.target = makefiles[(near_defining or defining)[0]]
            if near_defining:
                return draft.set("ok", f"defined in {draft.target}")
            files = [makefiles[d] for d in defining]
            return draft.set("not_checked", f"defined only in {_join_or(files)}; {_NO_DIRECTORY}", checked=False)
        for directory, targets in found.items():
            rel = makefiles[directory]
            if isinstance(targets, Unreadable):
                return draft.set("not_checked", targets.reason, checked=False)
            if targets.opaque is not None:
                return draft.set(
                    "not_checked", f"{rel} {targets.opaque}, so its targets are not all known", checked=False
                )
            if mention.overrides and targets.variables:
                detail = f"the command sets {min(mention.overrides)}, and {rel} names targets with variables"
                return draft.set("not_checked", detail, checked=False)
        if not candidates:
            return draft.set("not_checked", "no makefile where the doc runs it", checked=False)
        for directory in places:
            if (reason := self._buildable(directory, name)) is not None:
                return draft.set("not_checked", reason, checked=False)
        rels = [makefiles[d] for d in searched]
        return self._unproven(draft, mention, name, f"{_join_or(rels)} defines no target {name!r}")

    def _buildable(self, directory: str, name: str) -> str | None:
        """Why make may succeed on a target no rule names: a file of that name
        exists (in any letter case, as a case-insensitive file system finds it),
        or a built-in rule may make it from a file beside it.
        """
        path = posixpath.normpath(posixpath.join(directory, name))
        if path.startswith(("..", "/")):
            return f"{name} names a path outside the repository, which may exist where the command runs"
        repo = self.ctx.repo
        if repo.exists(path):
            return f"{path} exists, so make has nothing to do for it"
        if (folded := self._case_folded().get(path.lower())) is not None:
            return f"{folded} exists, and a case-insensitive file system finds it for {path}"
        parent, base = posixpath.split(path)
        sources = [f"{base},v", f"s.{base}", f"RCS/{base},v", f"RCS/{base}", f"SCCS/s.{base}"]
        stems = (base + ".", posixpath.splitext(base)[0] + ".")
        sources += [name for name in self.ctx.files_by_dir.get(parent, ()) if name.startswith(stems)]
        for source in sources:
            if repo.exists(candidate := posixpath.join(parent, source)):
                return f"{candidate} exists, and a built-in make rule may build {path} from it"
        return None

    def _case_folded(self) -> Mapping[str, str]:
        if self._folded is None:
            repo = self.ctx.repo
            self._folded = {path.lower(): path for path in sorted({*repo.files, *repo.dirs})}
        return self._folded

    def _owner_tasks(self, owner: str, envs: frozenset[str]) -> _Tasks:
        """The tasks one directory's own config files, file tasks and includes
        define, with ``envs`` the environments the command selects.
        """
        key = (owner, envs)
        if key in self._tasks:
            return self._tasks[key]
        tasks = _Tasks()
        replaced = False
        for rel in self.ctx.mise_configs.get(owner, ()):
            parsed = self.mise(rel)
            if isinstance(parsed, Unreadable):
                tasks.unreadable.append(parsed)
                continue
            found = config_file(rel)
            env = found.env if found is not None else None
            if env is not None and env not in envs:
                for name in parsed.tasks:
                    tasks.env_only.setdefault(name, rel)
                continue
            tasks.configs.append(rel)
            if parsed.opaque is not None:
                tasks.opaque.append(parsed.opaque)
            tasks.add(parsed.tasks, rel)
            replaced = replaced or parsed.declares_includes
            for entry in parsed.includes:
                self._include(tasks, owner, rel, entry)
        if not replaced:
            prefix = owner + "/" if owner else ""
            for rel in self.ctx.mise_task_files.get(owner, ()):
                entry = task_dir_entry(rel[len(prefix) :])
                if entry is not None:
                    self._task_file(tasks, rel, entry[1])
        self._tasks[key] = tasks
        return tasks

    def _task_file(self, tasks: _Tasks, rel: str, inner: str) -> None:
        """A file inside a task directory, ``inner`` being its path there."""
        parsed = self.mise(rel)
        if isinstance(parsed, Unreadable):
            tasks.unreadable.append(parsed)
            return
        if not rel.endswith(".toml"):
            names, maybe = file_task_names(inner)
            tasks.add(names, rel)
            for name in maybe:
                tasks.maybe.setdefault(name, rel)
            tasks.add(parsed.tasks, rel)
            tasks.opaque += [parsed.opaque] if parsed.opaque is not None else []
            return
        if parsed.opaque is not None:
            tasks.opaque.append(parsed.opaque)
        group = posixpath.dirname(inner).replace("/", ":")
        tasks.add(parsed.tasks, rel)
        if group:
            tasks.add((f"{group}:{name}" for name in parsed.tasks), rel)

    def _include(self, tasks: _Tasks, owner: str, config: str, entry: str) -> None:
        """A local ``[task_config] includes`` entry, taken from the config
        root and from the config file's own directory alike.
        """
        if "[" in entry:
            tasks.opaque.append(f"{config} includes {entry!r}, a pattern the docs check does not expand")
            return
        expansions = expand_braces(entry)
        if expansions is None:
            tasks.opaque.append(f"{config} includes {entry!r}, which expands to too many paths")
            return
        if any(has_glob(expanded) and len(expanded) > MAX_GLOB_LENGTH for expanded in expansions):
            tasks.opaque.append(
                f"{config} includes a glob longer than {MAX_GLOB_LENGTH} characters, which the docs check "
                "does not expand"
            )
            return
        patterns = {
            posixpath.normpath(posixpath.join(base, expanded))
            for base in (owner, posixpath.dirname(config))
            for expanded in expansions
        }
        tracked = self.ctx.repo.tracked
        for pattern in sorted(patterns):
            matcher = path_glob(pattern) if has_glob(pattern) else None
            for rel in sorted(tracked):
                if matcher is not None:
                    if matcher.matches(rel):
                        self._task_file(tasks, rel, posixpath.basename(rel))
                    elif (head := next((d for d in _parents(rel) if matcher.matches(d)), None)) is not None:
                        self._task_file(tasks, rel, rel[len(head) + 1 :])
                elif rel == pattern:
                    self._task_file(tasks, rel, posixpath.basename(rel))
                elif is_under(rel, pattern):
                    self._task_file(tasks, rel, rel[len(pattern) + 1 :])

    def _visible(self, directory: str, envs: frozenset[str]) -> _Tasks:
        """Every task mise sees from ``directory`` without a monorepo root:
        those of each directory from the root down to it.
        """
        tasks = _Tasks()
        for owner in _chain(directory):
            tasks.merge(self._owner_tasks(owner, envs))
        return tasks

    def _monorepo(self) -> _Monorepo | Unreadable | None:
        """The root config's monorepo settings, None when it is no monorepo root."""
        found: _Monorepo | None = None
        for rel in self.ctx.mise_configs.get("", ()):
            config = config_file(rel)
            if config is not None and config.env is not None:
                continue
            parsed = self.mise(rel)
            if isinstance(parsed, Unreadable):
                return parsed
            if parsed.monorepo_root and found is None:
                found = _Monorepo(parsed.config_roots, parsed.path_aliases)
        return found

    def _is_config_root(self, monorepo: _Monorepo, path: str) -> bool:
        if not path:
            return True
        if monorepo.config_roots is None:
            return self._has_mise(path)
        return self._listed_root(monorepo, path)

    def _listed_root(self, monorepo: _Monorepo, path: str) -> bool:
        """``path`` matches a ``config_roots`` entry; mise ignores a ``**`` entry."""
        for written in monorepo.config_roots or ():
            pattern = _repo_dir(written.strip("/"))
            if "**" in pattern:
                continue
            if pattern == path or (has_glob(pattern) and path_glob(pattern).matches(path)):
                return True
        return False

    def _nearest(self, directory: str, monorepo: _Monorepo) -> str:
        """The project ``directory`` is in: the nearest directory at or above
        it with a mise config file, or with file tasks when ``config_roots``
        lists it.
        """
        for owner in reversed(_chain(directory)):
            if self.ctx.mise_configs.get(owner):
                return owner
            if owner and self.ctx.mise_task_files.get(owner) and self._listed_root(monorepo, owner):
                return owner
        return ""

    def _own(self, owner: str, task: str, envs: frozenset[str]) -> _Lookup:
        tasks = self._owner_tasks(owner, envs)
        return _Lookup(tasks, task, f"no task {task!r} in {_join_or(tasks.configs) or _where(owner)}")

    def _lookups(
        self, name: str, works: Sequence[str], envs: frozenset[str], monorepo: _Monorepo | None
    ) -> list[_Lookup] | str:
        """Every way mise may read ``name`` run from one of ``works``, or why
        the name cannot be settled. As mise 2026.11 does: ``//p:t`` names a
        config root, or a directory the command runs in or under; ``p:t``
        is also ``//p:t`` (after path aliases, when ``p`` has no ``/``) from
        the root project or a directory above config root ``p`` (an alias may
        name a nested one), or from inside ``p``.
        """
        if name.startswith("//"):
            if monorepo is None:
                return _NEEDS_MONOREPO.format(form="//path:task")
            path, _, task = name[2:].partition(":")
            path = _repo_dir(monorepo.aliases.get(path, path))
            if not self._is_config_root(monorepo, path) and not any(_at_or_under(work, path) for work in works):
                return [_Lookup(_Tasks(), task, f"{_where(path)} is not a monorepo config root")]
            return [self._own(path, task, envs)]
        if name.startswith(":"):
            if monorepo is None:
                return _NEEDS_MONOREPO.format(form=":task")
            return [self._own(self._nearest(work, monorepo), name[1:], envs) for work in works]
        if monorepo is None:
            return [
                _Lookup(self._visible(work, envs), name, f"no task {name!r} visible from {_where(work)}")
                for work in works
            ]
        lookups = [self._own(self._nearest(work, monorepo), name, envs) for work in works]
        path, colon, task = name.partition(":")
        if colon and "/" not in path:
            target = _repo_dir(monorepo.aliases.get(path, path))
            root = self._is_config_root(monorepo, target)
            if any(
                (root and (not self._nearest(work, monorepo) or _at_or_under(target, work)))
                or (target and _at_or_under(work, target))
                for work in works
            ):
                lookups.append(self._own(target, task, envs))
        return lookups

    def _task(self, draft: Draft, mention: CommandMention) -> Draft:
        name = mention.name
        if name.endswith(":") or (name.startswith("//") and ":" not in name):
            return draft.set("skipped", "names no task", checked=False)
        monorepo = self._monorepo()
        if isinstance(monorepo, Unreadable):
            return draft.set("not_checked", monorepo.reason, checked=False)
        explicit = mention.directory is not None
        if mention.directory is not None:
            dirs = self.ctx.repo.dirs
            works = [d for d in self._named_dirs(draft.doc, mention.directory) if not d or d in dirs]
            if not works:
                return draft.set("skipped", f"no directory {mention.directory} in the repository", checked=False)
            if not any(self._has_mise(owner) for work in works for owner in _chain(work)):
                where = _where(mention.directory)
                return draft.set("skipped", f"no mise config in {where} or above it", checked=False)
        else:
            works = self._near(draft.doc)
        lookups = self._lookups(name, works, mention.environments, monorepo)
        if isinstance(lookups, str):
            return draft.set("not_checked", lookups, checked=False)
        read = _Tasks()
        for lookup in lookups:
            read.merge(lookup.tasks)
            if lookup.task in lookup.tasks.names:
                draft.target = lookup.tasks.names[lookup.task]
                return draft.set("ok", f"defined in {draft.target}")
        task = lookups[0].task
        if not explicit and not name.startswith((":", "//")):
            defining: list[str] = []
            for owner in sorted({*self.ctx.mise_configs, *self.ctx.mise_task_files}):
                tasks = self._owner_tasks(owner, mention.environments)
                read.merge(tasks)
                if name in tasks.names:
                    defining.append(tasks.names[name])
            if defining:
                draft.target = defining[0]
                return draft.set("not_checked", f"defined only in {_join_or(defining)}; {_NO_DIRECTORY}", checked=False)
        if read.unreadable:
            return draft.set("not_checked", read.unreadable[0].reason, checked=False)
        if read.opaque:
            return draft.set("not_checked", f"{read.opaque[0]}, so its tasks are not all known", checked=False)
        for lookup in lookups:
            if (rel := read.env_only.get(lookup.task)) is not None:
                found = config_file(rel)
                env = found.env if found is not None else None
                return draft.set(
                    "not_checked", f"defined only in {rel}, which mise reads only with MISE_ENV={env}", checked=False
                )
            if (rel := read.maybe.get(lookup.task)) is not None:
                return draft.set(
                    "not_checked", f"mise may drop the extension of {rel} from its task name", checked=False
                )
        if not explicit and not any(self._has_mise(owner) for work in works for owner in _chain(work)):
            return draft.set("not_checked", "no mise config where the doc runs it", checked=False)
        detail = " and ".join(dict.fromkeys(lookup.missing for lookup in lookups))
        return self._unproven(draft, mention, task.rsplit(":", 1)[-1], detail)

    def _has_mise(self, owner: str) -> bool:
        return bool(self.ctx.mise_configs.get(owner) or self.ctx.mise_task_files.get(owner))

    def _settle(
        self,
        draft: Draft,
        mention: CommandMention,
        evaluate: Callable[[str], _Selection | None],
        projects: Iterable[str],
        none_here: str,
        fix: Callable[[_Selection], str | None] = lambda _: None,
    ) -> Draft:
        """The working-directory rule (review B4) for a runner settled per
        directory. ``evaluate`` settles the mention run from one directory,
        None when the runner finds no project there. ``ok`` when a directory
        the doc may mean runs it; ``not_checked`` when only another project
        directory (``projects``) does, with ``fix`` saying how to select it, or
        when a directory cannot be settled; ``missing`` only when every
        directory with a project fails.
        """
        places = self._working_directories(draft.doc, mention)
        if mention.directory is not None and not places:
            return draft.set("skipped", f"no directory {mention.directory} in the repository", checked=False)
        settled = [found for d in places if (found := evaluate(d)) is not None]
        if (hit := next((found for found in settled if found.state == "ok"), None)) is not None:
            draft.target = hit.target
            return draft.set("ok", hit.detail)
        if mention.directory is None:
            for directory in sorted(set(projects) - set(places)):
                found = evaluate(directory)
                if found is not None and found.state == "ok":
                    draft.target, draft.fix = found.target, fix(found)
                    detail = f"{found.detail}, when run from {_where(directory)}; {_NO_DIRECTORY}"
                    return draft.set("not_checked", detail, checked=False)
                if found is not None:
                    settled.append(found)
        if (unknown := next((found for found in settled if found.state == "unknown"), None)) is not None:
            return draft.set("not_checked", unknown.detail, checked=False)
        if not settled:
            return draft.set("skipped" if mention.directory is not None else "not_checked", none_here, checked=False)
        return self._unproven(draft, mention, mention.name, settled[0].detail)

    def _looked_where_meant(self, draft: Draft, mention: CommandMention, tried: Mapping[str, list[str]]) -> list[str]:
        """The paths the tool would have found the name at, run from a directory the doc may mean; git is
        asked whether it ignores them. Another project directory's paths are not where the doc runs it.
        """
        places = self._working_directories(draft.doc, mention)
        return list(dict.fromkeys(path for cwd in places for path in tried.get(cwd, ())))

    def _cargo_repo(self) -> CargoProject:
        if self._cargo_project is None:
            repo = self.ctx.repo
            self._cargo_project = CargoProject(repo.files, self.cargo, repo.uninitialized_submodules, self._is_link)
        return self._cargo_project

    def _is_link(self, rel: str) -> bool:
        try:
            return (self.ctx.repo.repo_root / rel).is_symlink()
        except OSError, ValueError:
            return False

    def _cargo(self, draft: Draft, mention: CommandMention) -> Draft:
        project = self._cargo_repo()
        if not project.manifests:
            return draft.set("not_checked", "the repository has no Cargo.toml", checked=False)

        def run_it(found: _Selection) -> str | None:
            if mention.kind not in ("bin", "example") or found.target is None:
                return None
            package = project.package(posixpath.dirname(found.target))
            if isinstance(package, str):
                return None
            return f"name the package: cargo run -p {package.name} --{mention.kind} {mention.name}"

        tried: dict[str, list[str]] = {}
        settled = self._settle(
            draft,
            mention,
            lambda cwd: self._cargo_at(project, mention, cwd, (), tried.setdefault(cwd, [])),
            {*project.manifests, *project.configs},
            "no Cargo.toml where the doc runs it",
            run_it,
        )
        if settled.status != "missing":
            return settled
        return _unfound(
            mark_missing(self.ctx, settled, self._looked_where_meant(draft, mention, tried), settled.detail or ""),
            "cargo may run a target the repository does not show: a generated or ignored file, a package"
            " outside the repository, or one the doc builds first",
        )

    def _cargo_at(
        self, project: CargoProject, mention: CommandMention, cwd: str, aliases: tuple[str, ...], tried: list[str]
    ) -> _Selection | None:
        """What cargo does with ``mention`` run from ``cwd``. ``fail`` only
        when no package of the repository defines the name, so cargo's
        not-found error is certain wherever it runs; ``aliases`` are those
        being expanded, and ``tried`` takes the paths where cargo would have
        found the missing target or package.
        """
        if (unseen := project.unseen(cwd)) is not None:
            return _Selection("unknown", f"cargo runs in {cwd}, and {unseen}")
        if mention.kind == "subcommand":
            return self._cargo_alias(project, mention, cwd, aliases, tried)
        name, kind = mention.name, mention.kind
        if kind in ("bin", "example"):
            packages = project.default_run(cwd)
            if packages is None or isinstance(packages, str):
                return None if packages is None else _Selection("unknown", packages)
            for package in packages:
                if name in (package.sure_bins if kind == "bin" else package.sure_examples):
                    detail = (
                        f"{'an' if kind == 'example' else 'a'} {kind} target of package {package.name} "
                        f"({package.manifest})"
                    )
                    return _Selection("ok", detail, package.manifest)
            tried.extend(path for package in packages for path in project.target_paths(package, kind, name))
            searched = ", ".join(package.name for package in packages) or "none"
            return _Selection(
                "fail", f"no {kind} target {name!r} in the packages cargo run searches from {_where(cwd)} ({searched})"
            )
        found = project.member_names(cwd)
        if found is None or isinstance(found, str):
            return None if found is None else _Selection("unknown", found)
        workspace, names = found
        root = project.manifests[workspace.root]
        if name in names:
            return _Selection("ok", f"a member of the workspace of {root} ({names[name]})", names[name])
        if kind == "dependency":
            if name in project.locked(workspace.root):
                return _Selection("ok", f"a package {posixpath.join(workspace.root, 'Cargo.lock')} lists", root)
            return _Selection("unknown", f"-p {name} may name a dependency, which a fresh Cargo.lock lists")
        tried.extend(project.member_paths(workspace.root, name))
        return _Selection("fail", f"no package {name!r} in the workspace of {root}")

    def _cargo_alias(
        self, project: CargoProject, mention: CommandMention, cwd: str, aliases: tuple[str, ...], tried: list[str]
    ) -> _Selection | None:
        """``cargo X``: a repository alias (recursively expanded and its expansion
        checked), else a built-in alias, else a ``cargo-X`` on PATH.
        """
        name = mention.name
        if name in aliases:
            return _Selection("unknown", f"the alias {name!r} expands into itself, which cargo rejects")
        alias = project.alias(cwd, name)
        if isinstance(alias, str):
            return _Selection("unknown", alias)
        if alias is None and name not in CARGO_BUILT_IN_ALIASES:
            return _Selection("unknown", f"cargo runs cargo-{name} from PATH when no alias defines {name}")
        words = (CARGO_BUILT_IN_ALIASES[name],) if alias is None else alias.words
        source = f"cargo's alias {name!r}" if alias is None else f"the alias {name!r} in {alias.config}"
        runs = f"{source} runs `cargo {' '.join(words)}`"
        if project.manifest_dir(cwd) is None:
            return None
        results: list[_Selection] = []
        for expanded in cargo_mentions([*words, *mention.args], mention.text):
            if expanded.verdict != "check":
                return _Selection("unknown", f"{runs}: {expanded.reason}")
            found = self._cargo_at(project, expanded, cwd, (*aliases, name), tried)
            if found is None:
                return None
            results.append(found)
        if (failed := next((found for found in results if found.state == "fail"), None)) is not None:
            return _Selection("fail", f"{runs}: {failed.detail}")
        if (unknown := next((found for found in results if found.state == "unknown"), None)) is not None:
            return _Selection("unknown", f"{runs}: {unknown.detail}")
        return _Selection("ok", runs, alias.config if alias is not None else None)

    def _just_repo(self) -> JustProject:
        if self._just_project is None:
            repo = self.ctx.repo
            on_disk = functools.cache(functools.partial(repo.named_in, names=JUSTFILE_LOWER_NAMES))
            self._just_project = JustProject(repo.files, repo.tracked, repo.dirs, self.just, on_disk)
        return self._just_project

    def _hidden_dir(self, directory: str) -> str | None:
        """The directory at or above ``directory`` whose content the repository does not show: a
        nested repository git lists as one entry, or a submodule with no file checked out.
        """
        if self._hidden is None:
            repo = self.ctx.repo
            parents = {posixpath.dirname(path) for path in (*repo.files, *repo.dirs)}
            self._hidden = frozenset(repo.dirs - parents)
        return next((d for d in (directory, *_parents(directory)) if d in self._hidden), None)

    def _hidden_places(self, draft: Draft, mention: CommandMention, tool: str) -> Draft | None:
        """``skipped`` when every directory a named directory may be is one the repository does not
        show: the tool reads that repository's files, as make does.
        """
        places = self._working_directories(draft.doc, mention)
        if mention.directory is None or not places:
            return None
        hidden = [self._hidden_dir(place) for place in places]
        if not all(hidden):
            return None
        where = _where(hidden[0] or "")
        return draft.set(
            "skipped", f"{where} is another repository, whose {tool} the docs check does not read", checked=False
        )

    def _just_names(self, rel: str) -> set[str]:
        found = self.just(rel)
        if isinstance(found, Unreadable):
            return set()
        return {recipe.name for recipe in found.recipes} | {alias.name for alias in found.aliases}

    def _just(self, draft: Draft, mention: CommandMention) -> Draft | None:
        """``just`` with the recipe words before this one (``mention.args``), as just's invocation
        parser reads them from each directory the command may run from. A word that is an argument of
        an earlier recipe, or comes after one just stops at, is no reference.
        """
        project = self._just_repo()
        if not project.justfiles:
            return draft.set("not_checked", "the repository has no justfile", checked=False)
        if (hidden := self._hidden_places(draft, mention, "justfile")) is not None:
            return hidden
        # A word just reads differently when another follows it (`tools::` alone runs the module).
        words = (*mention.args, mention.name, *(("",) if mention.followed else ()))
        index = len(mention.args)
        steps: dict[str, Step | str | None] = {}

        def step(cwd: str) -> Step | str | None:
            if cwd not in steps:
                try:
                    found = project.justfile(cwd) is not None
                    steps[cwd] = project.steps(cwd, words, mention.overrides)[index] if found else None
                except JustUnsettled as exc:
                    steps[cwd] = str(exc)
            return steps[cwd]

        places = self._working_directories(draft.doc, mention)
        placed = [found for cwd in places if (found := step(cwd)) is not None]
        if placed and all(isinstance(found, Step) and found.outcome in ("argument", "after") for found in placed):
            return None
        tried: dict[str, list[str]] = {}

        def at(cwd: str) -> _Selection | None:
            if (hidden := self._hidden_dir(cwd)) is not None:
                return _Selection("unknown", f"{_where(hidden)} is another repository")
            found = step(cwd)
            if found is None or isinstance(found, str):
                return None if found is None else _Selection("unknown", found)
            if found.outcome in ("ok", "module"):
                return _Selection("ok", found.detail, found.file)
            if found.outcome == "fail":
                tried[cwd] = project.candidates(cwd, project.justfile(cwd) or "")
                return _Selection("fail", found.detail)
            if found.outcome in ("unknown", "argument") or cwd in places:
                # A word just reads as an argument somewhere runs from there; where the doc may run it,
                # one just never reaches is no proof either.
                return _Selection("unknown", f"{found.detail}, when run from {_where(cwd)}")
            return None

        settled = self._settle(draft, mention, at, project.justfiles, "no justfile where the doc runs it")
        if settled.status != "missing":
            return settled
        if (outside := self._searches_outside(places, project.justfile, "just")) is not None:
            return settled.set("not_checked", f"{settled.detail}; {outside}", checked=False)
        return _unfound(
            mark_missing(self.ctx, settled, self._looked_where_meant(draft, mention, tried), settled.detail or ""),
            _JUST_UNPROVEN,
        )

    @staticmethod
    def _searches_outside(places: Iterable[str], find: Callable[[str], str | None], tool: str) -> str | None:
        """Why a name may run after all: from a directory with no definition file at or above it in
        the repository, the tool searches the directories above the repository.
        """
        for cwd in places:
            try:
                if find(cwd) is None:
                    return f"run from {_where(cwd)}, {tool} looks above the repository"
            except JustUnsettled, TaskUnsettled:
                continue
        return None

    def _task_repo(self) -> TaskProject:
        if self._task_project is None:
            repo = self.ctx.repo
            on_disk = functools.cache(functools.partial(repo.named_in, names=TASK_LOWER_NAMES))
            self._task_project = TaskProject(repo.files, repo.tracked, repo.dirs, self.task, on_disk)
        return self._task_project

    def _taskfile(self, draft: Draft, mention: CommandMention) -> Draft:
        """``task NAME`` as Task looks it up from each directory the command may run from: an exact
        name, an alias, then a wildcard, across the Taskfile's includes.
        """
        project = self._task_repo()
        if not project.taskfiles:
            return draft.set("not_checked", "the repository has no Taskfile", checked=False)
        if (hidden := self._hidden_places(draft, mention, "Taskfile")) is not None:
            return hidden
        tried: dict[str, list[str]] = {}

        def at(cwd: str) -> _Selection | None:
            if (hidden := self._hidden_dir(cwd)) is not None:
                return _Selection("unknown", f"{_where(hidden)} is another repository")
            try:
                rel = project.taskfile(cwd)
                if rel is None:
                    return None
                found = project.lookup(cwd, mention.name)
            except TaskUnsettled as exc:
                return _Selection("unknown", str(exc))
            if found.outcome == "ok":
                return _Selection("ok", found.detail, found.file)
            if found.outcome == "fail":
                tried[cwd] = project.candidates(cwd, rel)
                return _Selection("fail", found.detail)
            return _Selection("unknown", found.detail)

        settled = self._settle(draft, mention, at, project.taskfiles, "no Taskfile where the doc runs it")
        if settled.status != "missing":
            return settled
        places = self._working_directories(draft.doc, mention)
        if (outside := self._searches_outside(places, project.taskfile, "task")) is not None:
            return settled.set("not_checked", f"{settled.detail}; {outside}", checked=False)
        return _unfound(
            mark_missing(self.ctx, settled, self._looked_where_meant(draft, mention, tried), settled.detail or ""),
            _TASK_UNPROVEN,
        )

    def _go_repo(self) -> GoProject:
        if self._go_project is None:
            self._go_project = GoProject(self.ctx.repo.files, self.go)
        return self._go_project

    def _go(self, draft: Draft, mention: CommandMention) -> Draft:
        """A go package path, under the rules of a path the doc names: ``skipped``
        when its first directory is in none of the directories it may run
        from, and, run by a bare name with no directory named, ``not_checked``
        when missing, since the doc may create it.
        """
        project = self._go_repo()
        if not project.mods and not project.works:
            return draft.set("not_checked", "the repository has no go.mod", checked=False)
        tried: list[tuple[str, str]] = []
        settled = self._settle(
            draft,
            mention,
            lambda cwd: self._go_at(project, mention, cwd, tried),
            {*project.mods, *project.works},
            "no go.mod where the doc runs it",
        )
        if settled.status != "missing":
            return settled
        lead, rest = _go_parts(mention.name)
        if len(rest) > 1 and not any(
            self.ctx.repo.exists(first) or first in self.ctx.repo.dirs
            for cwd, _ in tried
            if not (first := _repo_dir(posixpath.join(cwd, lead, rest[0]))).startswith("..")
        ):
            return settled.set("skipped", NO_FIRST_DIRECTORY, checked=False)
        by_cwd: dict[str, list[str]] = {}
        for cwd, target in tried:
            by_cwd.setdefault(cwd, []).append(target)
        missed = mark_missing(self.ctx, settled, self._looked_where_meant(draft, mention, by_cwd), settled.detail or "")
        if missed.status == "missing" and len(rest) <= 1 and mention.directory is None:
            return missed.set(
                "not_checked", f"{settled.detail}; the doc may create it before it runs it", checked=False
            )
        return _unfound(
            missed,
            "go may build a package the repository does not show: files a generator writes or git ignores,"
            " or a module of another repository",
        )

    def _go_at(
        self, project: GoProject, mention: CommandMention, cwd: str, tried: list[tuple[str, str]]
    ) -> _Selection | None:
        """What go does with a package path or tool run from ``cwd``. ``fail``
        only when the path is missing and nothing in the repository ends with
        it, so go's not-found error is certain wherever it runs.
        """
        if (unseen := self.ctx.repo.uninitialized_submodule_of(cwd)) is not None and cwd:
            return _Selection("unknown", f"go runs in {cwd}, and the submodule {unseen} is not checked out")
        context = project.context(cwd)
        if context is None or isinstance(context, str):
            return None if context is None else _Selection("unknown", context)
        name = mention.name
        if mention.kind == "tool":
            tools = project.tools(context)
            if isinstance(tools, str):
                return _Selection("unknown", tools)
            if name in tools:
                return _Selection("ok", f"a tool directive of {tools[name]}", tools[name])
            if name in BUILT_IN_TOOLS:
                return _Selection("ok", f"a tool go {name} provides itself")
            return _Selection("unknown", f"no tool directive names {name}, and go may build one another way")
        pattern = name == "..." or name.endswith("/...")
        is_file = name.endswith(".go")
        target = _repo_dir(posixpath.join(cwd, name.removesuffix("...").rstrip("/") or "."))
        if target.startswith(("..", "/")):
            return _Selection("unknown", f"{name} run from {_where(cwd)} leaves the repository")
        repo = self.ctx.repo
        if target in repo.files if is_file else (target == "" or target in repo.dirs):
            shown = target or "the repository root"
            if pattern:
                return _Selection("ok", f"{shown} exists", target)
            directory = posixpath.dirname(target) if is_file else target
            if not is_file and not any(n.endswith(".go") for n in self.ctx.files_by_dir.get(directory, ())):
                return _Selection("unknown", f"{shown} holds no .go file, so go fails another way")
            owner = project.module_dir(directory)
            if owner is None or not context.selects(owner):
                where = f"the module at {_where(owner)}" if owner is not None else "no module"
                return _Selection("unknown", f"{shown} is in {where}, which go does not select from {_where(cwd)}")
            return _Selection("ok", f"{shown} exists", target)
        if (link := next((p for p in (target, *_parents(target)) if p in repo.files), None)) is not None:
            return _Selection("unknown", f"{link} is a file, which may be a link to a directory")
        if context.module is None:
            return _Selection("unknown", f"{_where(cwd)} is in no module go.work uses")
        if (found := self._ending_with(name.removesuffix("...").rstrip("/"))) is not None:
            return _Selection("unknown", f"{found} exists, which the command reaches from another directory")
        tried.append((cwd, target))
        return _Selection("fail", f"no {'file' if is_file else 'directory'} {target} (from {_where(cwd)})")

    def _ending_with(self, path: str) -> str | None:
        """A repository path that ``path`` (with its leading ``./`` and ``../`` dropped) ends."""
        parts = [part for part in posixpath.normpath(path).split("/") if part not in (".", "..")]
        if not parts:
            return None
        rest = "/".join(parts)
        return next((p for p in self.ctx.by_basename.get(parts[-1], ()) if p == rest or p.endswith("/" + rest)), None)


def _at_or_under(directory: str, path: str) -> bool:
    return directory == path or is_under(directory, path)


# Reviews kept finding justfiles and Taskfiles the readers misread, so a name they do not find is not
# proof the tool lacks it; a name they find is, since a wrong `ok` needs a reader to invent one.
_JUST_UNPROVEN = "the justfile reader is not proven to match just in every case"
_TASK_UNPROVEN = "the Taskfile reader is not proven to match task in every case"


def _unfound(draft: Draft, why: str) -> Draft:
    """A cargo, go, just or task name the repository's files do not define is never ``missing``: the
    tool may find what the files do not show, or read them otherwise, which ``why`` names. It is ``unresolved``, or
    ``local_only`` once git says it ignores a path the tool would find it at (``draft.pending``).
    """
    if draft.status != "missing":
        return draft
    return draft.set("unresolved", f"{draft.detail}; not proof it is gone: {why}", checked=False)


def _go_parts(name: str) -> tuple[str, list[str]]:
    """A go path's leading ``.`` and ``..`` steps, and its other segments (``/...`` dropped)."""
    parts = (name.removesuffix("/...") if name.endswith("/...") else name).split("/")
    lead: list[str] = []
    while parts and parts[0] in (".", ".."):
        lead.append(parts.pop(0))
    return "/".join(lead) or ".", [part for part in parts if part]


def _repo_dir(path: str) -> str:
    normalized = posixpath.normpath(path) if path else "."
    return "" if normalized == "." else normalized


def _applies_without_environment(rel: str) -> bool:
    """A ``mise.<env>.toml`` applies only under that ``MISE_ENV``, which a reader may not set."""
    found = config_file(rel)
    return found is None or found.env is None


def _parents(path: str) -> list[str]:
    """``a/b/c`` → ``["a/b", "a"]``."""
    out: list[str] = []
    while "/" in path:
        path = posixpath.dirname(path)
        out.append(path)
    return out
