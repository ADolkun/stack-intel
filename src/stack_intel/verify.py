"""``stack-intel verify``: the analyzers checked against each other and against the source.

Each check asserts a relation between analyzers, or between an analyzer and the
source text, never a count or a name copied from the code, so renames, aliases
and new routes keep it green. A code shape the analyzers do not model yet can
still fail a check, which is what the command is for.

Checks:

- the backend model, the routes scan and the docs report lose no content;
- every live route's ``file:line`` holds its handler's ``def`` and its id
  resolves there; for an endpoint read to no ``def`` it holds the registration,
  and for a route installed code defines the ``include_router`` call that
  mounts it;
- the library capture file equals what ``stack-intel capture`` records now (it
  starts the app, like ``capture`` and ``runtime-check``);
- the dependency map and the routes scan list the same routes;
- the JSX elements and TypeScript declarations equal the AST oracles
  (``oracles/jsx_oracle.cjs``, ``oracles/decl_oracle.cjs``);
- every module-level Python function and class is in the symbol index;
- every frontend call row points at a call of its kind;
- every matched backend row is a live route;
- the docs report is self-consistent: every reference sits on its line, every
  failing reference has a specific message, every ``ok`` route reference is a
  live route, the symbol index agrees with the code words, and the lookups
  agree with the report.

A check whose config tables are missing (``Check.needs``) is skipped, never
run against an empty side, so none passes vacuously.
Nor does one that needs the backend pass over an app that did not resolve.

Output is one line per check; a failing check lists up to 20 offending rows.

Exit codes: 0 every check passed or was skipped, 1 a check failed, 2 a check
could not run (an old interpreter, a missing frontend toolchain, an analyzer
error) and none failed, or every check was skipped.
"""

from __future__ import annotations

import argparse
import ast
import codecs
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from functools import cache, cached_property
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, override
from urllib.parse import quote, unquote

from stack_intel import code_paths, code_words, doc_check, doc_regions, git_ignores, problems, py_index, py_sources
from stack_intel.analysis_runtime import AnalysisFailed, AnalysisRuntime, FrontendFailed, InvalidRoot, NotAnalysed
from stack_intel.config import Config, ConfigFile, NotConfigured, table_names
from stack_intel.doc_commands import continues
from stack_intel.file_reads import read_regular_file, read_regular_text
from stack_intel.oracles import compare_facts
from stack_intel.router_bases import REGISTRATION_CALLS, call_argument, is_route_decorator
from stack_intel.terminal import printable_lines
from stack_intel.ts_bridge import (
    NEUTRAL_DIR,
    HelperError,
    Toolchain,
    ToolchainUnavailable,
    incomplete_toolchain_problem,
    neutral_environment,
    run_in_own_session,
)

if TYPE_CHECKING:
    from stack_intel.backend_model import BackendModel
    from stack_intel.cli import Context
    from stack_intel.doc_report import DocReport, Reference

ORACLES_DIR = Path(compare_facts.__file__).resolve().parent
ORACLE_TIMEOUT_S = 300
SHOWN = 20
WRAP_LINES = 8
# The contexts of references read from an agent's JSON file: a launched script, an allowed command.
JSON_CONTEXTS = frozenset({"project", "allow"})
# An email autolink `<a@b.c>` is read as the link `mailto:a@b.c`.
_MAILTO = "mailto:"

Status = Literal["pass", "fail", "error", "skipped"]


class CannotRun(Exception):
    """A check's prerequisite is missing; the message says what and how to fix it."""


@dataclass(frozen=True)
class Outcome:
    name: str
    status: Status
    detail: str
    rows: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """What a check found: a one-line ``detail`` and the rows that violate it."""

    detail: str
    rows: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Skip:
    reason: str


#
# Each function takes rows (the analyzers' JSON, or small readers of the
# source) and returns the rows that break the relation, so a test can break
# each one on its own.


def lost_content(diagnostics: Iterable[Mapping[str, Any]]) -> list[str]:
    return [
        f"{d.get('file') or '-'}: [{d['kind']}] {d['message']}"
        for d in diagnostics
        if d.get("category") == "content_lost"
    ]


def unregistered_limitations(kinds: Iterable[str]) -> list[str]:
    return sorted({kind for kind in kinds if kind not in problems.LIMITATION_KINDS})


# A lambda endpoint's id is `module:<lambda>@L<line>` (possibly nested in a qualname).
_LAMBDA_QUALNAME = re.compile(r"(?:^|\.)<lambda>@L(\d+)$")

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
Located = tuple[str, ast.stmt]


def _read_python(path: Path, repo_root: Path) -> tuple[str, ast.Module] | None:
    try:
        source = code_paths.decode_python(read_regular_file(path, repo_root))
        return source, code_paths.parse_python(source)
    except (OSError, LookupError, *code_paths.PARSE_ERRORS):
        return None


def find_definitions(
    backend_dir: Path,
    module: str,
    qualname: str,
    repo_root: Path,
    read: Callable[[Path, Path], tuple[str, ast.Module] | None] = _read_python,
) -> list[Located]:
    """``(file, node)`` for each definition of ``module:qualname`` under ``backend_dir``;
    ``<locals>`` steps into a function body and ``Class()`` (an instance) names the class.
    """
    base = backend_dir / Path(*module.split("."))
    path = base / "__init__.py" if base.is_dir() else base.with_suffix(".py")
    if not path.is_file() or (parsed := read(path, repo_root)) is None:
        return []
    body = parsed[1].body
    found: list[Definition] = []
    for part in qualname.split("."):
        if part == "<locals>":
            continue
        found = _definitions(body, part.removesuffix("()"))
        body = [statement for node in found for statement in node.body]
    return [(code_paths.rel_posix(path, repo_root), node) for node in found]


