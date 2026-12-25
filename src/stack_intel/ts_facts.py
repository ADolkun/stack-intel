"""Per-file TypeScript facts (JSX elements and declarations) with a per-file cache.

``FactsCache.facts_for`` returns the helper's ``facts`` mode output for a set of
files. Unchanged files come from the cache; every miss goes to one helper run.
A file is unchanged when its ``(mtime_ns, size, ino, ctime_ns)`` stamp matches
(ctime because a rewrite cannot set it back the way it can mtime), and, when
the stamp was "racy" at caching time (changed within two seconds of the
snapshot, git's racy-clean rule), its content hash matches too. The whole cache
is dropped when ``FACTS_SCHEMA`` or the toolchain stamp (node, TypeScript, the
helper's own code) changes. A failed helper run caches nothing.

With a fact store, a file's facts are also kept between processes, by the
SHA-256 of its bytes (``FactsCache._stored`` and ``_store`` say when). Facts read
back from the store are kept in memory by stamp only when the stamp was not racy
at a clock read taken before the bytes were digested; a racy file is read from
the store again on every call. The docs check reads only the declarations, as symbol rows straight from those stored
facts (``FactsCache.decl_rows_for``).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from stack_intel import ts_bridge
from stack_intel.code_paths import FileStamp, SourceFile, cache_key, content_digest, is_racy
from stack_intel.fact_store import NO_STORE, Fact, FactStore
from stack_intel.problems import Problem, diagnostic
from stack_intel.result_types import FACTS_SCHEMA
from stack_intel.ts_bridge import HelperError, Toolchain, ToolchainUnavailable

if TYPE_CHECKING:
    from stack_intel.symbol_row import SymbolRow

    # The fact store writes a bare ``dict`` as JSON values and has no form for a typed one.
    JsonDict = Mapping[str, object]
else:
    JsonDict = dict

__all__ = [
    "FACTS_SCHEMA",
    "FactsCache",
    "FileFacts",
    "HelperError",
    "JsxElement",
    "ToolchainUnavailable",
    "TsDecl",
    "facts_problems",
]

SNIPPET_MAX = 500
SIGNATURE_MAX = 300
# Reading a file for its racy-entry hash: missing, permissions, or a directory.
_HASH_ERRORS: tuple[type[Exception], ...] = (OSError,)
# A malformed helper entry: a missing key or a value of the wrong type.
_ENTRY_ERRORS: tuple[type[Exception], ...] = (KeyError, TypeError, ValueError)


@dataclass(frozen=True)
class JsxElement:
    tag: str
    line: int
    column: int
    kind: Literal["open", "self_close"]
    parent: str | None
    snippet: str
    # Only for a tag listed in ``FactsCache(attribute_tags=...)``: its
    # string-literal attributes by name, the names of its other attributes (``...`` for a
    # spread), and the (line, column) of the nearest enclosing element with the same tag
    # (None at the top).
    attributes: dict[str, str] = field(default_factory=dict)
    dynamic: tuple[str, ...] = ()
    ancestor: tuple[int, int] | None = None


@dataclass(frozen=True)
class TsDecl:
    name: str
    kind: str
    line: int
    end_line: int
    column: int
    scope: str
    container: str | None
    exported: bool
    signature: str


@dataclass(frozen=True)
class FileFacts:
    rel: str
    # decode_failed: bytes that are not UTF-8 were read as U+FFFD; the facts
    # come from that text.
    status: Literal["ok", "read_failed", "decode_failed", "parse_failed", "extract_failed"]
    error: str | None
    syntax_errors: int
    first_syntax_error: JsonDict | None
    elements: tuple[JsxElement, ...]
    decls: tuple[TsDecl, ...]


@dataclass
class _Entry:
    stamp: Any  # code_paths.FileStamp
    racy: bool
    content_hash: str | None
    facts: FileFacts


def _file_facts(rel: str, entry: Mapping[str, Any]) -> FileFacts:
    elements = tuple(
        JsxElement(
            tag=str(e["tag"]),
            line=int(e["line"]),
            column=int(e["column"]),
            kind=e["kind"],
            parent=None if e["parent"] is None else str(e["parent"]),
            snippet=str(e["snippet"]),
            attributes={str(k): str(v) for k, v in e.get("attributes", {}).items()},
            dynamic=tuple(str(name) for name in e.get("dynamic", ())),
            ancestor=None if e.get("ancestor") is None else (int(e["ancestor"]["line"]), int(e["ancestor"]["column"])),
        )
        for e in entry["elements"]
    )
    decls = tuple(
        TsDecl(
            name=str(d["name"]),
            kind=str(d["kind"]),
            line=int(d["line"]),
            end_line=int(d["end_line"]),
            column=int(d["column"]),
            scope=str(d["scope"]),
            container=None if d["container"] is None else str(d["container"]),
            exported=bool(d["exported"]),
            signature=str(d["signature"]),
        )
        for d in entry["decls"]
    )
    first = entry["first_syntax_error"]
    return FileFacts(
        rel=rel,
        status=entry["status"],
        error=None if entry["error"] is None else str(entry["error"]),
        syntax_errors=int(entry["syntax_errors"]),
        first_syntax_error=dict(first) if first is not None else None,
        elements=elements,
        decls=decls,
    )


def facts_problems(facts: FileFacts, *, stage: str) -> list[Problem]:
    """Diagnostics for one file's facts: unreadable, undecodable, not
    extractable, or syntax errors.

    Syntax errors and undecodable bytes do not drop the file: its facts come
    from TypeScript's recovered tree or from the text with U+FFFD in place of
    the bad bytes, and the diagnostic says so.
    """
    rel = facts.rel
    out: list[Problem] = []
    if facts.status == "decode_failed":
        out.append(
            diagnostic(
                "decode_failed",
                stage=stage,
                step="decode file",
                file=rel,
                message=f"{rel}: could not decode file as UTF-8 ({facts.error}); facts come from the replaced text",
            )
        )
    if facts.status == "read_failed":
        return [
            diagnostic(
                "read_failed",
                stage=stage,
                step="read file",
                file=rel,
                message=f"{rel}: could not read file ({facts.error})",
            )
        ]
    if facts.status == "parse_failed":
        return [
            diagnostic(
                "parse_failed",
                stage=stage,
                step="parse file",
                file=rel,
                message=f"{rel}: could not parse file ({facts.error})",
            )
        ]
    if facts.status == "extract_failed":
        return [
            diagnostic(
                "analysis_failed",
                stage=stage,
                step="extract facts",
                file=rel,
                message=f"{rel}: could not extract JSX and declarations ({facts.error})",
            )
        ]
    if facts.syntax_errors <= 0:
        return out
    first = facts.first_syntax_error or {}
    count = facts.syntax_errors
    where = (
        f"; first at line {first.get('line')}, column {first.get('column')}: {first.get('message')}" if first else ""
    )
    return [
        *out,
        diagnostic(
            "typescript_syntax_error",
            stage=stage,
            step="parse file",
            file=rel,
            line=cast("int", first.get("line")) if isinstance(first.get("line"), int) else None,
            message=(
                f"TypeScript reported {count} syntax error{'' if count == 1 else 's'} in {rel}{where}; "
                "results come from TypeScript's recovered tree"
            ),
        ),
    ]


class FactsCache:
    """Per-file cache of the helper's ``facts`` output, keyed by normalized path.

    ``toolchain`` is called on every ``facts_for``; the runtime passes its own
    cached probe. ``clock`` and ``run_helper`` are injectable so tests control
    racy timing and count helper runs without patching globals.

    ``attribute_tags`` names the JSX tags whose elements also carry their
    string attributes and nearest same-tag ancestor (``JsxElement.attributes``,
    ``JsxElement.ancestor``). It is part of what the cache holds, so a cache
    serves one set of tags.
    """

    def __init__(
        self,
        repo_root: Path,
        toolchain: Callable[[], Toolchain],
        *,
        clock: Callable[[], int] = time.time_ns,
        run_helper: Callable[..., dict[str, Any]] = ts_bridge.run_helper,
        snippet_max: int = SNIPPET_MAX,
        signature_max: int = SIGNATURE_MAX,
        attribute_tags: Sequence[str] = (),
        store: FactStore | None = None,
    ) -> None:
        """``store``: where facts are kept between processes (default: nowhere)."""
        self.repo_root = repo_root
        self._store = store if store is not None else NO_STORE
        self._attribute_tags = sorted(set(attribute_tags))
        self._toolchain = toolchain
        self._clock = clock
        self._run_helper = run_helper
        self._snippet_max = snippet_max
        self._signature_max = signature_max
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
        # ``decl_rows_for``'s symbol rows by normalized path, with the stamp of the file they were read for.
        self._rows: dict[str, tuple[FileStamp, list[SymbolRow]]] = {}
        self._stamp: tuple[int, tuple[str, ...]] | None = None
        self._hits = 0
        self._misses = 0
        self._helper_runs = 0
        self._last_helper_ms: float | None = None

    def toolchain(self) -> Toolchain:
        """The current toolchain; raises ``ToolchainUnavailable`` when it is not usable."""
        toolchain = self._toolchain()
        if not toolchain.available:
            raise ToolchainUnavailable(ts_bridge.incomplete_toolchain_problem(toolchain))
        return toolchain

    def facts_for(
        self,
        files: Sequence[SourceFile],
        *,
        root: Path | None = None,
        suffixes: tuple[str, ...] | None = None,
        walked: Sequence[SourceFile] | None = None,
    ) -> dict[str, FileFacts]:
        """Facts for every file, keyed by ``SourceFile.rel``.

        ``walked`` is everything the walk returned (default ``files``), so a
        caller may fetch a subset without dropping the rest. When ``root`` and
        ``suffixes`` describe that walk, cached entries under ``root`` with those
        suffixes that the walk no longer returned (deleted files) are evicted.
        Raises ``ToolchainUnavailable`` or ``HelperError``.
        """
        with self._lock:
            toolchain = self.toolchain()
            self._follow(toolchain)
            result: dict[str, FileFacts] = {}
            misses: list[SourceFile] = []
            for source in files:
                facts = self._cached(source)
                if facts is None:
                    misses.append(source)
                else:
                    result[source.rel] = facts
            self._hits += len(files) - len(misses)
            self._misses += len(misses)
            if misses:
                result.update(self._fetch(toolchain, misses))
            if root is not None and suffixes is not None:
                self._evict(root, suffixes, files if walked is None else walked)
            return result

    def decl_rows_for(
        self, files: Sequence[SourceFile], *, root: Path, suffixes: tuple[str, ...]
    ) -> dict[str, FileFacts | list[SymbolRow]]:
        """``facts_for`` over a whole walk (``root``, ``suffixes``), except that a file whose stored
        facts read back plainly (``doc_universe.typescript_rows``) is its declarations' symbol rows.

        Those come only from the row stored under the digest of the bytes read here. They are kept
        in memory by stamp, but never for a racy file, which can change again without changing its
        stamp: its rows are read again on every call.
        """
        with self._lock:
            toolchain = self.toolchain()
            self._follow(toolchain)
            reader = self._reader(toolchain)
            result: dict[str, FileFacts | list[SymbolRow]] = {}
            rest: list[SourceFile] = []
            for source in files:
                found = self._cached(source)
                if found is None:
                    found = self._held_rows(source)
                if found is None and reader is not None:
                    found = self._plain_rows(reader, source)
                if found is None:
                    rest.append(source)
                else:
                    result[source.rel] = found
            self._hits += len(files) - len(rest)
            if rest:
                result.update(self.facts_for(rest))
            self._evict(root, suffixes, files)
            return result

    def _held_rows(self, source: SourceFile) -> list[SymbolRow] | None:
        key = cache_key(source.path)
        held = self._rows.get(key)
        if held is None:
            return None
        if held[0] != source.stamp:
            del self._rows[key]
            return None
        return held[1]

    def _plain_rows(self, reader: str, source: SourceFile) -> list[SymbolRow] | None:
        racy = is_racy(source.stamp, self._clock())
        try:
            digest = content_digest(source.path)
        except _HASH_ERRORS:
            return None
        data = self._store.get(_fact(reader, source).extractor, digest)
        if data is None:
            return None
        from stack_intel import doc_universe

        rows = doc_universe.typescript_rows(data, source.rel)
        if rows is not None and not racy:
            self._rows[cache_key(source.path)] = (source.stamp, rows)
        return rows

    def held(self, files: Sequence[SourceFile]) -> dict[str, FileFacts]:
        """The facts this cache or the store already has for ``files``, keyed by ``SourceFile.rel``;
        a file without them is left out. Starts no helper and waits for none: while another thread
        fetches, nothing is held. Raises ``ToolchainUnavailable``.
        """
        if not self._lock.acquire(blocking=False):
            return {}
        try:
            toolchain = self.toolchain()
            if (FACTS_SCHEMA, toolchain.stamp()) != self._stamp:
                return self._kept(toolchain, list(files))
            found = {source.rel: facts for source in files if (facts := self._cached(source)) is not None}
            return {**found, **self._kept(toolchain, [source for source in files if source.rel not in found])}
        finally:
            self._lock.release()

    def keeps(self) -> bool:
        """Whether facts outlive this process, so that another command can read them ahead."""
        return self._reader(self.toolchain()) is not None

    def _kept(self, toolchain: Toolchain, files: list[SourceFile]) -> dict[str, FileFacts]:
        reader = self._reader(toolchain)
        return self._stored(reader, files, self._digests(files)) if reader is not None and files else {}

    def _follow(self, toolchain: Toolchain) -> None:
        """Drops what this cache holds when the facts schema or the toolchain changed."""
        stamp = (FACTS_SCHEMA, toolchain.stamp())
        if stamp != self._stamp:
            self._entries.clear()
            self._rows.clear()
            self._stamp = stamp

    def _cached(self, source: SourceFile) -> FileFacts | None:
        key = cache_key(source.path)
        entry = self._entries.get(key)
        if entry is None or entry.stamp != source.stamp:
            return None
        if entry.racy:
            try:
                if content_digest(source.path) != entry.content_hash:
                    return None
            except _HASH_ERRORS:
                return None
            # Same bytes, and once the stamp is old enough a later edit must
            # change it, so stat alone decides from now on.
            if not is_racy(source.stamp, self._clock()):
                entry.racy = False
                entry.content_hash = None
        facts = entry.facts
        return facts if facts.rel == source.rel else replace(facts, rel=source.rel)

    def _fetch(self, toolchain: Toolchain, misses: list[SourceFile]) -> dict[str, FileFacts]:
        reader = self._reader(toolchain)
        digests: dict[str, str] = {}
        stored: dict[str, FileFacts] = {}
        if reader is not None:
            # Read before the digests: a stamp that is not racy at this time changes on any later
            # write, so the bytes digested afterwards are the bytes the stamp describes.
            before = self._clock()
            digests = self._digests(misses)
            stored = self._stored(reader, misses, digests)
            for source in misses:
                facts = stored.get(source.rel)
                if facts is not None and not is_racy(source.stamp, before):
                    self._entries[cache_key(source.path)] = _Entry(
                        source.stamp, racy=False, content_hash=None, facts=facts
                    )
        misses = [source for source in misses if source.rel not in stored]
        if not misses:
            return stored
        # The snapshot time precedes the helper's reads, so a file edited during
        # the run is racy relative to it and gets hash-checked next time.
        # Racy files are hashed here, before the helper reads them, rather than
        # by the helper: any later edit can then only mismatch the stored hash
        # and force a re-read, and the facts protocol stays as it is.
        before = self._clock()
        racy_hashes = self._racy_hashes(misses, before)
        started = time.perf_counter()
        response = self._run_helper(
            toolchain,
            "facts",
            {
                "files": [str(source.path) for source in misses],
                "snippet_max": self._snippet_max,
                "signature_max": self._signature_max,
                "attribute_tags": self._attribute_tags,
            },
            timeout_s=ts_bridge.FACTS_TIMEOUT_S,
        )
        self._helper_runs += 1
        self._last_helper_ms = round((time.perf_counter() - started) * 1000, 1)
        parsed = _parse_response(response, misses)
        for source in misses:
            facts = parsed[source.rel]
            racy = source.rel in racy_hashes
            content_hash = racy_hashes.get(source.rel)
            # A read failure can clear without changing the stamp (permissions),
            # and a racy file whose hash could not be taken cannot be validated.
            if facts.status == "read_failed" or (racy and content_hash is None):
                continue
            self._entries[cache_key(source.path)] = _Entry(source.stamp, racy, content_hash, facts)
            if reader is not None and not racy and source.rel in digests:
                self._store_facts(reader, source, digests[source.rel], facts)
        return {**stored, **parsed}

    def _reader(self, toolchain: Toolchain) -> str | None:
        """What read the facts, as the fact store names it: this cache's
        options and ``toolchain``'s runtime, TypeScript and helper code. None
        when facts are not kept: without a store, and for a TypeScript that
        is not the helper's own pinned install, since only that one is
        identified by its version, and for a compiler file that has no stamp.
        """
        if self._store is NO_STORE or toolchain.typescript_source != "helper":
            return None
        if not toolchain.typescript_version or toolchain.typescript_version != toolchain.lockfile_typescript_version:
            return None
        if toolchain.compiler_stamp is None:
            return None
        options = f"snippet={self._snippet_max} signature={self._signature_max} tags={','.join(self._attribute_tags)}"
        tools = (
            f"runtime={toolchain.runtime_kind}-{toolchain.runtime_version} "
            f"typescript={toolchain.typescript_version} helper={ts_bridge.helper_digest()} "
            # The version names a release, the stamps the files that run: a patched or
            # reinstalled compiler or runtime of the same version starts from nothing.
            f"compiler=[{toolchain.compiler_stamp}] binary=[{toolchain.runtime_stamp}]"
        )
        return f"ts_facts.file_facts schema={FACTS_SCHEMA} {options} {tools}"

    @staticmethod
    def _digests(misses: list[SourceFile]) -> dict[str, str]:
        """The content digest of each file that can be read, taken before the helper reads it."""
        out: dict[str, str] = {}
        for source in misses:
            try:
                out[source.rel] = content_digest(source.path)
            except _HASH_ERRORS:
                continue
        return out

    def _stored(self, reader: str, misses: list[SourceFile], digests: Mapping[str, str]) -> dict[str, FileFacts]:
        """The misses whose facts the store holds."""
        found: dict[str, FileFacts] = {}
        for source in misses:
            digest = digests.get(source.rel)
            if digest is None:
                continue
            facts = _fact(reader, source).load(self._store, digest)
            if facts is not None and facts.status == "ok":
                found[source.rel] = replace(facts, rel=source.rel)
        return found

    def _store_facts(self, reader: str, source: SourceFile, digest: str, facts: FileFacts) -> None:
        """Keeps ``facts`` under ``digest`` when the helper provably read the
        bytes that digest was taken from: the file was not racy before the
        run, so any write since has changed its stamp, and its stamp now is
        still the one it had. Only complete facts are kept.
        """
        if facts.status != "ok":
            return
        try:
            unchanged = FileStamp.from_stat(source.path.stat()) == source.stamp
        except OSError:
            return
        if unchanged:
            _fact(reader, source).save(self._store, digest, replace(facts, rel=""))

    @staticmethod
    def _racy_hashes(misses: list[SourceFile], now: int) -> dict[str, str | None]:
        """The content digest of each file too recent to trust by stamp, None when unreadable."""
        out: dict[str, str | None] = {}
        for source in misses:
            if is_racy(source.stamp, now):
                try:
                    out[source.rel] = content_digest(source.path)
                except _HASH_ERRORS:
                    out[source.rel] = None
        return out

    def _evict(self, root: Path, suffixes: tuple[str, ...], seen: Iterable[SourceFile]) -> None:
        prefix = cache_key(root).rstrip("/\\")
        keep = {cache_key(source.path) for source in seen}
        lowered = tuple(cache_key(suffix) for suffix in suffixes)
        for held in (self._entries, self._rows):
            for key in list(held):
                under = key.startswith((prefix + "/", prefix + "\\"))
                if under and key.endswith(lowered) and key not in keep:
                    del held[key]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._rows.clear()
            self._stamp = None

    def stats(self) -> dict[str, int | float | None]:
        with self._lock:
            return {
                "entries": len(self._entries.keys() | self._rows.keys()),
                "hits": self._hits,
                "misses": self._misses,
                "helper_runs": self._helper_runs,
                "last_helper_ms": self._last_helper_ms,
            }


def _name_kind(name: str) -> str:
    """The part of a file's name that decides how the helper reads its bytes:
    the extension picks the script kind (``common.cjs`` ``scriptKindFor``), and
    a declaration file (``a.d.ts``, ``a.d.mts``, ``a.d.json.ts``) is parsed as
    one, where a function without a body is a definition. TypeScript and the
    helper (``tsapi.cjs`` ``DECLARATION_FILE_RE``) each have their own rule for
    which names those are, so this is everything from the first ``.d.`` on,
    which both rules read, and the extension alone for a name without one.
    """
    start = name.lower().find(".d.")
    return name[start:] if start >= 0 else Path(name).suffix


def _fact(reader: str, source: SourceFile) -> Fact[FileFacts]:
    """The helper parses a file by its name's kind, so each kind has its own rows."""
    return Fact(f"{reader} name={_name_kind(source.path.name)}", FileFacts)


def _parse_response(response: dict[str, Any], misses: list[SourceFile]) -> dict[str, FileFacts]:
    """The facts of each requested file, checked against the facts protocol."""
    if response.get("facts_schema") != FACTS_SCHEMA:
        raise HelperError(
            "facts",
            "protocol",
            f"response has facts_schema {response.get('facts_schema')!r}, expected {FACTS_SCHEMA}",
        )
    entries = response.get("files")
    if not isinstance(entries, list):
        raise HelperError("facts", "decode output", "response has no 'files' list")
    by_path = {entry.get("path"): entry for entry in entries if isinstance(entry, dict)}
    parsed: dict[str, FileFacts] = {}
    for source in misses:
        entry = by_path.get(str(source.path))
        if entry is None:
            raise HelperError("facts", "protocol", f"response has no entry for {source.rel}")
        try:
            parsed[source.rel] = _file_facts(source.rel, entry)
        except _ENTRY_ERRORS as exc:
            raise HelperError(
                "facts", "decode output", f"{source.rel}: malformed entry ({type(exc).__name__}: {exc})"
            ) from exc
    return parsed
