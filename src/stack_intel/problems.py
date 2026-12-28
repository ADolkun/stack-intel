"""Diagnostics, limitations and the interpreter floor shared by every analyzer.

A *diagnostic* means content was lost or a resolver failed: it sets
``complete: false``. A *limitation* is a known blind spot that leaves the
result usable: it never changes ``complete``. Every kind is registered here so
a test can check that each emitted kind is documented in docs/tools.md
("Diagnostic kinds", "Limitation kinds").
"""

from __future__ import annotations

import re
import sys
import traceback
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from stack_intel.file_reads import read_regular_text
from stack_intel.terminal import printable

if TYPE_CHECKING:
    from stack_intel.result_types import DiagnosticDict, LimitationDict

Category = Literal["content_lost", "resolver"]

# This tool itself needs 3.14, so a missing or unparseable version file imposes nothing beyond that.
_FALLBACK_MIN_PYTHON: tuple[int, int] = (3, 14)

# Kind -> (category, one-line description). Content-lost kinds name the step
# that failed through ``Problem.step``.
DIAGNOSTIC_KINDS: Mapping[str, tuple[Category, str]] = {
    "list_failed": ("content_lost", "a directory could not be listed, so its files were not analyzed"),
    "stat_failed": ("content_lost", "a file's metadata could not be read, so the file was not analyzed"),
    "read_failed": ("content_lost", "a file could not be read"),
    "decode_failed": ("content_lost", "a file's bytes could not be decoded as text"),
    "parse_failed": ("content_lost", "a file could not be parsed"),
    "analysis_failed": ("content_lost", "an unexpected error stopped the analysis of one file"),
    "unresolved_app": (
        "resolver",
        "the configured app (module:attribute) did not resolve to exactly one FastAPI app, so no route is live",
    ),
    "typescript_syntax_error": (
        "content_lost",
        "TypeScript reported syntax errors; results come from TypeScript's recovered tree",
    ),
    "frontend_unavailable": (
        "content_lost",
        "the frontend could not be analyzed (missing frontend root, JavaScript runtime or TypeScript)",
    ),
    "frontend_client_module_missing": (
        "content_lost",
        "a configured frontend API client module does not exist, so its calls were not found",
    ),
    "unparsed_frontend_callsite": (
        "resolver",
        "a reference to an API client is not a call the analyzer can read",
    ),
    "unresolved_frontend_path": (
        "resolver",
        "a frontend API call's URL does not evaluate to a path starting with /",
    ),
    "docs_scope_empty": ("resolver", "[docs] scope names files and matches none, so no doc was checked"),
    "routes_capture_absent": (
        "resolver",
        (
            'with [backend] source = "capture", the full docs check found no captured route table in the commit (the '
            "capture file is missing, has no table, or git does not track it), so no route mention was checked"
        ),
    ),
}

