"""Docs-vs-code references: what the scope docs name, and whether it still exists.

For each Markdown file in the config's scope this extracts the links and
anchors, repository paths, backend routes and code symbols it names and the
scripts, make targets and mise tasks it runs, and has ``doc_resolvers`` resolve
each against **injected** inputs: the git-visible files
(``repo_files.RepoFiles``), the analyzed routes (DI rows), a symbol table
(``SymbolIndex`` rows), identifier words read from tracked code files and the
definition files of the commands (package.json, makefiles, mise files). Here
the report settles git-ignored paths in one batch, applies the ignore entries
and walks links from the reachability root to find orphaned docs. Text rules
(what counts as a path, a route or a symbol) live in ``doc_rules``; Markdown
structure comes from ``markdown_facts``.

``DocIndex`` keeps per-file Markdown facts, code words, the names each
package's ``__init__.py`` binds and the parsed definition files between reports,
keyed by the file stamp and checked by content inside the racy window, the
way ``symbol_resolve.SymbolIndex`` caches its Python index. Resolution itself
runs on every report.
"""

from __future__ import annotations

import bisect
import contextlib
import hashlib
import json
import os
import posixpath
import re
import stat
import sys
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import astuple, dataclass, replace
from functools import cached_property, lru_cache, partial
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from stack_intel import (
    agent_json,
    app_routes,
    doc_generate,
    doc_records,
    doc_regions,
    doc_universe,
    generated_record,
    git_history,
    timings,
)
from stack_intel.agent_names import NO_NAMES, AgentNames, read_names
from stack_intel.bun_declared import BunDeclaration, bun_declarations_from_bytes
from stack_intel.cargo_manifest import CargoFile, cargo_file_from_bytes
from stack_intel.code_paths import (
    FileStamp,
    bytes_digest,
    content_digest,
    is_racy,
    is_under,
    read_bytes_with_digest,
    read_file_bytes,
)
from stack_intel.code_words import (
    EMPTY,
    GROUP_WORDS,
    IMPORT_ROOTS,
    LENIENT_KINDS,
    NO_MODULES,
    OVERSIZED,
    PARALLEL_WORKERS,
    CodeWords,
    LenientFile,
    LenientWords,
    ModuleBindings,
    NativeRead,
    TopLevel,
    WordGroup,
    code_words_from_bytes,
    definition_names,
    is_code_file,
    is_python_file,
    module_bindings,
    named_owner,
    native_read_from_bytes,
    package_bindings_from_bytes,
    union,
    words_fact,
)
from stack_intel.config import DocIgnore
from stack_intel.definition_files import Unreadable, unreadable
from stack_intel.doc_claims import STRONG_FORMS
from stack_intel.doc_commands import (
    PACKAGE_MANIFEST,
    UNKNOWN_DIR,
    CommandMention,
    Creations,
    FenceDirectories,
    LocalPrograms,
    ProgramWrites,
    Runner,
    command_mentions,
    fence_command_mentions,
)
from stack_intel.doc_context import route_gone_cue
from stack_intel.doc_fixes import CODE_PATHSPEC_GROUPS, FixBuilder
from stack_intel.doc_history import history_context, is_adr
from stack_intel.doc_report import (
    ConfigFinding,
    DocEntry,
    DocReport,
    Finding,
    Reference,
    RouteRow,
    reference_message,
    route_rows,
    symbol_rows,
)
from stack_intel.doc_resolvers import (
    CommandResolver,
    Draft,
    FileClaimResolver,
    LinkResolver,
    PathHistory,
    PathResolver,
    ResolutionContext,
    RouteResolver,
    SymbolResolver,
    command_parts,
    drop_english,
    untracked_path,
)
from stack_intel.doc_rules import (
    BROKEN_STATUSES,
    DEFAULT_RULES,
    STAGE,
    DocRefsConfig,
    FrontendPage,
    MentionForms,
    NoPages,
    PageProvider,
    PageSet,
    PathForm,
    RouteMention,
    agent_name,
    bare_route_mention,
    code_literals,
    fence_title,
    has_glob,
    is_markdown,
    is_shell_fence,
    json_payloads,
    matches_any,
    method_route_mentions,
    normalize_repo_path,
    shared_methods,
    slash_command,
)
from stack_intel.doc_sites import (
    Site,
    SiteConfig,
    build_site,
    failed_site,
    front_slug_from_bytes,
    parse_site_config,
    site_config_files,
    site_of,
)
from stack_intel.doc_universe import PlainWords
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.file_reads import NotRegularFile, read_regular_file, read_regular_text, regular_file_stat
from stack_intel.git_history import RENAME_HOPS, HistoryReader, remote_slugs
from stack_intel.go_modules import GoFile, go_file_from_bytes
from stack_intel.just_recipes import JustFile, just_file_from_bytes
from stack_intel.make_targets import MakeTargets, make_targets_from_bytes
from stack_intel.markdown_facts import DOC_FACTS, CodeSpan, DocFacts, Fence, Heading, read_doc_facts
from stack_intel.mise_tasks import MiseFile, mise_file_from_bytes
from stack_intel.native_symbols import (
    NO_NATIVE,
    NativeFacts,
    go_package_dirs,
    is_native_file,
    native_index,
    tracks_rust,
)
from stack_intel.package_manifest import (
    Workspaces,
    npmrc_sets_if_present,
    package_scripts_from_bytes,
    pyproject_scripts_from_bytes,
    workspaces_from_bytes,
)
from stack_intel.problems import (
    ROUTES_CAPTURE_STALE,
    UNTRACKED_CODE_FILE,
    Problem,
    diagnostic,
    limitation,
    may_hide_routes,
)
from stack_intel.repo_files import RepoFiles
from stack_intel.symbol_row import SymbolRow
from stack_intel.task_tasks import TaskFile, task_file_from_bytes

# A limitation, not the `frontend_unavailable` diagnostic: existence still
# resolves through code words, so no status depends on frontend definitions.
FRONTEND_LIMITATION_KIND = "frontend_definitions_unavailable"

_STAT_ERRORS: tuple[type[Exception], ...] = (OSError,)


class Loaded(NamedTuple):
    """Whether a report was given the routes with the pages, and the symbol table."""

    routes: bool
    symbols: bool


EVERYTHING = Loaded(routes=True, symbols=True)


class NotLoaded(Exception):
    """A reference reads the routes or the symbol table, and the report was built without them
    (``Loaded``). Resolved anyway it would get the verdict of an empty table: a route or a name that
    exists would fail.
    """

    def __init__(self, table: str, doc: str, line: int) -> None:
        super().__init__(f"{doc}:{line} reads the {table}, which were not loaded for this report")


@dataclass
class _Entry:
    stamp: FileStamp
    racy: bool
    digest: str | None
    value: Any
    problems: tuple[Problem, ...]


type _Loader[V = Any] = Callable[[Path, str], tuple[V, str | None, list[Problem], bool]]


def _load_doc(path: Path, rel: str, store: FactStore) -> tuple[Any, str | None, list[Problem], bool]:
    facts, digest, problem = read_doc_facts(path, rel, stage=STAGE, store=store)
    return facts, digest, [problem] if problem is not None else [], digest is None


def _load_words(path: Path, rel: str, store: FactStore) -> tuple[Any, str | None, list[Problem], bool]:
    """A code file's words: a stored row as it reads back plainly (``doc_universe.plain_words``),
    else ``code_words_from_bytes``.
    """
    data, digest, problem = read_bytes_with_digest(path, rel, stage=STAGE)
    if data is None:
        return EMPTY, None, [problem] if problem is not None else [], True
    if store is not NO_STORE and digest is not None:
        stored = store.get(words_fact(rel).extractor, digest)
        plain = None if stored is None else doc_universe.plain_words(stored)
        if plain is not None:
            return plain, digest, [], False
    words, problems = code_words_from_bytes(rel, data, stage=STAGE, store=store, digest=digest)
    return words, digest, problems, False


_UNREAD_NATIVE = NativeRead(EMPTY, NativeFacts())


def mention_forms(tracked: Collection[str]) -> MentionForms:
    return MentionForms(tracks_rust(tracked), go_package_dirs(tracked))


def _load_native(path: Path, rel: str, store: FactStore) -> tuple[Any, str | None, list[Problem], bool]:
    """A Rust or Go file's words and ``NativeFacts``, from the store when it has them."""
    data, digest, problem = read_bytes_with_digest(path, rel, stage=STAGE)
    if data is None:
        return _UNREAD_NATIVE, None, [problem] if problem is not None else [], True
    return native_read_from_bytes(rel, data, store=store, digest=digest), digest, [], False


