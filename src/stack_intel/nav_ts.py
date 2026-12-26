"""Navigation for TypeScript and JavaScript: the helper's ``nav`` mode proves the sites, one process per call.

``navigate`` answers for one name, under one deadline:

1. **Scan.** Every file git lists that can spell the name is read: the sources the compiler reads
   (``.ts``, ``.tsx``, ``.mts``, ``.cts``, ``.js``, ``.jsx``, ``.mjs``, ``.cjs``, declaration files
   among them) and the kinds it does not (``.vue``, ``.svelte``, ``.astro``, ``.mdx``, HTML). The
   whole words found here are what a failure lists, and what a file that is not checked counts.
2. **Engine.** One helper process opens the configured tsconfig, the ``tsconfig*.json`` files beside
   it and everything they reference, with the libraries and packages those name. For every
   identifier spelled like the name it says whose it is (``ts/nav.cjs``).
3. **Check.** The helper's answer has the shape this module reads (``_shape``), each site it names
   must be a whole word where this module reads the file, each file's words must be the helper's
   identifiers, strings and comment words, each reference the compiler lists must be one of the
   sites, and ``nav.counts_add_up`` must hold. Otherwise the answer is a failure. The identifiers
   are the compiler's own; the words are counted here with a rule of this module's, so an identifier
   the rule does not read as a word refuses the answer.

Every engine failure, the deadline included, gives ``nav.failure``: nothing proven, every spelled
site listed. Files git does not list (``node_modules``, build output) are never scanned; references
the compiler finds there are counted.
"""

from __future__ import annotations

import codecs
import json
import os
import re
import shlex
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, cast

from stack_intel import nav, ts_bridge
from stack_intel.code_paths import FRAMEWORK_SUFFIXES, TS_SUFFIXES
from stack_intel.lsp_session import LspTimeout
from stack_intel.nav_python import (
    DEADLINE_S,
    FIX_COMMON_NAME,
    FIX_NONE,
    FIX_RETRY,
    FIX_TIMEOUT,
    LISTING_GRACE_S,
    MAX_RESIDUAL,
    TICK_EVERY,
    EngineProblem,
    _Deadline,
    _lines,
    _source,
)
from stack_intel.symbol_resolve import file_hint_matches

ENGINE = "typescript"
# The helper stops itself this long before the deadline, so that it can say what it had left.
HELPER_MARGIN_S = 0.5
UNREAD_SUFFIXES = (*FRAMEWORK_SUFFIXES, ".html", ".htm")
CONFIG_NAME = re.compile(r"tsconfig(\.[^/]+)?\.json")

FIX_NO_PROJECT = (
    "add the file to the `include` of a tsconfig beside the [frontend] tsconfig, or name its tsconfig there"
)


def fix_index(leaf: str, *, kept: bool) -> str:
    """What reads the TypeScript definitions without a deadline into the facts `symbol_refs` reads.
    ``kept``: facts outlive the process (`FactsCache.keeps`), so another command can read them.
    """
    if kept:
        return (
            f"run `stack-intel dump symbols {shlex.quote(leaf)} --side frontend` once: it reads the TypeScript "
            "files without a deadline and keeps what it read for every later call"
        )
    return (
        f'call `symbol_resolve` with name "{leaf}" and side "frontend" once on this server: it reads the '
        "TypeScript files without a deadline and the server keeps what it read (this toolchain's facts are "
        "not kept between processes)"
    )


FIX_UNSUPPORTED = (
    f'run "stack-intel setup": the helper is tested with the TypeScript it installs ({ts_bridge.TS_DIR_ENV} '
    "overrides it)"
)

FLAG_ATTRIBUTE, FLAG_IMPORT, FLAG_CALL, FLAG_LISTED = 1, 2, 4, 8
LINES_PER_CHECK = 4096

# The word rule of `ts/nav.cjs`, which the count of words here is checked against: a word is made of
# ECMAScript's identifier characters, `$`, `_`, ID_Continue, and the two zero-width joiners. The
# general categories give ID_Continue but for Other_ID_Start and Other_ID_Continue (added here) and
# Pattern_Syntax (taken out).
_ID_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Nl", "Mn", "Mc", "Nd", "Pc"})
_ID_ADDED = frozenset(
    "\u00b7\u0387\u1369\u136a\u136b\u136c\u136d\u136e\u136f\u1370\u1371\u1885\u1886\u19da\u200c\u200d\u2118\u212e"
    "\u309b\u309c\u30fb\uff65"
)
_ID_REMOVED = frozenset("\u2e2f")
_ESCAPE = r"\\u[0-9a-fA-F]{4}|\\u\{[0-9a-fA-F]{1,6}\}"
_ESCAPE_RE = re.compile(_ESCAPE)
_BRACED_ESCAPE_BEHIND = re.compile(r"\\u\{[0-9a-fA-F]{1,6}\}$")
# A run that may hold words written with escapes; `_escaped_words` splits it where a character is no word's.
_RUN = re.compile(rf"(?:[A-Za-z0-9_$]|[^\x00-\x7f]|{_ESCAPE})+")
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")

Position = tuple[int, int]  # 1-based line, 0-based code point column

# Why the definition's own file proves nothing, and what to do about it.
_UNPROVABLE: Mapping[nav.Reason, tuple[str, str]] = {
    "encoding": ("is not in UTF-8", "save it as UTF-8"),
    "symlink": ("is a symbolic link", "check the sites below by hand"),
    "syntax_error": ("has a syntax error", "fix the syntax error"),
}
_VERDICTS: Mapping[str, tuple[nav.ResidualStatus, nav.Reason]] = {
    "several": ("not_proven", "several_definitions"),
    "disagree": ("not_proven", "projects_disagree"),
    "unconfirmed": ("not_proven", "unconfirmed"),
    "standin": ("not_proven", "module_mock"),
    "override": ("other_definition", "possible_override"),
    "other": ("other_definition", "another_definition"),
    "error": ("not_checked", "engine_error"),
    "skipped": ("not_checked", "too_common"),
}
_RESIDUAL_ORDER: tuple[tuple[nav.ResidualStatus, nav.Reason], ...] = (
    ("not_proven", "unknown_receiver"),
    ("not_proven", "unresolved"),
    ("not_proven", "several_definitions"),
    ("not_proven", "projects_disagree"),
    ("not_proven", "unconfirmed"),
    ("not_proven", "module_mock"),
    ("other_definition", "possible_override"),
    ("other_definition", "another_definition"),
    ("not_proven", "string"),
    ("not_checked", "syntax_error"),
    ("not_checked", "encoding"),
    ("not_checked", "symlink"),
    ("not_checked", "no_project"),
    ("not_checked", "unsupported_file"),
    ("not_checked", "engine_error"),
    ("not_checked", "too_common"),
)


