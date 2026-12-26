"""FastAPI runtime oracle: import an app and dump what FastAPI actually built.

Run modes:

    fastapi_oracle.py --import-root DIR --app module:attr [--repo-root R] [--package P | --flat]
                      [--env-file F] [--set K=V ...] --out OUT.json
    fastapi_oracle.py --import-root DIR --app module:attr --repo-root R
                      --capture REQUEST.json [--env-file F] [--set K=V ...] --out OUT.json
    fastapi_oracle.py --import-root DIR --app module:attr [--package P] --routes-only
                      [--repo-root R] [--env-file F] [--set K=V ...] --out OUT.json
    fastapi_oracle.py --cases DIR [--repo-root R] --out OUT.json
    fastapi_oracle.py --compare RUNTIME.json DI.json

The first imports one app with ``DIR`` first on ``sys.path``. ``--env-file``
loads ``KEY=VALUE`` lines into the environment (existing values win, and no
value is ever printed); ``--set`` overrides. ``--cases`` imports every case
package of ``oracles/fastapi_cases.py`` and ``oracles/fastapi_dependency_cases.py``
present under ``DIR`` in one process, keyed by case id.

For each route, in Starlette dispatch order (``app.routes``, entering mounted
sub-applications, skipping FastAPI's own docs routes; from FastAPI 0.137, where
``include_router`` keeps the child router live, the routes
``fastapi.routing.iter_route_contexts`` gives, each as served), and the
``fastapi_version`` that built them:

- ``method``, ``path``, ``kind`` (``http``/``websocket``), ``handler``,
  ``handler_id`` (``module:qualname``), ``file`` (repo-relative POSIX when
  ``--repo-root`` is given) and ``line`` (the ``def`` line, not a decorator);
- ``library`` (with ``--package``, the backend package's name, or ``--flat``, a
  backend of every module in ``DIR`` itself): where installed code defines the
  handler (``dist``, ``file`` relative to the distribution, ``line``), null for a
  handler of the backend;
- ``route_deps``: the route-level dependencies (the first
  ``len(route.dependencies)`` of ``route.dependant.dependencies``) in FastAPI's
  order, each with ``via``: ``app``, ``router`` or ``route decorator``;
- ``param_deps``: the handler parameters' dependencies, each with its
  sub-dependencies recursively (``sub``);
- ``closure``: every dependency id reachable from the route, first-seen order.

A dependency callable is identified as ``module:qualname``: a class as ``C``,
an instance as ``C()`` (FastAPI reads its ``__call__``, not ``__init__``), a
method bound to an instance as ``C().m`` (FastAPI skips its first parameter)
and through the class or bound to the class as ``C.m``, a ``functools.partial``
by what it wraps, a closure ``X.<locals>.Y`` by ``X``, and a lambda as
``<lambda>@L<line>``.

``--routes-only`` is the first mode without the dependency keys of each route,
plus ``versions``: the version of ``fastapi`` and of each distribution a handler
is attributed to, and ``reads``: every file the import read (``files``, with
the sha256 of those inside the repository as first read) and directory it
listed (``dirs``, with the names of each inside the repository), the
interpreter's library directories and prefixes, the ``private`` working and
temporary directories, the repository ``projects`` whose installed metadata
it read, with the entry points that metadata holds, and the installed
``distributions`` whose lock entries count, with their versions (``_Reads``,
installed before FastAPI is imported, since that import is part of the app's).
``stack-intel capture`` records an app's route table with it.

``--capture`` imports the app like the first mode, and instead of the routes
records what installed code contributed to the places REQUEST.json names
(``includes``: ``{file, start, end}`` line spans of ``include_router`` calls;
``dependencies``: ``{binding: "module:name"}`` or ``{external: "dotted.name"}``):
the routes of each included router and the dependency trees, where a callable
of the package (``package`` in the request) is a leaf, with the definition
(distribution, file, line) of every installed callable and the version of each
distribution named. It writes one result per requested item, or the reason.

``--compare`` checks DI JSON (schema v2) against a runtime dump, reading an
analyzer id that names a dependency the library capture filled (``runtime_id``)
as the id FastAPI reports, and prints the
differences by class: ``route_missing``, ``route_extra``, ``order_mismatch``
(Starlette dispatch order), ``handler_mismatch``, ``location_mismatch`` (kind,
file and ``def`` line), ``route_deps_mismatch``, ``via_mismatch`` (app, router
or route decorator per route-level dependency), ``param_deps_mismatch``,
``closure_mismatch`` and ``redirect_slashes_mismatch``. It exits 1 when there
is any. A route registered twice is compared per occurrence (``#2``).
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import importlib
import importlib.util
import inspect
import itertools
import json
import os
import re
import sys
import sysconfig
import tempfile
import threading
import traceback
import types
import typing
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn, cast

if TYPE_CHECKING:
    from importlib.metadata import Distribution
    from typing import Protocol, TypedDict

    from fastapi import APIRouter, FastAPI
    from fastapi.dependencies.models import Dependant
    from starlette.routing import BaseRoute, Route, WebSocketRoute
    from typing_extensions import NotRequired

    class _ServedRoute(Protocol):
        """An API route as served: the route itself, or from FastAPI 0.137 its route context."""

        path: str
        endpoint: Callable[..., object]
        methods: set[str] | None
        dependencies: list[Any]
        dependant: Dependant

    class _Case(Protocol):
        @property
        def app(self) -> str: ...

    class _Library(TypedDict):
        dist: str
        file: str
        line: int

    class _DepTree(TypedDict):
        id: str
        param: str | None
        sub: list[_DepTree]
        how: NotRequired[str]
        via: NotRequired[str]

    class _CapturedNode(TypedDict):
        id: str
        via: NotRequired[str]
        param: NotRequired[str]
        sub: NotRequired[list[_CapturedNode]]

    class _ExpandedNode(TypedDict):
        sub: list[_CapturedNode]

    class _Span(TypedDict):
        file: str
        start: int
        end: int

    class _Request(TypedDict):
        # Each dependency is {"binding": "module:name"} or {"external": "dotted.name"}.
        dependencies: list[Mapping[str, str]]

    class _RuntimeDep(TypedDict):
        id: str
        param: str | None
        via: str

    class _AnalyzerDep(TypedDict):
        id: str
        param: NotRequired[str | None]
        via: NotRequired[str]

    class _HandlerRow(TypedDict):
        kind: NotRequired[str]
        file: NotRequired[str | None]
        line: NotRequired[int | None]
        library: NotRequired[_Library | None]

    class _RuntimeRow(_HandlerRow):
        method: str
        path: str
        handler_id: str
        route_deps: list[_RuntimeDep]
        param_deps: list[_RuntimeDep]
        closure: list[str]

    class _AnalyzerRow(_HandlerRow):
        method: str
        path: str
        order: NotRequired[int]
        handler_id: NotRequired[str]
        deps: NotRequired[list[_AnalyzerDep]]
        all_deps: NotRequired[list[str]]

    class _AnalyzerApp(TypedDict):
        redirect_slashes: NotRequired[bool]

    class _DependencyFunction(TypedDict):
        runtime_id: NotRequired[str]

    _RowT = typing.TypeVar("_RowT", bound=Mapping[str, object])

ORACLES_DIR = Path(__file__).resolve().parent
CASE_MODULES = (("fastapi_cases", "CASES"), ("fastapi_dependency_cases", "DEPENDENCY_CASES"))
_DEF_RE = re.compile(r"^\s*(?:async\s+)?def\s")
_SOURCE_ERRORS = (OSError, TypeError)
_SIGNATURE_ERRORS = (NameError, TypeError, ValueError, SyntaxError)
CLASSES = (
    "route_missing",
    "route_extra",
    "order_mismatch",
    "handler_mismatch",
    "location_mismatch",
    "route_deps_mismatch",
    "via_mismatch",
    "param_deps_mismatch",
    "closure_mismatch",
    "redirect_slashes_mismatch",
)


_REGISTRATION = "_stack_intel_registration"
_COMPREHENSIONS = frozenset({"<listcomp>", "<setcomp>", "<dictcomp>"})
_Site = tuple[str, int]


class _Caller(NamedTuple):
    """One repository frame of a registration's stack."""

    file: str
    start: int  # the lines of the call it is in
    end: int
    module: bool  # a module's or a class body's own code, not a function's


class _Registration(NamedTuple):
    """How one route was registered, as far as ``--watch`` asks."""

    at: tuple[_Site, ...]  # the watched lines of the registering call: the innermost repository frame
    stack: tuple[_Caller, ...]  # the repository frames, innermost first
    path: str  # as registered: the router's prefix and each include's go in front of it


class _Displaced(NamedTuple):
    lost: list[_Registration]  # through a watched line, and the entry was then taken out of its router
    moved: list[_Registration]  # in a watched file, and the entry is now behind one the router added later


