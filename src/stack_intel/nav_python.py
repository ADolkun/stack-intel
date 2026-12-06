"""Navigation for Python: ``ty server`` proves the sites, one process per call.

``navigate`` answers for one name:

1. **Scan.** Every Python file git lists is read, and those that spell the name are tokenized: the
   identifiers, the string literals and the comments that hold it. A file that does not parse
   contributes its whole-word matches, which are never proven.
2. **Engine.** A new ``ty server`` reads the disk. Its ``initialize`` reply must name the tested
   version, the three capabilities used and a position encoding this module converts. Its
   references of the definition must contain the definition.
3. **Residual.** Each identifier the references lack is asked with ``textDocument/definition``: it
   belongs to another definition, to this one (the engine disagreed with itself, and the site is
   counted), or to none the engine knows.
4. **Count.** ``nav.counts_add_up`` must hold, so an engine site where the name is not written
   turns the whole answer into a failure.

Every engine failure, the deadline included, gives ``nav.failure``: nothing proven, every spelled
site listed.
"""

from __future__ import annotations

import importlib.metadata
import io
import re
import tokenize
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from stack_intel import nav
from stack_intel.code_paths import PY_SUFFIXES
from stack_intel.lsp_session import (
    POSITION_ENCODINGS,
    LspDied,
    LspReplyError,
    LspSession,
    LspTimeout,
    code_point_column,
    wire_column,
)
from stack_intel.symbol_resolve import file_hint_matches

ENGINE = "ty"
# The one ty version the answers are tested against; `pyproject.toml` pins the same.
TESTED_TY = "1.2.0"
DEADLINE_S = 10.0
# Identifiers asked one by one; a name written more often than this is narrowed with `at`.
MAX_RESIDUAL = 5_000
REQUIRED_CAPABILITIES = ("referencesProvider", "callHierarchyProvider", "definitionProvider")

FIX_INSTALL = f"run `uv sync` in the project that installs stack-intel, which pins ty=={TESTED_TY}"
FIX_TIMEOUT = "pass at= or a narrower name"
FIX_RETRY = "run it again; if it repeats, the sites below are all there is to go on"

_STRING_TOKENS = frozenset(
    getattr(tokenize, name) for name in ("STRING", "FSTRING_MIDDLE", "TSTRING_MIDDLE") if hasattr(tokenize, name)
)
_SKIPPED_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT, tokenize.ENCODING})
_OPENERS = frozenset("([{")
_CLOSERS = frozenset(")]}")

Position = tuple[int, int]  # 1-based line, 0-based code point column


class EngineProblem(Exception):
    def __init__(self, cause: nav.Cause, detail: str, fix: str = FIX_RETRY) -> None:
        super().__init__(detail)
        self.cause: nav.Cause = cause
        self.detail = detail
        self.fix = fix


def installed_version() -> str | None:
    """The installed ty, from its package metadata; no process is started."""
    try:
        return importlib.metadata.version(ENGINE)
    except importlib.metadata.PackageNotFoundError:
        return None


def engine_command() -> list[str]:
    """The ty this package installed. PATH is not searched, so a repository's own ty never answers."""
    try:
        import ty

        return [ty.find_ty_bin(), "server"]
    except (ImportError, FileNotFoundError) as exc:
        raise EngineProblem("engine_unavailable", "ty is not installed beside stack-intel", FIX_INSTALL) from exc


# ── Scan ─────────────────────────────────────────────────────────────────


@dataclass
class _FileScan:
    """Where one file spells the name. ``parsed`` is False for a file that does not parse or
    tokenize: its ``identifiers`` are then every whole-word match."""

    lines: list[str]
    parsed: bool = True
    identifiers: list[Position] = field(default_factory=list)
    strings: list[Position] = field(default_factory=list)
    comments: int = 0
    import_lines: set[int] = field(default_factory=set)


def _word(leaf: str) -> re.Pattern[str]:
    return re.compile(rf"(?<!\w){re.escape(leaf)}(?!\w)")