@dataclass
class _File:
    r"""One file that spells the name, as this module reads it: lines end at ``\r\n``, ``\n`` or
    ``\r`` and a byte order mark is no character, which is how the helper counts. ``unchecked`` says
    why the engine is not asked about it.
    """

    lines: list[str]
    stamp: tuple[int, int]
    unchecked: nav.Reason | None = None
    # The compiler has to be given the file as it is read here for its places in it to fit.
    reread: bool = False
    _words: list[Position] | None = field(default=None, repr=False)


@dataclass
class _Scan:
    files: dict[str, _File]
    unread: tuple[str, ...]
    candidates: int
    stopped_after: int | None = None
    # Every TypeScript file that is `_File.reread`, whether or not it spells the name: the compiler reads it anyway.
    reread: list[str] = field(default_factory=list)


def _unescaped(token: str) -> str:
    def char(match: re.Match[str]) -> str:
        try:
            return chr(int(match[0].strip("\\u{}"), 16))
        except ValueError:
            return match[0]

    # Two escapes may write the halves of one character.
    return _ESCAPE_RE.sub(char, token).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


@lru_cache(maxsize=4096)
def _in_word(char: str) -> bool:
    if char < "\x80":
        return char.isalnum() or char in "_$"
    return (unicodedata.category(char) in _ID_CATEGORIES or char in _ID_ADDED) and char not in _ID_REMOVED


def _escaped_words(text: str, word: str) -> Iterator[int]:
    for run in _RUN.finditer(text):
        chunk = run[0]
        if "\\u" not in chunk:
            continue
        start = at = 0
        while at <= len(chunk):
            if at < len(chunk) and (escape := _ESCAPE_RE.match(chunk, at)):
                at = escape.end()
                continue
            if at < len(chunk) and _in_word(chunk[at]):
                at += 1
                continue
            token = chunk[start:at]
            if "\\u" in token and _unescaped(token) == word:
                yield run.start() + start
            at += 1
            start = at


def _line_words(text: str, word: str) -> list[int]:
    r"""The columns where ``text`` holds ``word`` as a whole word, also when it is written with
    ``\u`` escapes, which an identifier may be. An escape is part of the word it touches.
    """
    found = []
    at = text.find(word)
    while at != -1:
        end = at + len(word)
        before = text[at - 1] if at else " "
        after = text[end] if end < len(text) else " "
        if not (
            _in_word(before)
            or _in_word(after)
            or (after == "\\" and _ESCAPE_RE.match(text, end))
            or (before == "}" and _BRACED_ESCAPE_BEHIND.search(text[max(at - 10, 0) : at]))
        ):
            found.append(at)
        at = text.find(word, at + 1)
    if "\\u" in text:
        found = sorted({*found, *_escaped_words(text, word)})
    return found


class _Expired(Exception):
    pass


def _positions(lines: Sequence[str], word: str, expired: Callable[[], bool] = lambda: False) -> list[Position]:
    """Where ``lines`` hold ``word``. Raises ``_Expired`` when ``expired`` says so before the last line."""
    found = []
    for number, text in enumerate(lines, start=1):
        if number % LINES_PER_CHECK == 0 and expired():
            raise _Expired
        if word in text or "\\u" in text:
            found.extend((number, column) for column in _line_words(text, word))
    return found


def _unprovable(rel: str, reason: nav.Reason) -> EngineProblem:
    is_, fix = _UNPROVABLE[reason]
    return EngineProblem("engine_failed", f"{rel} {is_}, so nothing in it is proven", fix)


def _decode(data: bytes) -> tuple[str, bool]:
    """(the text, whether it is the UTF-8 this module and the compiler read alike)."""
    if data.startswith(_UTF16_BOMS):
        return data.decode("utf-16", "replace").replace("\r\n", "\n").replace("\r", "\n"), False
    source, _ = _source(data)
    try:
        return source.decode("utf-8"), True
    except UnicodeDecodeError:
        return source.decode("utf-8", "replace"), False


def _may_spell(data: bytes, needle: bytes) -> bool:
    r"""Whether the file can hold the name: its bytes, a ``\u`` escape that could write any of
    them, or an encoding in which the bytes say nothing.
    """
    return needle in data or b"\\u" in data or data.startswith(_UTF16_BOMS)


def _read_otherwise(data: bytes) -> bool:
    """Whether the compiler, left to read the file, would not hold the text `_decode` gives: bytes that are not
    UTF-8, or a second byte order mark.
    """
    if data.startswith(_UTF16_BOMS):
        return data.decode("utf-16", "replace").startswith("\ufeff")
    if data.startswith(codecs.BOM_UTF8 * 2):
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def words(found: _File, leaf: str) -> list[Position]:
    if found._words is None:  # noqa: SLF001 -- _File's cache, filled here
        found._words = _positions(found.lines, leaf)  # noqa: SLF001 -- _File's cache, filled here
    return found._words  # noqa: SLF001 -- _File's cache, filled here


def _read(root: Path, rel: str, needle: bytes | None = None) -> _File | None:
    """The file as the scan reads it; None when it cannot be read. With ``needle``, a file that
    cannot spell it is given without its lines.
    """
    path = root / rel
    try:
        linked = path.is_symlink()
        status = path.stat()
        data = path.read_bytes()
    except OSError:
        return None
    reread = rel.endswith(TS_SUFFIXES) and _read_otherwise(data)
    if needle is not None and not _may_spell(data, needle):
        return _File([], (status.st_mtime_ns, status.st_size), reread=reread)
    text, plain = _decode(data)
    entry = _File(_lines(text), (status.st_mtime_ns, status.st_size), reread=reread)
    if not rel.endswith(TS_SUFFIXES):
        entry.unchecked = "unsupported_file"
    elif linked:
        # The compiler may list the file under this path, under the one it points to, or both.
        entry.unchecked = "symlink"
    elif not plain:
        entry.unchecked = "encoding"
    return entry