def _definitions(body: list[ast.stmt], name: str) -> list[Definition]:
    """The definitions of ``name`` in the scope whose statements are ``body``: in its
    blocks too (``if``, ``try``, …), but in no other function or class.
    """
    found: list[Definition] = []
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, py_index.CONTROL_FLOW):
            pending.extend(statement for inner in py_index.control_flow_bodies(node) for statement in inner)
        elif isinstance(node, Definition) and node.name == name:
            found.append(node)
    return found


def find_registrations(
    path: Path, repo_root: Path, read: Callable[[Path, Path], tuple[str, ast.Module] | None] = _read_python
) -> dict[int, list[str | None]]:
    """By the line a route registration in ``path`` starts on, the endpoint it passes, as written: of
    ``add_api_route(path, endpoint)`` or of a route decorator applied by hand (``app.get(path)(endpoint)``).
    None where the call names no endpoint.
    """
    if (parsed := read(path, repo_root)) is None:
        return {}
    source, tree = parsed
    found: dict[int, list[str | None]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if is_route_decorator(node.func):
            call, endpoint = node.func, node.args[0] if node.args else None
        elif isinstance(node.func, ast.Attribute) and node.func.attr in REGISTRATION_CALLS:
            call, endpoint = node, call_argument(node, 1, "endpoint")
        else:
            continue
        written = None if endpoint is None else py_sources.source_segment(source, endpoint)
        found.setdefault(call.lineno, []).append(None if written is None else " ".join(written.split()))
    return found


def _is_written(handler: str, endpoint: str | None) -> bool:
    """Whether the route map's ``handler`` for an endpoint it reads to no ``def`` is ``endpoint``:
    cut short with ``…`` where it is long, ``?`` where there is none.
    """
    if endpoint is None:
        return handler == "?"
    return endpoint.startswith(handler[:-1]) if handler.endswith("…") else endpoint == handler


def handler_location_problems(
    routes: Iterable[Mapping[str, Any]],
    read_line: Callable[[str, int], str],
    definitions: Callable[[str, str], Iterable[Located]],
    registrations: Callable[[str], Mapping[int, Sequence[str | None]]],
) -> list[str]:
    """A named handler's line holds its ``def`` (a class's ``class``) and its id resolves there (to one of
    its definitions, where it has several); a lambda endpoint has no ``def``, so
    its line is the one its id names and holds the ``lambda``; an endpoint the
    analysis reads to no ``def`` (``unresolved:``, as a callable object) is
    registered by a call that starts on its line; a route installed code defines
    has no ``def`` in the repository, so its line holds the ``include_router``
    call that mounts it.
    """
    wrong: list[str] = []
    for route in routes:
        where = f"{route['method']} {route['path']}"
        if route.get("library"):
            if not _holds_include(route["file"], route["line"], read_line):
                wrong.append(f"{where}: {route['file']}:{route['line']} is not an include_router call")
            continue
        if route["handler_id"].startswith("unresolved:"):
            passed = registrations(route["file"]).get(route["line"], ())
            if not any(_is_written(route["handler"], endpoint) for endpoint in passed):
                wrong.append(f"{where}: {route['file']}:{route['line']} does not register {route['handler']}")
            continue
        line = read_line(route["file"], route["line"])
        module, _, qualname = route["handler_id"].partition(":")
        lambda_id = _LAMBDA_QUALNAME.search(qualname)
        if lambda_id is not None:
            if int(lambda_id.group(1)) != route["line"] or not re.search(r"\blambda\b", line):
                wrong.append(f"{where}: lambda {route['handler_id']} at {route['file']}:{route['line']}")
            continue
        if not re.match(rf"\s*(?:(?:async\s+)?def|class)\s+{re.escape(route['handler'])}\b", line):
            wrong.append(f"{where}: {route['file']}:{route['line']} is {line.strip()!r}")
            continue
        if (route["file"], route["line"]) not in {(file, node.lineno) for file, node in definitions(module, qualname)}:
            wrong.append(
                f"{where}: handler_id {route['handler_id']} does not resolve to {route['file']}:{route['line']}"
            )
    return wrong


def _holds_include(file: str, line: int, read_line: Callable[[str, int], str]) -> bool:
    """An ``include_router`` call starts on ``line``: it names the call, or it is the
    receiver of a method chain whose next line does.
    """
    text = read_line(file, line)
    if re.search(r"\binclude_router\b", text):
        return True
    try:
        following = read_line(file, line + 1)
    except IndexError:
        return False
    return bool(re.fullmatch(r"\s*[\w.]+\s*", text) and re.match(r"\s*\.\s*include_router\b", following))


def route_set_differences(
    di_routes: Iterable[Mapping[str, Any]], scan_routes: Iterable[Mapping[str, Any]]
) -> list[str]:
    di = {(r["method"], r["path"], r["handler_id"]) for r in di_routes}
    scan = {(r["method"], r["path"], r["handler_id"]) for r in scan_routes}
    return [f"only in the dependency map: {' '.join(key)}" for key in sorted(di - scan)] + [
        f"only in the routes scan: {' '.join(key)}" for key in sorted(scan - di)
    ]


def stray_matched_backends(routes: Mapping[str, Any]) -> list[str]:
    """Matched backend rows that are not among the live backend routes."""

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["method"], row["path"], row["handler"], row["file"], row["line"])

    live = {key(r) for r in (*routes["backend_routes"], *routes.get("library_routes", ()))}
    return [
        f"{m['backend']['method']} {m['backend']['path']} -> {m['backend']['file']}:{m['backend']['line']}"
        for m in routes["matches"]
        if key(m["backend"]) not in live
    ]


def unindexed_definitions(
    indexed: Iterable[tuple[str, str, int]], expected: Iterable[tuple[str, str, int]]
) -> list[str]:
    return [f"{file}:{line}: {name}" for file, name, line in sorted(set(expected) - set(indexed))]


# A WebSocket row points at the start of its URL expression: a string or
# template literal, a name or call (`getWsBaseUrl() + "/ws/…"`), or a parenthesis.
_EXPRESSION_START = re.compile(r"[`'\"(A-Za-z_$]")
_CLIENT_KINDS = frozenset({"call", "options", "instance", "global", "method"})