LIMITATION_KINDS: Mapping[str, str] = {
    "unmounted_router": "a router with registrations is not reachable from the app; its routes are not live",
    "unimported_router_change": (
        "a module that nothing imports when the app is imported changes another module's router; the change "
        "is not counted"
    ),
    "unresolved_include": "an include_router child could not be resolved to a router",
    "unread_router_change": (
        "a module the analysis found but does not read (a test file, a top-level directory without __init__.py, a "
        "module named like the standard library) registers on a router or app of the analyzed code; the change is "
        "not counted"
    ),
    "unresolved_include_prefix": "an include_router prefix= could not be evaluated",
    "unresolved_dependencies": "a dependencies= value or element could not be evaluated to Depends/Security calls",
    "unresolved_route_path": "a route path could not be evaluated",
    "unresolved_dependency": (
        "a Depends/Security target could not be resolved to a callable, or FastAPI would reject the declaration"
    ),
    "opaque_router_call": (
        "a router or app is passed to code that may add routes or dependencies the analyzer cannot see"
    ),
    "opaque_router_change": (
        "a router's routes, prefix or dependencies are changed in place, or its route list is handed on, so routes the "
        "analysis counts may be moved or removed"
    ),
    "asgi_mount": "mount() of a non-FastAPI ASGI app; its routes are not analyzed",
    "unread_caller": (
        "scripts or templates outside frontend.root are not read, so a route with no caller may be called from one "
        "of them; the message names them"
    ),
    "unread_client": (
        "the clients [[frontend.unread]] lists are not read, so their calls are in no figure and a route with no "
        "caller may be called through one of them; the message names them"
    ),
    "router_include_cycle": "routers include each other in a cycle; the edge closing the cycle is cut",
    "unsupported_route_registration": (
        "a Starlette-level route registration (route, add_route, websocket_route, add_websocket_route) or host"
    ),
    "unsupported_router_argument": "a router or app is built with routes=, whose routes the analyzer does not read",
    "custom_router_class": (
        "a router subclass overrides its constructor or a registration method, so its prefix, dependencies or "
        "routes may differ"
    ),
    "conditional_router_mount": "an include runs under a branch, so it may not happen at runtime",
    "deferred_router_mount": "an include registered inside a function nothing calls at import",
    "deferred_route_registration": "a route registered inside a function nothing calls at import",
    "unresolved_route_router": "a route decorator's base may be a router but could not be resolved",
    "unresolved_route_prefix": "a router's own prefix= could not be evaluated",
    "unresolved_mount_path": "a mount() path could not be evaluated",
    "mount_shadows_route": "a route registered after a mount that the mount's path overlaps may not be reached",
    "unresolved_route_methods": "a methods= value the analysis cannot evaluate; the route is reported as ANY",
    "unresolved_redirect_slashes": "an app's redirect_slashes= could not be evaluated; it is reported as True",
    "opaque_decorator": (
        "a package decorator returns a wrapper without functools.wraps, so FastAPI reads the wrapper, not the function"
    ),
    "shared_dependency_id": (
        "callables FastAPI reads with different parameters share one dependency id; one form's "
        "sub-dependencies are listed"
    ),
    "unresolved_http_method": "a frontend call's HTTP method could not be evaluated; it is reported as UNKNOWN",
    "url_variants_truncated": "a frontend URL has more variants than the evaluator keeps",
    "unresolved_prop_value": "a component prop or function parameter that feeds a URL receives a non-literal value at some call site",
    "recursive_router_call": (
        "a function called at import calls itself, directly or through other functions; the recursive call is "
        "not followed"
    ),
    "router_call_limit": (
        "a function called at import is too many calls deep, or past the call chains the analysis follows; it "
        "is not followed"
    ),
    "conditional_import": (
        "a module is imported under a branch, loop or handler, or first used through a lazy import in code that may "
        "not run, so the route changes it makes may not happen at runtime"
    ),
    "unresolved_lazy_modules": (
        "a module's __lazy_modules__ cannot be read, so its imports are read as lazy (they run at the first use of "
        "the name they bind)"
    ),
    "submodule_missing": "a git submodule is not checked out, so documentation references into it are not checked",
    "history_too_long": (
        "HEAD has more commits than the docs check reads for deleted paths, so it reads the history as cut off"
    ),
    "history_timeout": (
        "git did not list the deleted paths in time, so the docs check reads what it asked for as unknown"
    ),
    "history_unreadable": (
        "git failed to count the commits or list the deleted paths, so the docs check reads what it asked for "
        "as unknown"
    ),
    "unparsable_code_file": (
        "the docs check could not parse a code file, so it sees none of its definitions and reads its words as plain "
        "text; a name only that file holds is not checked"
    ),
    "oversized_code_file": (
        "a Python file is over the parse limit, so it is not parsed: the docs check sees none of its definitions "
        "and reads its words as plain text, so a name only that file holds is not checked, and the route analysis "
        "sees none of its routes, so a route only it could serve is not checked"
    ),
    "undecodable_code_file": (
        "the docs check could not decode a code file, so it sees none of its definitions and reads its words from a "
        "lossy decode; a name only that file holds is not checked"
    ),
    "untracked_code_file": (
        "git does not track a code file, so the docs check reads no routes, pages or definitions from it, "
        "as CI's checkout would not; a reference that only it could satisfy is not checked; run git add on it"
    ),
    "frontend_definitions_unavailable": (
        "the JavaScript runtime (Node.js or Bun) or TypeScript is unavailable, so the docs check has no frontend "
        "definition locations; "
        "frontend symbols still resolve through tracked code"
    ),
    "library_capture_stale": (
        "the library capture does not match the code: an installed version differs from the lock, or an entry "
        "matches nothing the analysis finds; run stack-intel capture"
    ),
    "routes_capture_stale": (
        'with [backend] source = "capture", the captured route table is missing or was captured from other code, '
        "lock, config or interpreter, so no route is known; run stack-intel capture"
    ),
    "frontend_pages_unavailable": (
        "the frontend pages could not be read (the JavaScript runtime or TypeScript is unavailable), so a path "
        "that only a page "
        "could satisfy is not checked"
    ),
    "next_app_unread": (
        "the Next.js app directory is a symlink or a submodule, so its pages are not read and a path that only a "
        "page could satisfy is not checked"
    ),
    "not_configured": (
        "the config has no [backend] or no [frontend] table, so that side is not analyzed; "
        "the message names what is missing from the answer"
    ),
    "files_not_read": (
        "no definition was found, and some source files of the repository are never read, so the name may be "
        "defined in one of them; the message counts them"
    ),
    "string_search_unread": (
        "a file the route string search covers could not be read, so a route a string in it names may be listed "
        "as backend-only"
    ),
    "unscanned_import": (
        "a frontend file imports a file the routes scan does not read (ignored, generated or missing), so a route "
        "it calls may be listed as backend-only"
    ),
    "unplaced_hole_call": (
        "a frontend call matches no route, but its hole may hold '/', so it may reach a route listed as backend-only"
    ),
    "frontend_provisioning": (
        "TypeScript is being installed in the background (first use), so frontend results are n/a until it is ready"
    ),
}