def scan(root: Path, files: Collection[str], leaf: str, expired: Callable[[], bool] = lambda: False) -> _Scan:
    """The files among ``files`` that spell ``leaf``, of the kinds the compiler reads and of the
    kinds it does not. ``expired`` is asked before each file and every ``LINES_PER_CHECK`` lines of
    one; a file it stops in is not scanned.
    """
    needle = leaf.encode()
    candidates = sorted(rel for rel in files if rel.endswith((*TS_SUFFIXES, *UNREAD_SUFFIXES)))
    found = _Scan({}, (), len(candidates))
    unread: list[str] = []
    for number, rel in enumerate(candidates):
        if expired():
            found.stopped_after = number
            break
        entry = _read(root, rel, needle)
        if entry is None:
            unread.append(rel)
            continue
        if entry.reread:
            found.reread.append(rel)
        try:
            entry._words = _positions(entry.lines, leaf, expired)  # noqa: SLF001 -- _File's cache, filled here
        except _Expired:
            found.stopped_after = number
            break
        if entry._words:  # noqa: SLF001 -- _File's cache, filled here
            found.files[rel] = entry
    found.unread = tuple(unread)
    return found


def config_files(tsconfig: str | None, visible: Collection[str]) -> list[str]:
    """The configured tsconfig and the ``tsconfig*.json`` files git lists beside it, repository-relative;
    none without a tsconfig.
    The helper adds what they reference. The siblings are opened because a build config rarely
    references the one its tests are checked with.
    """
    if tsconfig is None:
        return []
    beside = PurePosixPath(tsconfig).parent
    siblings = sorted(
        rel for rel in visible if PurePosixPath(rel).parent == beside and CONFIG_NAME.fullmatch(PurePosixPath(rel).name)
    )
    return list(dict.fromkeys([tsconfig, *siblings]))