def call_site_problem(call: Mapping[str, Any], read_line: Callable[[str, int], str]) -> str | None:
    r"""Why ``call`` does not point at a call of its kind, or None.

    Positions only, never names: an aliased import is still a client call.
    A client or builder row carries the callee as written and the line and
    column it starts at, which may be a later line than the call's own
    (``api\n  .get(…)``), so the source must hold that text there.
    """
    kind = call["kind"]
    if kind in _CLIENT_KINDS and not call["client"]:
        return f"{kind} row without a client"
    if kind == "builder" and not call["builder"]:
        return "builder row without a builder"
    if kind == "websocket":
        if call["client"] or call["builder"]:
            return "websocket row attributed to a client or builder"
        text = read_line(call["file"], call["line"])
        column = call["column"]
        if not 1 <= column <= len(text):
            return f"column {column} is outside the line ({len(text)} characters)"
        if not _EXPRESSION_START.match(text, column - 1):
            return f"column {column} does not start a URL expression: {text.strip()!r}"
        return None
    callee, line, column = call.get("callee"), call.get("callee_line"), call.get("callee_column")
    if not callee or line is None or column is None:
        return f"{kind} row without callee/callee_line/callee_column"
    if line < call["line"]:
        return f"callee_line {line} is before the call's line {call['line']}"
    text = read_line(call["file"], line)
    if not 1 <= column <= len(text):
        return f"callee_column {column} is outside line {line} ({len(text)} characters)"
    if not text.startswith(callee, column - 1):
        return f"callee {callee!r} is not at {line}:{column}: {text.strip()!r}"
    return None


def call_site_problems(calls: Iterable[Mapping[str, Any]], read_line: Callable[[str, int], str]) -> list[str]:
    return [
        f"{call['file']}:{call['line']}:{call['column']} ({call['kind']}): {found}"
        for call in calls
        if (found := call_site_problem(call, read_line)) is not None
    ]


def _between_backticks(text: str, line: str) -> bool:
    """``text`` sits between two backticks of ``line``. Any two neighbours
    count, not CommonMark's pairing: a span may open on the line before, and
    an escaped backtick outside a span shifts the pairs.
    """
    return any(text in part for part in line.split("`")[1:-1])


# A reference's text is a whole token of its line: what a doc writes next to it
# is white space, a quote, a bracket or punctuation, never more of a word, URL or path.
_TOKEN_BEFORE = r"(?<![^\s\"'`<>()\[\]{},;=|])"  # noqa: S105 -- a pattern over a doc's text
_TOKEN_AFTER = r"(?![^\s\"'`<>()\[\]{},;:.!?|\\])"  # noqa: S105 -- a pattern over a doc's text


def _token_pattern(text: str) -> re.Pattern[str]:
    return re.compile(_TOKEN_BEFORE + re.escape(text) + _TOKEN_AFTER)


def _holds_token(text: str, line: str) -> bool:
    return _token_pattern(text).search(line) is not None


def _starts_on_line(text: str, lines: Sequence[str], line: int) -> bool:
    """``text`` starts on 1-based ``line``, where any whitespace in it may be a
    line break (a code span or link may wrap), after a backslash in a shell
    command. A shell command may continue over any number of lines.
    """
    if _holds_token(text, lines[line - 1]):
        return True
    words = text.split()
    if len(words) < 2:
        return False
    pattern = re.compile(_TOKEN_BEFORE + r"(?:\s*\\)?\s+".join(re.escape(word) for word in words) + _TOKEN_AFTER)
    end = line
    while end < len(lines) and continues(lines[end - 1]):
        end += 1
    found = pattern.search("\n".join(lines[line - 1 : max(line - 1 + WRAP_LINES, end)]))
    return found is not None and found.start() < len(lines[line - 1])


_DEFINITION = re.compile(r"^ {0,3}\[((?:[^\]\\]|\\.)+)\]:[ \t]*\n?[ \t]*(<[^>\n]*>|\S+)", re.MULTILINE)
_INLINE_DESTINATION = re.compile(r"\(\s*(<[^>\n]*>|(?:[^\s()\\]|\\.|\((?:[^\s()\\]|\\.)*\))*)")
_REFERENCE_LABEL = re.compile(r"\[((?:[^\]\\]|\\.)*)\]")


def _label(text: str) -> str:
    return " ".join(text.casefold().split())


def _bare(destination: str) -> str:
    return destination[1:-1] if destination.startswith("<") else destination


def _link_definitions(lines: Sequence[str]) -> dict[str, str]:
    """Reference definitions by normalized label; the first of a label wins."""
    out: dict[str, str] = {}
    for found in _DEFINITION.finditer("\n".join(lines)):
        out.setdefault(_label(found.group(1)), _bare(found.group(2)))
    return out


def _closing_bracket(text: str, start: int) -> int | None:
    depth = 0
    i = start
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _link_destinations_opened_on(lines: Sequence[str], line: int, definitions: Mapping[str, str]) -> Iterator[str]:
    """Destinations of the links and images whose ``[`` is on 1-based ``line``.
    The link may close on a later line, and a reference-style one takes its
    destination from a definition elsewhere in the document.
    """
    window = "\n".join(lines[line - 1 : line - 1 + WRAP_LINES])
    for opener in re.finditer(r"(?<!\\)\[", window):
        if opener.start() >= len(lines[line - 1]):
            break
        close = _closing_bracket(window, opener.start())
        if close is None:
            continue
        text = window[opener.start() + 1 : close]
        inline = _INLINE_DESTINATION.match(window, close + 1)
        if inline is not None:
            yield _bare(inline.group(1))
            continue
        label = _REFERENCE_LABEL.match(window, close + 1)
        key = _label(label.group(1) or text) if label else _label(text)
        if key in definitions:
            yield definitions[key]


