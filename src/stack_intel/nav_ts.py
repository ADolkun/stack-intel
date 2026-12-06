"""Navigation for TypeScript and JavaScript: the helper's ``nav`` mode proves the sites, one process per call.

``navigate`` answers for one name, under one deadline:

1. **Scan.** Every file git lists that can spell the name is read: the sources the compiler reads
   (``.ts``, ``.tsx``, ``.mts``, ``.cts``, ``.js``, ``.jsx``, ``.mjs``, ``.cjs``, declaration files
   among them) and the kinds it does not (``.vue``, ``.svelte``, ``.astro``, ``.mdx``, HTML). The
   whole words found here are what a failure lists, and what a file that is not checked counts.
2. **Engine.** One helper process opens the configured tsconfig, the ``tsconfig*.json`` files beside
   it and everything they reference, with the libraries and packages those name. For every
   identifier spelled like the name it says whose it is (``ts/nav.cjs``).
3. **Check.** Each site the helper names must spell the name where this module reads the file, each
   reference the compiler lists under this name must be a scanned site, and ``nav.counts_add_up``
   must hold. Otherwise the answer is a failure.

Every engine failure, the deadline included, gives ``nav.failure``: nothing proven, every spelled
site listed. Files git does not list (``node_modules``, build output) are never scanned; references
the compiler finds there are counted.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from stack_intel import nav, ts_bridge
from stack_intel.code_paths import TS_SUFFIXES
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
# Each helper starts a compiler that uses every core and some hundred megabytes.
MAX_HELPERS = 2
# The helper stops itself this long before the deadline, so that it can say what it had left.
HELPER_MARGIN_S = 0.5
UNREAD_SUFFIXES = (".vue", ".svelte", ".astro", ".mdx", ".html", ".htm")
CONFIG_NAME = re.compile(r"tsconfig(\.[^/]+)?\.json")

FIX_NO_PROJECT = (
    "add the file to the `include` of a tsconfig beside the [frontend] tsconfig, or name its tsconfig there"
)
FIX_UNSUPPORTED = f'run "stack-intel setup": the helper is tested with the TypeScript it installs ({ts_bridge.TS_DIR_ENV} overrides it)'

FLAG_ATTRIBUTE, FLAG_IMPORT, FLAG_CALL, FLAG_LISTED = 1, 2, 4, 8

# The word rule of `ts/nav.cjs`, which the count of words here is checked against: every character
# outside ASCII is part of a word, except the Unicode spaces and line ends.
_WORD_CHARS = (
    r"A-Za-z0-9_$\x80-\x9f\xa1-\u167f\u1681-\u1fff\u200b-\u2027\u202a-\u202e\u2030-\u205e\u2060-\u2fff"
    r"\u3001-\ufefe\uff00-\U0010ffff"
)
_ESCAPE = r"\\u[0-9a-fA-F]{4}|\\u\{[0-9a-fA-F]{1,6}\}"
_TOKEN = re.compile(rf"(?:[{_WORD_CHARS}]|{_ESCAPE})+")
_ESCAPE_RE = re.compile(_ESCAPE)
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")

_helpers = threading.BoundedSemaphore(MAX_HELPERS)

Position = tuple[int, int]  # 1-based line, 0-based code point column

_VERDICTS: Mapping[str, tuple[nav.ResidualStatus, nav.Reason]] = {
    "several": ("not_proven", "several_definitions"),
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


# ── Scan ─────────────────────────────────────────────────────────────────


@dataclass
class _File:
    """One file that spells the name, as this module reads it: lines end at ``\\r\\n``, ``\\n`` or
    ``\\r`` and a byte order mark is no character, which is how the helper counts. ``unchecked`` says
    why the engine is not asked about it."""

    lines: list[str]
    stamp: tuple[int, int]
    unchecked: nav.Reason | None = None
    _words: list[Position] | None = field(default=None, repr=False)


@dataclass
class _Scan:
    files: dict[str, _File]
    unread: tuple[str, ...]
    candidates: int
    stopped_after: int | None = None


def _unescaped(token: str) -> str:
    def char(match: re.Match[str]) -> str:
        try:
            return chr(int(match[0].strip("\\u{}"), 16))
        except ValueError:
            return match[0]

    # Two escapes may write the halves of one character.
    return _ESCAPE_RE.sub(char, token).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _word(leaf: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![{_WORD_CHARS}]){re.escape(leaf)}(?![{_WORD_CHARS}])")


def _line_words(text: str, leaf: str, word: re.Pattern[str]) -> Iterator[int]:
    """The columns where ``text`` holds the name as a whole word, also when it is written with
    ``\\u`` escapes, which an identifier may be."""
    if "\\u" not in text:
        for match in word.finditer(text):
            yield match.start()
        return
    for match in _TOKEN.finditer(text):
        token = match[0]
        if token == leaf or ("\\u" in token and _unescaped(token) == leaf):
            yield match.start()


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
    """Whether the file can hold the name: its bytes, a ``\\u`` escape that could write any of
    them, or an encoding in which the bytes say nothing."""
    return needle in data or b"\\u" in data or data.startswith(_UTF16_BOMS)


def words(found: _File, leaf: str) -> list[Position]:
    if found._words is None:
        word = _word(leaf)
        found._words = [
            (number, column)
            for number, text in enumerate(found.lines, start=1)
            if leaf in text or "\\u" in text
            for column in _line_words(text, leaf, word)
        ]
    return found._words


def scan(root: Path, files: Collection[str], leaf: str, expired: Callable[[], bool] = lambda: False) -> _Scan:
    """The files among ``files`` that spell ``leaf``, of the kinds the compiler reads and of the
    kinds it does not. ``expired`` is asked before each file."""
    needle = leaf.encode()
    candidates = sorted(rel for rel in files if rel.endswith((*TS_SUFFIXES, *UNREAD_SUFFIXES)))
    found = _Scan({}, (), len(candidates))
    unread: list[str] = []
    for number, rel in enumerate(candidates):
        if expired():
            found.stopped_after = number
            break
        path = root / rel
        try:
            linked = path.is_symlink()
            status = path.stat()
            data = path.read_bytes()
        except OSError:
            unread.append(rel)
            continue
        if not _may_spell(data, needle):
            continue
        text, plain = _decode(data)
        entry = _File(_lines(text), (status.st_mtime_ns, status.st_size))
        if not rel.endswith(TS_SUFFIXES):
            entry.unchecked = "unsupported_file"
        elif linked:
            # The compiler may list the file under this path, under the one it points to, or both.
            entry.unchecked = "symlink"
        elif not plain:
            entry.unchecked = "encoding"
        if words(entry, leaf):
            found.files[rel] = entry
    found.unread = tuple(unread)
    return found


# ── The helper ───────────────────────────────────────────────────────────


def config_files(root: Path, frontend_root: str, tsconfig: str, visible: Collection[str]) -> list[str]:
    """The configured tsconfig and the ``tsconfig*.json`` files git lists beside it, repository-relative.
    The helper adds what they reference. The siblings are opened because a build config rarely
    references the one its tests are checked with."""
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


def _rows(found: Mapping[str, Any], key: str) -> Iterator[tuple[Position, str, int, int, int, str]]:
    """(position, verdict, owner, flags, caller, other name) of each row of a file's ``key`` list."""
    for row in found.get(key) or ():
        if not (
            isinstance(row, list)
            and len(row) >= 6
            and all(type(row[i]) is int for i in (0, 1, 3, 4, 5))
            and row[0] > 0
            and row[1] > 0
            and isinstance(row[2], str)
        ):
            raise EngineProblem(
                "engine_failed", f"the helper answered with what is not a site: {str(row)[:80]}", FIX_NONE
            )
        line, column, verdict, owner, flags, caller = row[:6]
        yield (line, column - 1), verdict, owner, flags, caller, str(row[6]) if len(row) > 6 else ""