def _scan_tokens(data: bytes, leaf: str, word: re.Pattern[str]) -> _FileScan:
    """Raises ``SyntaxError`` or ``tokenize.TokenError`` for a file that does not tokenize."""
    raw: list[bytes] = []
    source = io.BytesIO(data)

    def readline() -> bytes:
        line = source.readline()
        raw.append(line)
        return line

    encoding = "utf-8"
    found = _FileScan([])
    string_spans: list[tuple[Position, Position]] = []
    depth = 0
    at_start = True
    lazy = False
    importing = False
    for token in tokenize.tokenize(readline):
        kind = token.type
        if kind == tokenize.ENCODING:
            encoding = token.string
        if kind == tokenize.COMMENT:
            found.comments += len(word.findall(token.string))
        if kind in _SKIPPED_TOKENS:
            continue
        if kind == tokenize.NEWLINE:
            at_start, importing, lazy = True, False, False
            continue
        if at_start or lazy:
            importing = kind == tokenize.NAME and token.string in ("import", "from")
            lazy = at_start and kind == tokenize.NAME and token.string == "lazy"
            at_start = False
        if kind == tokenize.OP:
            if token.string in _OPENERS:
                depth += 1
            elif token.string in _CLOSERS:
                depth -= 1
            elif token.string == ";" and depth == 0:
                at_start, importing = True, False
        elif kind == tokenize.NAME:
            if token.string == leaf:
                found.identifiers.append(token.start)
                if importing:
                    found.import_lines.add(token.start[0])
        elif kind in _STRING_TOKENS and leaf in token.string:
            string_spans.append((token.start, token.end))
    found.lines = [line.decode(encoding, "replace") for line in raw]
    for (first, start), (last, end) in string_spans:
        for number in range(first, last + 1):
            text = found.lines[number - 1]
            low = start if number == first else 0
            high = end if number == last else len(text)
            found.strings.extend((number, match.start()) for match in word.finditer(text, low, high))
    return found


def _scan_words(data: bytes, word: re.Pattern[str]) -> _FileScan:
    lines = data.decode("utf-8", "replace").splitlines(keepends=True)
    found = _FileScan(lines, parsed=False)
    for number, text in enumerate(lines, start=1):
        found.identifiers.extend((number, match.start()) for match in word.finditer(text))
    return found


def scan(root: Path, files: Collection[str], leaf: str, unparsed: Collection[str]) -> dict[str, _FileScan]:
    """The files of ``files`` that spell ``leaf``. ``unparsed`` are those the symbol index could not parse."""
    needle = leaf.encode()
    word = _word(leaf)
    found: dict[str, _FileScan] = {}
    for rel in sorted(files):
        path = root / rel
        try:
            if path.is_symlink():
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if needle not in data:
            continue
        if rel in unparsed:
            result = _scan_words(data, word)
        else:
            try:
                result = _scan_tokens(data, leaf, word)
            except SyntaxError, tokenize.TokenError, ValueError, LookupError:
                result = _scan_words(data, word)
        if result.identifiers or result.strings or result.comments:
            found[rel] = result
    return found


# ── Engine replies ───────────────────────────────────────────────────────


def _garbage(method: str, reply: object) -> EngineProblem:
    return EngineProblem("engine_failed", f"ty answered {method} with what is not its result: {str(reply)[:80]}")


def _location(method: str, item: object) -> tuple[str, int, int]:
    """(uri, 0-based line, character) of a ``Location`` or a ``LocationLink``."""
    if isinstance(item, Mapping):
        uri = item.get("uri", item.get("targetUri"))
        span = item.get("range", item.get("targetSelectionRange"))
        start = span.get("start") if isinstance(span, Mapping) else None
        if isinstance(uri, str) and isinstance(start, Mapping):
            line, character = start.get("line"), start.get("character")
            if type(line) is int and type(character) is int and line >= 0 and character >= 0:
                return uri, line, character
    raise _garbage(method, item)


def _locations(method: str, reply: object) -> list[tuple[str, int, int]]:
    if reply is None:
        return []
    if isinstance(reply, Mapping):
        return [_location(method, reply)]
    if isinstance(reply, list):
        return [_location(method, item) for item in reply]
    raise _garbage(method, reply)