# A code file git does not track, which a reference only it could satisfy names (`doc_refs`).
UNTRACKED_CODE_FILE = "untracked_code_file"

# With `[backend] source = "capture"`: no route is known, so every route reference is not checked (`app_routes`).
ROUTES_CAPTURE_STALE = "routes_capture_stale"
# The same, reported by the full docs check when the commit holds no table (`doc_check`).
ROUTES_CAPTURE_ABSENT = "routes_capture_absent"

# The limitations that explain a route's `mount` state, by the state: the
# routes they concern carry it, so `queries.relevant_limitations` shows them
# for a route in that state and not for a static one.
MOUNT_STATE_KINDS: Mapping[str, str] = {
    "conditional_router_mount": "conditional",
    "conditional_import": "conditional",
    "deferred_router_mount": "deferred",
    "deferred_route_registration": "deferred",
}

# The backend findings that can hide, misplace or change a live route: the
# keys of `queries.BACKEND_ROUTE_GAPS`, which says how each one does. They live
# here so the runtime's docs check can read them without importing `queries`,
# which imports the runtime.
BACKEND_ROUTE_GAP_KINDS: frozenset[str] = frozenset(
    {
        "unresolved_route_router",
        "router_include_cycle",
        "list_failed",
        "stat_failed",
        "read_failed",
        "decode_failed",
        "parse_failed",
        "oversized_code_file",
        "analysis_failed",
        "unresolved_app",
        "unresolved_include",
        "unread_router_change",
        "opaque_router_call",
        "asgi_mount",
        "unsupported_route_registration",
        "unsupported_router_argument",
        "unresolved_route_path",
        "unresolved_route_prefix",
        "unresolved_include_prefix",
        "unresolved_mount_path",
        "mount_shadows_route",
        "opaque_router_change",
        "custom_router_class",
        "recursive_router_call",
        "router_call_limit",
        "unimported_router_change",
        "unresolved_lazy_modules",
        "library_capture_stale",
        "routes_capture_stale",
    }
)

# The limitations that name the path their routes would have or the path they sit at.
PREFIXED_KINDS: frozenset[str] = frozenset({"unresolved_include", "asgi_mount"})

ROUTE_GAPS_KEEPING_ROUTES: frozenset[str] = frozenset({"mount_shadows_route"})


def may_hide_routes(gap: Mapping[str, Any]) -> bool:
    """Whether a route gap (a limitation or diagnostic row) can hide a route from the analysis. A
    StaticFiles mount serves files and adds no route.
    """
    kind = gap.get("kind")
    return (
        kind in BACKEND_ROUTE_GAP_KINDS
        and kind not in ROUTE_GAPS_KEEPING_ROUTES
        and gap.get("static_files") is not True
    )


REASONS_SHOWN = 3


def listed(items: Sequence[str]) -> str:
    """``items`` joined, at most ``REASONS_SHOWN`` of them, then how many more there are."""
    more = f" and {len(items) - REASONS_SHOWN} more" if len(items) > REASONS_SHOWN else ""
    return ", ".join(items[:REASONS_SHOWN]) + more