class _Watched:
    """Which of the source lines ``--watch`` names ran, how each route was registered through them,
    and whether it is still where it was put. A line is ``(repository-relative file, line)``.
    """

    def __init__(self, repo_root: Path, sites: Iterable[_Site]) -> None:
        self.repo_root = repo_root
        self.lines: dict[str, set[int]] = defaultdict(set)
        for file, line in sites:
            self.lines[file].add(line)
        self.ran: set[_Site] = set()
        self.traced: set[str] = set()
        self.names: dict[str, str | None] = {}
        self.added: list[tuple[APIRouter, object]] = []  # (router, the entry added to its routes), in order
        self.children: dict[int, APIRouter] = {}  # by id of an include's entry that reads the child live
        # (parent, child, what was displaced in the child then) per include that copied the child's routes
        self.copied: list[tuple[APIRouter, APIRouter, _Displaced]] = []
        self.registered: list[tuple[_Registration, str]] = []  # with the method
        self.replaced = False
        # One object each, so that stop() can tell whether they are still in place.
        self.tracer = self._call
        self.settrace = sys.settrace

    def _relative(self, name: str) -> str | None:
        """``name`` relative to the repository, or None outside it and in an environment inside it."""
        if name not in self.names:
            try:
                path = Path(name).resolve().relative_to(self.repo_root)
            except (OSError, ValueError):
                self.names[name] = None
            else:
                installed = {"site-packages", "dist-packages"}.intersection(path.parts)
                self.names[name] = None if installed else path.as_posix()
        return self.names[name]

    def _file(self, name: str) -> str | None:
        """The watched file ``name`` is, or None."""
        rel = self._relative(name)
        return rel if rel in self.lines else None

    def start(self) -> None:
        def settrace(tracer: Any) -> None:
            # threading calls this with the tracer it was given, in each new thread.
            self.replaced = self.replaced or tracer is not self.tracer
            self.settrace(tracer)

        threading.settrace(self.tracer)
        self.settrace(self.tracer)
        sys.settrace = settrace

    def _call(self, frame: types.FrameType, event: str, arg: object) -> Any:  # noqa: ARG002 -- the signature sys.settrace calls
        file = self._file(frame.f_code.co_filename)
        if file is None:
            return None
        self.traced.add(file)
        return self._line

    def _line(self, frame: types.FrameType, event: str, arg: object) -> Any:  # noqa: ARG002 -- the signature sys.settrace calls
        file = self._file(frame.f_code.co_filename) if event == "line" else None
        if file is not None and frame.f_lineno in self.lines[file]:
            self.ran.add((file, frame.f_lineno))
        return self._line

    def registration(self, frame: types.FrameType | None, path: str) -> _Registration:
        """The registration made by the calls on the stack from ``frame`` down."""
        stack: list[_Caller] = []
        inner: tuple[int, int] | None = None  # of the innermost comprehension the next function's call is in
        while frame is not None:
            if (file := self._relative(frame.f_code.co_filename)) is not None:
                # Before Python 3.12 a comprehension has a frame of its own. It is no call of its own: its
                # lines are those of its function's call, as from 3.12 on.
                if frame.f_code.co_name in _COMPREHENSIONS:
                    inner = inner or _instruction_lines(frame)
                else:
                    start, end = inner or _instruction_lines(frame)
                    stack.append(_Caller(file, start, end, not frame.f_code.co_flags & inspect.CO_OPTIMIZED))
                    inner = None
            frame = frame.f_back
        at = tuple(
            (stack[0].file, line)
            for line in sorted(self.lines.get(stack[0].file, ()) if stack else ())
            if stack[0].start <= line <= stack[0].end
        )
        return _Registration(at, tuple(stack), path)

    def _under(self, entry: object) -> list[_Registration]:
        """The registrations ``entry`` serves: its own, or those of the router an include's entry reads."""
        if (child := self.children.get(id(entry))) is not None:
            return [found for below in child.routes for found in self._under(below)]
        made = getattr(entry, _REGISTRATION, None)
        return [] if made is None else [made]

    def copy_included(self, parent: APIRouter, child: APIRouter) -> None:
        self.copied.append((parent, child, self._displaced({id(child)})))

    def _displaced(self, routers: set[int]) -> _Displaced:
        """What was displaced in ``routers``, as they are now."""
        positions: dict[int, dict[int, int]] = {}
        furthest: dict[int, int] = {}
        lost: list[_Registration] = []
        moved: list[_Registration] = []
        for router, entry in self.added:
            if id(router) not in routers:
                continue
            if id(router) not in positions:
                positions[id(router)] = {id(route): k for k, route in enumerate(router.routes)}
            registrations = self._under(entry)
            position = positions[id(router)].get(id(entry))
            if position is None:
                lost.extend(found for found in registrations if found.at)
                continue
            # By file: a decorator before Python 3.11 and a call over several lines report another line.
            watched = [found for found in registrations if found.stack and found.stack[0].file in self.lines]
            if not watched:
                continue
            if position < furthest.get(id(router), 0):
                moved.extend(watched)
            else:
                furthest[id(router)] = position
        return _Displaced(lost, moved)

    def _read_by(self, app: FastAPI) -> set[int]:
        """The routers ``app`` serves from: its own, a sub-application's, one an include's entry reads, and one
        whose entries another of those holds. All of them where ``app`` hands requests to code whose routers
        cannot be read.
        """
        from starlette.routing import Host, Mount, Route
        from starlette.staticfiles import StaticFiles

        found: set[int] = set()
        entries: set[int] = set()
        pending: list[object] = [app]
        while pending:
            target = pending.pop()
            # Middleware can be given an application to hand requests to.
            for given in getattr(target, "user_middleware", ()):
                pending.extend(value for value in (*given.args, *given.kwargs.values()) if hasattr(value, "routes"))
            # What middleware is built around, it holds as `app`.
            while not hasattr(target, "routes") and hasattr(target, "app"):
                target = target.app
            router = getattr(target, "router", target)
            if not hasattr(router, "routes"):
                if not isinstance(router, StaticFiles):
                    return {id(one) for one, _ in self.added}
                continue
            if id(router) in found:
                continue
            found.add(id(router))
            for route in router.routes:
                entries.add(id(route))
                if (child := self.children.get(id(route))) is not None:
                    pending.append(child)
                elif isinstance(route, (Mount, Host)):
                    pending.append(route.app)
                # A plain route to an object rather than to a function or a class hands the request on.
                elif type(route) is Route and not (
                    inspect.isroutine(route.endpoint) or inspect.isclass(route.endpoint)
                ):
                    pending.append(route.endpoint)
        shared = (router for router, _ in self.added if any(id(route) in entries for route in router.routes))
        return found.union(map(id, shared))

    def displaced(self, app: FastAPI) -> _Displaced:
        """What was displaced among the routes ``app`` serves. A router whose routes an include copied
        counts as it was at that include.
        """
        read = self._read_by(app)
        found = [self._displaced(read)]
        # Backwards, so that a router copied into one that was copied itself is reached.
        for parent, child, then in reversed(self.copied):
            if id(parent) in read:
                read.add(id(child))
                found.append(then)
        return _Displaced(
            list(dict.fromkeys(one for part in found for one in part.lost)),
            list(dict.fromkeys(one for part in found for one in part.moved)),
        )

    def stop(self) -> list[_Site]:
        """The watched lines that did not run: none when the app touched the tracer, and none of a file
        that was loaded without being traced.
        """
        replaced = self.replaced or sys.gettrace() is not self.tracer
        sys.settrace = self.settrace
        self.settrace(None)
        threading.settrace(cast("Any", None))  # None removes it, which the stubs omit
        if replaced:
            return []
        loaded = {
            self._file(file)
            for module in list(sys.modules.values())
            if isinstance(file := getattr(module, "__file__", None), str)
        }
        return sorted(
            (file, line)
            for file, lines in self.lines.items()
            if file in self.traced or file not in loaded
            for line in lines
            if (file, line) not in self.ran
        )