class _Engine:
    """One ty session over a repository: positions in, repository sites out."""

    def __init__(self, session: LspSession, root: Path, scans: Mapping[str, _FileScan]) -> None:
        self.session = session
        self.root = root
        self._scans = scans
        self._lines: dict[str, list[str]] = {}
        self.version = ""

    def start(self) -> None:
        """``initialize``, then the self-check of its reply."""
        result = self.session.initialize(
            self.root, {"textDocument": {"references": {}, "definition": {}, "callHierarchy": {}}}
        )
        info = result.get("serverInfo")
        version = info.get("version") if isinstance(info, Mapping) else None
        found = version.split()[0] if isinstance(version, str) and version.split() else "(no version)"
        if found != TESTED_TY:
            detail = f"ty {found} answered, and this stack-intel is tested with ty {TESTED_TY}"
            raise EngineProblem("engine_version", detail, FIX_INSTALL)
        self.version = found
        capabilities = result.get("capabilities")
        offered = capabilities if isinstance(capabilities, Mapping) else {}
        if missing := [name for name in REQUIRED_CAPABILITIES if not offered.get(name)]:
            raise EngineProblem("engine_capability", f"ty {found} does not offer {', '.join(missing)}", FIX_INSTALL)
        if self.session.encoding not in POSITION_ENCODINGS:
            detail = f"ty {found} counts columns in {self.session.encoding or 'no stated encoding'}"
            raise EngineProblem("engine_capability", detail, FIX_INSTALL)

    def _line(self, rel: str, line: int) -> str:
        scanned = self._scans.get(rel)
        lines = scanned.lines if scanned is not None else self._lines.get(rel)
        if lines is None:
            try:
                lines = (self.root / rel).read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            except OSError:
                lines = []
            self._lines[rel] = lines
        return lines[line - 1] if 0 < line <= len(lines) else ""

    def at(self, rel: str, position: Position) -> dict[str, Any]:
        line, column = position
        character = wire_column(self._line(rel, line), column, self.session.encoding)
        return {
            "textDocument": {"uri": (self.root / rel).as_uri()},
            "position": {"line": line - 1, "character": character},
        }

    def site(self, location: tuple[str, int, int]) -> tuple[str | None, Position]:
        """(repository path or None for a file outside it, position)."""
        uri, line, character = location
        parts = urlsplit(uri)
        rel = None
        if parts.scheme == "file":
            try:
                rel = PurePosixPath(unquote(parts.path)).relative_to(self.root.as_posix()).as_posix()
            except ValueError:
                rel = None
        if rel is None:
            return None, (line + 1, character)
        return rel, (line + 1, code_point_column(self._line(rel, line + 1), character, self.session.encoding))

    def open(self, rel: str) -> None:
        text = "".join(self._scans[rel].lines)
        document = {"uri": (self.root / rel).as_uri(), "languageId": "python", "version": 1, "text": text}
        self.session.notify("textDocument/didOpen", {"textDocument": document})

    def references(self, rel: str, position: Position) -> list[tuple[str | None, Position]]:
        method = "textDocument/references"
        reply = self.session.request(method, {**self.at(rel, position), "context": {"includeDeclaration": True}})
        return list(dict.fromkeys(self.site(location) for location in _locations(method, reply)))

    def definitions(self, sites: Sequence[tuple[str, Position]]) -> list[list[tuple[str | None, Position]] | None]:
        """Per site, where the engine says the name there is defined; None where it answered with an
        error or with what is not a result."""
        method = "textDocument/definition"
        out: list[list[tuple[str | None, Position]] | None] = []
        for reply in self.session.request_many(method, [self.at(rel, position) for rel, position in sites]):
            if isinstance(reply, LspReplyError):
                out.append(None)
                continue
            try:
                out.append(list(dict.fromkeys(self.site(location) for location in _locations(method, reply))))
            except EngineProblem:
                out.append(None)
        return out

    def callers(self, rel: str, position: Position) -> list[tuple[str, str | None, int, list[Position]]]:
        """(caller name, file, line of its name, positions of its calls), one level up."""
        prepare, incoming = "textDocument/prepareCallHierarchy", "callHierarchy/incomingCalls"
        items = self.session.request(prepare, self.at(rel, position))
        if items is None:
            return []
        if not isinstance(items, list):
            raise _garbage(prepare, items)
        found = []
        for item in items:
            calls = self.session.request(incoming, {"item": item})
            if calls is None:
                continue
            if not isinstance(calls, list):
                raise _garbage(incoming, calls)
            for call in calls:
                origin = call.get("from") if isinstance(call, Mapping) else None
                ranges = call.get("fromRanges") if isinstance(call, Mapping) else None
                if not isinstance(origin, Mapping) or not isinstance(ranges, list):
                    raise _garbage(incoming, call)
                uri = origin.get("uri")
                caller_rel, (line, _) = self.site(
                    _location(incoming, {"uri": uri, "range": origin.get("selectionRange")})
                )
                calls_at = [self.site(_location(incoming, {"uri": uri, "range": span}))[1] for span in ranges]
                found.append((str(origin.get("name")), caller_rel, line, calls_at))
        return found