def _link_opens_on_line(text: str, lines: Sequence[str], line: int) -> bool:
    return any(
        text in (destination, unquote(destination))
        for destination in _link_destinations_opened_on(lines, line, _link_definitions(lines))
    )


class _StartTags(HTMLParser):
    """The attribute values of the tags that open on the first line fed, their
    character references converted as a browser reads them.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: list[str] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.getpos()[0] == 1:
            self.values.extend(value for _, value in attrs if value is not None)


def _html_attribute_opens_on_line(text: str, lines: Sequence[str], line: int) -> bool:
    """``text`` is an attribute value, percent-decoded or not, of an HTML tag whose ``<`` is on
    1-based ``line``; the attribute itself may follow on a later line.
    """
    tags = _StartTags()
    try:
        tags.feed("\n".join(lines[line - 1 : line - 1 + WRAP_LINES]))
        tags.close()
    except AssertionError:
        return False
    return any(text in (value, unquote(value)) for value in tags.values)


_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
# `"$CLAUDE_PROJECT_DIR"/x.sh`: a reference to a launched script is read without the quotes.
_QUOTED_VARIABLE = re.compile(r'"(\$\{?\w+(?::?-[^}"]*)?\}?)"/')


def _in_json_string(text: str, line: str) -> bool:
    """``text`` is a token of a JSON string value of ``line`` as decoded, escapes and all."""
    for literal in _JSON_STRING.finditer(line):
        if line[literal.end() :].lstrip().startswith(":"):
            continue
        try:
            value = json.loads(literal.group())
        except ValueError:
            continue
        if _holds_token(text, value) or _holds_token(text, _QUOTED_VARIABLE.sub(r"\1/", value)):
            return True
    return False


def _region_on_marker(ref: Reference, line: str) -> bool:
    """A region's reference sits on a marker: its begin marker for a generated
    region, a marker the finding names for a marker problem.
    """
    marker = doc_regions.marker_from_html(line.strip(), ref.line, level=0)
    if marker is None:
        return False
    if ref.text == "marker":
        detail = ref.detail or ""
        return repr(marker.name) in detail or (not marker.name and "names no kind" in detail)
    return marker.verb == "begin" and ref.text == " ".join((marker.name, *marker.args, "region"))


def reference_on_its_line(ref: Reference, lines: Sequence[str]) -> bool:
    """The reference's text, as written, starts on its reported line. Symbols,
    and paths outside a fence, are read only from code spans, so their text
    must sit between backticks there: the same word in prose would pass a
    wrong line. A link's text is the decoded href, so the line may hold it
    percent-encoded. A Markdown link's line is where its ``[`` opens: its
    destination may follow on a later line, or sit in a definition.
    """
    line = lines[ref.line - 1]
    if ref.kind == "region":
        return _region_on_marker(ref, line)
    if ref.context in JSON_CONTEXTS:
        return _in_json_string(ref.text, line)
    if ref.kind == "symbol" or (ref.kind == "path" and ref.context != "fence"):
        return _between_backticks(ref.text, line)
    if ref.kind == "link" and ref.context == "html":
        return _html_attribute_opens_on_line(ref.text, lines, ref.line)
    if _starts_on_line(ref.text, lines, ref.line):
        return True
    if ref.kind != "link":
        return False
    return (
        _holds_token(quote(ref.text, safe="/#?&=:.-_~%"), line)
        or _link_opens_on_line(ref.text, lines, ref.line)
        or (ref.text.startswith(_MAILTO) and f"<{ref.text.removeprefix(_MAILTO)}>" in line)
    )


def misplaced_references(docs: Mapping[str, Any], read_lines: Callable[[str], Sequence[str]]) -> list[str]:
    out: list[str] = []
    for doc, entry in docs.items():
        lines = read_lines(doc)
        out.extend(
            f"{doc}:{ref.line}: {ref.kind} {ref.text!r}"
            for ref in entry.references
            if not 1 <= ref.line <= len(lines) or not reference_on_its_line(ref, lines)
        )
    return out


def generic_failures(references: Iterable[Any], message: Callable[[Any], str]) -> list[str]:
    """Failing references whose finding says no more than ``<kind> <status>``."""
    return [
        f"{ref.doc}:{ref.line}: {ref.kind} {ref.status}"
        for ref in references
        if ref.broken and (not ref.detail or message(ref).startswith(f"{ref.kind} {ref.status}"))
    ]


def stray_route_references(di_routes: Iterable[Mapping[str, Any]], references: Iterable[Any]) -> list[str]:
    """``ok`` route references whose handler locations are not a live route's,
    or whose target is not one of the routes defined there.
    """
    by_location: dict[str, set[str]] = {}
    for r in di_routes:
        by_location.setdefault(f"{r['file']}:{r['line']}", set()).add(f"{r['method']} {r['path']}")

    def live_at(ref: Reference) -> bool:
        if not ref.defined_in or any(where not in by_location for where in ref.defined_in):
            return False
        return ref.target in set().union(*(by_location[where] for where in ref.defined_in))

    return [
        f"{ref.doc}:{ref.line}: {ref.text} -> {ref.target} {list(ref.defined_in)}"
        for ref in references
        if ref.kind == "route" and ref.status == "ok" and not live_at(ref)
    ]


def lookup_disagreements(report: DocReport) -> list[str]:
    """The lookups answer from the report: a checked ``ok`` route and symbol
    mention is found by its own query, and a doc's inbound links include the
    docs that link to it.
    """
    from stack_intel import doc_queries

    out: list[str] = []
    refs = sorted(report.references(), key=lambda r: (r.doc, r.line, r.text))

    route = next((r for r in refs if r.kind == "route" and r.status == "ok" and r.defined_in), None)
    if route is not None and route.target is not None:
        found = doc_queries.doc_refs_lookup(report, route=route.target, limit=None)
        mentions = {(m["file"], m["line"], m["text"]) for m in found.mentions.items} if found.mentions else set()
        if not found.definitions or not found.definitions.items:
            out.append(f"route {route.target}: the lookup finds no live route")
        if (route.doc, route.line, route.text) not in mentions:
            out.append(f"route {route.target}: the lookup misses the mention at {route.doc}:{route.line}")

    symbol = next((r for r in refs if r.kind == "symbol" and r.checked and r.status == "ok" and r.defined_in), None)
    if symbol is not None and symbol.target is not None:
        found = doc_queries.doc_refs_lookup(report, symbol=symbol.target, limit=None)
        defined = {f"{d['file']}:{d['line']}" for d in found.definitions.items} if found.definitions else set()
        mentions = {(m["file"], m["line"], m["text"]) for m in found.mentions.items} if found.mentions else set()
        if not set(symbol.defined_in) <= defined:
            out.append(f"symbol {symbol.target}: the lookup misses a definition of {list(symbol.defined_in)}")
        if (symbol.doc, symbol.line, symbol.text) not in mentions:
            out.append(f"symbol {symbol.target}: the lookup misses the mention at {symbol.doc}:{symbol.line}")

    for target, linkers in sorted(report.inbound.items()):
        if target not in report.docs or not linkers:
            continue
        found = doc_queries.doc_refs_lookup(report, doc=target, limit=None)
        inbound = {row["file"] for row in found.inbound.items} if found.inbound else set()
        if not {doc for doc, _ in linkers} <= inbound:
            out.append(
                f"doc {target}: the lookup misses inbound links from {sorted({d for d, _ in linkers} - inbound)}"
            )
        break
    return out


class Subject:
    """The analyzers' results for one checkout, each computed once."""

    def __init__(self, runtime: AnalysisRuntime) -> None:
        self.runtime = runtime
        self.repo_root = runtime.repo_root

    @cached_property
    def config(self) -> Config:
        return self.runtime.config("verify")

    @cached_property
    def backend_dir(self) -> Path:
        return self.repo_root / self.config.require_backend().root

    @cached_property
    def visible(self) -> frozenset[str]:
        return frozenset(self.runtime.analyzers.list_repo_files(self.repo_root).files)

    @cached_property
    def model(self) -> BackendModel:
        return self.runtime.get_backend_model()

    @cached_property
    def why_no_app(self) -> str | None:
        backend = self.config.backend
        if backend is None or backend.source == "capture":
            return None
        return problems.why_no_app(problem.as_dict() for problem in self.model.diagnostics)

    @cached_property
    def di(self) -> Mapping[str, Any]:
        return self.runtime.get_di()

    @cached_property
    def toolchain(self) -> Toolchain:
        toolchain = self.runtime.toolchain()
        if not toolchain.available:
            problem = incomplete_toolchain_problem(toolchain)
            raise CannotRun(f"the frontend toolchain is unavailable: {problem.message}. Fix: {problem.fix}")
        return toolchain

    @cached_property
    def routes(self) -> Mapping[str, Any]:
        _ = self.toolchain
        result = self.runtime.get_routes()
        missing = self.runtime.routes_frontend_problem()
        if missing is not None:
            raise CannotRun(f"the frontend was not analyzed: {missing.message}. Fix: {missing.fix}")
        return result

    @cached_property
    def report(self) -> DocReport:
        report = self.runtime.get_doc_report().report
        if empty := doc_check.empty_scope(self.runtime, self.config, report):
            raise CannotRun(". Fix: ".join(empty))
        return report

    def read_line(self, rel: str, line: int) -> str:
        return self.read_lines(rel)[line - 1]

    def read_lines(self, rel: str) -> list[str]:
        """A code file's lines, decoded as the analyzer of its language decodes it."""
        path = self.repo_root / rel
        data = read_regular_file(path, self.repo_root)
        if path.suffix == ".py":
            text = code_paths.decode_python(data)
        else:
            utf16 = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
            text = data.decode("utf-16" if utf16 else "utf-8-sig", "replace")
        return code_paths.split_source_lines(text)

    def read_doc_lines(self, rel: str) -> list[str]:
        """A doc's lines: the docs check reads every doc as UTF-8, whatever it is named."""
        return code_paths.split_source_lines(
            read_regular_text(self.repo_root / rel, self.repo_root, encoding="utf-8-sig")
        )