def gap_text(gaps: Sequence[Mapping[str, Any]]) -> str:
    return listed(
        [
            f"{gap.get('kind')} at {gap.get('file')}:{gap.get('line')}" if gap.get("line") else f"{gap.get('kind')}"
            for gap in gaps
        ]
    )


def hidden_under(gap: Mapping[str, Any]) -> str | None:
    """The path prefix the routes a gap may hide lie under, or None when it is not known."""
    named = gap.get("prefix") if gap.get("kind") in PREFIXED_KINDS else None
    return named if isinstance(named, str) else None


def diagnostic_text(row: Mapping[str, Any], *, named: bool = True) -> str:
    """A diagnostic's file, message and fix. ``named=False`` where the caller shows the file itself."""
    file, fix = row.get("file"), row.get("fix")
    message = strip_fix(str(row.get("message")), fix)
    if named and file and str(file) not in message:
        message = f"{file}: {message}"
    return f"{message.removesuffix('.')}. Fix: {fix}" if fix else message


def why_no_app(diagnostics: Iterable[Mapping[str, Any]], *, named: bool = True) -> str | None:
    """Why the static analysis serves no route since ``backend.app`` did not resolve, and the fix."""
    for row in diagnostics:
        if row.get("kind") == "unresolved_app":
            return diagnostic_text(row, named=named)
    return None


@dataclass(frozen=True)
class Problem:
    """One diagnostic (``category`` set) or limitation (``category`` None).

    ``file`` is repo-relative POSIX when the file is under the repo. ``step``
    names the failed operation (``read file``, ``list directory``, ...) and is
    None for limitations.
    """

    kind: str
    category: Category | None
    stage: str
    step: str | None
    file: str | None
    line: int | None
    message: str
    exception: str | None = None
    likely_cause: str | None = None
    # Set when the fix is known: the path that is missing and what to do about it.
    missing: str | None = None
    fix: str | None = None
    # frontend_unavailable only: the cause code (a toolchain probe code,
    # ``helper_failed``, ``frontend_not_found`` or ``no_clients``).
    problem: str | None = None
    # unresolved_include: the full path prefix its routes would have; asgi_mount: the path it is mounted at.
    # None when any part of it is not known.
    prefix: str | None = None
    # asgi_mount only: the mounted app is StaticFiles keeping Starlette's `__call__` and `get_response`, so it
    # adds no route and answers 405 to every method but GET and HEAD.
    static_files: bool = False
    # opaque_router_call only: the code the analysis saw uses ``mount`` or a Starlette registration.
    may_mount: bool = False

    @property
    def is_diagnostic(self) -> bool:
        return self.category is not None

    def as_dict(self) -> DiagnosticDict | LimitationDict:
        return self.as_limitation() if self.category is None else self.as_diagnostic()

    def as_limitation(self) -> LimitationDict:
        out: LimitationDict = {
            "kind": self.kind,
            "stage": self.stage,
            "file": self.file,
            "line": self.line,
            "message": self.message,
        }
        if self.fix is not None:
            out["fix"] = self.fix
        if self.kind in PREFIXED_KINDS:
            out["prefix"] = self.prefix
        if self.static_files:
            out["static_files"] = True
        if self.may_mount:
            out["may_mount"] = True
        return out

    def as_diagnostic(self) -> DiagnosticDict:
        if self.category is None:
            raise ValueError(f"{self.kind} is a limitation, not a diagnostic")
        out: DiagnosticDict = {
            "kind": self.kind,
            "category": self.category,
            "stage": self.stage,
            "step": self.step,
            "file": self.file,
            "line": self.line,
            "message": self.message,
        }
        if self.exception is not None:
            out["exception"] = self.exception
        if self.likely_cause is not None:
            out["likely_cause"] = self.likely_cause
        if self.missing is not None:
            out["missing"] = self.missing
        if self.fix is not None:
            out["fix"] = self.fix
        if self.problem is not None:
            out["problem"] = self.problem
        return out


ProblemLike = Problem | Mapping[str, object]


def failure_message(file: str | None, step: str, exc: BaseException) -> str:
    """``"<file>: could not <step> (<ExceptionType>: <text>)"``."""
    subject = f"{file}: " if file else ""
    return f"{subject}could not {step} ({type(exc).__name__}: {exc})"