def _declares_packages(root: Path, frontend_root: str) -> bool:
    try:
        manifest = json.loads((root / frontend_root / "package.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return False
    return isinstance(manifest, dict) and any(manifest.get(key) for key in ("dependencies", "devDependencies"))


_ROW_VERDICTS = frozenset({"proven", "none", "mention", *_VERDICTS})


def _shape(response: Mapping[str, Any]) -> None:
    """Raises ``EngineProblem`` unless every field this module reads has the type it is read as, so
    that valid JSON of another shape is a failed engine and no error of this module.
    """

    def need(*, ok: bool, what: str, value: object) -> None:
        if not ok:
            detail = f"the helper's answer is not one this version reads: {what} is {value!r:.60}"
            raise EngineProblem("engine_failed", detail, FIX_NONE)

    def text(value: object, what: str, *, optional: bool = True) -> None:
        need(ok=isinstance(value, str) or (optional and value is None), what=what, value=value)

    def whole(value: object, what: str, least: int = 0) -> None:
        need(ok=type(value) is int and value >= least, what=what, value=value)

    def listed(value: object, what: str) -> list[Any]:
        need(ok=isinstance(value, list), what=what, value=value)
        return cast("list[Any]", value)

    def mapping(value: object, what: str) -> Mapping[str, Any]:
        need(ok=isinstance(value, Mapping), what=what, value=value)
        return cast("Mapping[str, Any]", value)

    def definition(value: object, what: str) -> None:
        found = mapping(value, what)
        text(found.get("file"), f"{what}.file", optional=False)
        whole(found.get("line"), f"{what}.line", 1)
        whole(found.get("column"), f"{what}.column", 1)
        for key in ("kind", "container", "header"):
            text(found.get(key), f"{what}.{key}")

    status = response.get("status")
    text(status, "status", optional=False)
    for key in ("typescript", "detail", "cause"):
        text(response.get(key), key)
    if "definition" in response:
        definition(response["definition"], "definition")
    if status == "ambiguous":
        for group in listed(response.get("groups"), "groups"):
            found = mapping(group, "a group")
            for index in listed(found.get("candidates"), "a group's candidates"):
                need(ok=index is None or type(index) is int, what="a group's candidate", value=index)
            definition(found.get("definition"), "a group's definition")
    if status != "ok":
        return
    definition(response.get("definition"), "definition")
    for path, found in mapping(response.get("files"), "files").items():
        entry = mapping(found, f"files[{path}]")
        text(entry.get("status"), "a file's status", optional=False)
        if entry["status"] != "ok":
            continue
        for key in ("names", "others", "mentions"):
            for row in listed(entry.get(key), f"a file's {key}"):
                ok = (
                    isinstance(row, list)
                    and len(row) == (7 if key == "others" else 6)
                    and all(type(row[i]) is int for i in (0, 1, 3, 4, 5))
                    and row[0] > 0
                    and row[1] > 0
                    and row[2] in _ROW_VERDICTS
                    and (key != "others" or (isinstance(row[6], str) and row[6] != ""))
                )
                need(ok=ok, what="a site", value=row)
        for alias in listed(entry.get("aliases"), "a file's aliases"):
            ok = isinstance(alias, list) and len(alias) == 2 and isinstance(alias[0], str) and type(alias[1]) is int
            need(ok=ok and alias[1] >= 0, what="an alias", value=alias)
        whole(entry.get("comments"), "a file's comments")
        whole(entry.get("foreign"), "a file's foreign")
    for owner in listed(response.get("owners"), "owners"):
        found = mapping(owner, "an owner")
        text(found.get("file"), "an owner's file")
        text(found.get("container"), "an owner's container")
        need(
            ok=found.get("line") is None or type(found["line"]) is int, what="an owner's line", value=found.get("line")
        )
    for caller in listed(response.get("callers"), "callers"):
        found = mapping(caller, "a caller")
        text(found.get("name"), "a caller's name", optional=False)
        text(found.get("file"), "a caller's file", optional=False)
        whole(found.get("line"), "a caller's line", 1)
    for row in listed(response.get("engine"), "engine"):
        ok = (
            isinstance(row, list)
            and len(row) == 5
            and isinstance(row[0], str)
            and type(row[1]) is int
            and type(row[2]) is int
            and row[1] > 0
            and row[2] > 0
            and isinstance(row[3], str)
            and isinstance(row[4], bool)
        )
        need(ok=ok, what="a reference", value=row)
    for key in ("outside", "symbol_batches", "package_files"):
        whole(response.get(key), key)


def _rows(found: Mapping[str, Any], key: str) -> Iterator[tuple[Position, str, int, int, int, str]]:
    """(position, verdict, owner, flags, caller, other name) of each row of a file's ``key`` list."""
    for row in found[key]:
        line, column, verdict, owner, flags, caller = row[:6]
        yield (line, column - 1), verdict, owner, flags, caller, row[6] if len(row) > 6 else ""


class _Reply:
    """The helper's answer over a repository, as sites of ``nav``."""

    def __init__(
        self, root: Path, leaf: str, response: Mapping[str, Any], scanned: _Scan, visible: Collection[str]
    ) -> None:
        self.root = root
        self.leaf = leaf
        self.response = response
        self.scanned = scanned
        self.visible = visible
        self.prefix = root.as_posix().rstrip("/") + "/"

    def rel(self, file: object) -> str | None:
        path = str(file).replace(os.sep, "/")
        return path[len(self.prefix) :] if path.startswith(self.prefix) else None

    def owner(self, index: int, *, related: bool) -> str:
        owners = self.response["owners"]
        found = owners[index] if 0 <= index < len(owners) else {}
        file = self.rel(found.get("file")) if found.get("file") else None
        if file is None:
            return "outside the repository"
        if found.get("module"):
            return f"the module {file}"
        name = f"{found['container']}.{self.leaf}" if found.get("container") else self.leaf
        return f"{name} {file}:{found.get('line')}" + (" (overrides or implements it)" if related else "")


def _site(rel: str, position: Position, flags: int = 0, *, in_string: bool = False, alias: str = "") -> nav.Site:
    line, column = position
    return nav.Site(rel, line, column + 1, nav.role_of(rel, on_import=bool(flags & FLAG_IMPORT)), in_string, alias)


def _fallback(
    scanned: _Scan, leaf: str, until: float, extra: Iterable[nav.Site] = ()
) -> tuple[tuple[nav.Site, ...], int]:
    """(every whole word of the scan as a site, with ``extra`` sites the scan lacks; how many were left
    out when the clock passed ``until``). A word in a string or a comment is among them: without the
    engine nothing tells it from an identifier.
    """
    sites: dict[tuple[str, int, int], nav.Site] = {}
    left_out = 0
    for rel, found in scanned.files.items():
        positions = words(found, leaf)
        for number, position in enumerate(positions):
            if number % TICK_EVERY == 0 and time.monotonic() > until:
                left_out += len(positions) - number
                break
            sites[rel, position[0], position[1] + 1] = _site(rel, position)
    for site in extra:
        sites.setdefault((site.file, site.line, site.column), site)
    return tuple(sites[key] for key in sorted(sites)), left_out


@dataclass
class Started:
    """A call's deadline and what its scan found. ``AnalysisRuntime.symbol_refs`` makes it before it
    asks the index, so the scan decides whether TypeScript is asked at all and the index is asked
    inside the deadline.
    """

    deadline: _Deadline
    leaf: str
    scanned: _Scan

    @property
    def spells(self) -> bool:
        """Whether a file spells the name, or the scan stopped before it knew."""
        return bool(self.scanned.files) or self.scanned.stopped_after is not None


def begin(
    root: Path, visible: Collection[str], name: str, *, deadline_s: float | None = None, until: float | None = None
) -> Started:
    """``until`` (``time.monotonic``) is where a deadline that began before this call ends."""
    deadline = _Deadline(DEADLINE_S if deadline_s is None else deadline_s)
    if until is not None:
        deadline.at = until
    leaf = nav.split_name(name)[1]
    return Started(deadline, leaf, scan(root.resolve(), visible, leaf, expired=lambda: deadline.left() <= 0))


def spelled_sites(root: Path, visible: Collection[str], name: str, until: float) -> tuple[nav.Site, ...]:
    """Every whole word of the TypeScript and JavaScript files that spells the name, as far as the
    files are read by ``until`` (``time.monotonic``).
    """
    started = begin(root, visible, name, until=until)
    return _fallback(started.scanned, started.leaf, until + LISTING_GRACE_S)[0]


def engine_label(toolchain: ts_bridge.Toolchain) -> str:
    return f"{ENGINE} {toolchain.typescript_version}" if toolchain.typescript_version else ENGINE


def problem_of(
    exc: ts_bridge.ToolchainUnavailable | ts_bridge.HelperError, deadline_s: float, index_fix: str
) -> EngineProblem:
    """``index_fix``: the fix when the TypeScript definitions were not read in time (`fix_index`)."""
    if isinstance(exc, ts_bridge.ToolchainUnavailable):
        return EngineProblem("engine_unavailable", exc.problem.message, exc.problem.fix)
    if exc.step == "busy" and exc.mode == "nav":
        return EngineProblem("engine_busy", f"busy: {exc.detail}", "ask again when they have answered")
    if exc.step == "busy":
        return EngineProblem("engine_busy", f"busy: {exc.detail}", index_fix)
    if exc.step == "timeout" and exc.mode == "nav":
        detail = f"the helper was stopped at the {deadline_s:g} s deadline"
        return EngineProblem("engine_timeout", f"{detail} {exc.stopped}" if exc.stopped else detail, FIX_TIMEOUT)
    if exc.step == "timeout":
        detail = f"the TypeScript definitions were not read within the {deadline_s:g} s deadline"
        if exc.stopped:
            detail += f": the helper was stopped {exc.stopped}"
        return EngineProblem("engine_timeout", detail, index_fix)
    return EngineProblem("engine_failed", f"the helper did not answer: {exc.detail} (step '{exc.step}')")


def failure(
    name: str,
    view: nav.View,
    started: Started,
    problem: EngineProblem,
    *,
    engine: str,
    target: nav.Target | None = None,
    extra: Iterable[nav.Site] = (),
    requests: int = 0,
) -> nav.NavAnswer:
    """``nav.failure`` with every whole word of the scan, and ``extra`` sites the scan lacks."""
    scanned = started.scanned
    spelled, left_out = _fallback(scanned, started.leaf, started.deadline.at + LISTING_GRACE_S, extra)
    detail = problem.detail
    if left_out:
        detail += f"; {left_out} more sites that spell the name are not listed, for lack of time"
    return nav.failure(
        name,
        view,
        problem.cause,
        detail,
        problem.fix,
        target=target,
        engine=engine,
        identifiers=spelled,
        strings=(),
        comments=0,
        unread=scanned.unread,
        requests=requests,
    )


def navigate(
    root: Path,
    name: str,
    candidates: Sequence[nav.Candidate],
    owner_candidates: Sequence[nav.Candidate],
    visible: Collection[str],
    *,
    toolchain: ts_bridge.Toolchain,
    frontend_root: str,
    tsconfig: str | None,
    view: nav.View = "references",
    at: str | None = None,
    file_hint: str | None = None,
    deadline_s: float | None = None,
    started: Started | None = None,
) -> nav.NavAnswer:
    """``candidates``: the index's TypeScript definitions of the name's last part.
    ``owner_candidates``: its definitions of the part before, asked for the member when the index
    holds none (an interface's property is not indexed). ``visible``: the files git lists.
    The deadline (``deadline_s``, or ``started``'s when the caller began the call) covers the scan,
    the wait for one of ``ts_bridge.MAX_HELPERS`` helpers, and the helper.
    """
    root = root.resolve()
    if started is None:
        started = begin(root, visible, name, deadline_s=deadline_s)
    deadline, scanned = started.deadline, started.scanned
    deadline_s = deadline.seconds
    left = deadline.left
    owner, leaf = nav.split_name(name)
    label = engine_label(toolchain)

    def answer(status: nav.Status, **fields: Any) -> nav.NavAnswer:  # noqa: ANN401 - NavAnswer's own fields
        return nav.NavAnswer(name=name, view=view, status=status, **fields)

    def failed(
        problem: EngineProblem, target: nav.Target | None = None, extra: Iterable[nav.Site] = (), requests: int = 0
    ) -> nav.NavAnswer:
        return failure(name, view, started, problem, engine=label, target=target, extra=extra, requests=requests)

    if scanned.stopped_after is not None:
        detail = (
            f"the {deadline_s:g} s ran out while reading the files: "
            f"scanned {scanned.stopped_after} of {scanned.candidates} files"
        )
        return failed(EngineProblem("scan_timeout", detail, FIX_COMMON_NAME))

    if not toolchain.available:
        # Before the index is asked: without a toolchain it holds no TypeScript definition at all.
        missing = ts_bridge.incomplete_toolchain_problem(toolchain)
        return failed(EngineProblem("engine_unavailable", missing.message, missing.fix))

    def absolute(rel: str) -> str:
        return str(root / rel)

    request: dict[str, Any] = {
        "frontendRoot": absolute(frontend_root),
        "repoRoot": str(root),
        "configs": [absolute(rel) for rel in config_files(tsconfig, visible)],
        "name": leaf,
        "owner": owner.rpartition(".")[2] if owner else None,
        "files": [absolute(rel) for rel, found in scanned.files.items() if found.unchecked is None],
        "reread": [absolute(rel) for rel in scanned.reread],
        "view": view,
        "max_sites": MAX_RESIDUAL,
    }
    options: list[nav.Candidate] = []
    owners: list[nav.Candidate] = []
    owner_owner, owner_leaf = nav.split_name(owner) if owner is not None else (None, "")
    if at is not None:
        place = nav.parse_at(at)
        if place is None:
            return answer("not_found", detail=f"at={at!r} is not path:line")
        rel, line = PurePosixPath(place[0]).as_posix().removeprefix("./"), place[1]
        options = [c for c in candidates if (c.file, c.line) == (rel, line)]
        # The line of the owner, for a member the index does not hold.
        owners = [] if options else [c for c in owner_candidates if (c.file, c.line) == (rel, line)]
        if not options and not owners:
            in_file = scanned.files.get(rel)
            written = in_file is not None and any(p[0] == line for p in words(in_file, leaf))
            if in_file is not None and written and in_file.unchecked in _UNPROVABLE:
                return failed(_unprovable(rel, in_file.unchecked))
            if in_file is None or not written or in_file.unchecked is not None:
                return answer("not_found", detail=f"`{leaf}` is not written on {rel}:{line}")
            request["use"] = {"file": absolute(rel), "line": line}
    else:
        hinted = [c for c in candidates if not file_hint or file_hint_matches(c.file, file_hint)]
        options = nav.narrow(hinted, owner)
        if not options and owner is not None:
            hinted = [c for c in owner_candidates if not file_hint or file_hint_matches(c.file, file_hint)]
            owners = nav.narrow(hinted, owner_owner)
        if not options and not owners:
            return answer("not_found")
    if options:
        request["targets"] = [{"file": absolute(c.file), "line": c.line} for c in options]
    elif owners:
        request["owners"] = [{"file": absolute(c.file), "line": c.line, "name": owner_leaf} for c in owners]

    try:
        # The wall clock, which the helper reads too: its start and the compiler's count against the deadline.
        request["deadline_at_ms"] = int((time.time() + left() - HELPER_MARGIN_S) * 1000)
        with ts_bridge.helper_deadline(deadline.at):
            response = ts_bridge.run_helper(toolchain, "nav", request, timeout_s=max(left(), 0.01))
    except (ts_bridge.ToolchainUnavailable, ts_bridge.HelperError) as exc:
        return failed(problem_of(exc, deadline_s, FIX_NONE))
    return _conclude(root, name, view, response, started, candidates, options, label, visible, frontend_root)


def _conclude(
    root: Path,
    name: str,
    view: nav.View,
    response: Mapping[str, Any],
    started: Started,
    candidates: Sequence[nav.Candidate],
    options: Sequence[nav.Candidate],
    label: str,
    visible: Collection[str],
    frontend_root: str,
) -> nav.NavAnswer:
    """The answer the helper's ``response`` gives for ``name``: proven when its sites add up, else a
    failure that lists every site that spells the name.
    """
    deadline, scanned = started.deadline, started.scanned
    deadline_s = deadline.seconds
    leaf = started.leaf

    def answer(status: nav.Status, **fields: Any) -> nav.NavAnswer:  # noqa: ANN401 - NavAnswer's own fields
        return nav.NavAnswer(name=name, view=view, status=status, **fields)

    def failed(
        problem: EngineProblem, target: nav.Target | None = None, extra: Iterable[nav.Site] = (), requests: int = 0
    ) -> nav.NavAnswer:
        return failure(name, view, started, problem, engine=label, target=target, extra=extra, requests=requests)

    target: nav.Target | None = None
    try:
        _shape(response)
        reply = _Reply(root, leaf, response, scanned, visible)
        status = response["status"]
        if response.get("typescript"):
            label = f"{ENGINE} {response['typescript']}"
        if status == "not_found":
            return answer("not_found", detail=response.get("detail") or "")
        if status == "ambiguous":
            return answer("ambiguous", candidates=_ambiguous(reply, options))
        if "definition" in response:
            target = _target(reply, response["definition"], candidates, leaf)
        if status == "unsupported":
            raise EngineProblem("engine_capability", str(response.get("detail")), FIX_UNSUPPORTED)
        if status == "timeout":
            detail = f"the helper stopped at the {deadline_s:g} s deadline while {response.get('detail')}"
            raise EngineProblem("engine_timeout", detail, FIX_TIMEOUT)
        if status == "failed":
            cause = response.get("cause")
            fix = FIX_NO_PROJECT if cause == "no_project" else FIX_RETRY if cause == "changed" else FIX_NONE
            raise EngineProblem("engine_failed", str(response.get("detail")), fix)
        if status != "ok" or target is None:
            raise EngineProblem("engine_failed", f"the helper answered with status {status!r}", FIX_NONE)
        proven, unspelled = _prove(
            reply, target, view, deadline, declares_packages=_declares_packages(root, frontend_root)
        )
    except LspTimeout:
        problem = EngineProblem(
            "engine_timeout", f"the helper was stopped at the {deadline_s:g} s deadline", FIX_TIMEOUT
        )
    except EngineProblem as exc:
        problem = exc
    else:
        result = answer("proven", target=target, engine=label, unread=scanned.unread, **proven)
        if not unspelled and nav.counts_add_up(result):
            return result
        detail = (
            f"the compiler's sites do not add up: {result.proven_identifiers} proven + "
            f"{result.residual_count('other_definition')} of other definitions + "
            f"{result.residual_count('not_proven')} not proven + {result.residual_count('not_checked')} not checked "
            f"is not the {result.identifier_sites} places `{leaf}` is written"
            + (f", and {len(unspelled)} of its references are where the helper named no site" if unspelled else "")
        )
        every = (*result.sites, *(site for residual in result.residuals for site in residual.sites), *unspelled)
        return failed(EngineProblem("engine_inconsistent", detail, FIX_NONE), target, every, result.requests)
    return failed(problem, target)


@dataclass(frozen=True)
class Definition:
    """A definition named by its place: a frontend function a route match names, at its ``def_line``."""

    name: str
    file: str
    line: int


def navigate_many(
    root: Path,
    definitions: Sequence[Definition],
    visible: Collection[str],
    *,
    toolchain: ts_bridge.Toolchain,
    frontend_root: str,
    tsconfig: str | None,
    view: nav.View = "callers",
    deadline_s: float | None = None,
) -> list[nav.NavAnswer]:
    """`navigate` for each of ``definitions``, under one deadline and one helper process (a batch
    request): the answers, in order. Each is proven or a failure on its own terms, as alone.
    """
    root = root.resolve()
    deadline = _Deadline(DEADLINE_S if deadline_s is None else deadline_s)
    label = engine_label(toolchain)
    begun = [begin(root, visible, d.name, until=deadline.at) for d in definitions]
    answers: dict[int, nav.NavAnswer] = {}
    asked: list[int] = []
    items: list[dict[str, Any]] = []

    def absolute(rel: str) -> str:
        return str(root / rel)

    for i, (wanted, started) in enumerate(zip(definitions, begun, strict=True)):
        if started.scanned.stopped_after is not None:
            detail = f"the {deadline.seconds:g} s ran out while reading the files that spell `{started.leaf}`"
            problem = EngineProblem("scan_timeout", detail, FIX_COMMON_NAME)
            answers[i] = failure(wanted.name, view, started, problem, engine=label)
            continue
        asked.append(i)
        items.append(
            {
                "name": started.leaf,
                "targets": [{"file": absolute(wanted.file), "line": wanted.line}],
                "files": [absolute(rel) for rel, found in started.scanned.files.items() if found.unchecked is None],
                "reread": [absolute(rel) for rel in started.scanned.reread],
                "view": view,
                "max_sites": MAX_RESIDUAL,
            }
        )
    if items:
        request = {
            "frontendRoot": absolute(frontend_root),
            "repoRoot": str(root),
            "configs": [absolute(rel) for rel in config_files(tsconfig, visible)],
            "batch": items,
            "deadline_at_ms": int((time.time() + deadline.left() - HELPER_MARGIN_S) * 1000),
        }
        replies: list[Mapping[str, Any]] = []
        rest: EngineProblem | None = None
        try:
            with ts_bridge.helper_deadline(deadline.at):
                response = ts_bridge.run_helper(toolchain, "nav", request, timeout_s=max(deadline.left(), 0.01))
            replies, rest = _batch_replies(response, len(items), deadline.seconds)
        except (ts_bridge.ToolchainUnavailable, ts_bridge.HelperError) as exc:
            rest = problem_of(exc, deadline.seconds, FIX_NONE)
        except EngineProblem as exc:
            rest = exc
        for n, i in enumerate(asked):
            wanted, started = definitions[i], begun[i]
            if n < len(replies):
                answers[i] = _conclude(
                    root, wanted.name, view, replies[n], started, (), (), label, visible, frontend_root
                )
            else:
                assert rest is not None
                answers[i] = failure(wanted.name, view, started, rest, engine=label)
    return [answers[i] for i in range(len(definitions))]


def _batch_replies(
    response: Mapping[str, Any], count: int, deadline_s: float
) -> tuple[list[Mapping[str, Any]], EngineProblem | None]:
    """(the answers of a batch response, in order; the problem of the items after them, None when
    every item of the ``count`` asked has its answer). A batch the deadline stopped keeps the answers
    it finished. Raises ``EngineProblem`` for a response this version cannot read.
    """
    status = response.get("status")
    if status == "unsupported":
        raise EngineProblem("engine_capability", str(response.get("detail")), FIX_UNSUPPORTED)
    answers = response.get("answers", [] if status == "timeout" else None)
    if status not in ("ok", "timeout") or not isinstance(answers, list) or len(answers) > count:
        detail = (
            f"the helper's answer is not one this version reads: a batch of {count} answered with status {status!r}"
        )
        raise EngineProblem("engine_failed", detail, FIX_NONE)
    rest = None
    if status == "timeout":
        detail = f"the helper stopped at the {deadline_s:g} s deadline while {response.get('detail')}"
        rest = EngineProblem("engine_timeout", detail, FIX_TIMEOUT)
    elif len(answers) != count:
        detail = f"the helper's answer is not one this version reads: {len(answers)} answers to a batch of {count}"
        raise EngineProblem("engine_failed", detail, FIX_NONE)
    typescript = response.get("typescript")
    out = []
    for found in answers:
        if not isinstance(found, Mapping):
            raise EngineProblem(
                "engine_failed", f"the helper's answer is not one this version reads: {found!r:.60}", FIX_NONE
            )
        out.append({"typescript": typescript, **found} if isinstance(typescript, str) else found)
    return out, rest


def _target(
    reply: _Reply, definition: Mapping[str, Any], candidates: Sequence[nav.Candidate], leaf: str
) -> nav.Target | None:
    file = reply.rel(definition["file"])
    if file is None:
        return None
    line, column = definition["line"], definition["column"]
    for candidate in candidates:
        if (candidate.file, candidate.line) == (file, line):
            return nav.Target(candidate.qualified(leaf), file, line, column, candidate.kind, candidate.header)
    container = definition.get("container")
    name = f"{container}.{leaf}" if container else leaf
    return nav.Target(name, file, line, column, definition.get("kind") or "name", definition.get("header") or "")


def _ambiguous(reply: _Reply, options: Sequence[nav.Candidate]) -> tuple[nav.Candidate, ...]:
    """One candidate per definition the checker tells apart: an indexed one where there is one."""
    found = []
    for group in reply.response["groups"]:
        indexes = [i for i in group["candidates"] if i is not None and 0 <= i < len(options)]
        definition = group["definition"]
        file = reply.rel(definition["file"])
        if indexes:
            found.append(options[min(indexes)])
        elif file is not None:
            kind, header = definition.get("kind") or "name", definition.get("header") or ""
            found.append(nav.Candidate(file, definition["line"], kind, "member", definition.get("container"), header))
    return tuple(found)


def _prove(
    reply: _Reply, target: nav.Target, view: nav.View, deadline: _Deadline, *, declares_packages: bool
) -> tuple[dict[str, Any], tuple[nav.Site, ...]]:
    """(the fields of a proven answer, the compiler's references where the helper named no site).
    Raises ``EngineProblem`` for a site that is no whole word where the file is read here and for a
    file whose words are not the helper's, and ``LspTimeout`` past the deadline.
    """
    leaf, scanned, response = reply.leaf, reply.scanned, reply.response
    at_target = (target.file, (target.line, target.column - 1))
    proven: list[nav.Site] = []
    calls: dict[int, list[int]] = {}
    not_calls = 0
    groups: dict[tuple[nav.ResidualStatus, nav.Reason], list[nav.Site]] = {}
    owners: dict[nav.Reason, Counter[str]] = {"another_definition": Counter(), "possible_override": Counter()}
    mentions: list[nav.Site] = []
    # Per answered file: where the helper named a site, under the name or under another.
    named: dict[str, set[Position]] = {}
    identifier_sites = comments = added = 0
    saw_target = False

    def changed(rel: str, found: _File | None) -> bool:
        try:
            status = (reply.root / rel).stat()
        except OSError:
            return True
        return found is None or (status.st_mtime_ns, status.st_size) != found.stamp

    def disagrees(rel: str, found: _File | None, detail: str) -> EngineProblem:
        if changed(rel, found):
            return EngineProblem("engine_failed", f"{rel} changed while it was read")
        return EngineProblem("engine_inconsistent", detail, FIX_NONE)

    def take(site: nav.Site, verdict: str, owner: int, flags: int, caller: int) -> None:
        nonlocal not_calls, added
        if verdict == "proven":
            proven.append(site)
            added += not flags & FLAG_LISTED and not site.in_string
            if flags & FLAG_CALL:
                calls.setdefault(caller, []).append(site.line)
            else:
                not_calls += 1
            return
        if verdict == "none":
            key: tuple[nav.ResidualStatus, nav.Reason] = (
                "not_proven",
                "unknown_receiver" if flags & FLAG_ATTRIBUTE else "unresolved",
            )
        else:
            key = _VERDICTS[verdict]
        groups.setdefault(key, []).append(site)
        if key[1] in owners:
            owners[key[1]][reply.owner(owner, related=bool(flags & FLAG_LISTED) and verdict == "override")] += 1

    def check(rel: str, entry: _File, position: Position, written: Collection[Position], word: str) -> None:
        line, column = position
        if position not in written:
            detail = f"the compiler names a site at {rel}:{line}:{column + 1} where `{word}` is not written"
            raise disagrees(rel, entry, detail)
        if position in named[rel]:
            raise disagrees(rel, entry, f"the compiler names the site at {rel}:{line}:{column + 1} twice")
        named[rel].add(position)

    def count(rel: str, entry: _File, word: str, written: Collection[Position], sites: int, elsewhere: int) -> None:
        """Every word the scan found is one of the helper's identifiers, strings or other words."""
        if len(written) - sites != elsewhere:
            detail = (
                f"the compiler read {sites} identifiers and strings and {elsewhere} other words that spell "
                f"`{word}` in {rel}, where the file holds {len(written)}"
            )
            raise disagrees(rel, entry, detail)

    for path, found in response["files"].items():
        deadline.check()
        rel = reply.rel(path)
        if rel is None or rel not in reply.visible:
            continue
        entry = scanned.files.get(rel)
        if found["status"] != "ok":
            if entry is not None and entry.unchecked is None:
                entry.unchecked = "syntax_error" if found["status"] == "syntax_error" else "no_project"
            continue
        if entry is None:
            # A file that has the definition only under another name.
            entry = _read(reply.root, rel)
        if entry is None:
            raise disagrees(rel, None, f"{rel} could not be read")
        named.setdefault(rel, set())

        others: dict[str, list[tuple[Position, str, int, int, int]]] = {alias: [] for alias, _ in found["aliases"]}
        for position, verdict, owner, flags, caller, alias in _rows(found, "others"):
            if alias not in others:
                raise EngineProblem("engine_failed", f"the helper named a site under {alias!r:.40} and no such name")
            others[alias].append((position, verdict, owner, flags, caller))
        if entry.unchecked is not None:
            # Read through a link or in another encoding: the helper's places are not this module's.
            # The end of this function lists the words of `leaf` there, so they are named too.
            named[rel].update(words(entry, leaf))
            for alias, rows in others.items():
                sites = [nav.Site(rel, position[0], position[1] + 1, alias=alias) for position, *_ in rows]
                named[rel].update(position for position, *_ in rows)
                groups.setdefault(("not_checked", entry.unchecked), []).extend(sites)
                identifier_sites += len(sites)
            continue
        written = set(words(entry, leaf))
        for position, verdict, owner, flags, caller, _ in _rows(found, "names"):
            deadline.tick()
            check(rel, entry, position, written, leaf)
            identifier_sites += 1
            if (rel, position) == at_target:
                saw_target = verdict == "proven"
                if saw_target:
                    continue
            take(_site(rel, position, flags), verdict, owner, flags, caller)
        strings = 0
        for position, verdict, owner, flags, caller, _ in _rows(found, "mentions"):
            check(rel, entry, position, written, leaf)
            strings += 1
            site = _site(rel, position, flags, in_string=True)
            if verdict == "proven":
                take(site, verdict, owner, flags, caller)
            else:
                mentions.append(site)
        count(rel, entry, leaf, written, len(found["names"]) + strings, found["comments"] + found["foreign"])
        comments += found["comments"]
        for (alias, elsewhere), rows in zip(found["aliases"], others.values(), strict=True):
            spelled = set(_positions(entry.lines, alias))
            for position, verdict, owner, flags, caller in rows:
                deadline.tick()
                check(rel, entry, position, spelled, alias)
                identifier_sites += 1
                take(_site(rel, position, flags, alias=alias), verdict, owner, flags, caller)
            count(rel, entry, alias, spelled, len(rows), elsewhere)
    if not saw_target:
        held = scanned.files.get(target.file)
        # A definition in a file nothing is proven in is not a failure of the helper's to check by hand.
        if held is not None and held.unchecked in _UNPROVABLE:
            raise _unprovable(target.file, held.unchecked)
        detail = f"the helper does not prove the definition of `{leaf}` at {target.file}:{target.line} itself"
        raise EngineProblem("engine_failed", detail, FIX_NONE)

    for rel, entry in scanned.files.items():
        deadline.check()
        if entry.unchecked is None and rel not in named:
            # Asked about and not answered.
            entry.unchecked = "engine_error"
        if entry.unchecked is not None:
            sites = [_site(rel, position) for position in words(entry, leaf)]
            identifier_sites += len(sites)
            groups.setdefault(("not_checked", entry.unchecked), []).extend(sites)

    unlisted = response["outside"]
    unspelled: list[nav.Site] = []
    for path, line, column, text, is_name in response["engine"]:
        deadline.tick()
        rel = reply.rel(path)
        if rel is None or rel not in reply.visible:
            unlisted += 1
        elif rel in named:
            # A reference that is no name (a keyword) spells nothing the answer lists.
            if (is_name or text == leaf) and (line, column - 1) not in named[rel]:
                unspelled.append(nav.Site(rel, line, column))
        elif rel not in scanned.files or (is_name and text != leaf):
            # In a file the helper gave no sites for, where the scan lists only the name itself.
            unspelled.append(nav.Site(rel, line, column))

    if mentions:
        groups[("not_proven", "string")] = mentions

    def order(site: nav.Site) -> tuple[str, int, int]:
        return site.file, site.line, site.column

    residuals = tuple(
        nav.Residual(
            key[0], key[1], tuple(sorted(groups[key], key=order)), tuple(owners.get(key[1], Counter()).most_common())
        )
        for key in _RESIDUAL_ORDER
        if groups.get(key)
    )
    fields: dict[str, Any] = {
        "sites": tuple(sorted(proven, key=order)),
        "residuals": residuals,
        "identifier_sites": identifier_sites,
        "comments": comments,
        "unlisted": unlisted,
        "engine_added": added,
        "requests": response["symbol_batches"],
    }
    if declares_packages and not response["package_files"]:
        fields["unchecked"] = (
            (
                "the packages package.json names are not installed (no node_modules), so a reference typed "
                "through one of them is listed under not proven"
            ),
        )
    if view == "callers":
        named_callers = response["callers"]
        callers = []
        for index, lines in calls.items():
            caller = named_callers[index] if 0 <= index < len(named_callers) else None
            file = reply.rel(caller["file"]) if caller else None
            if caller is None or file is None:
                raise EngineProblem("engine_failed", "the helper named a caller outside the repository", FIX_NONE)
            callers.append(nav.Caller(caller["name"], file, caller["line"], tuple(sorted(lines))))
        fields["callers"] = tuple(sorted(callers, key=lambda c: (c.file, c.line, c.name)))
        fields["not_calls"] = not_calls
    return fields, tuple(unspelled)