# ── The answer ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Spelled:
    """Everything the scan found, as sites."""

    identifiers: tuple[nav.Site, ...]
    strings: tuple[nav.Site, ...]
    comments: int


def _site(scans: Mapping[str, _FileScan], rel: str, position: Position, *, in_string: bool = False) -> nav.Site:
    line, column = position
    scanned = scans.get(rel)
    role = nav.role_of(rel, on_import=scanned is not None and line in scanned.import_lines)
    return nav.Site(rel, line, column + 1, role, in_string)


def _spelled(scans: Mapping[str, _FileScan]) -> _Spelled:
    return _Spelled(
        tuple(_site(scans, rel, position) for rel, found in scans.items() for position in found.identifiers),
        tuple(
            _site(scans, rel, position, in_string=True) for rel, found in scans.items() for position in found.strings
        ),
        sum(found.comments for found in scans.values()),
    )


def _target(candidate: nav.Candidate, name: str, scans: Mapping[str, _FileScan]) -> nav.Target:
    scanned = scans.get(candidate.file)
    column = next(
        (
            column
            for line, column in (scanned.identifiers if scanned and scanned.parsed else ())
            if line == candidate.line
        ),
        None,
    )
    if column is None:
        detail = f"{candidate.file} changed while it was read: its line {candidate.line} no longer defines the name"
        raise EngineProblem("engine_failed", detail)
    return nav.Target(name, candidate.file, candidate.line, column + 1, candidate.kind, candidate.header)


def _owner_labels(candidates: Sequence[nav.Candidate], leaf: str) -> dict[tuple[str, int], str]:
    return {
        (c.file, c.line): f"{f'{c.container}.{leaf}' if c.container else leaf} {c.file}:{c.line}" for c in candidates
    }