def crash_site(exc: BaseException) -> str:
    """``file:line in function`` of the frame that raised, so the reply is debuggable without the log."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown frame"
    last = frames[-1]
    return f"{Path(last.filename).name}:{last.lineno} in {last.name}"


def strip_fix(message: str, fix: str | None) -> str:
    """``message`` without a trailing ``". Fix: <fix>"``, for callers that add the fix themselves."""
    suffix = f". Fix: {fix}"
    if fix and message.endswith(suffix):
        return message[: -len(suffix)]
    return message


def diagnostic(
    kind: str,
    *,
    stage: str,
    step: str,
    file: str | None,
    line: int | None = None,
    message: str | None = None,
    exc: BaseException | None = None,
    likely_cause: str | None = None,
    missing: str | None = None,
    fix: str | None = None,
    problem: str | None = None,
    python_floor: tuple[int, int] | None = None,
) -> Problem:
    """Build a registered diagnostic.

    ``message`` defaults to ``failure_message(file, step, exc)``. ``line``
    defaults to the exception's ``lineno``. A ``parse_failed`` SyntaxError on an
    interpreter older than ``python_floor`` (the repo minimum) gets a
    ``likely_cause`` naming the mismatch.
    """
    if kind not in DIAGNOSTIC_KINDS:
        raise ValueError(f"diagnostic kind {kind!r} is not registered in problems.DIAGNOSTIC_KINDS")
    if message is None:
        if exc is None:
            raise ValueError(f"diagnostic {kind!r} for {file!r} needs a message or an exception")
        message = failure_message(file, step, exc)
    if line is None and exc is not None:
        lineno = getattr(exc, "lineno", None)
        line = lineno if isinstance(lineno, int) else None
    if likely_cause is None and kind == "parse_failed" and isinstance(exc, SyntaxError) and python_floor is not None:
        likely_cause = interpreter_likely_cause(python_floor)
    return Problem(
        kind=kind,
        category=DIAGNOSTIC_KINDS[kind][0],
        stage=stage,
        step=step,
        file=file,
        line=line,
        message=message,
        exception=type(exc).__name__ if exc is not None else None,
        likely_cause=likely_cause,
        missing=missing,
        fix=fix,
        problem=problem,
    )


def limitation(
    kind: str, *, stage: str, file: str | None, line: int | None, message: str, fix: str | None = None
) -> Problem:
    """Build a registered limitation; ``fix`` is what removes it, when one thing does."""
    if kind not in LIMITATION_KINDS:
        raise ValueError(f"limitation kind {kind!r} is not registered in problems.LIMITATION_KINDS")
    return Problem(kind=kind, category=None, stage=stage, step=None, file=file, line=line, message=message, fix=fix)


def partition(problems: Iterable[Problem]) -> tuple[list[Problem], list[Problem]]:
    """Split into ``(diagnostics, limitations)``, keeping order."""
    diagnostics: list[Problem] = []
    limitations: list[Problem] = []
    for problem in problems:
        (diagnostics if problem.is_diagnostic else limitations).append(problem)
    return diagnostics, limitations


def _field(problem: ProblemLike, name: str) -> object:
    if isinstance(problem, Problem):
        return getattr(problem, name)
    return problem.get(name)


# step -> (singular phrase, plural phrase) for the incomplete banner.
_STEP_PHRASES: Mapping[str, tuple[str, str]] = {
    "list directory": ("directory could not be listed", "directories could not be listed"),
    "stat file": ("file could not be inspected", "files could not be inspected"),
    "read file": ("file could not be read", "files could not be read"),
    "decode file": ("file could not be decoded", "files could not be decoded"),
    "parse file": ("file could not be parsed", "files could not be parsed"),
    "analyze module": ("module could not be analyzed", "modules could not be analyzed"),
    "extract facts": ("file could not be analyzed", "files could not be analyzed"),
    "index symbols": ("file could not be analyzed", "files could not be analyzed"),
    "read signatures": ("file changed while it was read", "files changed while they were read"),
    "read member shapes": ("file changed while it was read", "files changed while they were read"),
    "extract calls": ("file could not be analyzed", "files could not be analyzed"),
    "read tsconfig": ("tsconfig could not be read", "tsconfigs could not be read"),
    "resolve link": ("doc holds a link that could not be followed", "docs hold links that could not be followed"),
    "run typescript helper (facts mode)": (
        "TypeScript helper run failed",
        "TypeScript helper runs failed",
    ),
}

# kind -> (singular, plural), for diagnostics whose step does not name what was lost.
_KIND_PHRASES: Mapping[str, tuple[str, str]] = {
    "typescript_syntax_error": ("file has TypeScript syntax errors", "files have TypeScript syntax errors"),
    "frontend_unavailable": ("frontend could not be analyzed", "frontends could not be analyzed"),
    "frontend_client_module_missing": ("API client module is missing", "API client modules are missing"),
    "unparsed_frontend_callsite": ("API client reference could not be read", "API client references could not be read"),
    "unresolved_frontend_path": ("frontend URL is not a path", "frontend URLs are not paths"),
    "unresolved_app": ("app could not be resolved", "apps could not be resolved"),
    "docs_scope_empty": ("[docs] scope matches no file", "[docs] scopes match no file"),
    "routes_capture_absent": (
        "captured route table is not in the commit",
        "captured route tables are not in the commit",
    ),
}


# (kind, step) -> (singular, plural), for a step its kind's phrase does not describe.
_KIND_STEP_PHRASES: Mapping[tuple[str, str], tuple[str, str]] = {
    ("unresolved_frontend_path", "read base_path"): ("API client sets no base_path", "API clients set no base_path"),
    ("unresolved_frontend_path", "read written url"): (
        "frontend URL reads a value written elsewhere",
        "frontend URLs read values written elsewhere",
    ),
}


def _phrase(step: str | None, kind: str | None, count: int) -> str:
    phrases = (
        _KIND_STEP_PHRASES.get((kind or "", step or ""))
        or _KIND_PHRASES.get(kind or "")
        or _STEP_PHRASES.get(step or "")
    )
    if phrases is not None:
        return f"{count} {phrases[0] if count == 1 else phrases[1]}"
    label = step or kind or "unknown step"
    return f"{count} failure{'' if count == 1 else 's'} at step '{label}'"


def incomplete_banner(diagnostics: Sequence[ProblemLike]) -> str:
    """One-line banner naming what was lost, grouped by step and category.

    Example: ``⚠ INCOMPLETE — 2 files could not be read, 1 include could not be
    resolved; counts may be undercounts.``
    """
    groups: dict[tuple[str | None, str | None, object], int] = {}
    for problem in diagnostics:
        step = cast("str | None", _field(problem, "step"))
        kind = cast("str | None", _field(problem, "kind"))
        # Kinds with their own phrase group by kind; the rest share a step phrase.
        if (kind, step) in _KIND_STEP_PHRASES:
            key = (step, kind, _field(problem, "category"))
        elif kind in _KIND_PHRASES:
            key = (None, kind, _field(problem, "category"))
        else:
            key = (step, None, _field(problem, "category"))
        groups[key] = groups.get(key, 0) + 1
    parts = [_phrase(step, kind, count) for (step, kind, _category), count in groups.items()]
    content_lost = any(_field(p, "category") == "content_lost" for p in diagnostics)
    tail = "counts may be undercounts" if content_lost else "results may be imprecise"
    return f"⚠ INCOMPLETE — {', '.join(parts) or 'no diagnostics recorded'}; {tail}."


def diagnostic_rows(diagnostics: Sequence[Mapping[str, Any]]) -> list[str]:
    """One indented line per diagnostic, naming its file, with its fix when it has one."""
    # Each row is escaped here: callers join rows into one text.
    return [printable(f"  [{row['kind']}] {diagnostic_text(row)}") for row in diagnostics]


def limitations_banner(limitations: Sequence[ProblemLike], *, total: int | None = None) -> str:
    """Multi-line banner for non-fatal limitations, one `printable` bullet per entry.

    Rendered before the result: a blind spot that is easy to skim past is the
    failure this channel exists to prevent. ``total`` is the number of
    limitations the analysis found, when ``limitations`` holds only the ones that
    can affect the result.
    """
    count = (
        f"{len(limitations)} of {total}" if total is not None and total > len(limitations) else str(len(limitations))
    )
    lines = [
        (
            f"ⓘ {count} analysis limitation(s) — informational, results stay "
            f"usable but may look more confident than they are:"
        )
    ]
    lines.extend(
        printable(f"  • [{_field(lim, 'kind') or '?'}] {location_prefix(lim)}{_field(lim, 'message') or ''}")
        for lim in limitations
    )
    return "\n".join(lines)


def location_prefix(problem: ProblemLike) -> str:
    """``file:line: ``, ``file: ``, or nothing for a problem of no file."""
    file, line = _field(problem, "file"), _field(problem, "line")
    if not file:
        return ""
    return f"{file}:{line}: " if line else f"{file}: "


# What uv and pyenv write: `3.15`, `3.15.1`, `3.15t`, `3.15+freethreaded`,
# `cpython@3.15`, `cpython-3.15`, `python3.15`. Only the major and minor count.
_PYTHON_VERSION_RE = re.compile(r"(?:c?python[-@]?)?(\d{1,4})\.(\d{1,4})(?!\d)", re.IGNORECASE)


def _parse_min_python(text: str) -> tuple[int, int] | None:
    """Parse a ``.python-version`` body into ``(major, minor)``, or None."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PYTHON_VERSION_RE.match(stripped.split()[0])
        return (int(match[1]), int(match[2])) if match else None
    return None