def check_backend_content(s: Subject) -> Verdict:
    lost = lost_content(p.as_dict() for p in s.model.diagnostics)
    unknown = unregistered_limitations(p.kind for p in s.model.limitations)
    rows = lost + [f"limitation kind not registered: {kind}" for kind in unknown]
    return Verdict(f"{len(s.model.routes)} routes, {len(s.model.limitations)} limitations", rows)


def check_handler_locations(s: Subject) -> Verdict:
    if not s.model.routes:
        return Verdict("the app has no live routes", ["no live routes: is backend.app right?"])
    rows = [
        {
            "method": r.method,
            "path": r.path,
            "handler": r.handler,
            "handler_id": r.handler_id,
            "file": r.file,
            "line": r.line,
            "library": r.library,
        }
        for r in s.model.routes
    ]

    # Each file is read, split and parsed once, however many of its routes are asked about.
    read = cache(_read_python)
    lines = cache(s.read_lines)

    def registrations(rel: str) -> dict[int, list[str | None]]:
        return find_registrations(s.repo_root / rel, s.repo_root, read)

    wrong = handler_location_problems(
        rows,
        lambda rel, line: lines(rel)[line - 1],
        lambda module, qualname: find_definitions(s.backend_dir, module, qualname, s.repo_root, read),
        cache(registrations),
    )
    return Verdict(f"{len(rows)} routes", wrong)


def check_di_matches_routes(s: Subject) -> Verdict:
    scan = [*s.routes["backend_routes"], *s.routes["library_routes"]]
    return Verdict(f"{len(s.di['routes'])} routes in both", route_set_differences(s.di["routes"], scan))


def check_routes_content(s: Subject) -> Verdict:
    return Verdict(
        f"{len(s.routes['frontend_calls'])} frontend calls",
        lost_content(s.routes["diagnostics"]),
    )