def navigate(
    root: Path,
    name: str,
    candidates: Sequence[nav.Candidate],
    visible: Collection[str],
    unparsed: Collection[str] = (),
    *,
    view: nav.View = "references",
    at: str | None = None,
    file_hint: str | None = None,
    deadline_s: float | None = None,
) -> nav.NavAnswer:
    """``candidates``: the index's definitions of the name's last part. ``visible``: the files git
    lists. ``unparsed``: the Python files among them that the index could not parse."""
    root = root.resolve()
    deadline_s = DEADLINE_S if deadline_s is None else deadline_s
    owner, leaf = nav.split_name(name)
    scans = scan(root, [rel for rel in visible if rel.endswith(PY_SUFFIXES)], leaf, unparsed)
    spelled = _spelled(scans)

    def answer(status: nav.Status, **fields: Any) -> nav.NavAnswer:
        return nav.NavAnswer(name=name, view=view, status=status, **fields)

    chosen: nav.Candidate | None = None
    use: tuple[str, Position] | None = None
    if at is not None:
        place = nav.parse_at(at)
        if place is None:
            return answer("not_found", detail=f"at={at!r} is not path:line")
        rel, line = PurePosixPath(place[0]).as_posix().removeprefix("./"), place[1]
        chosen = next((c for c in candidates if (c.file, c.line) == (rel, line)), None)
        if chosen is None:
            scanned = scans.get(rel)
            on_line = [
                p for p in (scanned.identifiers if scanned is not None and scanned.parsed else ()) if p[0] == line
            ]
            if not on_line:
                return answer("not_found", detail=f"`{leaf}` is not written on {rel}:{line}")
            use = (rel, on_line[0])
    else:
        options = nav.narrow(candidates, owner)
        if file_hint:
            options = [c for c in options if file_hint_matches(c.file, file_hint)]
        if not options:
            return answer("not_found")
        if len(options) > 1:
            return answer("ambiguous", candidates=tuple(options))
        chosen = options[0]

    target: nav.Target | None = None
    engine_label = ENGINE
    requests = 0
    try:
        if chosen is not None:
            target = _target(chosen, name, scans)
        with LspSession(engine_command(), root, deadline_s=deadline_s) as session:
            try:
                engine = _Engine(session, root, scans)
                engine.start()
                engine_label = f"{ENGINE} {engine.version}"
                if use is not None:
                    found = _target_at_use(engine, use, name, view, candidates, scans)
                    if isinstance(found, nav.NavAnswer):
                        return found
                    target = found
                assert target is not None
                proven = _prove(engine, target, leaf, candidates, scans, visible, unparsed, view)
            finally:
                requests = max(session.requests - 1, 0)
    except LspTimeout:
        problem = EngineProblem("engine_timeout", f"ty was stopped after {deadline_s:g} s", FIX_TIMEOUT)
    except EngineProblem as exc:
        problem = exc
    except (LspDied, LspReplyError, OSError) as exc:
        problem = EngineProblem("engine_failed", f"ty did not answer: {exc}")
    else:
        result = answer("proven", target=target, engine=engine_label, requests=requests, **proven)
        if nav.counts_add_up(result):
            return result
        detail = (
            f"ty's sites do not add up: {result.proven_identifiers} proven + "
            f"{result.residual_count('other_definition')} of other definitions + "
            f"{result.residual_count('not_proven')} not proven + {result.residual_count('not_checked')} not checked "
            f"is not the {result.identifier_sites} places `{leaf}` is written"
        )
        problem = EngineProblem("engine_inconsistent", detail)
    return nav.failure(
        name,
        view,
        problem.cause,
        problem.detail,
        problem.fix,
        target=target,
        engine=engine_label,
        identifiers=spelled.identifiers,
        strings=spelled.strings,
        comments=spelled.comments,
        requests=requests,
    )


def _target_at_use(
    engine: _Engine,
    use: tuple[str, Position],
    name: str,
    view: nav.View,
    candidates: Sequence[nav.Candidate],
    scans: Mapping[str, _FileScan],
) -> nav.Target | nav.NavAnswer:
    """The definition of the name used at ``use``: an indexed one with its header, or the place the
    engine names, when the name is written there."""
    rel, position = use
    leaf = nav.split_name(name)[1]
    definitions = engine.definitions([use])[0]
    if definitions is None:
        raise EngineProblem("engine_failed", f"ty did not say what `{leaf}` on {rel}:{position[0]} is")
    places = [(file, where) for file, where in definitions if file is not None]
    if len(places) != 1 or len(definitions) != 1:
        detail = f"ty names {len(definitions)} definitions in the repository for `{leaf}` on {rel}:{position[0]}"
        return nav.NavAnswer(name=name, view=view, status="not_found", detail=detail)
    file, (line, column) = places[0]
    scanned = scans.get(file)
    if scanned is None or not scanned.parsed or (line, column) not in scanned.identifiers:
        detail = f"`{leaf}` on {rel}:{position[0]} is defined at {file}:{line} under another name"
        return nav.NavAnswer(name=name, view=view, status="not_found", detail=detail)
    for candidate in candidates:
        if (candidate.file, candidate.line) == (file, line):
            return nav.Target(name, file, line, column + 1, candidate.kind, candidate.header)
    return nav.Target(name, file, line, column + 1, "name", scanned.lines[line - 1].strip())