class _Reply:
    """The helper's answer over a repository, as sites of ``nav``."""

    def __init__(self, root: Path, leaf: str, response: Mapping[str, Any], scanned: _Scan, visible: Collection[str]):
        self.root = root
        self.leaf = leaf
        self.response = response
        self.scanned = scanned
        self.visible = visible
        self.prefix = root.as_posix().rstrip("/") + "/"

    def rel(self, file: object) -> str | None:
        path = str(file).replace(os.sep, "/")
        return path[len(self.prefix) :] if path.startswith(self.prefix) else None

    def owner(self, index: int, related: bool) -> str:
        owners = self.response.get("owners") or []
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
    engine nothing tells it from an identifier."""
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


def navigate(
    root: Path,
    name: str,
    candidates: Sequence[nav.Candidate],
    owner_candidates: Sequence[nav.Candidate],
    visible: Collection[str],
    *,
    toolchain: ts_bridge.Toolchain,
    frontend_root: str,
    tsconfig: str,
    view: nav.View = "references",
    at: str | None = None,
    file_hint: str | None = None,
    deadline_s: float | None = None,
) -> nav.NavAnswer:
    """``candidates``: the index's TypeScript definitions of the name's last part.
    ``owner_candidates``: its definitions of the part before, asked for the member when the index
    holds none (an interface's property is not indexed). ``visible``: the files git lists.
    ``deadline_s`` covers the scan, the wait for one of ``MAX_HELPERS`` helpers, and the helper."""
    root = root.resolve()
    deadline_s = DEADLINE_S if deadline_s is None else deadline_s
    deadline = _Deadline(deadline_s)
    left = deadline.left
    owner, leaf = nav.split_name(name)
    scanned = scan(root, visible, leaf, expired=lambda: left() <= 0)
    engine_label = f"{ENGINE} {toolchain.typescript_version}" if toolchain.typescript_version else ENGINE

    def answer(status: nav.Status, **fields: Any) -> nav.NavAnswer:
        return nav.NavAnswer(name=name, view=view, status=status, **fields)

    def failed(
        problem: EngineProblem, target: nav.Target | None = None, extra: Iterable[nav.Site] = (), requests: int = 0
    ) -> nav.NavAnswer:
        spelled, left_out = _fallback(scanned, leaf, deadline.at + LISTING_GRACE_S, extra)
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
            engine=engine_label,
            identifiers=spelled,
            strings=(),
            comments=0,
            unread=scanned.unread,
            requests=requests,
        )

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

    absolute = lambda rel: str(root / rel)  # noqa: E731
    request: dict[str, Any] = {
        "frontendRoot": absolute(frontend_root),
        "repoRoot": str(root),
        "configs": [absolute(rel) for rel in config_files(root, frontend_root, tsconfig, visible)],
        "name": leaf,
        "owner": owner.rpartition(".")[2] if owner else None,
        "files": [absolute(rel) for rel, found in scanned.files.items() if found.unchecked is None],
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
            if in_file is None or in_file.unchecked is not None or all(p[0] != line for p in words(in_file, leaf)):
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

    target: nav.Target | None = None
    try:
        if not _helpers.acquire(timeout=max(left(), 0.0)):
            detail = f"{MAX_HELPERS} other questions held the engine for the whole {deadline_s:g} s"
            raise EngineProblem("engine_busy", f"busy: {detail}", "ask again when they have answered")
        try:
            request["deadline_ms"] = max(int((left() - HELPER_MARGIN_S) * 1000), 0)
            response = ts_bridge.run_helper(toolchain, "nav", request, timeout_s=max(left(), 0.01))
        finally:
            _helpers.release()
        reply = _Reply(root, leaf, response, scanned, visible)
        status = response.get("status")
        if isinstance(version := response.get("typescript"), str):
            engine_label = f"{ENGINE} {version}"
        if status == "not_found":
            return answer("not_found", detail=str(response.get("detail") or ""))
        if status == "ambiguous":
            return answer("ambiguous", candidates=_ambiguous(reply, options, leaf))
        if isinstance(definition := response.get("definition"), Mapping):
            target = _target(reply, definition, candidates, leaf)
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
        proven, unspelled = _prove(reply, target, view, deadline, _declares_packages(root, frontend_root))
    except LspTimeout:
        problem = EngineProblem(
            "engine_timeout", f"the helper was stopped at the {deadline_s:g} s deadline", FIX_TIMEOUT
        )
    except EngineProblem as exc:
        problem = exc
    except ts_bridge.ToolchainUnavailable as exc:
        problem = EngineProblem("engine_unavailable", exc.problem.message, exc.problem.fix)
    except ts_bridge.HelperError as exc:
        if exc.step == "timeout":
            detail = f"the helper was stopped at the {deadline_s:g} s deadline"
            problem = EngineProblem("engine_timeout", detail, FIX_TIMEOUT)
        else:
            problem = EngineProblem("engine_failed", f"the helper did not answer: {exc.detail} (step '{exc.step}')")
    else:
        result = answer("proven", target=target, engine=engine_label, unread=scanned.unread, **proven)
        if not unspelled and nav.counts_add_up(result):
            return result
        detail = (
            f"the compiler's sites do not add up: {result.proven_identifiers} proven + "
            f"{result.residual_count('other_definition')} of other definitions + "
            f"{result.residual_count('not_proven')} not proven + {result.residual_count('not_checked')} not checked "
            f"is not the {result.identifier_sites} places `{leaf}` is written"
            + (f", and {len(unspelled)} of its references are where the scan found no such name" if unspelled else "")
        )
        every = (*result.sites, *(site for residual in result.residuals for site in residual.sites), *unspelled)
        return failed(EngineProblem("engine_inconsistent", detail, FIX_NONE), target, every, result.requests)
    return failed(problem, target)


def _target(
    reply: _Reply, definition: Mapping[str, Any], candidates: Sequence[nav.Candidate], leaf: str
) -> nav.Target | None:
    file = reply.rel(definition.get("file"))
    line, column = definition.get("line"), definition.get("column")
    if file is None or type(line) is not int or type(column) is not int:
        return None
    for candidate in candidates:
        if (candidate.file, candidate.line) == (file, line):
            return nav.Target(candidate.qualified(leaf), file, line, column, candidate.kind, candidate.header)
    container = definition.get("container")
    name = f"{container}.{leaf}" if container else leaf
    return nav.Target(
        name, file, line, column, str(definition.get("kind") or "name"), str(definition.get("header") or "")
    )


def _ambiguous(reply: _Reply, options: Sequence[nav.Candidate], leaf: str) -> tuple[nav.Candidate, ...]:
    """One candidate per definition the checker tells apart: an indexed one where there is one."""
    found = []
    for group in reply.response.get("groups") or ():
        indexes = [i for i in group.get("candidates") or () if type(i) is int and 0 <= i < len(options)]
        definition = group.get("definition") or {}
        file = reply.rel(definition.get("file"))
        if indexes:
            found.append(options[min(indexes)])
        elif file is not None:
            kind, header = str(definition.get("kind") or "name"), str(definition.get("header") or "")
            found.append(
                nav.Candidate(
                    file, int(definition.get("line") or 0), kind, "member", definition.get("container"), header
                )
            )
    return tuple(found)


def _prove(
    reply: _Reply, target: nav.Target, view: nav.View, deadline: _Deadline, declares_packages: bool
) -> tuple[dict[str, Any], tuple[nav.Site, ...]]:
    """(the fields of a proven answer, the compiler's references under this name where the scan found
    no such name). Raises ``EngineProblem`` for a site that does not spell the name where the file is
    read here, and ``LspTimeout`` past the deadline."""
    leaf, scanned, response = reply.leaf, reply.scanned, reply.response
    files = response.get("files")
    if not isinstance(files, Mapping):
        raise EngineProblem("engine_failed", "the helper's answer has no files", FIX_NONE)
    at_target = (target.file, (target.line, target.column - 1))
    proven: list[nav.Site] = []
    calls: dict[int, list[int]] = {}
    not_calls = 0
    groups: dict[tuple[nav.ResidualStatus, nav.Reason], list[nav.Site]] = {}
    owners: dict[nav.Reason, Counter[str]] = {"another_definition": Counter(), "possible_override": Counter()}
    mentions: list[nav.Site] = []
    spelled: dict[str, set[Position]] = {}
    written: dict[str, set[Position]] = {}
    identifier_sites = comments = added = 0
    saw_target = False

    def changed(rel: str) -> bool:
        found = scanned.files.get(rel)
        try:
            status = (reply.root / rel).stat()
        except OSError:
            return True
        return found is not None and (status.st_mtime_ns, status.st_size) != found.stamp

    def disagrees(rel: str, detail: str) -> EngineProblem:
        if changed(rel):
            return EngineProblem("engine_failed", f"{rel} changed while it was read")
        return EngineProblem("engine_inconsistent", detail, FIX_NONE)

    def checked(rel: str, position: Position, *, spells: bool = True) -> None:
        """The helper's site is a word the scan found there (``spells``), or at least on a line the file has."""
        found = scanned.files.get(rel)
        line, column = position
        if found is not None and (position in written[rel] if spells else 0 < line <= len(found.lines)):
            return
        if spells or changed(rel):
            raise disagrees(
                rel, f"the compiler names a site at {rel}:{line}:{column + 1} where `{leaf}` is not written"
            )

    for path, found in files.items():
        deadline.check()
        rel = reply.rel(path)
        if rel is None or rel not in reply.visible or not isinstance(found, Mapping):
            continue
        entry = scanned.files.get(rel)
        if found.get("status") != "ok":
            if entry is not None and entry.unchecked is None:
                entry.unchecked = "syntax_error" if found.get("status") == "syntax_error" else "no_project"
            continue
        in_comments = found.get("comments")
        written[rel] = set(words(entry, leaf)) if entry is not None else set()
        positions = spelled.setdefault(rel, set())
        for position, verdict, owner, flags, caller, _ in _rows(found, "names"):
            deadline.tick()
            checked(rel, position)
            if position in positions:
                line, column = position
                raise disagrees(rel, f"the compiler names the site at {rel}:{line}:{column + 1} twice")
            positions.add(position)
            identifier_sites += 1
            site = _site(rel, position, flags)
            if (rel, position) == at_target:
                saw_target = verdict == "proven"
                if verdict == "proven":
                    continue
            if verdict == "proven":
                proven.append(site)
                added += not flags & FLAG_LISTED
                if flags & FLAG_CALL:
                    calls.setdefault(caller, []).append(site.line)
                else:
                    not_calls += 1
                continue
            if verdict == "none":
                key: tuple[nav.ResidualStatus, nav.Reason] = (
                    "not_proven",
                    "unknown_receiver" if flags & FLAG_ATTRIBUTE else "unresolved",
                )
            elif verdict in _VERDICTS:
                key = _VERDICTS[verdict]
            else:
                raise EngineProblem("engine_failed", f"the helper answered with the verdict {verdict!r}", FIX_NONE)
            groups.setdefault(key, []).append(site)
            if key[1] in owners:
                owners[key[1]][reply.owner(owner, bool(flags & FLAG_LISTED) and verdict == "override")] += 1
        for position, verdict, _, flags, caller, alias in _rows(found, "others"):
            if verdict != "proven":
                continue
            checked(rel, position, spells=False)
            proven.append(_site(rel, position, flags, alias=alias))
            if flags & FLAG_CALL:
                calls.setdefault(caller, []).append(position[0])
            else:
                not_calls += 1
        for position, verdict, _, flags, caller, _ in _rows(found, "mentions"):
            checked(rel, position)
            positions.add(position)
            site = _site(rel, position, flags, in_string=True)
            if verdict != "proven":
                mentions.append(site)
                continue
            proven.append(site)
            if flags & FLAG_CALL:
                calls.setdefault(caller, []).append(position[0])
            else:
                not_calls += 1
        # Every word the scan found is one of the helper's identifiers, strings or comment words.
        if type(in_comments) is not int or len(written[rel]) - len(positions) != in_comments:
            raise disagrees(
                rel,
                f"the compiler read {len(positions)} identifiers and strings and {in_comments} comment words "
                f"that spell `{leaf}` in {rel}, where the file holds {len(written[rel])}",
            )
        comments += in_comments
    if not saw_target:
        detail = f"the helper does not prove the definition of `{leaf}` at {target.file}:{target.line} itself"
        raise EngineProblem("engine_failed", detail, FIX_NONE)

    for rel, entry in scanned.files.items():
        deadline.check()
        if entry.unchecked is None and rel not in spelled:
            # Asked about and not answered.
            entry.unchecked = "engine_error"
        if entry.unchecked is not None:
            sites = [_site(rel, position) for position in words(entry, leaf)]
            identifier_sites += len(sites)
            groups.setdefault(("not_checked", entry.unchecked), []).extend(sites)

    unlisted = int(response.get("outside") or 0)
    unspelled: list[nav.Site] = []
    for row in response.get("engine") or ():
        deadline.tick()
        path, line, column, text = row[:4]
        rel = reply.rel(path)
        if rel is None or rel not in reply.visible:
            unlisted += 1
        elif text == leaf and rel in spelled and (line, column - 1) not in spelled[rel]:
            unspelled.append(nav.Site(rel, line, column))
        elif text == leaf and rel not in scanned.files:
            unspelled.append(nav.Site(rel, line, column))

    if mentions:
        groups[("not_proven", "string")] = mentions
    order = lambda site: (site.file, site.line, site.column)  # noqa: E731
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
        "requests": int(response.get("symbol_batches") or 0),
    }
    if declares_packages and not response.get("package_files"):
        fields["unchecked"] = (
            "the packages package.json names are not installed (no node_modules), so a reference typed "
            "through one of them is listed under not proven",
        )
    if view == "callers":
        named = response.get("callers") or []
        callers = []
        for index, lines in calls.items():
            caller = named[index] if 0 <= index < len(named) else {}
            file = reply.rel(caller.get("file"))
            if file is None:
                raise EngineProblem("engine_failed", "the helper named a caller outside the repository", FIX_NONE)
            callers.append(
                nav.Caller(str(caller.get("name")), file, int(caller.get("line") or 0), tuple(sorted(lines)))
            )
        fields["callers"] = tuple(sorted(callers, key=lambda c: (c.file, c.line, c.name)))
        fields["not_calls"] = not_calls
    return fields, tuple(unspelled)