def declared_python_version(version_file: Path | None, root: Path | None = None) -> tuple[int, int] | None:
    """The ``(major, minor)`` a ``.python-version`` file names; None when there is
    no file, or it cannot be read or parsed. ``root`` as in ``read_min_python``.
    """
    if version_file is None:
        return None
    try:
        return _parse_min_python(read_regular_text(version_file, root, encoding="utf-8-sig"))
    except OSError, UnicodeDecodeError:
        return None


def read_min_python(version_file: Path | None, root: Path | None = None) -> tuple[tuple[int, int], str | None]:
    """Minimum supported Python from the repo's ``.python-version`` file, and
    why the file was not used when it exists but cannot be read.

    Falls back to ``_FALLBACK_MIN_PYTHON`` when no file is configured or it is
    missing, unreadable or unparseable, so the guard never crashes on a
    stripped-down checkout. ``root`` is the repository the file belongs to
    (``file_reads.read_regular_file``).
    """
    if version_file is None:
        return _FALLBACK_MIN_PYTHON, None
    try:
        parsed = _parse_min_python(read_regular_text(version_file, root, encoding="utf-8-sig"))
    except FileNotFoundError:
        return _FALLBACK_MIN_PYTHON, None
    except (OSError, UnicodeDecodeError) as exc:
        return _FALLBACK_MIN_PYTHON, f"cannot read it ({type(exc).__name__}: {exc})"
    return parsed or _FALLBACK_MIN_PYTHON, None