def check_call_sites(s: Subject) -> Verdict:
    calls = s.routes["frontend_calls"]
    return Verdict(f"{len(calls)} frontend calls", call_site_problems(calls, s.read_line))


def check_matched_backends_are_live(s: Subject) -> Verdict:
    return Verdict(f"{len(s.routes['matches'])} matches", stray_matched_backends(s.routes))


def check_library_capture(s: Subject) -> Verdict:
    from stack_intel import capture, runner

    backend = s.config.require_backend()
    configured = s.config.require_capture()
    try:
        python = runner.interpreter(None, configured, s.repo_root)
    except runner.OracleRunError as exc:
        raise CannotRun(
            f"{exc}. Fix: install the backend's dependencies so the interpreter exists, for example "
            f"`uv sync --locked` in {backend.root}"
        ) from exc
    note = None
    try:
        if backend.source == "capture":
            made = capture.capture_app_routes(s.repo_root, backend, configured, python)
            different, note = capture.check_app_routes(s.repo_root, backend, configured, made)
        else:
            made, _ = capture.make_capture(s.repo_root, backend, configured, python)
            different = capture.compare(s.repo_root / configured.file, made, s.repo_root)
    except (capture.CaptureError, runner.OracleRunError) as exc:
        raise CannotRun(str(exc)) from exc
    if "app_routes" in made:
        detail = f"{configured.file}: {len(made['app_routes']['routes'])} captured app routes"
        return Verdict(detail if note is None else f"{detail}; note: {note}", different)
    routes = sum(len(include["routes"]) for include in made["includes"])
    detail = (
        f"{configured.file}: {len(made['includes'])} includes ({routes} routes), {len(made['dependencies'])} "
        "dependencies"
    )
    return Verdict(detail, different)


def run_oracle(runtime: Sequence[str], script: Path, args: Sequence[str]) -> None:
    """Run an oracle script; ``runtime`` is `Toolchain.runtime_argv`.

    An oracle runs the TypeScript compiler as a child, so it gets a session of
    its own and a timeout kills both. Like the helper, it is not started in the
    repository, where Bun would read settings; its arguments are absolute paths.
    """
    try:
        proc = run_in_own_session(
            [*runtime, str(script), *args], timeout=ORACLE_TIMEOUT_S, cwd=str(NEUTRAL_DIR), env=neutral_environment()
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CannotRun(f"{script.name} could not run ({type(exc).__name__}: {exc})") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()[-1500:]
        raise CannotRun(f"{script.name} exited with code {proc.returncode}: {tail}")


def _visible_list(directory: str, s: Subject) -> Path:
    path = Path(directory) / "visible.json"
    path.write_text(json.dumps(sorted(s.visible)), encoding="utf-8")
    return path


def _oracle_rows(path: Path, key: str) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))[key]


def comparison_rows(result: Mapping[str, Any]) -> list[str]:
    rows = [f"only in the oracle: {k}" for k in result["missing"]]
    rows += [f"only in the tool: {k}" for k in result["extra"]]
    for field_name, items in result["mismatches"].items():
        rows += [f"{key}: {field_name} oracle {want!r}, tool {got!r}" for key, want, got in items]
    return rows


def check_jsx_oracle(s: Subject) -> Verdict:
    from stack_intel import jsx_usage

    toolchain = s.toolchain
    frontend_root = s.config.require_frontend().root
    found: list[problems.Problem] = []
    facts = s.runtime.facts_cache()
    try:
        tool_rows = jsx_usage.all_jsx_elements(
            Path(frontend_root),
            facts=facts,
            repo_root=s.repo_root,
            frontend_root=frontend_root,
            include_tests=True,
            problems=found,
            visible=s.visible,
        )
    except (ToolchainUnavailable, HelperError, jsx_usage.JsxRootError) as exc:
        raise CannotRun(str(exc)) from exc
    with tempfile.TemporaryDirectory(prefix="stack-intel-verify-") as tmp:
        out = Path(tmp) / "jsx.json"
        run_oracle(
            toolchain.runtime_argv(),
            ORACLES_DIR / "jsx_oracle.cjs",
            [
                str(toolchain.typescript_dir),
                str(s.repo_root),
                frontend_root,
                str(s.repo_root / frontend_root),
                str(out),
                "",
                str(_visible_list(tmp, s)),
            ],
        )
        oracle_rows = [compare_facts.jsx_row(r) for r in _oracle_rows(out, "elements") if r["file"] in s.visible]
    tool = [
        {
            "file": r.file,
            "tag": r.tag,
            "line": r.line,
            "column": r.column,
            "kind": r.kind,
            "parent": r.parent,
            "is_test": r.is_test,
        }
        for r in tool_rows
    ]
    result = compare_facts.compare(oracle_rows, tool, ("file", "line", "column", "tag"), compare_facts.JSX_FIELDS)
    return Verdict(f"{result['tool']} elements", comparison_rows(result))


def check_declaration_oracle(s: Subject) -> Verdict:
    toolchain = s.toolchain
    frontend_root = s.config.require_frontend().root
    found: list[problems.Problem] = []
    try:
        decls = s.runtime.symbol_index().typescript_decls(found)
    except (ToolchainUnavailable, HelperError) as exc:
        raise CannotRun(str(exc)) from exc
    tool = [{"file": rel, **vars(decl), "is_test": code_paths.is_test_path(rel)} for rel, decl in decls]
    with tempfile.TemporaryDirectory(prefix="stack-intel-verify-") as tmp:
        out = Path(tmp) / "decls.json"
        run_oracle(
            toolchain.runtime_argv(),
            ORACLES_DIR / "decl_oracle.cjs",
            [
                str(toolchain.typescript_dir),
                str(s.repo_root / frontend_root),
                str(out),
                str(s.repo_root),
                str(_visible_list(tmp, s)),
            ],
        )
        oracle_rows = [compare_facts.decl_row(r) for r in _oracle_rows(out, "decls") if r["file"] in s.visible]
    result = compare_facts.compare(
        oracle_rows,
        [compare_facts.decl_row(r) for r in tool],
        ("file", "line", "column", "name"),
        compare_facts.DECL_FIELDS,
    )
    return Verdict(f"{result['tool']} declarations", comparison_rows(result))