def _prove(
    engine: _Engine,
    target: nav.Target,
    leaf: str,
    candidates: Sequence[nav.Candidate],
    scans: Mapping[str, _FileScan],
    visible: Collection[str],
    broken: Collection[str],
    view: nav.View,
) -> dict[str, Any]:
    """The fields of a proven answer. Raises ``EngineProblem`` when the engine's reply lacks the definition."""
    declaration = (target.file, (target.line, target.column - 1))
    engine.open(target.file)
    identifiers = {(rel, position) for rel, found in scans.items() if found.parsed for position in found.identifiers}
    strings = {(rel, position) for rel, found in scans.items() if found.parsed for position in found.strings}
    unparsed = {rel for rel, found in scans.items() if not found.parsed}

    proven: set[tuple[str, Position]] = set()
    in_strings: set[tuple[str, Position]] = set()
    unlisted = 0
    for rel, position in engine.references(target.file, declaration[1]):
        if rel is None or rel not in visible:
            unlisted += 1
        elif rel in unparsed:
            continue
        elif (rel, position) in strings:
            in_strings.add((rel, position))
        else:
            # Kept even where the name is not written: the count then fails, and with it the answer.
            proven.add((rel, position))
    if declaration not in proven:
        raise EngineProblem(
            "engine_failed", f"ty's references of `{leaf}` lack its definition at {target.file}:{target.line}"
        )

    rest = sorted(identifiers - proven)
    asked, beyond = rest[:MAX_RESIDUAL], rest[MAX_RESIDUAL:]
    labels = _owner_labels(candidates, leaf)
    added: list[tuple[str, Position]] = []
    unknown: list[tuple[str, Position]] = []
    several: list[tuple[str, Position]] = []
    errors: list[tuple[str, Position]] = []
    others: list[tuple[str, Position]] = []
    owners: Counter[str] = Counter()
    for site, definitions in zip(asked, engine.definitions(asked), strict=True):
        if definitions is None:
            errors.append(site)
        elif not definitions:
            unknown.append(site)
        elif definitions == [declaration]:
            added.append(site)
        elif declaration in definitions:
            several.append(site)
        else:
            others.append(site)
            file, (line, _) = definitions[0]
            owners["outside the repository" if file is None else labels.get((file, line), f"{file}:{line}")] += 1

    def sites(found: Iterable[tuple[str, Position]], *, in_string: bool = False) -> tuple[nav.Site, ...]:
        return tuple(_site(scans, rel, position, in_string=in_string) for rel, position in sorted(found))

    residuals = [
        nav.Residual("not_proven", "unknown_receiver", sites(unknown)),
        nav.Residual("not_proven", "several_definitions", sites(several)),
        nav.Residual("other_definition", "another_definition", sites(others), tuple(owners.most_common())),
        nav.Residual("not_proven", "string", sites(strings - in_strings, in_string=True)),
        nav.Residual(
            "not_checked",
            "syntax_error",
            tuple(_site(scans, rel, position) for rel in sorted(unparsed) for position in scans[rel].identifiers),
        ),
        nav.Residual("not_checked", "engine_error", sites(errors)),
        nav.Residual("not_checked", "too_common", sites(beyond)),
    ]
    fields: dict[str, Any] = {
        "sites": tuple(
            sorted(
                (*sites((proven | set(added)) - {declaration}), *sites(in_strings, in_string=True)),
                key=lambda site: (site.file, site.line, site.column),
            )
        ),
        "residuals": tuple(residual for residual in residuals if residual.sites),
        "identifier_sites": sum(len(found.identifiers) for found in scans.values()),
        "comments": sum(found.comments for found in scans.values()),
        "unlisted": unlisted,
        "engine_added": len(added),
    }
    if view == "callers":
        fields.update(_callers(engine, declaration, (proven | set(added)) - {declaration}, visible, broken))
    return fields


def _callers(
    engine: _Engine,
    declaration: tuple[str, Position],
    references: Collection[tuple[str, Position]],
    visible: Collection[str],
    broken: Collection[str],
) -> dict[str, Any]:
    """Callers in files git does not list, or that do not parse, are counted and not named."""
    calls_by_caller: dict[tuple[str, int, str], set[int]] = {}
    call_sites: set[tuple[str, Position]] = set()
    unlisted = 0
    for caller, rel, line, calls in engine.callers(*declaration):
        if rel is None or rel not in visible or rel in broken:
            unlisted += 1
            continue
        call_sites.update((rel, position) for position in calls)
        calls_by_caller.setdefault((rel, line, caller), set()).update(position[0] for position in calls)
    return {
        "callers": tuple(
            nav.Caller(caller, rel, line, tuple(sorted(lines)))
            for (rel, line, caller), lines in sorted(calls_by_caller.items())
        ),
        "not_calls": sum(1 for site in references if site not in call_sites),
        "unlisted_callers": unlisted,
    }