def min_python_version(version_file: Path | None, root: Path | None = None) -> tuple[int, int]:
    """``read_min_python``'s floor."""
    return read_min_python(version_file, root)[0]


def runtime_is_compatible(minimum: tuple[int, int], version_info: tuple[int, ...] | None = None) -> bool:
    """True when the interpreter is new enough to parse backend source.

    Compares with ``>=`` because a newer interpreter parses older syntax. The
    version is injectable so the guard is testable without an old interpreter.
    """
    running = tuple((sys.version_info[:2] if version_info is None else version_info)[:2])
    return running >= tuple(minimum)


def runtime_refusal(repo_root: Path, python_version_file: str | None) -> str | None:
    """The message for refusing to analyze when this interpreter is older than the repo's
    minimum Python (``python_version_file``, repo-relative), else None.
    """
    minimum = min_python_version(repo_root / python_version_file if python_version_file else None, repo_root)
    if runtime_is_compatible(minimum):
        return None
    running = f"{sys.version_info[0]}.{sys.version_info[1]}"
    required = "{}.{}".format(*minimum)
    return (
        f"Error: Python {running} is older than the repo minimum {required}. "
        f"Backend source uses syntax this interpreter cannot parse, so results would be "
        f"silently incomplete. Re-run with Python >={required} (e.g. `uv run --python {required}`)."
    )


def interpreter_likely_cause(minimum: tuple[int, int], version_info: tuple[int, ...] | None = None) -> str | None:
    """The ``likely_cause`` for a SyntaxError, when the interpreter is too old."""
    if runtime_is_compatible(minimum, version_info):
        return None
    running = (sys.version_info[:2] if version_info is None else version_info)[:2]
    return f"interpreter too old: running {running[0]}.{running[1]}, repo requires >={minimum[0]}.{minimum[1]}"