def _instruction_lines(frame: types.FrameType) -> tuple[int, int]:
    """The first and last line of the call ``frame`` is in (only its current line before Python 3.11)."""
    positions = getattr(frame.f_code, "co_positions", None)
    if positions is None:
        return frame.f_lineno, frame.f_lineno
    start, end, _, _ = next(itertools.islice(positions(), frame.f_lasti // 2, None))
    return start or frame.f_lineno, end or start or frame.f_lineno


class _Registrations:
    """How many route-level dependencies each endpoint got from its decorator,
    recorded when a route is first registered (not when an include copies it).

    FastAPI builds ``route.dependencies`` as app deps, then each include's and
    router's deps, then the decorator's, so position tells where each came from.
    """

    def __init__(self) -> None:
        self.decorator_counts: dict[int, set[int]] = defaultdict(set)  # id(endpoint) -> counts seen
        # id(endpoint) -> (path as registered, methods, count) per registration, so
        # stacked decorators on one endpoint keep their own counts.
        self.registrations: dict[int, list[tuple[str, frozenset[str], int]]] = defaultdict(list)
        self.depth = 0
        self.watched: _Watched | None = None

    def install(self) -> None:
        from fastapi import routing

        original_add = routing.APIRouter.add_api_route
        original_ws = routing.APIRouter.add_api_websocket_route
        original_include = routing.APIRouter.include_router
        registrations = self

        def add_api_route(
            router: Any,
            path: str,
            endpoint: Callable[..., object],
            *args: Any,
            **kwargs: Any,
        ) -> None:
            registrations.record(endpoint, kwargs.get("dependencies"), path, kwargs.get("methods"))
            made = registrations.made(sys._getframe(1), path)  # noqa: SLF001 -- the caller is what is asked
            original_add(router, path, endpoint, *args, **kwargs)
            if made is not None:
                registrations.added(router, made, kwargs.get("methods") or ("GET",))

        def add_api_websocket_route(
            router: Any,
            path: str,
            endpoint: Callable[..., object],
            *args: Any,
            **kwargs: Any,
        ) -> None:
            registrations.record(endpoint, kwargs.get("dependencies"), path, None)
            made = registrations.made(sys._getframe(1), path)  # noqa: SLF001 -- the caller is what is asked
            original_ws(router, path, endpoint, *args, **kwargs)
            if made is not None:
                registrations.added(router, made, ("WS",))

        def include_router(
            router: Any,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            before = len(router.routes)
            registrations.depth += 1
            try:
                original_include(router, *args, **kwargs)
            finally:
                registrations.depth -= 1
            if registrations.watched is not None:
                child = args[0] if args else kwargs["router"]
                registrations.included(router, router.routes[before:], child)

        routing.APIRouter.add_api_route = add_api_route
        routing.APIRouter.add_api_websocket_route = add_api_websocket_route
        routing.APIRouter.include_router = include_router

    def made(self, frame: types.FrameType, path: str) -> _Registration | None:
        if self.watched is None or self.depth:
            return None
        return self.watched.registration(frame, path)

    def added(self, router: APIRouter, made: _Registration, methods: Iterable[str]) -> None:
        assert self.watched is not None
        route = router.routes[-1]
        setattr(route, _REGISTRATION, made)
        self.watched.added.append((router, route))
        self.watched.registered.extend((made, method.upper()) for method in methods)

    def included(self, router: APIRouter, entries: Sequence[BaseRoute], child: APIRouter) -> None:
        """Up to FastAPI 0.136 an include copies the child's routes, in order; later ones add one entry
        that reads the child's routes live.
        """
        from starlette.routing import Route, WebSocketRoute

        assert self.watched is not None
        if len(entries) == 1 and type(entries[0]).__name__ == "_IncludedRouter":
            self.watched.children[id(entries[0])] = child
            self.watched.added.append((router, entries[0]))
            return
        self.watched.copy_included(router, child)
        served = [route for route in child.routes if isinstance(route, (Route, WebSocketRoute))]
        for copy, route in zip(entries, served, strict=False):
            if (made_at := getattr(route, _REGISTRATION, None)) is not None:
                setattr(copy, _REGISTRATION, made_at)
                self.watched.added.append((router, copy))

    def record(
        self, endpoint: object, dependencies: Collection[object] | None, path: object, methods: Iterable[str] | None
    ) -> None:
        if self.depth == 0:
            count = len(dependencies or ())
            self.decorator_counts[id(endpoint)].add(count)
            upper = frozenset(m.upper() for m in methods or ())
            self.registrations[id(endpoint)].append((str(path), upper, count))

    def decorator_count(self, endpoint: object, path: str, methods: Iterable[str] | None) -> int | None:
        """The decorator's dependency count for this route, or None when ambiguous."""
        counts = self.decorator_counts.get(id(endpoint), set())
        if len(counts) == 1:
            return next(iter(counts))
        # Stacked decorators: an include only prepends a prefix, so the registered
        # path is a suffix of the live one and the methods are unchanged.
        upper = frozenset(m.upper() for m in methods or ())
        matching = {
            count
            for registered, registered_methods, count in self.registrations.get(id(endpoint), ())
            if path.endswith(registered) and registered_methods == upper
        }
        return next(iter(matching)) if len(matching) == 1 else None


REGISTRATIONS = _Registrations()


def _outer_qualname(qualname: str) -> str:
    """``X.<locals>.Y`` -> ``X``: a closure is identified by the function that made it."""
    return qualname.split(".<locals>", 1)[0]


def _instance_qualname(qualname: str, *, member: bool) -> str:
    """``C`` -> ``C()`` for an instance, ``C.m`` -> ``C().m`` for a method bound to one."""
    owner, dot, attr = qualname.rpartition(".")
    return _outer_qualname(f"{owner}().{attr}" if member and dot else f"{qualname}()")


def callable_id(call: object) -> str:
    if isinstance(call, functools.partial):
        return callable_id(call.func)
    if inspect.ismethod(call):
        func = call.__func__
        if inspect.isclass(call.__self__) or not inspect.isfunction(func):
            return callable_id(func)
        return f"{func.__module__}:{_instance_qualname(func.__qualname__, member=True)}"
    if inspect.isclass(call):
        return f"{call.__module__}:{_outer_qualname(call.__qualname__)}"
    if inspect.isfunction(call):
        qualname = call.__qualname__
        if "<locals>" in qualname:
            return f"{call.__module__}:{_outer_qualname(qualname)}"
        if call.__name__ == "<lambda>":
            return f"{call.__module__}:<lambda>@L{call.__code__.co_firstlineno}"
        return f"{call.__module__}:{qualname}"
    if inspect.isbuiltin(call):
        return f"{getattr(call, '__module__', None) or 'builtins'}:{call.__qualname__}"
    cls = type(call)
    return f"{cls.__module__}:{_instance_qualname(cls.__qualname__, member=False)}"


def _unwrapped(endpoint: Callable[..., object]) -> Callable[..., object]:
    """``endpoint`` without its wrappers and ``functools.partial``s."""
    target = inspect.unwrap(endpoint)
    while isinstance(target, functools.partial):
        target = inspect.unwrap(target.func)
    return target


def _code_of(endpoint: Callable[..., object]) -> Callable[..., object]:
    """What ``endpoint`` is identified and located by: the function or class it runs, a callable object's
    ``__call__``, or, where that is not Python code, the object's type.
    """
    target = _unwrapped(endpoint)
    if hasattr(target, "__qualname__"):
        return target
    call = inspect.unwrap(type(target).__call__)
    return call if inspect.isfunction(call) else type(target)


def _endpoint_name(endpoint: Callable[..., object]) -> str:
    target = _unwrapped(endpoint)
    return getattr(endpoint, "__name__", None) or getattr(target, "__name__", None) or type(target).__name__


def endpoint_id(func: Callable[..., object]) -> str:
    """``module:qualname`` of a route handler, ``<locals>`` kept: handlers are not
    merged like closures. A lambda is ``<lambda>@L<line>``, as two lambdas share a name.
    """
    target = _code_of(func)
    qualname = target.__qualname__
    if getattr(target, "__name__", "") == "<lambda>" and qualname.endswith("<lambda>"):
        qualname = f"{qualname}@L{target.__code__.co_firstlineno}"
    # A method of a built-in type has no ``__module__``.
    return f"{getattr(target, '__module__', None) or 'builtins'}:{qualname}"


def _rel(path: str | None, repo_root: Path | None) -> str | None:
    if path is None:
        return None
    p = Path(path).resolve()
    if repo_root is not None:
        try:
            return p.relative_to(repo_root).as_posix()
        except ValueError:
            pass
    return p.as_posix()


def def_location(func: Callable[..., object], repo_root: Path | None) -> tuple[str | None, int | None]:
    """(file, line of the ``def``) for a function, skipping its decorators."""
    target = _code_of(func)
    try:
        path = inspect.getsourcefile(target)
        lines, start = inspect.getsourcelines(target)
    except _SOURCE_ERRORS:
        return None, None
    line = start
    if inspect.isclass(target):
        line += next((k for k, text in enumerate(lines) if text.lstrip().startswith("class ")), 0)
    elif getattr(target, "__name__", "") != "<lambda>":
        line += next((k for k, text in enumerate(lines) if _DEF_RE.match(text)), 0)
    return _rel(path, repo_root), line


def _param_kind(endpoint: Callable[..., object], name: str | None) -> str:
    from fastapi import params

    try:
        signature = inspect.signature(endpoint, eval_str=True)
    except _SIGNATURE_ERRORS:
        signature = inspect.signature(endpoint)
    parameter = signature.parameters.get(name or "")
    if parameter is None:
        return "unknown"
    if isinstance(parameter.default, params.Depends):
        return "default"
    if typing.get_origin(parameter.annotation) is typing.Annotated:
        return "annotated"
    return "unknown"


def _dep_tree(dependant: Dependant, seen: tuple[int, ...] = ()) -> _DepTree:
    node: _DepTree = {"id": callable_id(dependant.call), "param": dependant.name, "sub": []}
    if id(dependant) in seen:
        return node
    node["sub"] = [_dep_tree(d, (*seen, id(dependant))) for d in dependant.dependencies if d.call is not None]
    return node


def _closure(nodes: list[_DepTree]) -> list[str]:
    out: list[str] = []
    todo = list(reversed(nodes))
    while todo:
        node = todo.pop()
        if node["id"] not in out:
            out.append(node["id"])
        todo.extend(reversed(node["sub"]))
    return out


def _served_routes(route_list: Iterable[BaseRoute]) -> Iterator[tuple[BaseRoute, _ServedRoute]]:
    """``(original route, route as served)`` for each route, in dispatch order.

    Up to FastAPI 0.136, ``include_router`` copies the child's routes into the
    parent, so a route list holds them as served. From 0.137 it keeps the child
    router live behind one ``_IncludedRouter`` entry, and
    ``fastapi.routing.iter_route_contexts`` (0.137.2+) gives each route as
    served: the full path and the include's dependencies. An API route is then
    its route context, which reads like an ``APIRoute``; other routes are the
    Starlette route FastAPI builds for them.
    """
    import fastapi
    from fastapi import routing

    iterate = getattr(routing, "iter_route_contexts", None)
    if iterate is None:
        for route in route_list:
            if type(route).__name__ == "_IncludedRouter":
                # 0.137.0 and 0.137.1 keep includes live but cannot list the routes as served.
                raise SystemExit(
                    f"walking app.routes failed: FastAPI {fastapi.__version__} keeps included routers live "
                    "but has no fastapi.routing.iter_route_contexts; use FastAPI 0.137.2 or later"
                )
            yield route, cast("_ServedRoute", route)
        return
    for context in iterate(route_list):
        original = context.original_route
        # The private field holds the effective route for an included one; there is no public accessor.
        effective = getattr(context, "_route_context", None)
        if effective is None:
            yield original, cast("_ServedRoute", original)
        elif isinstance(original, routing.APIRoute):
            yield original, context
        else:
            yield original, effective.starlette_route or original


def walk_app(
    app: FastAPI, repo_root: Path | None, installed: _Installed | None = None, *, dependencies: bool = True
) -> dict[str, object]:
    """Every route of ``app`` in dispatch order, entering mounted applications.
    ``installed`` attributes a handler of installed code to its distribution.
    Without ``dependencies`` the rows have no dependency keys (``--routes-only``).
    """
    from fastapi import FastAPI, routing
    from starlette.routing import Mount, Route, WebSocketRoute

    routes: list[dict[str, object]] = []
    mounts: list[dict[str, object]] = []
    other: list[dict[str, object]] = []

    def visit(route_list: Iterable[BaseRoute], prefix: str, n_app: int, app_id: str) -> None:
        for original, route in _served_routes(route_list):
            if isinstance(original, (routing.APIRoute, routing.APIWebSocketRoute)):
                is_ws = isinstance(original, routing.APIWebSocketRoute)
                first = len(routes)
                routes.extend(
                    _api_route_rows(
                        route,
                        is_ws=is_ws,
                        prefix=prefix,
                        n_app=n_app,
                        app_id=app_id,
                        repo_root=repo_root,
                        order=len(routes),
                        installed=installed,
                        dependencies=dependencies,
                    )
                )
                if (made := getattr(original, _REGISTRATION, None)) is not None:
                    for row in routes[first:]:
                        row["registration"] = made._asdict()
            elif isinstance(route, Mount):
                visit_mount(route, prefix, app_id)
            elif isinstance(route, (Route, WebSocketRoute)):
                row = _plain_route_row(route, prefix, repo_root, installed)
                if row is not None:
                    # Dispatch order: the plain route comes before the API route of this index.
                    other.append({**row, "order": len(routes)})
            else:
                other.append({"path": prefix + getattr(route, "path", "?"), "kind": type(route).__name__})

    def visit_mount(route: Mount, prefix: str, app_id: str) -> None:
        sub_app = route.app
        if isinstance(sub_app, FastAPI):
            mounts.append({"path": prefix + route.path, "app": "FastAPI"})
            visit(sub_app.routes, prefix + route.path, len(sub_app.router.dependencies), f"mount:{prefix + route.path}")
            return
        row: dict[str, object] = {"path": prefix + route.path, "app": type(sub_app).__name__}
        if _keeps_static_files_dispatch(sub_app):
            row["static_files"] = True
        mounts.append(row)
        if getattr(route, "routes", None):
            visit(route.routes, prefix + route.path, 0, app_id)

    visit(app.routes, "", len(app.router.dependencies), "app")
    return {
        "redirect_slashes": bool(cast("object", app.router.redirect_slashes)),
        "routes": routes,
        "mounts": mounts,
        "other_routes": other,
        "summary": {
            "routes": len(routes),
            "http": sum(1 for r in routes if r["kind"] == "http"),
            "websocket": sum(1 for r in routes if r["kind"] == "websocket"),
        },
    }


def _keeps_static_files_dispatch(app: object) -> bool:
    """Whether ``app`` is Starlette's StaticFiles with its ``__call__`` and ``get_response``, which answer
    405 to every method but GET and HEAD, whatever its class is named.
    """
    static = getattr(sys.modules.get("starlette.staticfiles"), "StaticFiles", None)
    return (
        static is not None
        and isinstance(app, static)
        and type(app).__call__ is static.__call__
        and getattr(app.get_response, "__func__", None) is static.get_response
    )


def _api_route_rows(
    route: _ServedRoute,
    *,
    is_ws: bool,
    prefix: str,
    n_app: int,
    app_id: str,
    repo_root: Path | None,
    order: int,
    installed: _Installed | None,
    dependencies: bool = True,
) -> list[dict[str, object]]:
    """One row per method of a FastAPI route (``WS`` for a WebSocket route)."""
    endpoint = route.endpoint
    file, line = def_location(endpoint, repo_root)
    row: dict[str, object] = {
        "path": prefix + route.path,
        "kind": "websocket" if is_ws else "http",
        "handler": _endpoint_name(endpoint),
        "handler_id": endpoint_id(endpoint),
        "file": file,
        "line": line,
        "library": _library_of(endpoint, installed),
        "app": app_id,
    }
    if dependencies:
        route_deps, param_deps = _route_dependencies(route, endpoint, n_app, is_ws=is_ws)
        row.update(route_deps=route_deps, param_deps=param_deps, closure=_closure([*route_deps, *param_deps]))
    methods = ["WS"] if is_ws else sorted(route.methods or ())
    return [{"method": method, "order": order + k, **row} for k, method in enumerate(methods)]


def _library_of(endpoint: Callable[..., object], installed: _Installed | None) -> _Library | None:
    """Where installed code defines ``endpoint``; None for a handler of the package or without ``installed``."""
    if installed is None:
        return None
    try:
        return installed.location(endpoint)
    except _NotCapturable:
        return None


def _layered_dependants(
    route: _ServedRoute,
    endpoint: Callable[..., object],
    n_app: int,
    *,
    is_ws: bool,
) -> list[tuple[Dependant, str]]:
    """The route's dependants with the layer each comes from: ``app``, ``router``,
    ``route decorator`` (``unknown`` when stacked decorators leave it ambiguous)
    for the route-level ones, ``direct`` for those of the handler's parameters.
    """
    n_route = len(route.dependencies)
    n_decorator = REGISTRATIONS.decorator_count(
        endpoint, route.path, None if is_ws else getattr(route, "methods", None)
    )
    out: list[tuple[Dependant, str]] = []
    for index, dependant in enumerate(route.dependant.dependencies):
        if dependant.call is None:
            continue
        if index >= n_route:
            layer = "direct"
        elif index < n_app:
            layer = "app"
        elif n_decorator is None:
            layer = "unknown"
        else:
            layer = "route decorator" if index >= n_route - n_decorator else "router"
        out.append((dependant, layer))
    return out


def _route_dependencies(
    route: _ServedRoute,
    endpoint: Callable[..., object],
    n_app: int,
    *,
    is_ws: bool,
) -> tuple[list[_DepTree], list[_DepTree]]:
    """The route's dependency layers (app, router, decorator) and its parameters'
    dependencies, each a tree, in FastAPI's order.
    """
    route_deps: list[_DepTree] = []
    param_deps: list[_DepTree] = []
    for dependant, layer in _layered_dependants(route, endpoint, n_app, is_ws=is_ws):
        tree = _dep_tree(dependant)
        if layer == "direct":
            param_deps.append({**tree, "how": _param_kind(endpoint, dependant.name)})
        else:
            route_deps.append({**tree, "param": None, "via": layer})
    return route_deps, param_deps


def _plain_route_row(
    route: Route | WebSocketRoute, prefix: str, repo_root: Path | None, installed: _Installed | None
) -> dict[str, object] | None:
    """A Starlette ``Route`` or ``WebSocketRoute``; None for FastAPI's own
    ``/docs``, ``/redoc`` and ``/openapi.json``.
    """
    module = getattr(route.endpoint, "__module__", "") or ""
    if module.startswith("fastapi."):
        return None
    file, line = def_location(route.endpoint, repo_root)
    row: dict[str, object] = {
        "path": prefix + route.path,
        "kind": type(route).__name__,
        "methods": sorted(getattr(route, "methods", None) or ()),
        "handler_id": endpoint_id(route.endpoint),
        "file": file,
        "line": line,
    }
    # Without a name of its own, the id's last segment (``__call__``) would pass for the route's name.
    if not hasattr(route.endpoint, "__qualname__"):
        row["handler"] = _endpoint_name(route.endpoint)
    if (library := _library_of(route.endpoint, installed)) is not None:
        row["library"] = library
    return row


def load_app(spec: str) -> FastAPI:
    module_name, _, attribute = spec.partition(":")
    if not module_name or not attribute:
        raise ValueError(f"--app {spec!r}: expected module:attribute")
    factory = attribute.endswith("()")
    app: Any = importlib.import_module(module_name)
    for part in attribute.removesuffix("()").split("."):
        app = getattr(app, part)
    return app() if factory else app


class _NotCapturable(Exception):
    """A requested fact cannot be recorded; the message says why."""


class _IncludeSites:
    """The router handed to each ``include_router`` call written in the package at a requested place.

    The call is attributed to the innermost frame outside FastAPI, so a router
    that library code includes while it builds is not mistaken for the consumer's.
    """

    def __init__(self, repo_root: Path, spans: list[_Span]) -> None:
        self.repo_root = repo_root
        self.spans = spans
        self.routers: list[list[APIRouter]] = [[] for _ in spans]

    def install(self) -> None:
        from fastapi import routing

        original = routing.APIRouter.include_router
        sites = self

        def include_router(
            router: Any,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            sites.record(sys._getframe(1), cast("APIRouter", args[0] if args else kwargs.get("router")))  # noqa: SLF001 -- the one way to the caller's frame
            return original(router, *args, **kwargs)

        routing.APIRouter.include_router = include_router

    def record(self, frame: types.FrameType | None, child: APIRouter) -> None:
        while frame is not None and frame.f_globals.get("__name__", "").split(".")[0] == "fastapi":
            frame = frame.f_back
        if frame is None:
            return
        try:
            file = Path(frame.f_code.co_filename).resolve().relative_to(self.repo_root).as_posix()
        except (OSError, ValueError):
            return
        for index, span in enumerate(self.spans):
            if span["file"] == file and span["start"] <= frame.f_lineno <= span["end"]:
                self.routers[index].append(child)


def _normalized(dist: str) -> str:
    return re.sub(r"[-_.]+", "-", dist).lower()


def _top_level_owners(distributions: Iterable[Distribution]) -> dict[str, list[str]]:
    """The distributions that hold each top-level name, as ``packages_distributions`` of later Pythons gives
    them. 3.10's reads ``top_level.txt`` alone, which hatchling, flit, pdm and uv's build backend do not write.
    """
    owners: dict[str, list[str]] = defaultdict(list)
    for dist in distributions:
        names = (dist.read_text("top_level.txt") or "").split()
        if not names:
            inferred = {
                path.parts[0] if len(path.parts) > 1 else inspect.getmodulename(path) or str(path)
                for path in dist.files or ()
            }
            names = [name for name in inferred if "." not in name]
        for name in names:
            owners[name].append(dist.metadata["Name"])
    return owners


class _Installed:
    """Which installed distribution defines a callable, and the versions of those named. The backend is
    ``package``, or with None every module the import loaded from ``import_root`` itself.
    """

    def __init__(self, package: str | None, import_root: Path) -> None:
        import importlib.metadata

        self.package = package
        self.import_root = import_root.resolve()
        self.metadata = importlib.metadata
        if sys.version_info >= (3, 11):
            self.owners = importlib.metadata.packages_distributions()
        else:
            self.owners = _top_level_owners(importlib.metadata.distributions())
        roots = {Path(entry).resolve() for entry in sys.path if entry and Path(entry).is_dir()}
        self.roots = sorted(roots, key=lambda root: len(root.parts), reverse=True)
        self.versions: dict[str, str] = {"fastapi": importlib.metadata.version("fastapi")}
        self.records: dict[str, frozenset[str]] = {}

    def _recorded(self, name: str) -> frozenset[str]:
        if name not in self.records:
            self.records[name] = frozenset(str(path) for path in self.metadata.distribution(name).files or ())
        return self.records[name]

    def in_package(self, callable_id: str) -> bool:
        module = callable_id.split(":", 1)[0]
        if self.package is not None:
            return module.split(".")[0] == self.package
        file = getattr(sys.modules.get(module), "__file__", None)
        return file is not None and self._root(Path(file).resolve()) == self.import_root

    def _root(self, path: Path) -> Path | None:
        """The deepest ``sys.path`` directory ``path`` is under (an environment inside the import root's)."""
        return next((root for root in self.roots if path.is_relative_to(root)), None)

    def location(self, call: object, *, folded: bool = False) -> _Library:
        """``folded``: a closure is located at the function that made it, as its id names that function."""
        file, line = _definition(_outer_function(call) if folded else call)
        if file is None or line is None:
            raise _NotCapturable(f"{callable_id(call)} has no source file")
        path = Path(file).resolve()
        root = self._root(path)
        if root is None:
            # A package file linked in from a cache is on the import path where it was imported from.
            path = _imported_as(path)
            root = self._root(path)
        if root is None:
            raise _NotCapturable(f"{file} is not on the import path")
        rel = path.relative_to(root)
        top = rel.parts[0].removesuffix(".py")
        owners = self.owners.get(top)
        if (top == self.package) if self.package is not None else (root == self.import_root):
            raise _NotCapturable(f"{callable_id(call)} is defined in the backend package, not in installed code")
        if not owners:
            raise _NotCapturable(f"{rel.as_posix()} ({callable_id(call)}) is not in an installed distribution")
        # Distributions of one namespace package share its top-level name; the one whose RECORD lists the file owns it.
        listing = [name for name in sorted(owners) if rel.as_posix() in self._recorded(name)]
        if not listing and len(owners) > 1:
            raise _NotCapturable(
                f"{rel.as_posix()} ({callable_id(call)}) is in no RECORD of {', '.join(sorted(owners))}, "
                "which share its top-level name"
            )
        dist = _normalized((listing or sorted(owners))[0])
        self.versions[dist] = self.metadata.version(dist)
        return {"dist": dist, "file": rel.as_posix(), "line": line}


def _imported_as(target: Path) -> Path:
    """The path a loaded module has on the import path when its file is a link to ``target``, else ``target``."""
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and file.endswith(".py") and os.path.realpath(file) == str(target):
            # Its directory resolved, as the import path's are, and the link to the file kept.
            return Path(os.path.realpath(os.path.dirname(file)), os.path.basename(file))
    return target


def _outer_function(call: object) -> object:
    """The function that made a closure dependency, else ``call``."""
    while isinstance(call, functools.partial):
        call = call.func
    if not (inspect.isfunction(call) and "<locals>" in call.__qualname__):
        return call
    outer: Any = sys.modules.get(call.__module__)
    for part in call.__qualname__.split(".<locals>", 1)[0].split("."):
        outer = getattr(outer, part, None)
    return call if outer is None else outer


def _definition(call: object) -> tuple[str | None, int | None]:
    """Where FastAPI reads ``call``: a function's ``def``, a class's ``class``
    line, an instance's class's ``__call__``.
    """
    if isinstance(call, functools.partial):
        return _definition(call.func)
    if inspect.ismethod(call):
        return _definition(call.__func__)
    if inspect.isclass(call) or inspect.isroutine(call):
        return def_location(call, None)
    return def_location(type(call).__call__, None)


class _Recording:
    """The dependency trees of one captured entry and the installed callables they name."""

    def __init__(self, installed: _Installed) -> None:
        self.installed = installed
        self.callables: dict[str, _Library] = {}

    def node(self, dependant: Dependant, *, via: str | None = None, seen: tuple[int, ...] = ()) -> _CapturedNode:
        call = dependant.call
        node: _CapturedNode = {"id": callable_id(call)}
        if via is not None:
            node["via"] = via
        elif dependant.name is not None:
            node["param"] = dependant.name
        if self.installed.in_package(node["id"]):
            return node
        self.callables.setdefault(node["id"], self.installed.location(call, folded=True))
        node["sub"] = (
            []
            if id(dependant) in seen
            else [self.node(d, seen=(*seen, id(dependant))) for d in dependant.dependencies if d.call is not None]
        )
        return node

    def routes(self, child: APIRouter) -> list[dict[str, object]]:
        from fastapi import routing

        rows: list[dict[str, object]] = []
        for original, route in _served_routes(child.routes):
            if not isinstance(original, (routing.APIRoute, routing.APIWebSocketRoute)):
                continue
            is_ws = isinstance(original, routing.APIWebSocketRoute)
            endpoint = route.endpoint
            location = self.installed.location(endpoint)
            route_deps: list[_CapturedNode] = []
            param_deps: list[_CapturedNode] = []
            for dependant, layer in _layered_dependants(route, endpoint, 0, is_ws=is_ws):
                if layer == "direct":
                    param_deps.append(self.node(dependant))
                elif layer == "unknown":
                    raise _NotCapturable(
                        f"{route.path}: which router or decorator a dependency comes from is ambiguous"
                    )
                else:
                    route_deps.append(self.node(dependant, via=layer))
            rows.extend(
                {
                    "method": method,
                    "path": route.path,
                    "kind": "websocket" if is_ws else "http",
                    "handler_id": endpoint_id(endpoint),
                    "location": location,
                    "route_deps": route_deps,
                    "param_deps": param_deps,
                }
                for method in (["WS"] if is_ws else sorted(route.methods or ()))
            )
        if not rows:
            raise _NotCapturable("the router has no routes")
        return rows

    def dependency(self, call: object) -> _CapturedNode:
        from fastapi.dependencies.utils import get_dependant

        runtime_id = callable_id(call)
        if self.installed.in_package(runtime_id):
            raise _NotCapturable(f"it is {runtime_id}, a callable of the package, which the analysis reads from source")
        dependant = get_dependant(path="", call=cast("Callable[..., object]", call))
        return self.node(dependant)


def _import_dotted(dotted: str) -> object:
    parts = dotted.split(".")
    for count in range(len(parts), 0, -1):
        try:
            obj: Any = importlib.import_module(".".join(parts[:count]))
        except ModuleNotFoundError:
            continue
        for part in parts[count:]:
            obj = getattr(obj, part)
        return obj
    raise _NotCapturable(f"no module named {parts[0]!r}")


def _resolve_dependency(item: Mapping[str, str]) -> object:
    if "binding" in item:
        module_name, _, name = item["binding"].partition(":")
        obj: Any = importlib.import_module(module_name)
        for part in name.split("."):
            obj = getattr(obj, part)
        return obj
    return _import_dotted(item["external"])


def capture_library(request: _Request, sites: _IncludeSites, installed: _Installed) -> dict[str, object]:
    """What the app built that the request asks for, one result per requested item, in order.

    A result is ``{"routes": [...], "callables": {...}}`` / ``{"sub": ...}`` or ``{"reason": ...}``.
    """
    includes: list[dict[str, object]] = []
    for routers in sites.routers:
        if len(routers) != 1:
            reason = (
                "the call did not run while the app was imported"
                if not routers
                else f"the call ran {len(routers)} times"
            )
            includes.append({"reason": reason})
            continue
        recording = _Recording(installed)
        try:
            includes.append({"routes": recording.routes(routers[0]), "callables": recording.callables})
        except _NotCapturable as exc:
            includes.append({"reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one entry that cannot be read must not hide the others
            includes.append({"reason": f"{type(exc).__name__}: {exc}"})
    dependencies: list[dict[str, object]] = []
    for item in request["dependencies"]:
        recording = _Recording(installed)
        try:
            node = recording.dependency(_resolve_dependency(item))
            # `dependency` refuses a callable of the package, the only kind of node left unexpanded.
            sub = cast("_ExpandedNode", node)["sub"]
            dependencies.append({"id": node["id"], "sub": sub, "callables": recording.callables})
        except _NotCapturable as exc:
            dependencies.append({"reason": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one entry that cannot be read must not hide the others
            dependencies.append({"reason": f"{type(exc).__name__}: {exc}"})
    return {"includes": includes, "dependencies": dependencies, "versions": installed.versions}


class _Reads:
    """What the import of the app reads: every regular file opened for reading (``open`` audit events,
    which ``io.open_code`` raises for source files too) or loaded as a module, and every directory
    listed (``os.listdir`` and ``os.scandir``, which ``glob``, ``os.walk``, ``pathlib`` and
    ``pkgutil.iter_modules`` go through). Each is kept as opened (made absolute) and as its realpath.
    A file inside ``repo_root`` is hashed when first opened, so an edit while the app is imported is
    seen. The oracle's own files are left out. A bytecode cache read (in ``__pycache__`` or under
    ``sys.pycache_prefix``) counts as its source, or as itself when it has none.
    """

    # The import system lists sys.path entries to find modules and distributions: the modules it finds
    # are recorded as files, and distribution metadata is what the lock pins.
    _FINDERS = frozenset({"importlib._bootstrap_external", "importlib.metadata"})
    # Module discovery lists a directory for the modules in it: only names that could be modules count.
    _DISCOVERY = ("pkgutil", "importlib.resources")
    # The standard library's listing helpers, looked through to find who asked for a listing.
    _HELPERS = frozenset({"os", "glob", "fnmatch", "posixpath", "ntpath", "genericpath", "pathlib", "pathlib._local"})

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root
        self.files: dict[str, tuple[str, str | None]] = {}
        self.dirs: dict[str, tuple[str, list[str] | None, bool]] = {}
        self.active = False
        self._local = threading.local()

    def install(self) -> None:
        self.active = True
        sys.addaudithook(self._hook)

    def _hook(self, event: str, args: tuple[object, ...]) -> None:
        if not self.active or getattr(self._local, "busy", False):
            return
        if event == "open" and args:
            path, flags = args[0], args[2] if len(args) > 2 else 0
            if isinstance(path, int) or path is None:
                return
            if isinstance(flags, int) and flags & os.O_ACCMODE == os.O_WRONLY:
                return
            record = self._add_file
        elif event in ("os.listdir", "os.scandir"):
            path = args[0] if args else None
            if isinstance(path, int) or sys._getframe(1).f_globals.get("__name__") in self._FINDERS:  # noqa: SLF001 -- the stdlib's way to the caller
                return
            path = "." if path is None else path
            record = functools.partial(self._add_dir, discovery=self._by_discovery(sys._getframe(1)))  # noqa: SLF001 -- the stdlib's way to the caller
        else:
            return
        self._local.busy = True
        try:
            record(os.fsdecode(cast("str | bytes | os.PathLike[str]", path)))
        finally:
            self._local.busy = False

    def _by_discovery(self, frame: types.FrameType | None) -> bool:
        while frame is not None and frame.f_globals.get("__name__") in self._HELPERS:
            frame = frame.f_back
        name = frame.f_globals.get("__name__", "") if frame is not None else ""
        return isinstance(name, str) and any(name == m or name.startswith(m + ".") for m in self._DISCOVERY)

    def _add_dir(self, path: str, *, discovery: bool) -> None:
        opened = os.path.abspath(path)
        if opened in self.dirs:
            real, names, before = self.dirs[opened]
            # Listed both ways, every name counts.
            self.dirs[opened] = (real, names, before and discovery)
            return
        real = os.path.realpath(opened)
        names: list[str] | None = None
        # The names a repository directory holds, which the listing returns: an ignored one is not an input.
        if Path(real).is_relative_to(self.repo_root):
            try:
                names = sorted(os.listdir(real))
            except OSError:
                names = []
        self.dirs[opened] = (real, names, discovery)

    def _add_file(self, path: str) -> None:
        opened = os.path.abspath(path)
        prefix = sys.pycache_prefix
        if opened.endswith(".pyc") and (
            "__pycache__" in Path(opened).parts
            or (prefix is not None and Path(opened).is_relative_to(os.path.abspath(prefix)))
        ):
            # A module run from its cache was read as its source: one whose import raised, or that replaced
            # itself in sys.modules, leaves no other trace. A cache without its source counts as itself.
            try:
                source = importlib.util.source_from_cache(opened)
            except ValueError:
                source = None
            if source is not None and os.path.isfile(source):
                opened = source
        if opened in self.files:
            return
        real = os.path.realpath(opened)
        if not os.path.isfile(real) or Path(real).is_relative_to(ORACLES_DIR):
            return
        digest = None
        if Path(real).is_relative_to(self.repo_root):
            try:
                with open(real, "rb") as stream:
                    # hashlib.file_digest is 3.11's.
                    sha256 = hashlib.sha256()
                    while chunk := stream.read(1 << 18):
                        sha256.update(chunk)
                    digest = sha256.hexdigest()
            except OSError:
                pass
        self.files[opened] = (real, digest)

    def stop(self) -> dict[str, object]:
        """The files and directories read, with the places the import may read without them being
        inputs: the interpreter's library directories (``libraries``) and the private working and
        temporary directories, both as given and as realpaths; the interpreter's prefixes
        (``interpreters``), so one inside the repository is known; and ``projects``, the directories
        that the ``direct_url.json`` of a distribution whose metadata the import read points at, or that
        hold an ``.egg-info`` it read, each with the ``entry_points.txt`` of that metadata (None
        without one); and ``distributions``, those whose lock entries count (``_counted``).
        """
        self.active = False
        for module in list(sys.modules.values()):
            file = getattr(module, "__file__", None)
            if isinstance(file, str):
                self._add_file(file)
        paths = sysconfig.get_paths()
        libraries = {paths[name] for name in ("stdlib", "platstdlib", "purelib", "platlib")}
        if isinstance(dynload := sysconfig.get_config_var("DESTSHARED"), str):
            libraries.add(dynload)
        private = {os.getcwd(), tempfile.gettempdir()}
        interpreters = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
        return {
            "files": [
                {"path": real, "opened": opened, "sha256": digest}
                for opened, (real, digest) in sorted(self.files.items())
            ],
            "dirs": [
                {"path": real, "opened": opened, "names": names, "discovery": discovery}
                for opened, (real, names, discovery) in sorted(self.dirs.items())
            ],
            "libraries": _both_forms(libraries),
            "private": _both_forms(private),
            "interpreters": sorted({os.path.realpath(p) for p in interpreters}),
            "projects": [{"path": path, "entry_points": text} for path, text in sorted(self._projects(), key=str)],
            "distributions": _counted(self.files, self.dirs),
        }

    def _projects(self) -> set[tuple[str, str | None]]:
        from urllib.parse import urlsplit
        from urllib.request import url2pathname

        found: set[tuple[str, str | None]] = set()
        for info in {Path(real).parent for real, _ in self.files.values()}:
            project: Path | str | None = None
            if info.name.endswith(".egg-info"):
                # A project's own build metadata: its directory, or the one above a src/ layout.
                project = next((d for d in (info.parent, info.parent.parent) if _holds_metadata_sources(d)), None)
            elif info.name.endswith(".dist-info"):
                try:
                    url = json.loads((info / "direct_url.json").read_text(encoding="utf-8"))["url"]
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if isinstance(url, str) and url.startswith("file://"):
                    project = url2pathname(urlsplit(url).path)
            if project is not None:
                found.add((os.path.realpath(project), _entry_points_text(info)))
        return found


def _counted(
    files: Mapping[str, tuple[str, str | None]], dirs: Mapping[str, tuple[str, list[str] | None, bool]]
) -> dict[str, str]:
    """The distributions installed in ``purelib`` or ``platlib`` whose lock entries can change what the
    import builds, by normalized name, with their installed versions: each one the import ran a module of
    or opened a file of (by its ``RECORD``), read metadata of other than ``entry_points.txt``, that owns a
    ``.pth`` file (every interpreter start runs it), or that holds a file in or below a directory under
    them that the import listed itself (the import system's own search is not recorded). A read counts
    as opened and as its realpath, against each form of the directory, so a venv whose files link
    elsewhere (uv's symlink mode) still matches. A file no ``RECORD`` lists counts for nobody.
    """
    import bisect
    import csv
    import importlib.metadata

    paths = sysconfig.get_paths()
    forms: dict[str, set[str]] = {}
    for site in (paths["purelib"], paths["platlib"]):
        forms.setdefault(os.path.realpath(site), set()).update({os.path.abspath(site), os.path.realpath(site)})
    owners: dict[str, set[str]] = defaultdict(set)
    metadata: dict[str, str] = {}
    versions: dict[str, str] = {}
    counted: set[str] = set()
    for real_site, site_forms in sorted(forms.items()):
        try:
            entries = sorted(os.listdir(real_site))
        except OSError:
            continue
        for entry in entries:
            info = Path(real_site, entry)
            if not entry.endswith((".dist-info", ".egg-info")) or not info.is_dir():
                continue
            dist = importlib.metadata.PathDistribution(info)
            fields = dist.metadata
            raw_name, version = (fields[key] if key in fields else None for key in ("Name", "Version"))  # noqa: SIM401 -- PackageMetadata has no get on 3.10
            if not isinstance(raw_name, str) or not isinstance(version, str):
                continue
            name = _normalized(raw_name)
            versions.setdefault(name, version)
            try:
                with open(info / "RECORD", encoding="utf-8", newline="") as stream:
                    listed = [row[0] for row in csv.reader(stream) if row]
            except OSError:
                listed = [str(path) for path in dist.files or ()]
            for form in site_forms:
                metadata[os.path.join(form, entry)] = name
                for rel in listed:
                    owners[os.path.normpath(os.path.join(form, rel))].add(name)
            if any(rel.endswith(".pth") and "/" not in rel for rel in listed):
                counted.add(name)
    for opened, (real, _) in files.items():
        for path in (opened, real):
            info, base = os.path.split(path)
            if info in metadata:
                # Entry points are read of every distribution (pydantic's plugins, for one) and only run
                # code that is then a read of its own.
                if base != "entry_points.txt":
                    counted.add(metadata[info])
            else:
                counted |= owners.get(path, set())
    owned = sorted(owners)
    every_site = [form for site_forms in forms.values() for form in site_forms]
    for opened, (real, _, _) in dirs.items():
        for path in (opened, real):
            if not any(path == site or path.startswith(site + os.sep) for site in every_site):
                continue
            prefix = path.rstrip(os.sep) + os.sep
            for owned_path in owned[bisect.bisect_left(owned, prefix) :]:
                if not owned_path.startswith(prefix):
                    break
                counted |= owners[owned_path]
    return {name: versions[name] for name in sorted(counted)}


def _entry_points_text(info: Path) -> str | None:
    try:
        return (info / "entry_points.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _holds_metadata_sources(directory: Path) -> bool:
    return any((directory / name).is_file() for name in ("pyproject.toml", "setup.cfg", "setup.py"))


def _both_forms(paths: set[str]) -> list[str]:
    return sorted({form for path in paths for form in (os.path.abspath(path), os.path.realpath(path))})


def load_env_file(path: Path) -> int:
    """Set ``KEY=VALUE`` lines that are not already in the environment; returns how many."""
    count = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        line = line.removeprefix("export ")
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value
            count += 1
    return count


def load_case_definitions() -> dict[str, _Case]:
    cases: dict[str, _Case] = {}
    for module_name, attribute in CASE_MODULES:
        if not (ORACLES_DIR / f"{module_name}.py").is_file():
            continue
        module = importlib.import_module(f"stack_intel.oracles.{module_name}")
        cases.update(getattr(module, attribute))
    return cases


def run_cases(root: Path, repo_root: Path | None) -> dict[str, object]:
    out: dict[str, object] = {}
    for case_id, case in sorted(load_case_definitions().items()):
        package = case.app.split(":", 1)[0].split(".", 1)[0]
        if not (root / package).is_dir():
            continue
        try:
            out[case_id] = {"app": case.app, **walk_app(load_app(case.app), repo_root)}
        except Exception as exc:  # noqa: BLE001 - one broken case must not hide the others
            out[case_id] = {"app": case.app, "error": f"{type(exc).__name__}: {exc}"}
    return {"cases": out}


def keyed(rows: list[_RowT]) -> dict[tuple[str, str, int], _RowT]:
    """Rows keyed by (method, path, occurrence), so a route registered twice compares pairwise."""
    seen: dict[tuple[str, str], int] = defaultdict(int)
    out = {}
    for row in rows:
        base = (cast("str", row["method"]), cast("str", row["path"]))
        out[(*base, seen[base])] = row
        seen[base] += 1
    return out


def _label(key: tuple[str, str, int]) -> str:
    return f"{key[0]} {key[1]}" + (f" #{key[2] + 1}" if key[2] else "")


class Difference(NamedTuple):
    """One difference between the runtime and the analyzer.

    ``key`` is the ``keyed`` key of the route it concerns, ``None`` for a
    difference in the app as a whole (dispatch order, ``redirect_slashes``).
    ``text`` is the line ``compare`` prints.
    """

    cls: str
    key: tuple[str, str, int] | None
    text: str


def differences(runtime: Mapping[str, object], di: Mapping[str, object]) -> list[Difference]:
    out: list[Difference] = []
    expected = keyed(cast("list[_RuntimeRow]", runtime["routes"]))
    actual = keyed(sorted(cast("list[_AnalyzerRow]", di["routes"]), key=lambda r: r.get("order", 0)))
    runtime_ids = {
        dep_id: entry["runtime_id"]
        for dep_id, entry in cast("Mapping[str, _DependencyFunction]", di.get("dependency_functions", {})).items()
        if "runtime_id" in entry
    }
    common = [key for key in expected if key in actual]
    analyzer_order = [key for key in actual if key in expected]
    if common != analyzer_order:
        first = next(k for k, (a, b) in enumerate(zip(common, analyzer_order, strict=False)) if a != b)
        out.append(
            Difference(
                "order_mismatch",
                None,
                f"route {first + 1} of the routes both have: runtime {_label(common[first])}, "
                f"analyzer {_label(analyzer_order[first])}",
            )
        )
    if "redirect_slashes" in runtime:
        have = cast("_AnalyzerApp", di.get("app") or {}).get("redirect_slashes")
        if have != runtime["redirect_slashes"]:
            out.append(
                Difference("redirect_slashes_mismatch", None, f"runtime {runtime['redirect_slashes']}, analyzer {have}")
            )
    for key, row in expected.items():
        got = actual.get(key)
        if got is None:
            out.append(Difference("route_missing", key, _label(key)))
        else:
            out.extend(compare_route(key, row, got, runtime_ids))
    out.extend(Difference("route_extra", key, _label(key)) for key in actual if key not in expected)
    return out


def compare(runtime: Mapping[str, object], di: Mapping[str, object]) -> dict[str, list[str]]:
    diffs: dict[str, list[str]] = {name: [] for name in CLASSES}
    for difference in differences(runtime, di):
        diffs[difference.cls].append(difference.text)
    return diffs


def _where(row: _HandlerRow) -> tuple[object, ...]:
    """Where a handler is defined: its ``def`` in the repository, or in installed code (dist, file in the dist,
    line).
    """
    library = row.get("library")
    if library:
        return (row.get("kind"), library["dist"], library["file"], library["line"])
    return (row.get("kind"), row.get("file"), row.get("line"))


def compare_route(
    key: tuple[str, str, int], row: _RuntimeRow, got: _AnalyzerRow, runtime_ids: Mapping[str, str]
) -> list[Difference]:
    """One route both sides have: its handler, location and dependencies. An analyzer
    dependency the library capture filled is read as the id FastAPI reports for it (``runtime_ids``).
    """

    def known(dep_id: str) -> str:
        return runtime_ids.get(dep_id, dep_id)

    label = _label(key)
    out: list[Difference] = []

    def differ(cls: str, text: str) -> None:
        out.append(Difference(cls, key, f"{label}: {text}"))

    if got.get("handler_id") != row["handler_id"]:
        differ("handler_mismatch", f"runtime {row['handler_id']}, analyzer {got.get('handler_id')}")
    want_where, have_where = _where(row), _where(got)
    if want_where != have_where:
        differ("location_mismatch", f"runtime {want_where}, analyzer {have_where}")
    deps = got.get("deps") or []
    want_route = [d["id"] for d in row["route_deps"]]
    have_route = [known(d["id"]) for d in deps if d.get("via") != "direct"]
    if want_route != have_route:
        differ("route_deps_mismatch", f"runtime {want_route}, analyzer {have_route}")
    else:
        # The runtime cannot tell a stacked decorator's dependencies apart ("unknown").
        want_via = [d["via"] for d in row["route_deps"]]
        have_via = [d.get("via") for d in deps if d.get("via") != "direct"]
        if any(w != h for w, h in zip(want_via, have_via, strict=False) if w != "unknown"):
            differ("via_mismatch", f"runtime {want_via}, analyzer {have_via}")
    want_params = sorted((d["param"], d["id"]) for d in row["param_deps"])
    have_params = sorted((d.get("param"), known(d["id"])) for d in deps if d.get("via") == "direct")
    if want_params != have_params:
        differ("param_deps_mismatch", f"runtime {want_params}, analyzer {have_params}")
    have_closure = {known(dep_id) for dep_id in got.get("all_deps") or ()}
    if set(row["closure"]) != have_closure:
        missing = sorted(set(row["closure"]) - have_closure)
        extra = sorted(have_closure - set(row["closure"]))
        differ("closure_mismatch", f"missing {missing}, extra {extra}")
    return out


def _print_compare(diffs: dict[str, list[str]], show: int = 20) -> int:
    total = 0
    for name in CLASSES:
        rows = diffs[name]
        total += len(rows)
        print(f"{name}: {len(rows)}")
        for row in rows[:show]:
            print(f"  {row}")
        if len(rows) > show:
            print(f"  ... {len(rows) - show} more")
    return 1 if total else 0


def _site(text: str) -> tuple[str, int]:
    file, _, line = text.rpartition(":")
    return file, int(line)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--import-root", type=Path)
    parser.add_argument("--app")
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--package")
    parser.add_argument("--flat", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--routes-only", action="store_true")
    parser.add_argument(
        "--watch", action="append", default=[], type=_site, metavar="FILE:LINE", help="report whether this line runs"
    )
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("RUNTIME", "DI"))
    args = parser.parse_args(argv)
    if args.flat and args.package is not None:
        parser.error("--flat and --package are mutually exclusive")
    if args.compare is None and args.out is None:
        parser.error("--out is required unless --compare is given")
    if args.compare is None and args.cases is None and (args.import_root is None or args.app is None):
        parser.error("give --cases DIR, or --import-root DIR with --app module:attr")
    if args.capture is not None and (args.cases is not None or args.repo_root is None):
        parser.error("--capture needs --import-root, --app and --repo-root, and no --cases")
    if args.routes_only and (args.capture is not None or args.cases is not None):
        parser.error("--routes-only needs --import-root and --app, and no --capture or --cases")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.compare is not None:
        runtime_path, di_path = args.compare
        runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        di = json.loads(di_path.read_text(encoding="utf-8"))
        return _print_compare(compare(runtime, di))

    sys.dont_write_bytecode = True
    if args.env_file is not None:
        load_env_file(args.env_file)
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep or not key:
            print(f"--set {item!r}: expected KEY=VALUE", file=sys.stderr)
            return 2
        os.environ[key] = value
    repo_root = args.repo_root.resolve() if args.repo_root else None
    # Before FastAPI is imported: importing it is part of the import, and reads distribution metadata.
    reads = _Reads(repo_root or Path.cwd()) if args.routes_only else None
    if reads is not None:
        reads.install()
    REGISTRATIONS.install()
    if args.capture is not None and repo_root is not None:
        request = json.loads(args.capture.read_text(encoding="utf-8"))
        sites = _IncludeSites(repo_root, request["includes"])
        sites.install()
        sys.path.insert(0, str(args.import_root.resolve()))
        load_app(args.app)
        result = capture_library(request, sites, _Installed(request["package"], args.import_root))
    elif args.cases is not None:
        root = args.cases.resolve()
        sys.path.insert(0, str(root))
        result = run_cases(root, repo_root)
    elif reads is not None:
        # After FastAPI is imported, so that the repository cannot shadow it.
        sys.path.insert(0, str(args.import_root.resolve()))
        app = load_app(args.app)
        read = reads.stop()
        installed = _Installed(args.package, args.import_root)
        result = {"app": args.app, **walk_app(app, repo_root, installed, dependencies=False)}
        result["versions"] = installed.versions
        result["reads"] = read
    else:
        watched = _Watched(repo_root, args.watch) if args.watch and repo_root is not None else None
        sys.path.insert(0, str(args.import_root.resolve()))
        if watched is not None:
            REGISTRATIONS.watched = watched
            watched.start()
        app = load_app(args.app)
        watch: dict[str, object] = {}
        if watched is not None:
            unran = watched.stop()
            lost, moved = watched.displaced(app)
            watch = {
                "unran": unran,
                "lost": [made._asdict() for made in lost],
                "moved": [made._asdict() for made in moved],
                "registrations": [{**made._asdict(), "method": method} for made, method in watched.registered],
            }
        result = {
            "app": args.app,
            **walk_app(
                app, repo_root, _Installed(args.package, args.import_root) if args.package or args.flat else None
            ),
            **watch,
        }
    import fastapi

    # The include model the analysis must use to compare with this run.
    result["fastapi_version"] = fastapi.__version__
    write_atomically(args.out, json.dumps(result, indent=1, sort_keys=False) + "\n")
    return 0


def write_atomically(path: Path, text: str) -> None:
    """A reader sees no file or the whole of it, never a partial one."""
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as tmp:
        tmp.write(text)
    os.replace(tmp.name, path)


def exit_without_joining_threads(run: Callable[[], int]) -> NoReturn:
    """Exits with ``run``'s status the way ``raise SystemExit(run())`` would, but through ``os._exit``:
    a normal exit joins non-daemon threads, so one the app started at import would keep the process
    alive after the result is written. Exit handlers do not run.
    """
    try:
        code = run()
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            code = exc.code or 0
        else:
            print(exc.code, file=sys.stderr)
            code = 1
    except BaseException:  # noqa: BLE001 -- anything the app raises is exit 1
        traceback.print_exc()
        code = 1
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        try:
            if stream is not None:
                stream.flush()
        except BaseException:  # noqa: BLE001, S110, PERF203 -- the app may have closed or replaced it
            pass
    os._exit(code)


if __name__ == "__main__":
    exit_without_joining_threads(main)