def _load_bindings(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    data, digest, problem = read_bytes_with_digest(path, rel, stage=STAGE)
    if data is None:
        return frozenset(), None, [problem] if problem is not None else [], True
    names, problems = package_bindings_from_bytes(rel, data, stage=STAGE)
    return names, digest, problems, False


def _load_definition(
    path: Path, rel: str, parse: Callable[[str, bytes], Any]
) -> tuple[Any, str | None, list[Problem], bool]:
    """A definition file parsed by ``parse``; a file that cannot be read is
    ``Unreadable`` (not cached: the failure can clear without a stamp change).
    """
    try:
        data = read_file_bytes(path)
    except OSError as exc:
        return unreadable(rel, exc), None, [], True
    return parse(rel, data), bytes_digest(data), [], False


def _load_scripts(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, package_scripts_from_bytes)


def _load_workspaces(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, workspaces_from_bytes)


def _load_pyproject(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, pyproject_scripts_from_bytes)


def _load_npmrc(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, npmrc_sets_if_present)


def _load_bun_declarations(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, bun_declarations_from_bytes)


def _load_make_targets(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, lambda _rel, data: make_targets_from_bytes(data))


def _load_mise_file(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, mise_file_from_bytes)


def _load_cargo_file(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, cargo_file_from_bytes)


def _load_go_file(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, go_file_from_bytes)


def _load_just_file(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, just_file_from_bytes)


def _load_task_file(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, task_file_from_bytes)


def _load_site_config(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, parse_site_config)


def _load_front_slug(path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
    return _load_definition(path, rel, front_slug_from_bytes)


def _try_digest(path: Path) -> str | None:
    try:
        return content_digest(path)
    except _STAT_ERRORS:
        return None


# Enough that an edit reads again only a small part of the files, few enough that joining the groups stays fast.
_WORD_GROUPS = 64


def _json_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode(), usedforsecurity=False).hexdigest()


def _stamps_digest(members: Mapping[str, FileStamp]) -> str:
    return _json_digest([(rel, *astuple(stamp)) for rel, stamp in members.items()])


class WordGroups(NamedTuple):
    """The code files that are not Python, Rust or Go in groups, each group's words kept in the fact store
    with its files' stamps: a large repository's words are then read without reading its files. A group has
    one row in each checkout, so a change replaces its words.
    """

    kept: list[PlainWords]  # the words of each group whose files are as they were kept
    covered: frozenset[str]  # the files those groups hold
    unkept: dict[str, dict[str, FileStamp]]  # the other groups' files and stamps, by their row's key


class DocIndex:
    """Per-file Markdown facts, code words, package bindings, package.json
    scripts, makefile targets and mise tasks, cached by file stamp.

    An entry stored inside git's racy window also keeps the SHA-256 of the
    bytes it came from, and is reused only while the file still hashes the
    same; read failures are never cached because they can clear without a
    stamp change.

    A git-visible path that holds no regular file in this checkout (a symlink
    that is dangling, leaves the repository or names a FIFO or device) is
    read as absent, with no problem: a doc or code file contributes nothing,
    and a definition file is ``Unreadable``, so what depends on it is
    ``not_checked``.
    """

    def __init__(
        self, repo_root: Path, *, clock: Callable[[], int] = time.time_ns, store: FactStore | None = None
    ) -> None:
        """``store``: where parsed docs, code words and what tracked programs' texts give
        (``doc_commands.program_text``) are kept between processes (default: nowhere).
        """
        self.repo_root = repo_root
        self._clock = clock
        self._lock = threading.RLock()
        self._store = store if store is not None else NO_STORE
        # Every path the last report read through this index, with the stamp it had (None: no regular file).
        self.last_read: dict[str, FileStamp | None] = {}
        self._docs: dict[str, _Entry] = {}
        # The SHA-256 of the bytes each doc's facts came from.
        self._digests: dict[str, str] = {}
        self._words: dict[str, _Entry] = {}
        self._bindings: dict[str, _Entry] = {}
        self._scripts: dict[str, _Entry] = {}
        self._make_targets: dict[str, _Entry] = {}
        self._mise_files: dict[str, _Entry] = {}
        self._npmrc: dict[str, _Entry] = {}
        self._bun_files: dict[str, _Entry] = {}
        self._workspaces: dict[str, _Entry] = {}
        self._pyprojects: dict[str, _Entry] = {}
        self._cargo_files: dict[str, _Entry] = {}
        self._go_files: dict[str, _Entry] = {}
        self._just_files: dict[str, _Entry] = {}
        self._task_files: dict[str, _Entry] = {}
        self._natives: dict[str, _Entry] = {}
        self._site_configs: dict[str, _Entry] = {}
        self._front_slugs: dict[str, _Entry] = {}
        # Each code file's words and problems as the running report's prefetch read them: the words
        # pass takes them from here, so a file is statted and gated once per report.
        self._report_words: dict[str, tuple[Any, list[Problem]]] = {}

    @property
    def store(self) -> FactStore:
        return self._store

    def clear(self) -> None:
        with self._lock:
            self._docs.clear()
            self._digests.clear()
            self._words.clear()
            self._bindings.clear()
            self._scripts.clear()
            self._make_targets.clear()
            self._mise_files.clear()
            self._npmrc.clear()
            self._bun_files.clear()
            self._workspaces.clear()
            self._pyprojects.clear()
            self._cargo_files.clear()
            self._go_files.clear()
            self._just_files.clear()
            self._task_files.clear()
            self._natives.clear()
            self._site_configs.clear()
            self._front_slugs.clear()

    def _load_doc(self, path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
        loaded = _load_doc(path, rel, self._store)
        if (digest := loaded[1]) is not None:
            self._digests[rel] = digest
        return loaded

    def _load_words(self, path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
        return _load_words(path, rel, self._store)

    def command_mentions(
        self, doc: str, facts: DocFacts, programs: ProgramWrites, *, prose: bool
    ) -> Sequence[tuple[CommandMention, int, str]]:
        """``_command_mentions`` of a doc, kept between processes under the doc's bytes. Beside them it
        reads only what ``programs`` answers, so those answers are kept too and asked again.
        """
        key = _json_digest([self._digests[doc], posixpath.dirname(doc), prose])
        kept = _DOC_COMMANDS.load(self._store, key)
        if kept is not None and all(programs(program) == runners for program, runners in kept.asked):
            return kept.found
        asked: dict[str, frozenset[Runner]] = {}

        def ask(program: str) -> frozenset[Runner]:
            asked[program] = programs(program)
            return asked[program]

        found = _command_mentions(facts, ask, prose=prose)
        _DOC_COMMANDS.save(self._store, key, _DocCommands(tuple(asked.items()), tuple(found)))
        return found

    @contextlib.contextmanager
    def command_readings(self, doc: str) -> Generator[Callable[[str], list[list[Any]]]]:
        """``command_parts`` of the lines of ``doc``, kept between processes under the doc's bytes."""
        key = self._digests[doc]
        kept = _DOC_COMMAND_PARTS.load(self._store, key) or {}
        size = len(kept)

        def read(text: str) -> list[list[Any]]:
            found = kept.get(text)
            if found is None:
                found = kept[text] = command_parts(text)
            return found

        yield read
        if len(kept) > size:
            _DOC_COMMAND_PARTS.save(self._store, key, kept)

    def doc_facts(self, rel: str, problems: list[Problem]) -> DocFacts | None:
        with self._lock:
            return self._cached(self._docs, rel, self._load_doc, problems, None)

    def code_words(self, rel: str, problems: list[Problem]) -> CodeWords | PlainWords:
        with self._lock:
            read = self._report_words.pop(rel, None)
            if read is not None:
                problems.extend(read[1])
                return read[0]
            if is_native_file(rel):
                return self._native_read(rel, problems).words
            return self._cached(self._words, rel, self._load_words, problems, EMPTY)

    def word_groups(self, rels: Iterable[str]) -> WordGroups:
        """``WordGroups`` of those of ``rels`` that have a plain words row; nothing is grouped without a store."""
        if self._store is NO_STORE:
            return WordGroups([], frozenset(), {})
        grouped: dict[int, dict[str, FileStamp]] = {}
        for rel, stamp in self._stamps_of(rel for rel in rels if not is_python_file(rel) and not is_native_file(rel)):
            # A file with no stamp is read by itself, which says what is wrong with it.
            if stamp is not None:
                number = zlib.crc32(rel.encode("utf-8", "surrogateescape")) % _WORD_GROUPS
                grouped.setdefault(number, {})[rel] = stamp
        now = self._clock()
        found = WordGroups([], frozenset(), {})
        covered: set[str] = set()
        for number, members in grouped.items():
            # A file just written may change again and keep its stamp.
            if any(is_racy(stamp, now) for stamp in members.values()):
                continue
            key = _json_digest([os.fspath(self.repo_root), number])
            words = None
            match self._store.get(GROUP_WORDS.extractor, key):
                case [stamps, row] if stamps == _stamps_digest(members):
                    words = doc_universe.plain_words(row)
            if words is None:
                found.unkept[key] = members
            else:
                found.kept.append(words)
                covered.update(members)
        return found._replace(covered=frozenset(covered))

    def keep_words(
        self, unkept: Mapping[str, Mapping[str, FileStamp]], read: Mapping[str, CodeWords | PlainWords]
    ) -> None:
        """Keep each group whose every file is in ``read``, which leaves out a file read with a problem,
        and was read under the stamp it was grouped by.
        """
        for key, members in unkept.items():
            if all(rel in read and self.last_read.get(rel) == stamp for rel, stamp in members.items()):
                words = union(read[rel] for rel in members)
                GROUP_WORDS.save(self._store, key, WordGroup(_stamps_digest(members), words))
        # A hook may be ended before its exit.
        self._store.flush()

    def native_facts(self, rel: str, problems: list[Problem]) -> NativeFacts:
        with self._lock:
            return self._native_read(rel, problems).facts

    def _native_read(self, rel: str, problems: list[Problem]) -> NativeRead:
        return self._cached(self._natives, rel, self._load_native, problems, _UNREAD_NATIVE)

    def _load_native(self, path: Path, rel: str) -> tuple[Any, str | None, list[Problem], bool]:
        return _load_native(path, rel, self._store)

    def package_bindings(self, rel: str, problems: list[Problem]) -> frozenset[str]:
        with self._lock:
            return self._cached(self._bindings, rel, _load_bindings, problems, frozenset())

    def package_scripts(self, rel: str) -> frozenset[str] | Unreadable:
        with self._lock:
            return self._definition(self._scripts, rel, _load_scripts)

    def make_targets(self, rel: str) -> MakeTargets | Unreadable:
        with self._lock:
            return self._definition(self._make_targets, rel, _load_make_targets)

    def mise_file(self, rel: str) -> MiseFile | Unreadable:
        with self._lock:
            return self._definition(self._mise_files, rel, _load_mise_file)

    def npmrc_if_present(self, rel: str) -> bool | Unreadable:
        with self._lock:
            return self._definition(self._npmrc, rel, _load_npmrc)

    def bun_declarations(self, rel: str) -> tuple[BunDeclaration, ...] | Unreadable:
        with self._lock:
            return self._definition(self._bun_files, rel, _load_bun_declarations)

    def package_workspaces(self, rel: str) -> Workspaces | Unreadable:
        with self._lock:
            return self._definition(self._workspaces, rel, _load_workspaces)

    def pyproject_scripts(self, rel: str) -> frozenset[str] | Unreadable:
        with self._lock:
            return self._definition(self._pyprojects, rel, _load_pyproject)

    def cargo_file(self, rel: str) -> CargoFile | Unreadable:
        with self._lock:
            return self._definition(self._cargo_files, rel, _load_cargo_file)

    def go_file(self, rel: str) -> GoFile | Unreadable:
        with self._lock:
            return self._definition(self._go_files, rel, _load_go_file)

    def just_file(self, rel: str) -> JustFile | Unreadable:
        with self._lock:
            return self._definition(self._just_files, rel, _load_just_file)

    def task_file(self, rel: str) -> TaskFile | Unreadable:
        with self._lock:
            return self._definition(self._task_files, rel, _load_task_file)

    def site_config(self, rel: str) -> SiteConfig | Unreadable:
        with self._lock:
            return self._definition(self._site_configs, rel, _load_site_config)

    def front_slug(self, rel: str) -> bool | Unreadable:
        with self._lock:
            return self._definition(self._front_slugs, rel, _load_front_slug)

    def _definition[V](self, cache: dict[str, _Entry], rel: str, load: _Loader[V]) -> V | Unreadable:
        """A definition file's parsed value, or ``Unreadable`` when it cannot
        be read: a definition file is not a report problem.
        """
        problems: list[Problem] = []
        value = self._cached(cache, rel, load, problems, None, absent=unreadable)
        if value is None:
            return Unreadable(rel, problems[0].message.removeprefix(f"{rel}: "))
        return value

    def prune(
        self,
        docs: Iterable[str],
        words: Iterable[str] | None,
        inits: Iterable[str],
        definitions: Iterable[str],
        natives: Iterable[str] | None = None,
    ) -> None:
        """Drop entries for files a report no longer read. ``words`` is None
        when the report needed no words, which says nothing about the files.
        ``definitions``: the command definition files (package.json, makefile, Cargo.toml, go.mod and so on) it read.
        ``natives``: the Rust and Go files it read the definitions of, None when it read no symbol table; their words
        share those entries.
        """
        with self._lock:
            keep_definitions = set(definitions)
            for cache in (
                self._scripts,
                self._make_targets,
                self._mise_files,
                self._npmrc,
                self._bun_files,
                self._workspaces,
                self._pyprojects,
                self._cargo_files,
                self._go_files,
                self._just_files,
                self._task_files,
                self._site_configs,
                self._front_slugs,
            ):
                for key in [k for k in cache if k not in keep_definitions]:
                    del cache[key]
            keep_docs = set(docs)
            for key in [k for k in self._docs if k not in keep_docs]:
                del self._docs[key]
                self._digests.pop(key, None)
            keep_inits = set(inits)
            for key in [k for k in self._bindings if k not in keep_inits]:
                del self._bindings[key]
            native_words = None if words is None else [rel for rel in words if is_native_file(rel)]
            if natives is not None or native_words is not None:
                natives = [*(natives or ()), *(native_words or ())]
            for cache, keep in ((self._words, words), (self._natives, natives)):
                if keep is not None:
                    kept = set(keep)
                    for key in [k for k in cache if k not in kept]:
                        del cache[key]

    def seed_words(self, rel: str, stamp: FileStamp, words: CodeWords | PlainWords) -> None:
        """Code words another reader built from this stamp's content (the symbol
        index, from the tree it parsed), unless a valid entry is there already.
        A package's ``__init__.py`` gets its bindings from the same words.
        """
        with self._lock:
            entry = self._words.get(rel)
            if entry is None or entry.stamp != stamp:
                self._words[rel] = _Entry(stamp, racy=False, digest=None, value=words, problems=())
            if words.top is not None and posixpath.basename(rel) == "__init__.py":
                bound = self._bindings.get(rel)
                if bound is None or bound.stamp != stamp:
                    self._bindings[rel] = _Entry(stamp, racy=False, digest=None, value=words.top.names, problems=())

    def _prefetch(self, docs: Iterable[str], code: Iterable[str], unkept: dict[str, dict[str, FileStamp]]) -> None:
        """Loads a report's docs and code words ahead of its walk. The walk
        finds the docs cached and takes the words, with their problems, from
        ``_report_words``. The loads run on threads only on a free-threaded
        Python (CI's docs check uses one): under the GIL, threads only contend
        for it. The caller holds the lock for the whole report.

        Read in turn, the files of each of the ``unkept`` groups come together, after
        the rest, and the group is then kept and taken out: a hook cut at its limit
        keeps the groups it finished.
        """
        doc_jobs = [(self._docs, rel, self._load_doc, None) for rel in docs]

        def code_job(rel: str) -> tuple[dict[str, _Entry], str, _Loader, Any]:
            if is_native_file(rel):
                return (self._natives, rel, self._load_native, _UNREAD_NATIVE)
            return (self._words, rel, self._load_words, EMPTY)

        def load(job: tuple[dict[str, _Entry], str, _Loader, Any]) -> None:
            cache, rel, loader, failed = job
            found: list[Problem] = []
            value = self._cached(cache, rel, loader, found, failed)
            if cache is self._natives:
                self._report_words[rel] = (value.words, found)
            elif cache is self._words:
                self._report_words[rel] = (value, found)

        if sys._is_gil_enabled():  # noqa: SLF001 -- the stdlib names it so
            grouped = {rel for members in unkept.values() for rel in members}
            for job in [*doc_jobs, *(code_job(rel) for rel in code if rel not in grouped)]:
                load(job)
            for key in list(unkept):
                members = unkept.pop(key)
                for rel in members:
                    load(code_job(rel))
                read = {rel: self._report_words[rel][0] for rel in members if not self._report_words[rel][1]}
                self.keep_words({key: members}, read)
        else:
            with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
                for _ in pool.map(load, [*doc_jobs, *map(code_job, code)]):
                    pass

    def _cached[V, F](
        self,
        cache: dict[str, _Entry],
        rel: str,
        load: _Loader[V],
        problems: list[Problem],
        failed: F,
        absent: Callable[[str, NotRegularFile], F] | None = None,
    ) -> V | F:
        path = self.repo_root / rel
        self.last_read[rel] = None
        try:
            stamp = FileStamp.from_stat(regular_file_stat(path, self.repo_root))
        except NotRegularFile as exc:
            cache.pop(rel, None)
            return failed if absent is None else absent(rel, exc)
        except _STAT_ERRORS as exc:
            cache.pop(rel, None)
            problems.append(diagnostic("stat_failed", stage=STAGE, step="stat file", file=rel, exc=exc))
            return failed
        self.last_read[rel] = stamp
        entry = cache.get(rel)
        if entry is not None and self._still_valid(entry, path, stamp):
            problems.extend(entry.problems)
            return entry.value
        racy = is_racy(stamp, self._clock())
        value, digest, found, read_failed = load(path, rel)
        problems.extend(found)
        if read_failed or (racy and digest is None):
            cache.pop(rel, None)
        else:
            cache[rel] = _Entry(stamp, racy, digest if racy else None, value, tuple(found))
        return value

    def stamp_of(self, rel: str) -> FileStamp | None:
        """The stamp `last_read` would hold for ``rel`` now."""
        try:
            return FileStamp.from_stat(regular_file_stat(self.repo_root / rel, self.repo_root))
        except _STAT_ERRORS:
            return None

    def _stamps_of(self, rels: Iterable[str]) -> Iterator[tuple[str, FileStamp | None]]:
        """``stamp_of`` each file. Resolving a path costs a call per folder above it,
        so under a folder with no link in its path, each folder is resolved once.
        """
        root = os.fspath(self.repo_root)
        real_root = os.path.realpath(root)
        plain: dict[str, bool] = {}
        for rel in rels:
            folder, _, _ = rel.rpartition("/")
            if folder not in plain:
                plain[folder] = os.path.realpath(f"{root}/{folder}") == os.path.normpath(f"{real_root}/{folder}")
            if plain[folder]:
                with contextlib.suppress(*_STAT_ERRORS):
                    st = os.lstat(f"{root}/{rel}")
                    if stat.S_ISREG(st.st_mode):
                        yield rel, FileStamp.from_stat(st)
                        continue
            yield rel, self.stamp_of(rel)

    def _still_valid(self, entry: _Entry, path: Path, stamp: FileStamp) -> bool:
        """Same stamp, and for an entry stored inside the racy window, same
        content; an entry confirmed after the window drops its digest.
        """
        if entry.stamp != stamp:
            return False
        if not entry.racy:
            return True
        if _try_digest(path) != entry.digest:
            return False
        if not is_racy(stamp, self._clock()):
            entry.racy = False
            entry.digest = None
        return True

    def report(
        self,
        repo: RepoFiles,
        routes: Iterable[Mapping[str, Any]],
        unmounted_routes: Iterable[Mapping[str, Any]],
        route_limitations: Iterable[Mapping[str, Any]],
        symbols: Iterable[Any],
        *,
        frontend_available: bool,
        config: DocRefsConfig,
        extra_problems: Sequence[Problem] = (),
        pages: PageProvider | None = None,
        only: Collection[str] | None = None,
        route_diagnostics: Iterable[Mapping[str, Any]] = (),
        routes_error: str | None = None,
        lines: Mapping[str, Sequence[range]] | None = None,
        loaded: Loaded = EVERYTHING,
        hints: bool = True,
        index_problems: Sequence[Problem] = (),
        prose_commands: bool = False,
        wanted: Loaded = EVERYTHING,
        frontend_cause: tuple[str, str] | None = None,
        history_for: Callable[[Draft], bool] | None = None,
        never_held: bool = False,
    ) -> DocReport:
        """Resolve every scope doc, or with ``only`` just those of them
        (``DocReport.only`` says what such a report leaves out; the caller may
        pass no routes or symbols when ``needs`` says they are not read, and
        says so in ``loaded``: a reference that reads one of them anyway
        raises ``NotLoaded``, since without its table it would get another
        verdict). ``lines`` focuses the report further (``DocReport.lines``).
        ``extra_problems`` (DI diagnostics) are carried into the report as they
        are; ``index_problems`` (the Python symbol index's) too, except a parse
        or decode failure of a code file whose words the report reads leniently,
        which that file's limitation already reports. ``route_diagnostics`` are the backend analysis's own diagnostics
        (rows with ``kind``, ``file`` and ``line``), which a generated routes table must not
        hide; ``routes_error`` says the backend analysis raised, so none was built. ``pages`` finds the frontend's
        pages; without one only the backend routes are known. ``hints=False`` leaves out the removal hints of the names
        that pass (``FixBuilder.apply``). A code span of ``just`` or ``task`` and plain words (`just works`) is a
        command only when a recipe or task has its first word; ``prose_commands`` keeps it as one anyway, for
        ``doc-impact``, whose change may have removed that recipe. ``wanted`` says which references the report holds:
        without ``wanted.routes`` none that reads the routes (route mentions and ``routes`` regions), without
        ``wanted.symbols`` none of kind ``symbol`` or ``file_claim``; every other reference is resolved as with them.
        ``frontend_cause`` is the message and the fix of why ``frontend_available`` is false, when known.
        ``history_for`` says which failing references git history is searched for (``FixBuilder.apply``).
        """
        with self._lock:
            self.last_read = {}
            provider = pages or NoPages()
            with timings.span("pages"):
                page_set = provider.pages(repo.tracked, repo.submodules)
                # The pages git-visible untracked files add, read only when there are such files.
                untracked_pages = (
                    provider.pages(repo.files, repo.submodules).pages if repo.files != repo.tracked else ()
                )
            run = _Run(
                self,
                repo,
                config,
                route_rows(routes),
                route_rows(unmounted_routes),
                symbol_rows(symbols),
                page_set,
                None if only is None else frozenset(only),
                tuple(route_diagnostics),
                routes_error,
                lines,
                loaded,
                prose_commands=prose_commands,
                untracked_pages=untracked_pages,
                wanted=wanted,
            )
            self._report_words.clear()
            try:
                with timings.span("facts"):
                    if run.checks_symbols:
                        self._prefetch(run.checked, run.words_to_read(), run.word_groups.unkept)
                    else:
                        self._prefetch(run.checked, (), {})
                report = run.build(
                    tuple(route_limitations),
                    frontend_available=frontend_available,
                    extra_problems=[*extra_problems, *page_set.problems],
                    hints=hints,
                    index_problems=index_problems,
                    frontend_cause=frontend_cause,
                    history_for=history_for,
                    never_held=never_held,
                )
            finally:
                self._report_words.clear()
            # A scoped report reads only some of the files, which says nothing about the others.
            if only is None:
                self.prune(
                    run.facts_read,
                    run.words_read if run.words_used else None,
                    run.inits_read,
                    run.definitions_read,
                    run.natives_read if loaded.symbols else None,
                )
            return report

    def needs(
        self,
        repo: RepoFiles,
        config: DocRefsConfig,
        only: Collection[str],
        lines: Mapping[str, Sequence[range]] | None = None,
        *,
        wanted: Loaded = EVERYTHING,
    ) -> Loaded:
        """Whether a report limited to ``only`` (and to ``lines`` and ``wanted``, as ``report`` takes them)
        reads the routes and pages and the symbol table with the code words: what the references it resolves
        read (``_Reads``).
        """
        with self._lock:
            routes = symbols = False
            forms = mention_forms(repo.tracked)
            for doc in sorted(only):
                if doc not in repo.files or not config.in_scope(doc):
                    continue
                facts = self.doc_facts(doc, [])
                if facts is None:
                    continue
                reads = _Reads(facts, config.checks_for(doc), doc in config.agent_files, _selects(lines, doc), forms)
                symbols = symbols or (wanted.symbols and reads.symbols())
                routes = routes or (wanted.routes and reads.routes())
            return Loaded(routes, symbols)


_HISTORY_KINDS = frozenset({"symbol", "path", "route", "command"})
_RECORD_KINDS = _HISTORY_KINDS | {"file_claim"}
# Config and recipe fences, which a tool's manual fills with the reader's own paths; `mise-toml` is a dialect.
_EXAMPLE_FENCE_LANGUAGES = frozenset({"toml", "yaml", "yml", "json", "jsonc", "json5", "just", "make", "makefile"})
_FENCE_COMMENT_RE = re.compile(r"\s*(?:#|//)\s*(\S+)\s*$")
# How many lines above the last line of prose before a fence still introduce it.
_INTRO_LINES = 3
_EXAMPLE_FENCE = "a config example: no file of this repository that the doc names holds this line"
_TITLED_EXAMPLE = "the doc shows it in a block titled with it, an example file the repository never had"
_CODE_NAMES = "the repository's code names it ({}): a place the program reads or writes, not a file of this repository"
_CREATING_LEAD_RE = re.compile(r"\b(?:creat|writ|sav|add|mak|generat|touch|scaffold|copy|download|new|nam|call)")
# Words before a span that say the doc runs what it names (Run `./bootstrap.sh` first.).
_RUN_CUE_RE = re.compile(
    r"\b(?:run|runs|running|ran|execut(?:e|es|ed|ing)|invok(?:e|es|ed|ing)|call(?:s|ed|ing)?|sourc(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)


def _run_cue(span: CodeSpan) -> bool:
    at = span.sentence.find(f"`{span.text}`")
    return _RUN_CUE_RE.search(span.sentence[:at] if at >= 0 else span.lead) is not None


def _command_mentions(
    facts: DocFacts, programs: ProgramWrites | None = None, *, prose: bool = True
) -> list[tuple[CommandMention, int, str]]:
    """Every command mention of a doc as ``(mention, line, context)``, read in
    document order so each is told what the doc has created before it, in any
    section: a tutorial's later step runs what an earlier one made, and where
    its earlier fences may have left the reader. ``prose``: a code span may be
    English (``command_mentions``).
    """
    created = Creations(programs)
    directories = FenceDirectories()
    heading_lines, section_ends = _section_ends(facts.headings)
    reads: list[tuple[int, CodeSpan | Fence]] = [(span.line, span) for span in facts.code_spans]
    reads.extend((fence.line, fence) for fence in facts.fences if is_shell_fence(fence.info))
    found: list[tuple[CommandMention, int, str]] = []
    for line, read in sorted(reads, key=lambda item: item[0]):
        created.reach(line)
        if isinstance(read, Fence):
            mentions = fence_command_mentions(
                read.lines, created, labeled=bool(read.info.split()), directories=directories
            )
            found.extend((mention, read.content_line + offset, "fence") for offset, mention in mentions)
            continue
        found.extend(
            (directories.carry(mention), read.line, read.context)
            for mention in command_mentions(read.text, created, span=prose)
        )
        if " " not in read.text:
            if _CREATING_LEAD_RE.search(read.lead):
                created.add_path(read.text)
            if _run_cue(read):
                heading = bisect.bisect_right(heading_lines, line) - 1
                created.add_program_span(read.text, section_ends[heading] if heading >= 0 else None)
    return found


@dataclass(frozen=True)
class _DocCommands:
    asked: tuple[tuple[str, frozenset[Runner]], ...]
    found: tuple[tuple[CommandMention, int, str], ...]


# Read from the facts, so named with what they depend on.
_DOC_COMMANDS = Fact(f"doc_refs.commands {DOC_FACTS.extractor}", _DocCommands)
_DOC_COMMAND_PARTS = Fact("doc_refs.command_parts", dict)


# A doc retries its failing commands from the directories its earlier fences may leave the reader
# in at most this many times per line and per command of the doc, which keeps that work linear in
# the doc's size.
_CARRY_CHECKS_PER_LINE = 8


@dataclass
class _Spare:
    left: int


# The code blocks whose string and template literals a program runs commands from (`` $`npm run build` ``).
_SCRIPT_FENCES = frozenset({"js", "jsx", "ts", "tsx", "mjs", "cjs", "javascript", "typescript"})
_RUN_IN_CODE = "the doc's code runs it as the subject of an example"


class _Examples:
    """What marks a doc's command as an example's rather than one the reader runs here: a code
    block titled with a file outside the repository's tree (the example file's content: no tracked
    directory holds it, and git never had it), or the same command run by the doc's code
    (``run_from_code``), which makes it the example's subject.
    """

    def __init__(
        self,
        doc: str,
        facts: DocFacts,
        repo: RepoFiles,
        known: Callable[[str], bool],
        quoted: Callable[[Fence], list[str] | None],
        quotes: Callable[[Sequence[str], str], bool],
    ) -> None:
        self.doc = doc
        self.facts = facts
        self.repo = repo
        self.known = known
        self.quoted = quoted
        self.quotes = quotes
        self._run: dict[tuple[str, str], str] | None = None

    def settle(self, draft: Draft, mention: CommandMention, line: int) -> None:
        title = self._untracked_title(line)
        if title is not None:
            draft.set(
                "not_checked", f"the block shows {title}, an example file the repository does not track", checked=False
            )
        elif (why := self.run_from_code().get((mention.runner, mention.name))) is not None:
            draft.set("not_checked", why, checked=False)

    def _untracked_title(self, line: int) -> str | None:
        fence = next((f for f in self.facts.fences if f.content_line <= line < f.content_line + len(f.lines)), None)
        title = fence_title(fence.info) if fence is not None else None
        if title is None:
            return None
        written = title.lstrip("/")
        places = {posixpath.normpath(written), posixpath.normpath(posixpath.join(posixpath.dirname(self.doc), written))}
        if any(
            (parent := posixpath.dirname(place)) == "" or parent in self.repo.dirs or self.known(place)
            for place in places
            if not place.startswith("..")
        ):
            return None
        return title

    def run_from_code(self) -> dict[tuple[str, str], str]:
        """The ``(runner, name)`` of each command the doc's code runs, with why it is an example's: a
        string or template literal of a JavaScript or TypeScript block (``await $`npm run build```), or
        a string value on a config-example line (``run = "npm run build"`` in a ``toml`` block that no
        tracked file it may quote holds, as ``_EXAMPLE_FENCE`` reads it). A config line a tracked file
        holds is the repository's own, whose commands are the reader's too.
        """
        if self._run is None:
            run: dict[tuple[str, str], str] = {}
            for fence in self.facts.fences:
                words = fence.info.split()
                if words and words[0].lower() in _SCRIPT_FENCES:
                    for literal in code_literals(fence.lines):
                        for mention in command_mentions(literal):
                            run.setdefault((mention.runner, mention.name), _RUN_IN_CODE)
                    continue
                files = self.quoted(fence)
                if files is None:
                    continue
                for offset, line in enumerate(fence.lines):
                    if self.quotes(files, line):
                        continue
                    for literal in code_literals([line]):
                        for mention in command_mentions(literal):
                            run.setdefault(
                                (mention.runner, mention.name),
                                f"a config example of the doc runs it (line {fence.content_line + offset})",
                            )
            self._run = run
        return self._run


def _unrooted(path: str) -> str:
    return path[2:] if path.startswith("./") else path.removeprefix("/")


_TEST_SEGMENTS = frozenset({"test", "tests", "__tests__", "fixtures", "testdata", "spec"})
_TEST_NAME_RE = re.compile(r"test_.*\.py|.*_test\..*|.*\.(?:test|spec)\..*")
# Characters that end the token a path is spelled in: white space, quotes, brackets and separators.
_TOKEN_END = frozenset(" \t\r\n\"'`<>()[]{},;")


def is_test_file(rel: str) -> bool:
    """A test or fixture file, by its path: it may name any path, a typo of this repository's included."""
    *dirs, name = rel.split("/")
    return any(part in _TEST_SEGMENTS for part in dirs) or _TEST_NAME_RE.fullmatch(name) is not None


def first_spellings(files: Iterable[tuple[str, str]], paths: Sequence[str]) -> dict[str, str]:
    """For each of ``paths``, the first of ``files`` (``(rel, text)``) that spells it (``spells_path``)."""
    named: dict[str, str] = {}
    for rel, text in files:
        for path in paths:
            if path not in named and spells_path(text, path):
                named[path] = rel
        if len(named) == len(paths):
            break
    return named


def spells_path(text: str, path: str) -> bool:
    """Whether ``text`` holds ``path`` with no letter, digit, ``_``, ``.`` or ``-`` right before or after it:
    ``"$HOME/.config/tool"`` and ``./.config/tool/x.toml`` spell ``.config/tool``, ``.config/tool.bak`` does not.
    One inside a URL or a ref (a token holding ``://`` or ``@``) names another repository's file.
    """
    start = text.find(path)
    # The end of the last URL or ref token read: a match before it is inside it, so no token is read twice.
    foreign_end = -1
    while start >= 0:
        end = start + len(path)
        whole = not (start and _path_char(text[start - 1])) and not (end < len(text) and _path_char(text[end]))
        if whole and start >= foreign_end:
            head, tail = _token_around(text, start, end)
            if "://" not in text[head:tail] and "@" not in text[head:tail]:
                return True
            foreign_end = tail
        start = text.find(path, start + 1)
    return False


def _token_around(text: str, start: int, end: int) -> tuple[int, int]:
    head = start
    while head > 0 and text[head - 1] not in _TOKEN_END:
        head -= 1
    tail = end
    while tail < len(text) and text[tail] not in _TOKEN_END:
        tail += 1
    return head, tail


def _path_char(char: str) -> bool:
    return char.isalnum() or char in "_.-"


def _section_ends(headings: Sequence[Heading]) -> tuple[list[int], list[int | None]]:
    """The line of each heading, and the line of the next heading of the same or a higher level
    after it, where its section ends (None: the doc's end).
    """
    ends: list[int | None] = [None] * len(headings)
    open_: list[int] = []
    for index, heading in enumerate(headings):
        while open_ and headings[open_[-1]].level >= heading.level:
            ends[open_.pop()] = heading.line
        open_.append(index)
    return [heading.line for heading in headings], ends


Selected = Callable[[int], bool]


def _selects(lines: Mapping[str, Sequence[range]] | None, doc: str) -> Selected:
    """Whether a report resolves the references at a line of ``doc``: every line, or for a focused report
    (``lines``) only the doc's lines there.
    """
    if lines is None:
        return lambda _line: True
    spans = tuple(lines.get(doc, ()))
    return lambda line: any(line in span for span in spans)


@dataclass(frozen=True)
class _Reads:
    """What resolving the selected references of one doc reads beyond the files. It is the one rule both
    ``DocIndex.needs`` (what the caller loads) and ``_Run`` (the words it reads ahead, the roots the docs
    declare) go by.
    """

    facts: DocFacts
    checks: tuple[str, ...]
    agent_file: bool
    selected: Selected
    forms: MentionForms

    def symbol_spans(self) -> bool:
        """A span the symbols check resolves: one shaped like a symbol or, in an agent file, like the
        name of a subagent, skill or command. Only those spans read the symbol table and the code words.
        """
        return "symbols" in self.checks and any(
            self.forms.mention(span.text) is not None
            or (self.agent_file and (slash_command(span.text) is not None or agent_name(span.text) is not None))
            for span in self.facts.code_spans
            if self.selected(span.line)
        )

    def failing_claims(self) -> bool:
        """A file claim that can fail: its finding names where the symbol table defines the name."""
        return (
            "paths" in self.checks
            and "symbols" in self.checks
            and any(claim.form in STRONG_FORMS and self.selected(claim.line) for claim in self.facts.file_claims)
        )

    def route_mentions(self) -> bool:
        return "routes" in self.checks and any(self.selected(line) for _, line, _, _ in _route_mentions(self.facts))

    def symbols(self) -> bool:
        return self.symbol_spans() or self.failing_claims()

    def routes(self) -> bool:
        return self.route_mentions() or any(
            region.kind == "routes" and self.selected(region.begin) for region in self.facts.regions
        )


def _route_mentions(facts: DocFacts) -> Iterator[tuple[RouteMention, int, str, bool]]:
    """Every route mention of a doc as ``(mention, line, context, bare)``: a
    code span is a bare ``/path`` only when it names no ``METHOD /path``.
    """
    for span in facts.code_spans:
        mentions = method_route_mentions(span.text, code=True)
        bare = None if mentions else bare_route_mention(span.text)
        found = mentions or ([] if bare is None else [bare])
        if not found:
            continue
        gone = route_gone_cue(span.sentence, f"`{span.text}`")
        also = shared_methods(span.sentence, span.text)
        for mention in found:
            yield replace(mention, gone=gone, also=also), span.line, span.context, bare is not None
    for fence in facts.fences:
        for offset, text in enumerate(fence.lines):
            for mention in method_route_mentions(text, code=True):
                yield mention, fence.content_line + offset, "fence", False
    for run in facts.text_runs:
        for mention in method_route_mentions(run.text):
            yield mention, run.line, run.context, False


_INDEX_FAILURES = frozenset({"parse_failed", "decode_failed"})


def _one_per_file(problems: Sequence[Problem]) -> list[Problem]:
    """``problems`` with one leniently read code file's limitation once (its words and its package bindings
    each report it), and not at all beside a diagnostic of the same file (the backend route analysis's).
    """
    seen = {problem.file for problem in problems if problem.is_diagnostic}
    out: list[Problem] = []
    for problem in problems:
        if problem.kind in LENIENT_KINDS:
            if problem.file in seen:
                continue
            seen.add(problem.file)
        out.append(problem)
    return out


def import_roots(config: DocRefsConfig, tracked: Collection[str]) -> tuple[str, ...]:
    """Where an absolute import may resolve from: ``IMPORT_ROOTS``, the backend root, and each directory
    holding a tracked ``pyproject.toml`` or ``setup.py`` with its ``src/`` (a monorepo's packages).
    """
    backend = [root.prefix for root in config.path_roots if root.name == "backend-rel"]
    projects = sorted(
        posixpath.dirname(rel) for rel in tracked if posixpath.basename(rel) in ("pyproject.toml", "setup.py")
    )
    return (
        *IMPORT_ROOTS,
        *backend,
        *(root for project in projects for root in (project, posixpath.join(project, "src"))),
    )


def _history_roles(
    drafts: Sequence[Draft],
    config: DocRefsConfig,
    files: Collection[str],
    facts_of: Callable[[str], DocFacts | None],
) -> None:
    """A symbol, path, route or command that fails or resolves nowhere in a
    history or proposal section (``doc_history``), or in a doc that records
    past work (``doc_records``; an ADR goes by its sections), is
    ``historical``: it may name what no longer exists on purpose. So is a
    file claim of a record. Links are never history, and neither agent files
    nor docs a ``[[docs.rules]]`` entry covers have history roles.
    """
    records = doc_records.Records(files, config.agent_files)
    for draft in drafts:
        if draft.kind not in _RECORD_KINDS or not (draft.status in BROKEN_STATUSES or draft.status == "unresolved"):
            continue
        if draft.doc in config.agent_files or config.user_rule(draft.doc) is not None:
            continue
        facts = facts_of(draft.doc)
        if facts is None:
            continue
        if draft.kind in _HISTORY_KINDS and (context := history_context(draft.doc, facts, draft.line)) is not None:
            draft.set("historical", context.reason, checked=False)
        elif not is_adr(draft.doc, facts.adr) and (reason := records.reason(draft.doc)) is not None:
            draft.recorded = draft.status in BROKEN_STATUSES
            draft.set("historical", reason, checked=False)


def _ignore(entry: DocIgnore, draft: Draft) -> bool:
    """Mark ``draft`` ``ignored`` where ``entry`` names it and it fails; whether the draft uses the entry.
    The entry's text is the draft's as written; a file claim is also matched with its whitespace runs
    folded, as the report writes it.
    """
    if draft.kind != entry.kind or not (
        entry.text in (draft.text, draft.raw_text)
        or (draft.kind == "file_claim" and " ".join(entry.text.split()) == draft.text)
    ):
        return False
    if draft.status in BROKEN_STATUSES:
        draft.set("ignored", f"ignored ({draft.status}): {entry.reason}", checked=False)
    elif draft.status == "not_checked":
        # An ignored reference names no untracked file to add (`_untracked`), and needs no route read.
        draft.untracked = draft.unread = ()
    else:
        # An entry written while the record still failed stays used.
        return draft.recorded
    return True


def failing_paths(
    drafts: Sequence[Draft],
    config: DocRefsConfig,
    files: Collection[str],
    facts_of: Callable[[str], DocFacts | None],
) -> list[Draft]:
    """Those of ``drafts``, failing paths ``doc-impact`` reads where the docs check reads none, that still
    fail under what a path mention of their doc is under: its checks, history roles and ignore entries.
    """
    checked = [
        draft
        for draft in drafts
        if "paths" in config.checks_for(draft.doc) and not config.describes_other_project(draft.doc)
    ]
    _history_roles(checked, config, files, facts_of)
    for entry in config.ignore:
        for draft in checked:
            if draft.doc == entry.file:
                _ignore(entry, draft)
    return [draft for draft in checked if draft.status in BROKEN_STATUSES]


class _Run:
    """One report: walks the scope docs, hands each reference to its resolver
    (``doc_resolvers``), settles the git-ignored paths in one batch, applies
    the ignore entries, finds the orphans and assembles the ``DocReport``.
    It also reads and caches the inputs a resolver asks for (a doc's facts,
    the code words) through the ``DocIndex``.
    """

    def __init__(
        self,
        index: DocIndex,
        repo: RepoFiles,
        config: DocRefsConfig,
        routes: tuple[RouteRow, ...],
        unmounted: tuple[RouteRow, ...],
        symbols: tuple[SymbolRow, ...],
        page_set: PageSet,
        only: frozenset[str] | None = None,
        route_diagnostics: tuple[Mapping[str, Any], ...] = (),
        routes_error: str | None = None,
        lines: Mapping[str, Sequence[range]] | None = None,
        loaded: Loaded = EVERYTHING,
        *,
        prose_commands: bool = False,
        untracked_pages: Sequence[FrontendPage] = (),
        wanted: Loaded = EVERYTHING,
    ) -> None:
        self.index = index
        self.lines = lines
        self.wanted = wanted
        self.prose_commands = prose_commands
        self.loaded = loaded
        self.route_diagnostics = route_diagnostics
        self.routes_error = routes_error
        self.page_problems = page_set.problems
        self.page_skipped = page_set.skipped
        self.only = only
        self.repo = repo
        self.config = config
        self.problems: list[Problem] = []
        self.inits_read = sorted(rel for rel in repo.tracked if posixpath.basename(rel) == "__init__.py")
        # Read for every report, not on demand: the lookup qualifies dotted
        # names with the same bindings the check used.
        bindings = {posixpath.dirname(rel): index.package_bindings(rel, self.problems) for rel in self.inits_read}
        self.forms = mention_forms(repo.tracked)
        # With the symbol table: a Rust or Go definition is one of its rows.
        self.natives_read = (
            [rel for rel in sorted(repo.tracked) if is_native_file(rel) and not config.is_config_file(rel)]
            if loaded.symbols
            else []
        )
        native = (
            native_index({rel: index.native_facts(rel, self.problems) for rel in self.natives_read})
            if self.natives_read
            else NO_NATIVE
        )
        self.ctx = ResolutionContext.build(
            repo, config, routes, unmounted, symbols, bindings, page_set, native, untracked_pages
        )
        self.scope = sorted(rel for rel in repo.files if config.in_scope(rel))
        in_scope = set(self.scope)
        # The docs this report resolves: all of `scope`, or the ones a scoped report names.
        self.checked = self.scope if only is None else [doc for doc in self.scope if doc in only]
        self.json_docs = [
            rel
            for rel in agent_json.reference_files(repo.files)
            if rel not in in_scope and (only is None or rel in only)
        ]
        self.facts_read: set[str] = set()
        self.words_read: set[str] = set()
        self.definitions_read: set[str] = set()
        self._facts: dict[str, DocFacts | None] = {}
        symbol_docs = [doc for doc in self.checked if "symbols" in config.checks_for(doc)]
        # Whether to load every code file's words ahead of the walk. A scoped report asks its docs.
        self.checks_symbols = (
            wanted.symbols
            and bool(symbol_docs)
            and (
                only is None
                or any((reads := self._reads(doc)) is not None and reads.symbol_spans() for doc in symbol_docs)
            )
        )
        self._words: CodeWords | None = None
        self._files_by_owner: dict[str, list[str]] | None = None
        self._untracked_words: Mapping[str, CodeWords | PlainWords] | None = None
        self._lenient = LenientWords(EMPTY)
        self._remotes: frozenset[str] | None = None
        self._removed: PathHistory | None = None
        self._removed_read = False
        self._uncommitted: frozenset[str] = frozenset()
        self._history_reader: HistoryReader | None = None
        self._docs_before: dict[tuple[str, str], list[str]] = {}
        self._files_at: dict[str, list[str]] = {}
        # `(doc, line)` of each config-fence line a tracked file the fence may quote holds: the repository's own.
        self._quoted_lines: set[tuple[str, int]] = set()
        self._modules: ModuleBindings = NO_MODULES
        self._definitions: dict[tuple[Callable[[str], Any], str], Any] = {}
        self._texts: dict[str, str | None] = {}
        self._bodies: dict[tuple[str, tuple[str, ...]], str | doc_regions.Unavailable] = {}
        self._generate_sources: doc_generate.Sources | None = None
        self._sites: tuple[Site, ...] | None = None
        self._site_of: dict[str, Site | None] = {}
        self.region_bodies: dict[tuple[str, str, tuple[str, ...], int], str | doc_regions.Unavailable] = {}
        self._record: dict[str, str] | None = None
        self.notes: list[str] = []
        self.unrecorded: list[str] = []
        self.links = LinkResolver(self.ctx, self.facts, self.site_of)
        self.paths = PathResolver(self.ctx, self.remotes, self.removed_paths, self.moved)
        self._agent_names: AgentNames = NO_NAMES
        self._agent_names_read = False
        self.symbols = SymbolResolver(
            self.ctx,
            self.words,
            self.modules,
            self.agent_names,
            self.lenient,
            self.facts,
            self.remotes,
            self.site_of,
            self.untracked_words,
            once_defined=self.once_defined,
            member_file=self.member_file,
        )
        self.claims = FileClaimResolver(self.ctx, self.claimed_text, self.facts, self.remotes)
        self.local_programs = LocalPrograms(repo.tracked, self.claimed_text, index.store)
        self.commands = CommandResolver(
            self.ctx,
            self.package_scripts,
            self.make_targets,
            self.mise_file,
            self.npmrc_if_present,
            self.bun_declarations,
            self.package_workspaces,
            self.pyproject_scripts,
            self.cargo_file,
            self.go_file,
            self.just_file,
            self.task_file,
        )

    def remotes(self) -> frozenset[str]:
        if self._remotes is None:
            self._remotes = remote_slugs(self.repo.repo_root)
        return self._remotes

    def once_had(self, path: str) -> bool:
        """The repository has ``path`` (a file or directory) or git history deleted it, or a file under it.
        Where the history is unknown (cut off, too long, or unreadable) a deleted path is not known.
        """
        if path in self.repo.files or path in self.repo.dirs:
            return True
        history = self.removed_paths()
        return history is not None and history.had(path)

    def moved(self, doc: str, line: int, old: str, new: str) -> str | None:
        """Whether history moved the file ``old`` to ``new``, as what to say of it, by the renames of its commits or, not yet committed,
        by ``old`` deleted and ``new`` not in ``HEAD``, while ``line`` of ``doc`` has ``old`` as a code span of its
        own and ``doc`` reads as it did before the move. An edit since may give the folder the path is read from, or
        record the move. Past a pair git may have chosen by chance, ``old`` moved but not knowably to ``new``, unless a
        file ending in ``/old`` was there before, which the doc may have meant.
        """
        history = self.removed_paths()
        if history is None or not history.had(old):
            return None
        lines = (self.claimed_text(doc) or "").splitlines()
        written = lines[line - 1] if 0 < line <= len(lines) else ""
        if not re.search(rf"`{re.escape(old)}(:\d+(-\d+)?)?`", written):
            return None
        said = f"moved to {new}"
        root = self.repo.repo_root
        if old in self._uncommitted:
            if git_history.object_type(root, "HEAD", new) is not None:
                return None
            before = "HEAD"
        else:
            if self._history_reader is None:
                self._history_reader = HistoryReader(root, cache_dir=git_history.history_cache_dir(root))
            first = rename = self._history_reader.renamed_path(old)
            unsure = first is not None and not first.sure
            for _ in range(RENAME_HOPS - 1):
                if rename is None or rename.new == new:
                    break
                rename = self._history_reader.renamed_path(rename.new)
                unsure = unsure or (rename is not None and not rename.sure)
            if first is None:
                return None
            before = f"{first.sha}^"
            if (rename is None or rename.new != new) and (not unsure or self._had_tail(before, old)):
                return None
            if unsure:
                said = "moved, and git cannot say where"
        if (before, doc) not in self._docs_before:
            text = git_history.show(root, before, f"./{doc}")
            self._docs_before[before, doc] = (text or b"").decode("utf-8", "replace").splitlines()
        return said if lines == self._docs_before[before, doc] else None

    def _had_tail(self, rev: str, path: str) -> bool:
        """Whether ``rev`` had a file ending in ``/path``."""
        if rev not in self._files_at:
            self._files_at[rev] = git_history.tree_files(self.repo.repo_root, rev) or []
        return any(held.endswith("/" + path) for held in self._files_at[rev])

    def once_defined(self, name: str) -> bool:
        """Whether this repository defines ``name`` at ``HEAD`` or its history removed a definition of it:
        asked only of a name the work tree neither defines nor uses.
        """
        root = self.repo.repo_root
        pathspecs = [spec for group in CODE_PATHSPEC_GROUPS for spec in group]
        if git_history.defines_at_head(root, name, pathspecs):
            return True
        if self._history_reader is None:
            self._history_reader = HistoryReader(root, cache_dir=git_history.history_cache_dir(root))
        self._history_reader.find_removed([name], CODE_PATHSPEC_GROUPS)
        return self._history_reader.removed(name) is not None

    def removed_paths(self) -> PathHistory | None:
        """The paths this repository's history deleted, and those the work tree or index deleted since ``HEAD``,
        read on first use. Where the history may be missing (a shallow clone, a partial one whose filter may omit trees) git cannot say, and nothing is known.
        """
        if not self._removed_read:
            root = self.repo.repo_root
            removed = git_history.removed_paths(root, cache_dir=git_history.history_cache_dir(root))
            paths = removed.paths
            if paths is not None:
                uncommitted = git_history.uncommitted_deletions(root)
                if uncommitted.unknown is None:
                    self._uncommitted = uncommitted.paths or frozenset()
                    paths |= self._uncommitted
                else:
                    self.problems.append(
                        limitation(
                            uncommitted.unknown,
                            stage=STAGE,
                            file=None,
                            line=None,
                            message=(
                                "git did not list what the work tree deleted: a rename or deletion not yet "
                                "committed does not count"
                            ),
                        )
                    )
            self._removed = None if paths is None else PathHistory(paths)
            self._removed_read = True
            if removed.unknown is not None:
                why = {
                    "history_too_long": (
                        f"HEAD has more than {git_history.MAX_HISTORY_COMMITS:,} commits, so the deleted paths are "
                        "not listed"
                    ),
                    "history_timeout": (
                        f"git did not list the deleted paths within {git_history.REMOVED_PATHS_TIMEOUT_S:g} s"
                    ),
                    "history_unreadable": "git failed to list the deleted paths",
                }[removed.unknown]
                self.problems.append(
                    limitation(
                        removed.unknown,
                        stage=STAGE,
                        file=None,
                        line=None,
                        message=(
                            f"{why}: paths a doc says were removed, or that history never had, are checked as if "
                            "the history were cut off"
                        ),
                    )
                )
        return self._removed

    def claimed_text(self, rel: str) -> str | None:
        """A file a doc claims a name is in, read once per report; None when it is not UTF-8 text."""
        if rel not in self._texts:
            try:
                self._texts[rel] = read_regular_text(self.repo.repo_root / rel, self.repo.repo_root)
            except OSError, UnicodeDecodeError:
                self._texts[rel] = None
        return self._texts[rel]

    def facts(self, rel: str) -> DocFacts | None:
        if rel not in self._facts:
            self.facts_read.add(rel)
            self._facts[rel] = self.index.doc_facts(rel, self.problems)
        return self._facts[rel]

    def _reads(self, doc: str) -> _Reads | None:
        facts = self.facts(doc)
        if facts is None:
            return None
        return _Reads(
            facts,
            self.config.checks_for(doc),
            doc in self.config.agent_files,
            _selects(self.lines, doc),
            self.forms,
        )

    def _need(self, table: str, doc: str, line: int) -> None:
        if not getattr(self.loaded, table):
            raise NotLoaded(table, doc, line)

    @property
    def words_used(self) -> bool:
        return self._words is not None

    def _definition[T](self, rel: str, read: Callable[[str], T]) -> T:
        """A definition file read once per report by each reader that reads it."""
        key = (read, rel)
        if key not in self._definitions:
            self.definitions_read.add(rel)
            self._definitions[key] = read(rel)
        return self._definitions[key]

    def package_scripts(self, directory: str) -> frozenset[str] | Unreadable:
        return self._definition(posixpath.join(directory, PACKAGE_MANIFEST), self.index.package_scripts)

    def npmrc_if_present(self, directory: str) -> bool | Unreadable:
        return self._definition(posixpath.join(directory, ".npmrc"), self.index.npmrc_if_present)

    def bun_declarations(self, rel: str) -> tuple[BunDeclaration, ...] | Unreadable:
        return self._definition(rel, self.index.bun_declarations)

    def package_workspaces(self, rel: str) -> Workspaces | Unreadable:
        return self._definition(rel, self.index.package_workspaces)

    def pyproject_scripts(self, rel: str) -> frozenset[str] | Unreadable:
        return self._definition(rel, self.index.pyproject_scripts)

    def make_targets(self, rel: str) -> MakeTargets | Unreadable:
        return self._definition(rel, self.index.make_targets)

    def cargo_file(self, rel: str) -> CargoFile | Unreadable:
        return self._definition(rel, self.index.cargo_file)

    def go_file(self, rel: str) -> GoFile | Unreadable:
        return self._definition(rel, self.index.go_file)

    def just_file(self, rel: str) -> JustFile | Unreadable:
        return self._definition(rel, self.index.just_file)

    def task_file(self, rel: str) -> TaskFile | Unreadable:
        return self._definition(rel, self.index.task_file)

    def mise_file(self, rel: str) -> MiseFile | Unreadable:
        return self._definition(rel, self.index.mise_file)

    def site_of(self, doc: str) -> Site | None:
        """The docs site that renders ``doc``; the sites' config files are read on the first call."""
        if self._sites is None:
            sites = []
            paths = sorted(self.repo.tracked)
            for rel in site_config_files(paths):
                config = self._definition(rel, self.index.site_config)
                if isinstance(config, Unreadable):
                    continue
                try:
                    site = build_site(rel, config, paths, partial(self._definition, read=self.index.front_slug))
                except Exception as exc:  # noqa: BLE001 - one site's config must not stop the check
                    site = failed_site(rel, config, exc)
                if site is not None:
                    sites.append(site)
            self._sites = tuple(sites)
        if doc not in self._site_of:
            self._site_of[doc] = site_of(self._sites, doc)
        return self._site_of[doc]

    def code_files(self) -> list[str]:
        """Every tracked code file except the consumer's config
        (``DocRefsConfig.is_config_file``).
        """
        return [rel for rel in sorted(self.repo.tracked) if is_code_file(rel) and not self.config.is_config_file(rel)]

    @cached_property
    def word_groups(self) -> WordGroups:
        return self.index.word_groups(self.code_files())

    def words_to_read(self) -> list[str]:
        """The `code_files` whose words are not in a kept group."""
        return [rel for rel in self.code_files() if rel not in self.word_groups.covered]

    def member_file(self, owner: str, member: str) -> str | None:
        """A file named for ``owner``, in a language with no definition reader, that spells ``member``."""
        if self._files_by_owner is None:
            found: dict[str, list[str]] = {}
            for rel in self.code_files():
                if (name := named_owner(rel)) is not None:
                    found.setdefault(name, []).append(rel)
            self._files_by_owner = found
        for rel in self._files_by_owner.get(owner, ()):
            # A file of a kept group is first read here, and a failed one on each lookup.
            problems: list[Problem] = []
            words = self.index.code_words(rel, problems).words
            self.problems.extend(problem for problem in problems if problem not in self.problems)
            if member in words:
                return rel
        return None

    def words(self) -> CodeWords:
        """Identifier words of the `code_files`, read on first use."""
        if self._words is None:
            with timings.span("words"):
                groups = self.word_groups
                found: list[CodeWords | PlainWords] = list(groups.kept)
                strict: list[CodeWords | PlainWords] = list(groups.kept)
                read: dict[str, CodeWords | PlainWords] = {}
                lenient: list[LenientFile] = []
                tops: dict[str, TopLevel] = {}
                for rel in self.code_files():
                    self.words_read.add(rel)
                    if rel in groups.covered:
                        continue
                    problems: list[Problem] = []
                    words = self.index.code_words(rel, problems)
                    self.problems.extend(problems)
                    found.append(words)
                    if not problems:
                        read[rel] = words
                    if (kind := next((p.kind for p in problems if p.kind in LENIENT_KINDS), None)) is not None:
                        lenient.append(self._lenient_file(rel, kind, words))
                    else:
                        strict.append(words)
                    if words.top is not None:
                        tops[rel] = words.top
                if groups.unkept:
                    self.index.keep_words(groups.unkept, read)
                self._words = union(found)
                if lenient:
                    self._lenient = LenientWords.of(union(strict), lenient)
                self._modules = module_bindings(tops, self._import_roots(), [file.rel for file in lenient])
        return self._words

    def untracked_words(self) -> Mapping[str, CodeWords | PlainWords]:
        """The identifier words of each git-visible untracked code file, read on first use; their
        problems are dropped, as the report drops every problem of an untracked file.
        """
        if self._untracked_words is None:
            found: dict[str, CodeWords | PlainWords] = {}
            for rel in sorted(self.repo.files - self.repo.tracked):
                if is_code_file(rel) and not self.config.is_config_file(rel):
                    self.words_read.add(rel)
                    found[rel] = self.index.code_words(rel, [])
            self._untracked_words = MappingProxyType(found)
        return self._untracked_words

    def _lenient_file(self, rel: str, kind: str, words: CodeWords | PlainWords) -> LenientFile:
        """``rel`` with the names its text defines; every word of it when it can no longer be read, or is
        too large to parse, whose tokens would take as much memory as its tree.
        """
        held = CodeWords(frozenset(words.words), frozenset(words.dotted))
        if kind == OVERSIZED:
            return LenientFile(rel, kind, held, held.words)
        try:
            text = read_file_bytes(self.repo.repo_root / rel).decode("utf-8", "replace")
        except OSError:
            return LenientFile(rel, kind, held, held.words)
        return LenientFile(rel, kind, held, definition_names(text))

    def lenient(self) -> LenientWords:
        """The code files whose words were read leniently, read with the words."""
        self.words()
        return self._lenient

    def strict_words(self) -> CodeWords:
        """The words of the code files that were not read leniently: what a fix may suggest."""
        words = self.words()
        return self._lenient.strict if self._lenient.files else words

    def _index_problems(self, found: Sequence[Problem]) -> list[Problem]:
        """``found`` without the parse or decode failures of the code files whose words were read leniently:
        the symbol index does not see their definitions, and their words keep a name it cannot see from
        passing or failing (`SymbolResolver`).
        """
        if not any(p.kind in _INDEX_FAILURES for p in found):
            return list(found)
        lenient = {file.rel for file in self.lenient().files}
        return [p for p in found if not (p.kind in _INDEX_FAILURES and p.file in lenient)]

    def _import_roots(self) -> tuple[str, ...]:
        return import_roots(self.config, self.repo.tracked)

    def agent_names(self) -> AgentNames:
        """The subagents, skills and commands the repository defines, read on first use."""
        if not self._agent_names_read:
            self._agent_names = read_names(self.repo.repo_root, self.repo.files, self.config.skill_roots)
            self._agent_names_read = True
        return self._agent_names

    def modules(self) -> ModuleBindings:
        """The top-level names of the Python `code_files`, read with the words."""
        self.words()
        return self._modules

    @staticmethod
    def _captured_mounts(route_limitations: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
        """The prefix of each application a captured app mounts that is neither a FastAPI app nor
        StaticFiles. Only a captured app's: its prefix is what the running app has, where a static
        mount's may hide a dynamic part. A StaticFiles mount is left out because it adds no route and an
        SPA served from `/` would otherwise take every path and method; `_static_files_mounts` has it.
        """
        return tuple(
            str(lim["prefix"])
            for lim in route_limitations
            if lim.get("kind") == "asgi_mount"
            and lim.get("stage") == app_routes.STAGE
            and lim.get("prefix") is not None
            and not lim.get("static_files")
        )

    def _static_gaps(self, route_limitations: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
        """The route gaps of a static analysis that may hide a route: the ones a generated `routes` region
        refuses to list through. A captured app's are left to `_captured_mounts` and the stale-capture
        verdict.
        """
        return tuple(
            gap
            for gap in (*route_limitations, *self.route_diagnostics)
            if gap.get("stage") != app_routes.STAGE and may_hide_routes(gap)
        )

    @staticmethod
    def _static_files_mounts(route_limitations: Sequence[Mapping[str, Any]]) -> tuple[tuple[str | None, str], ...]:
        """``(prefix, where)`` of each mount proven to be StaticFiles, static or captured: the prefix, or
        None when the analysis could not evaluate it, and the text a detail names the mount by.
        """
        mounts = []
        for lim in route_limitations:
            if lim.get("kind") != "asgi_mount" or lim.get("static_files") is not True:
                continue
            prefix = lim.get("prefix")
            prefix = prefix if isinstance(prefix, str) else None
            mounts.append((prefix, (prefix or "/") if prefix is not None else f"{lim.get('file')}:{lim.get('line')}"))
        return tuple(mounts)

    def build(
        self,
        route_limitations: tuple[Mapping[str, Any], ...],
        *,
        frontend_available: bool,
        extra_problems: Sequence[Problem],
        hints: bool = True,
        index_problems: Sequence[Problem] = (),
        frontend_cause: tuple[str, str] | None = None,
        history_for: Callable[[Draft], bool] | None = None,
        never_held: bool = False,
    ) -> DocReport:
        scope = self.checked
        unknown = next(
            (str(lim.get("message")) for lim in route_limitations if lim.get("kind") == ROUTES_CAPTURE_STALE), None
        )
        routes = RouteResolver(
            self.ctx,
            self._declared_roots(),
            unknown,
            self._captured_mounts(route_limitations),
            self._static_gaps(route_limitations),
            self._static_files_mounts(route_limitations),
        )
        drafts: dict[str, list[Draft]] = {}
        json_docs = []
        with timings.span("drafts"):
            for doc in scope:
                facts = self.facts(doc)
                checks = self.config.checks_for(doc)
                drafts[doc] = self._doc_drafts(doc, facts, checks, routes) if facts is not None else []
                if facts is not None:
                    drafts[doc].extend(self._region_drafts(doc, facts, route_limitations))
                if self.config.describes_other_project(doc):
                    self._unproven_in_skill(doc, drafts[doc])
            for doc in self.json_docs:
                if json_drafts := self._json_drafts(doc, self.config.checks_for(doc)):
                    drafts[doc] = json_drafts
                    json_docs.append(doc)
        every = [d for items in drafts.values() for d in items]
        with timings.span("pending"):
            self._settle_pending(every)
        drafts = {doc: drop_english(items) for doc, items in drafts.items()}
        every = [d for items in drafts.values() for d in items]
        with timings.span("history roles"):
            _history_roles(every, self.config, self.repo.files, self.facts)
        with timings.span("reader paths"):
            self._reader_paths([d for doc in scope for d in drafts[doc]])
        with timings.span("ignores"):
            config_findings = self._apply_ignores(drafts)
        with timings.span("fixes"):
            history = HistoryReader(self.repo.repo_root, cache_dir=git_history.history_cache_dir(self.repo.repo_root))
            fixes = FixBuilder(
                self.ctx,
                self.paths,
                routes,
                self.commands,
                self.facts,
                self.strict_words,
                self.modules,
                history,
            )
            fixes.apply(every, hints=hints, history_for=history_for, never_held=never_held)

        docs: dict[str, DocEntry] = {}
        for doc in scope:
            rule = self.config.rule_for(doc)
            facts = self.facts(doc)
            refs = sorted((d.freeze() for d in drafts[doc]), key=lambda r: (r.line, r.kind, r.text))
            docs[doc] = DocEntry(
                doc=doc,
                checks=rule.checks if rule is not None else self.config.checks_for(doc),
                rule_reason=rule.reason if rule is not None else None,
                headings=facts.headings if facts is not None else (),
                references=tuple(refs),
                default_rule=rule in DEFAULT_RULES,
                agent=doc in self.config.agent_files,
            )
        for doc in json_docs:
            rule = self.config.rule_for(doc)
            refs = sorted((d.freeze() for d in drafts[doc]), key=lambda r: (r.line, r.kind, r.text))
            docs[doc] = DocEntry(
                doc=doc,
                checks=rule.checks if rule is not None else self.config.checks_for(doc),
                rule_reason=rule.reason if rule is not None else None,
                headings=(),
                references=tuple(refs),
                agent=True,
            )

        inbound = self._inbound(scope) if self.only is None else {}
        reachable = self._reachable() if self.only is None else set()
        orphans = (
            tuple(
                sorted(
                    rel
                    for rel in self.repo.files
                    if self.config.in_orphan_scope(rel) and is_markdown(rel) and rel not in reachable
                )
            )
            if self.only is None
            else ()
        )
        from_index = self._index_problems(index_problems)
        problems = _one_per_file(
            [
                *self.repo.submodule_limitations(STAGE),
                *self.problems,
                *self.ctx.problems,
                *extra_problems,
                *from_index,
                *self._not_configured(scope),
                *self._untracked(file for d in every if d.status != "ignored" for file in d.untracked),
            ]
        )
        if not frontend_available:
            cause, fix = frontend_cause or ("JavaScript runtime or TypeScript unavailable", None)
            problems.append(
                Problem(
                    kind=FRONTEND_LIMITATION_KIND,
                    category=None,
                    stage=STAGE,
                    step=None,
                    file="frontend",
                    line=None,
                    message=(
                        f"frontend definitions were not indexed ({cause}), so frontend symbols carry no definition "
                        "location; their existence still resolves through tracked code"
                        + ("" if fix is None else f". Fix: {fix}")
                    ),
                    fix=fix,
                )
            )
        file_references = self._generated_files()
        notes = sorted(self.notes)
        if self.unrecorded:
            notes.append(generated_record.unrecorded_note(sorted(self.unrecorded), self.config.generated.record_fix))
        return DocReport(
            docs=docs,
            inbound=inbound,
            orphans=orphans,
            reachable=frozenset(reachable),
            config_findings=tuple(config_findings),
            routes=self.ctx.routes,
            route_limitations=route_limitations,
            route_diagnostics=self.route_diagnostics,
            symbols=self.ctx.symbols,
            problems=tuple(problems),
            config=self.config,
            package_bindings=self.ctx.package_bindings,
            only=None if self.only is None else frozenset(docs),
            file_references=file_references,
            region_bodies=self.region_bodies,
            notes=tuple(notes),
            lines=None if self.lines is None else {doc: tuple(self.lines.get(doc, ())) for doc in docs},
            agent_symbols=self.agent_names().symbol_rows(),
        )

    def _sources(self, route_limitations: Sequence[Mapping[str, Any]]) -> doc_generate.Sources:
        return doc_generate.Sources(
            root=self.repo.repo_root,
            files=self.repo,
            import_roots=self._import_roots(),
            backend_configured=self.config.backend_configured,
            routes=self.ctx.routes,
            route_gaps=(*route_limitations, *self.route_diagnostics),
            routes_error=self.routes_error,
            pages=self.ctx.pages,
            pages_available=self.ctx.pages_available,
            pages_kind=self.config.frontend_pages,
            page_problems=self.page_problems,
            page_skipped=self.page_skipped,
        )

    def _generated_body(
        self,
        region: doc_regions.Region,
        route_limitations: Sequence[Mapping[str, Any]],
    ) -> str | doc_regions.Unavailable:
        """What a region of a kind ``doc_generate`` writes should hold: the same for every region
        of that kind and arguments, generated once per report.
        """
        key = (region.kind, region.args)
        if key not in self._bodies:
            if self._generate_sources is None:
                self._generate_sources = self._sources(route_limitations)
            self._bodies[key] = doc_generate.generate(region, self._generate_sources)
        return self._bodies[key]

    def _region_drafts(
        self,
        doc: str,
        facts: DocFacts,
        route_limitations: Sequence[Mapping[str, Any]],
    ) -> list[Draft]:
        """One reference per generated region, ``ok`` or ``stale`` (``not_checked`` for a
        region whose generator is unavailable), and one ``invalid_region`` per marker problem.
        A kind nothing is generated for here is not compared.
        """
        selected = _selects(self.lines, doc)
        out: list[Draft] = []
        for region in facts.regions:
            if not selected(region.begin):
                continue
            if region.kind in doc_generate.KINDS:
                if region.kind == "routes":
                    if not self.wanted.routes:
                        continue
                    self._need("routes", doc, region.begin)
                body = self._generated_body(region, route_limitations)
                self.region_bodies[(doc, region.kind, region.args, region.begin)] = body
                text = " ".join((region.kind, *region.args, "region"))
                if isinstance(body, doc_regions.Unavailable):
                    out.append(
                        Draft(
                            doc,
                            region.begin,
                            "region",
                            text,
                            "html",
                            status="not_checked",
                            detail=f"not generated: {body.reason}",
                            checked=False,
                            unread=body.unread,
                        )
                    )
                    continue
                stale = doc_regions.compare(region, body) == "stale"
                out.append(
                    Draft(
                        doc,
                        region.begin,
                        "region",
                        text,
                        "html",
                        status="stale" if stale else "ok",
                        detail="differs from what stack-intel generates for this repository" if stale else None,
                        fix=self.config.generated.fix if stale else None,
                    )
                )
                continue
            status = doc_regions.state(region, self.config.generated)
            if status is not None:
                entry = generated_record.region_entry(self.config.generated.inputs, region.body)
                key = generated_record.region_key(doc, region.kind)
                status, detail, fix = self._recorded(doc, region.begin, key, entry, status)
                out.append(
                    Draft(
                        doc,
                        region.begin,
                        "region",
                        f"{region.kind} region",
                        "html",
                        status=status,
                        detail=detail,
                        fix=fix,
                    )
                )
        out.extend(
            Draft(
                doc,
                problem.line,
                "region",
                "marker",
                "html",
                status="invalid_region",
                detail=problem.message,
                fix=problem.fix,
            )
            for problem in facts.region_problems
            if selected(problem.line)
        )
        return out

    def _quoted_files(self, doc: str, facts: DocFacts, fence: Fence) -> list[str] | None:
        """For a config or recipe fence (``toml``, ``yaml``, ``json``, ``just``, ``make``, or a dialect
        such as ``mise-toml``), the tracked files it may quote: those its title (``toml [mise.toml]``,
        ``title="x.yml"``), a first-line comment or a code span in the prose just before it names.
        None for any other fence. A tool's manual fills such fences with the reader's own paths, so
        only a line one of these files holds speaks for this repository.
        """
        words = fence.info.split()
        if not words or words[0].lower().rsplit("-", 1)[-1] not in _EXAMPLE_FENCE_LANGUAGES:
            return None
        named = [word.removeprefix("title=") for word in words[1:]]
        if fence.lines and (comment := _FENCE_COMMENT_RE.match(fence.lines[0])) is not None:
            named.append(comment.group(1))
        before = [run.line for run in facts.text_runs if run.line < fence.line]
        before += [span.line for span in facts.code_spans if span.line < fence.line]
        if before:
            last = max(before)
            named += [span.text for span in facts.code_spans if last - _INTRO_LINES <= span.line <= last]
        doc_dir = posixpath.dirname(doc)
        found: list[str] = []
        for written in named:
            name = written.strip("[]\"'`")
            for path in (name, posixpath.join(doc_dir, name)) if name else ():
                rel = normalize_repo_path(path)
                if rel and rel in self.repo.files and rel not in found:
                    found.append(rel)
        return found

    def _quotes(self, files: Sequence[str], line: str) -> bool:
        text = line.strip()
        return any(text in quoted for rel in files if (quoted := self.claimed_text(rel)) is not None)

    def _generated_files(self) -> tuple[Reference, ...]:
        """One reference per generated file that is in the checkout (the agent
        cards): ``ok`` when it holds what is generated, else ``stale``.
        """
        root = self.repo.repo_root
        found: list[Reference] = []
        for rel, expected in self.config.generated.present_files(self.repo.files):
            if self.only is not None and rel not in self.only:
                continue
            try:
                text = doc_regions.file_text(read_regular_file(root / rel, root))
            except OSError:
                continue
            entry = None if text is None else generated_record.digest(self.config.generated.inputs, text)
            status, detail, fix = self._recorded(rel, 1, rel, entry, "ok" if text == expected else "stale")
            found.append(
                Reference(
                    doc=rel,
                    line=1,
                    kind="region",
                    text=rel,
                    context="html",
                    target=None,
                    status=status,
                    detail=detail,
                    checked=True,
                    fix=fix,
                )
            )
        return tuple(found)

    def _recorded(
        self, doc: str, line: int, key: str, entry: str | None, status: doc_regions.RegionState
    ) -> tuple[str, str | None, str | None]:
        """``(status, detail, fix)`` of a generated text whose digest as it stands is ``entry``: a ``stale`` one
        whose record entry is that digest is ``other_release``, and an ``ok`` one without it gets a note.
        """
        if self._record is None:
            self._record = generated_record.read(self.repo.repo_root, self.repo.files)
        recorded = entry is not None and self._record.get(key) == entry
        fix = self.config.generated.fix
        if status == "ok":
            if not recorded:
                self.unrecorded.append(f"{doc}:{line}")
            return "ok", None, None
        if recorded:
            self.notes.append(generated_record.other_release_note(doc, line, fix))
            return "other_release", generated_record.OTHER_RELEASE, fix
        return "stale", "differs from what stack-intel generates for this repository", fix

    @staticmethod
    def _untracked(files: Iterable[str]) -> list[Problem]:
        return [
            limitation(
                UNTRACKED_CODE_FILE,
                stage=STAGE,
                file=rel,
                line=None,
                message=(
                    "git does not track it, so the docs check reads no routes or definitions from it, and a "
                    f"reference only it could satisfy is not checked. Fix: run git add {rel}"
                ),
                fix=f"run git add {rel}",
            )
            for rel in sorted(set(files))
        ]

    def _not_configured(self, scope: Sequence[str]) -> list[Problem]:
        """One limitation per side the config lacks, when some doc in ``scope``
        runs a check that side would feed. None for a config without ``[docs]``,
        which asked for no docs to be checked.
        """
        config = self.config
        if not config.docs_configured:
            return []
        checks = {check for doc in scope for check in config.checks_for(doc)}
        notes: list[tuple[str, str]] = []
        if not config.backend_configured and "routes" in checks:
            notes.append(
                (
                    "backend",
                    "route references are not checked against backend routes",
                )
            )
        if config.frontend_root is None and checks & {"routes", "symbols"}:
            notes.append(
                (
                    "frontend",
                    (
                        "frontend pages and TypeScript definitions are not indexed; "
                        "frontend names still resolve through tracked code"
                    ),
                )
            )
        return [
            limitation(
                "not_configured",
                stage=STAGE,
                file=config.path,
                line=None,
                message=f"no [{side}] table: {what}",
            )
            for side, what in notes
        ]

    def _doc_drafts(self, doc: str, facts: DocFacts, checks: tuple[str, ...], routes: RouteResolver) -> list[Draft]:
        """The references of ``doc``: every link, and what sits on a selected line (every line, unless the
        report is focused). What a reference is judged by beyond its own line is read from the whole
        doc whatever is selected: what the doc created before a command, which lines of a fence run
        where the reader is, the host a section shows requests to.
        """
        selected = _selects(self.lines, doc)
        out: list[Draft] = []
        if "links" in checks:
            out.extend(self.links.link(doc, link) for link in facts.links)
        if "paths" in checks:
            with self.index.command_readings(doc) as read_command:
                for span in facts.code_spans:
                    if not selected(span.line):
                        continue
                    form: PathForm = "command" if any(ch.isspace() for ch in span.text.strip()) else "span"
                    out.extend(
                        self.paths.paths(
                            doc,
                            span.text,
                            form,
                            span.line,
                            span.context,
                            span,
                            payload=lambda text=span.text: json_payloads([text], unquoted=True)[0],
                            read_command=read_command,
                        )
                    )
                for fence in facts.fences:
                    commands = (
                        self.paths.command_lines(fence.lines)
                        if is_shell_fence(fence.info)
                        else [False] * len(fence.lines)
                    )
                    quoted = self._quoted_files(doc, facts, fence)
                    payloads = lru_cache(maxsize=None)(
                        partial(json_payloads, fence.lines, unquoted=is_shell_fence(fence.info))
                    )
                    for offset, text in enumerate(fence.lines):
                        line = fence.content_line + offset
                        if selected(line):
                            held = quoted is not None and self._quotes(quoted, text)
                            if held:
                                self._quoted_lines.add((doc, line))
                            doubt = _EXAMPLE_FENCE if quoted is not None and not held else None
                            out.extend(
                                self.paths.paths(
                                    doc,
                                    text,
                                    "fence",
                                    line,
                                    "fence",
                                    command=commands[offset],
                                    doubt=doubt,
                                    payload=lambda offset=offset, payloads=payloads: payloads()[offset],
                                    read_command=read_command,
                                )
                            )
            self.paths.spread_removals(out)
        named: dict[int, Draft] = {}
        if "symbols" in checks:
            for index, span in enumerate(facts.code_spans):
                if selected(span.line) and self.forms.mention(span.text) is None:
                    found_name = self.symbols.agent_name(doc, span.text, span.line, span.context, span.lead, span.trail)
                    if found_name is not None:
                        named[index] = found_name
        slash_spans = {(draft.line, draft.text) for draft in named.values() if draft.text.startswith("/")}
        if "routes" in checks and self.wanted.routes:
            for mention, line, context, bare in _route_mentions(facts):
                if not selected(line) or (bare and (line, mention.text) in slash_spans):
                    continue
                self._need("routes", doc, line)
                out.append(
                    routes.route(doc, mention, line, context, bare=bare, external_host=facts.external_host_at(line))
                )
        if "symbols" in checks and self.wanted.symbols:
            for index, span in enumerate(facts.code_spans):
                if not selected(span.line):
                    continue
                mention = self.forms.mention(span.text)
                if (
                    mention is not None
                    and mention.go_import
                    and (
                        (doc, span.line, mention.text.removesuffix("()")) in self.paths.kept
                        or (
                            "paths" not in checks
                            and self.paths.names_existing_path(doc, span.text, span.line, span.context)
                        )
                    )
                ):
                    continue
                if mention is not None:
                    self._need("symbols", doc, span.line)
                    out.append(
                        self.symbols.symbol(doc, mention, span.line, span.context, span.lead, span.trail, span=span)
                    )
                elif index in named:
                    out.append(named[index])
        if "paths" in checks and "symbols" in checks and self.wanted.symbols:
            for claim in facts.file_claims:
                if not selected(claim.line):
                    continue
                if claim.form in STRONG_FORMS:
                    self._need("symbols", doc, claim.line)
                out.append(self.claims.claim(doc, claim, facts.external_host_at(claim.line)))
        if "commands" in checks:
            found = self.index.command_mentions(
                doc,
                facts,
                partial(self.local_programs.runners, directory=posixpath.dirname(doc)),
                prose=not self.prose_commands,
            )
            examples = _Examples(
                doc, facts, self.repo, self.once_had, partial(self._quoted_files, doc, facts), self._quotes
            )
            spare = _Spare(_CARRY_CHECKS_PER_LINE * (facts.line_count + len(found)))
            for mention, line, context in found:
                if not selected(line):
                    # What a line's verdict may spend depends on the lines before it, so a focused report
                    # spends what the whole one does.
                    if mention.carried:
                        self._spend(doc, mention, line, context, spare)
                    continue
                draft = self._command(doc, mention, line, context, spare)
                if draft is not None and draft.status == "missing":
                    examples.settle(draft, mention, line)
                if draft is not None:
                    out.append(draft)
        return out

    def _spend(self, doc: str, mention: CommandMention, line: int, context: str, spare: _Spare) -> None:
        """Spend of ``spare`` what ``_command`` spends on this mention, without resolving it from the
        directories it was carried to.
        """
        draft = self.commands.command(doc, mention, line, context)
        if draft is not None and draft.status == "missing" and len(mention.carried) <= spare.left:
            spare.left -= len(mention.carried)

    def _command(self, doc: str, mention: CommandMention, line: int, context: str, spare: _Spare) -> Draft | None:
        """A command's verdict; a failure stays one only when the command also fails from every
        directory an earlier fence may have left the reader in (``CommandMention.carried``).
        ``spare``: how many of those directories the doc may still check a failure from, which this
        spends.
        """
        draft = self.commands.command(doc, mention, line, context)
        if draft is None or draft.status != "missing" or not mention.carried:
            return draft
        lead = "an earlier fence of the doc may leave the reader"
        if len(mention.carried) > spare.left:
            detail = f"{lead} in more directories than the check resolves its commands from"
            return draft.set("not_checked", detail, checked=False)
        spare.left -= len(mention.carried)
        carried = mention.carried_directories()
        doc_dir = posixpath.dirname(doc)
        for place in carried:
            if place == UNKNOWN_DIR:
                detail = f"{lead} in a directory the check cannot follow"
                return draft.set("not_checked", detail, checked=False)
            if not any(d in self.repo.dirs for d in (place, posixpath.normpath(posixpath.join(doc_dir, place)))):
                return draft.set("not_checked", f"{lead} in {place}, which holds no tracked file", checked=False)
        for place in carried:
            there = self.commands.command(doc, replace(mention, directory=place, carried=()), line, context)
            if there is not None and there.status != "missing":
                detail = f"; from there: {there.detail}" if there.detail else ""
                return draft.set("not_checked", f"{lead} in {place}{detail}", checked=False)
        return draft

    def _json_drafts(self, doc: str, checks: tuple[str, ...]) -> list[Draft]:
        """The references of an agent JSON file (it is a doc of the report only
        when it has some): the scripts it launches
        through a project-directory variable (``paths``), and for
        ``.claude/settings.json`` the commands it allows (``commands``).
        """
        try:
            text = read_regular_text(
                self.repo.repo_root / doc, self.repo.repo_root, encoding="utf-8-sig", errors="replace"
            )
        except OSError:
            return []
        selected = _selects(self.lines, doc)
        out: list[Draft] = []
        if "paths" in checks:
            for line, token, unproven in agent_json.project_paths(doc, text):
                if not selected(line):
                    continue
                draft = self.paths.project_path(doc, token, line)
                if draft is None:
                    continue
                if unproven is not None and draft.status in BROKEN_STATUSES:
                    draft.pending = ()
                    draft.set("not_checked", unproven, checked=False)
                out.append(draft)
        if "commands" in checks:
            for line, allowed in agent_json.allowed_commands(doc, text):
                if not selected(line):
                    continue
                command, prefix = agent_json.split_allowed(allowed)
                mentions = command_mentions(command)
                if len(mentions) != 1 or mentions[0].text != command:
                    continue
                draft = self.commands.command(doc, mentions[0], line, "allow")
                if draft is not None:
                    out.append(self._allowed(draft, mentions[0], prefix=prefix))
        return out

    def _unproven_in_skill(self, doc: str, drafts: Sequence[Draft]) -> None:
        """A skill may describe another project: of its references only a link into the
        skill's own directory and a mapped home path this repository has or had can fail.
        """
        skill = self.config.skill_dir(doc) or ""
        for draft in drafts:
            if draft.status not in BROKEN_STATUSES or draft.kind == "region" or self.paths.mapped_here(draft):
                continue
            if draft.kind == "link" and draft.target is not None and is_under(draft.target, skill):
                continue
            draft.pending = ()
            draft.set("not_checked", "a skill may describe another project", checked=False)

    def _allowed(self, draft: Draft, mention: CommandMention, *, prefix: bool) -> Draft:
        """A prefix rule may allow longer names (``make lint:*`` and ``lint-all``), so a miss that
        starts a defined name is not proven. A namespaced name counts: ``task db:*`` allows
        ``db:migrate``.
        """
        unfound = draft.status == "missing" or (draft.status == "unresolved" and mention.runner in ("just", "task"))
        if unfound and prefix:
            names, _ = self.commands.definitions(draft.doc, mention)
            longer = next((name for name in sorted(names) if name.startswith(mention.name)), None)
            if longer is not None:
                return draft.set("not_checked", f"the allowed prefix may match {longer!r}", checked=False)
        return draft

    def _declared_roots(self) -> frozenset[str]:
        """The roots the route-checked docs declare with an un-gated
        ``METHOD /path``, read before any bare ``/path`` is judged so the
        verdict does not depend on the order the docs are walked in. Every
        scope doc counts, also for a scoped report, whose verdicts must be the
        full report's; one that names no route itself needs none of them, nor one without route references.
        """
        if not self.wanted.routes:
            return frozenset()
        if self.only is not None and not any(
            (reads := self._reads(doc)) is not None and reads.route_mentions() for doc in self.checked
        ):
            return frozenset()
        roots: set[str] = set()
        for doc in self.scope:
            facts = self.facts(doc)
            if facts is None or "routes" not in self.config.checks_for(doc):
                continue
            for mention, _, _, bare in _route_mentions(facts):
                root = RouteResolver.declared_root(mention, bare=bare, prefixes=self.config.route_prefixes)
                if root is not None:
                    roots.add(root)
        return frozenset(roots)

    def _reader_paths(self, drafts: Sequence[Draft]) -> None:
        """``not_checked`` for a ``missing`` path this repository never had that is one of the reader's
        project: the doc titles one of its blocks with it (the example's own file), or, when it has two
        segments or more, a code file spells it as a whole path (a place the program reads or writes).
        A line the doc quotes from a tracked file names this repository's paths.
        """
        spelled: list[tuple[Draft, str]] = []
        for draft in drafts:
            if draft.kind != "path" or draft.status != "missing" or (draft.doc, draft.line) in self._quoted_lines:
                continue
            written = self.paths.never_here(draft)
            if written is None:
                continue
            if written in self._block_titles(draft.doc):
                draft.set("not_checked", _TITLED_EXAMPLE, checked=False)
            elif "/" in written and not self._docs_path(draft, written):
                spelled.append((draft, written))
        if not spelled:
            return
        named = self._code_naming(sorted({written for _, written in spelled}))
        for draft, written in spelled:
            if (rel := named.get(written)) is not None:
                draft.set("not_checked", _CODE_NAMES.format(rel), checked=False)

    def _docs_path(self, draft: Draft, written: str) -> bool:
        """A literal path the docs scope covers: code that points at a doc never written is stale too. A
        glob names no one doc.
        """
        return any(
            path and not has_glob(path) and matches_any(path, self.config.scope) for path in (written, draft.target)
        )

    def _block_titles(self, doc: str) -> frozenset[str]:
        facts = self.facts(doc)
        titles = (fence_title(fence.info) for fence in facts.fences) if facts is not None else ()
        return frozenset(_unrooted(title) for title in titles if title is not None)

    def _code_naming(self, paths: Sequence[str]) -> dict[str, str]:
        """For each of ``paths``, the first code file in sorted order (``code_files``) that spells it whole
        (``spells_path``), comments included. One ``git grep`` finds the files that hold any of them.
        """
        holding = git_history.files_holding(self.repo.repo_root, None, paths)
        if holding is None:
            return {}
        code = (
            (rel, text)
            for rel in sorted(holding)
            if rel in self.repo.tracked and is_code_file(rel) and not self.config.is_config_file(rel)
            if not is_test_file(rel)
            if (text := self.claimed_text(rel)) is not None
        )
        return first_spellings(code, paths)

    def _settle_pending(self, drafts: Sequence[Draft]) -> None:
        pending = [d for d in drafts if d.pending]
        asked = {path for d in pending for p in d.pending for path in (p, p + "/")}
        ignored = self.repo.ignored(asked) if asked else frozenset()
        for draft in pending:
            if any(p in ignored or p + "/" in ignored for p in draft.pending):
                draft.set("local_only", "ignored by git, so it exists only locally")
            draft.pending = ()

    def _inbound(self, scope: Sequence[str]) -> dict[str, tuple[tuple[str, int], ...]]:
        inbound: dict[str, list[tuple[str, int]]] = {}
        for doc in scope:
            facts = self.facts(doc)
            if facts is None:
                continue
            for link in facts.links:
                target = self.links.markdown_target(doc, link)
                if target is not None and target != doc:
                    inbound.setdefault(target, []).append((doc, link.line))
        return {target: tuple(sorted(set(rows))) for target, rows in sorted(inbound.items())}

    def _reachable(self) -> set[str]:
        reachability = self.config.reachability
        if reachability is None or reachability.root not in self.repo.files:
            return set()
        root = reachability.root
        reached = {root}
        queue = deque([root])
        while queue:
            doc = queue.popleft()
            facts = self.facts(doc)
            if facts is None:
                continue
            for link in facts.links:
                target = self.links.markdown_target(doc, link)
                if target is not None and target not in reached:
                    reached.add(target)
                    queue.append(target)
        return reached

    def _apply_ignores(self, drafts: Mapping[str, list[Draft]]) -> list[ConfigFinding]:
        """Mark failing references an entry names as ``ignored``. An entry is
        used when it names a failing reference, or one that could not be
        checked here (a link or path into a submodule that is not checked
        out), so a local run without submodules does not call a CI-needed
        entry unused.
        """
        findings: list[ConfigFinding] = []
        for index, entry in enumerate(self.config.ignore):
            # Whether an entry for a doc this report did not resolve is used is not known here.
            if self.only is not None and entry.file not in drafts:
                continue
            used = False
            for draft in drafts.get(entry.file, ()):
                used = _ignore(entry, draft) or used
            # Nor is it known of a doc a focused report resolved in part, or of a kind of reference one left out.
            if (
                not used
                and self.lines is None
                and (self.wanted.routes or entry.kind != "route")
                and (self.wanted.symbols or entry.kind not in ("symbol", "file_claim"))
            ):
                findings.append(
                    ConfigFinding(
                        file=self.config.path,
                        line=self.config.ignore_line(index),
                        kind="ignore",
                        text=entry.text,
                        message=unused_ignore_message(entry),
                        fix=f"delete the [[docs.ignore]] entry #{index + 1}",
                    )
                )
        return findings


def unused_ignore_message(entry: DocIgnore) -> str:
    """What the finding of an entry that suppresses nothing says; it names the entry wherever its config lies."""
    return f"unused ignore entry: {entry.kind} {entry.text!r} in {entry.file} (no failing reference matches it)"


def build_report(
    repo: RepoFiles,
    routes: Iterable[Mapping[str, Any]],
    unmounted_routes: Iterable[Mapping[str, Any]],
    route_limitations: Iterable[Mapping[str, Any]],
    symbols: Iterable[Any],
    *,
    frontend_available: bool,
    config: DocRefsConfig,
    extra_problems: Sequence[Problem] = (),
    pages: PageProvider | None = None,
) -> DocReport:
    """One report with a throwaway cache (tests and one-shot callers)."""
    return DocIndex(repo.repo_root).report(
        repo,
        routes,
        unmounted_routes,
        route_limitations,
        symbols,
        frontend_available=frontend_available,
        config=config,
        extra_problems=extra_problems,
        pages=pages,
    )


# What other modules take from here: `doc-impact` judges drawn paths with `failing_paths` and reads imports from `import_roots`, the runtime builds reports with
# `DocIndex`, takes its settings from `DocRefsConfig.from_config` and drops
# problems of untracked files with `untracked_path` (defined with the
# resolvers, which filter routes and symbols by it); tests and one-shot
# callers use `build_report` and the result types.
__all__ = [
    "DocIndex",
    "DocRefsConfig",
    "DocReport",
    "Finding",
    "Reference",
    "build_report",
    "failing_paths",
    "import_roots",
    "reference_message",
    "untracked_path",
]