def python_definitions(path: Path, root: Path) -> list[tuple[str, int]] | None:
    """``(name, line)`` of the module-level functions and classes of one file, read by Python's
    own decoder and parser (PEP 263, BOM), or None when Python rejects the file. A file that
    cannot be read gives ``[]``, so the index's lost content on it still fails the check, and so
    does source over the parse limit, which the index reports as a limitation.
    """
    try:
        data = read_regular_file(path, root)
    except OSError:
        return []
    if len(data) > code_paths.MAX_PARSE_SIZE:
        return []
    try:
        tree = ast.parse(data)
    except code_paths.PARSE_ERRORS:
        return None
    return [
        (node.name, node.lineno)
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    ]


def git_python_files(root: Path) -> list[str]:
    """The ``.py`` and ``.pyi`` files git lists, tracked or untracked and not ignored: a listing
    of its own, so a walk that misses every file cannot skip the check.
    """
    found = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", *git_ignores.listing_rules(root), "--", "*.py", "*.pyi"],
        cwd=root,
        env=code_paths.git_environment(),
        capture_output=True,
        check=False,
        creationflags=code_paths.GIT_CREATIONFLAGS,
    )
    if found.returncode != 0:
        raise CannotRun(f"git ls-files failed: {found.stderr.decode(errors='replace').strip()}")
    return [rel for rel in found.stdout.decode(errors="surrogateescape").split("\0") if rel]


def unscanned_files(indexed_files: AbstractSet[str], scanned: AbstractSet[str]) -> list[str]:
    return [f"{rel}: in the index, but the check's scan did not read it" for rel in sorted(indexed_files - scanned)]


def lost_python_content(diagnostics: Iterable[Mapping[str, Any]], rejected: AbstractSet[str]) -> list[str]:
    """Lost content of the symbol index, but for files Python itself rejects: the index can do no
    better there, so those are limitations, not discrepancies.
    """
    return lost_content(d for d in diagnostics if d.get("file") not in rejected)


def check_python_index(s: Subject) -> Verdict | Skip:
    found: list[problems.Problem] = []
    indexed = {(rel, symbol.name, symbol.line) for rel, symbol in s.runtime.symbol_index().python_symbols(found)}
    expected: set[tuple[str, str, int]] = set()
    rejected: set[str] = set()
    scanned: set[str] = set()
    walk: list[problems.Problem] = []
    for source in code_paths.iter_source_files(
        s.repo_root, code_paths.PY_SUFFIXES, s.repo_root, walk, visible=s.visible
    ):
        scanned.add(source.rel)
        definitions = python_definitions(source.path, s.repo_root)
        if definitions is None:
            rejected.add(source.rel)
            continue
        expected.update((source.rel, name, line) for name, line in definitions)
    rows = (
        lost_python_content((p.as_dict() for p in found), rejected)
        + unindexed_definitions(indexed, expected)
        + unscanned_files({rel for rel, _, _ in indexed}, scanned)
    )
    if not expected and not rows:
        if any(python_definitions(s.repo_root / rel, s.repo_root) for rel in git_python_files(s.repo_root)):
            rows = ["git lists Python files with module-level definitions, the check's scan found none"]
        else:
            return Skip("git lists no Python file with a module-level function or class")
    detail = f"{len(expected)} module-level definitions"
    if rejected:
        detail += f"; files Python rejects, counted as limitations: {len(rejected)}"
    return Verdict(detail, rows)


def check_docs_content(s: Subject) -> Verdict:
    report = s.report
    return Verdict(f"{len(report.docs)} docs", lost_content(p.as_dict() for p in report.diagnostics))


def check_docs_reference_lines(s: Subject) -> Verdict:
    report = s.report
    return Verdict(
        f"{sum(len(e.references) for e in report.docs.values())} references",
        misplaced_references(report.docs, s.read_doc_lines),
    )


def check_docs_failure_messages(s: Subject) -> Verdict:
    from stack_intel import doc_refs

    report = s.report
    broken = [r for r in report.references() if r.broken]
    return Verdict(
        f"{len(broken)} failing references", generic_failures(report.references(), doc_refs.reference_message)
    )


def check_docs_routes_are_live(s: Subject) -> Verdict:
    report = s.report
    refs = [r for r in report.references() if r.kind == "route" and r.status == "ok"]
    return Verdict(f"{len(refs)} ok route references", stray_route_references(s.di["routes"], report.references()))


def absent_code_words(symbols: Iterable[Any], read: Callable[[str], bytes]) -> list[str]:
    """Python definitions the symbol index holds that are not identifier words of their file."""
    by_file: dict[str, set[str]] = {}
    for row in symbols:
        if row.language == "python":
            by_file.setdefault(row.file, set()).add(row.name)
    absent: list[str] = []
    for rel, names in sorted(by_file.items()):
        words, found = code_words.code_words_from_bytes(rel, read(rel))
        if found:
            absent.extend(f"{rel}: [{p.kind}] {p.message}" for p in found)
            continue
        absent.extend(f"{rel}: {name}" for name in sorted(names - words.words))
    return absent


def check_docs_code_words(s: Subject) -> Verdict:
    """The symbol check's two sources agree: a definition the index holds in a
    tracked Python file is also an identifier word of that file.
    """
    files = {row.file for row in s.report.symbols if row.language == "python"}
    return Verdict(
        f"{len(files)} files with Python symbols",
        absent_code_words(s.report.symbols, lambda rel: read_regular_file(s.repo_root / rel, s.repo_root)),
    )


def check_docs_lookups(s: Subject) -> Verdict:
    return Verdict("route, symbol and doc lookups", lookup_disagreements(s.report))


@dataclass(frozen=True)
class Check:
    name: str
    run: Callable[[Subject], Verdict | Skip]
    needs: tuple[str, ...] = ()  # config tables, `backend.capture` included


BACKEND = ("backend",)
BOTH_SIDES = ("backend", "frontend", "frontend.clients")
FRONTEND = ("frontend",)
DOCS = ("docs",)
# The two docs checks that compare the report with the backend analysis.
DOCS_AND_BACKEND = ("docs", "backend")

CHECKS: tuple[Check, ...] = (
    Check("backend-content", check_backend_content, BACKEND),
    Check("handler-locations", check_handler_locations, BACKEND),
    Check("python-index", check_python_index),
    Check("routes-content", check_routes_content, BOTH_SIDES),
    Check("di-matches-routes", check_di_matches_routes, BOTH_SIDES),
    Check("call-sites", check_call_sites, BOTH_SIDES),
    Check("matched-backends-are-live", check_matched_backends_are_live, BOTH_SIDES),
    Check("library-capture", check_library_capture, ("backend.capture",)),
    Check("jsx-oracle", check_jsx_oracle, FRONTEND),
    Check("declaration-oracle", check_declaration_oracle, FRONTEND),
    Check("docs-content", check_docs_content, DOCS),
    Check("docs-reference-lines", check_docs_reference_lines, DOCS),
    Check("docs-failure-messages", check_docs_failure_messages, DOCS),
    Check("docs-routes-are-live", check_docs_routes_are_live, DOCS_AND_BACKEND),
    Check("docs-code-words", check_docs_code_words, DOCS_AND_BACKEND),
    Check("docs-lookups", check_docs_lookups, DOCS),
)


CAPTURED_SKIP = 'captured app ([backend] source = "capture")'


def run_check(check: Check, subject: Subject) -> Outcome:
    try:
        if missing := subject.config.missing(*check.needs):
            return Outcome(check.name, "skipped", f"the config has no {table_names(missing, 'or')} table")
        # With no live route, a check that compares with the routes would pass over nothing.
        if {"backend", "backend.capture"}.intersection(check.needs) and (unresolved := subject.why_no_app):
            return Outcome(check.name, "error", unresolved)
        verdict = check.run(subject)
        if isinstance(verdict, Skip):
            return Outcome(check.name, "skipped", verdict.reason)
    except NotConfigured as exc:
        return Outcome(check.name, "skipped", f"the config has no {table_names(exc.tables, 'or')} table")
    except NotAnalysed:
        return Outcome(check.name, "skipped", CAPTURED_SKIP)
    except CannotRun as exc:
        return Outcome(check.name, "error", str(exc))
    except FrontendFailed as exc:
        return Outcome(check.name, "error", f"{exc.problem.message}. Fix: {exc.problem.fix}")
    except AnalysisFailed as exc:
        return Outcome(check.name, "error", exc.message)
    except (InvalidRoot, OSError, UnicodeDecodeError) as exc:
        return Outcome(check.name, "error", f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 -- one check's bug is its error; the rest still run
        detail = f"failed unexpectedly at {problems.crash_site(exc)}: {type(exc).__name__}: {exc}"
        return Outcome(check.name, "error", detail)
    return Outcome(check.name, "fail" if verdict.rows else "pass", verdict.detail, tuple(verdict.rows))


def verify(runtime: AnalysisRuntime, checks: Sequence[Check] = CHECKS) -> list[Outcome]:
    subject = Subject(runtime)
    return [run_check(check, subject) for check in checks]


def exit_code(outcomes: Iterable[Outcome]) -> int:
    statuses = {o.status for o in outcomes}
    return 1 if "fail" in statuses else 2 if "error" in statuses or statuses == {"skipped"} else 0


def render(outcomes: Sequence[Outcome]) -> str:
    width = max((len(o.name) for o in outcomes), default=0)
    lines: list[str] = []
    for outcome in outcomes:
        lines.append(f"{outcome.status.upper():<7} {outcome.name:<{width}}  {outcome.detail.splitlines()[0]}")
        lines.extend(f"          {row}" for row in outcome.rows[:SHOWN])
        if len(outcome.rows) > SHOWN:
            lines.append(f"          ... {len(outcome.rows) - SHOWN} more")
        lines.extend(f"          {extra}" for extra in outcome.detail.splitlines()[1:])
    captured = [o.name for o in outcomes if o.status == "skipped" and o.detail == CAPTURED_SKIP]
    if captured:
        lines.append(
            f"verify: skipped {', '.join(captured)}: they check the static backend analysis, which a captured app "
            "does not build (library-capture checks the captured route table)"
        )
    counts = {status: sum(1 for o in outcomes if o.status == status) for status in ("pass", "fail", "error", "skipped")}
    lines.append(
        f"verify: {len(outcomes)} checks, {counts['pass']} passed, {counts['fail']} failed, "
        f"{counts['error']} could not run, {counts['skipped']} skipped"
    )
    return printable_lines(lines)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("only", nargs="*", metavar="check", help="run only these checks (default: all)")


def run(args: argparse.Namespace, context: Context) -> int:
    known = {check.name: check for check in CHECKS}
    unknown = [name for name in args.only if name not in known]
    if unknown:
        print(f"verify: unknown check {unknown[0]!r}; choose from {', '.join(known)}", file=sys.stderr)
        return 2
    runtime = AnalysisRuntime(context.repo_root, ConfigFile.locate(context.repo_root, args.config), [])
    if not runtime.runtime_compatible():
        running, required = runtime.runtime_versions()
        print(
            f"verify: Python {running} is older than the backend's {required}; run with Python >={required}",
            file=sys.stderr,
        )
        return 2
    outcomes = verify(runtime, [known[name] for name in args.only] or CHECKS)
    print(render(outcomes))
    if outcomes and all(outcome.status == "skipped" for outcome in outcomes):
        print("verify: no check applies to this config", file=sys.stderr)
    return exit_code(outcomes)
