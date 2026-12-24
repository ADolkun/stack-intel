"""The library capture file: facts about installed code that static analysis cannot see.

``stack-intel capture`` writes ``.stack-intel/library-capture.json`` from a running
app (``format: 1``); the analysis reads it without running anything.

- ``includes``: the routes of a router an ``include_router`` call mounts when the
  router comes from installed code, found by the call's file, the text of its
  router argument and its ``occurrence`` among the calls of that file with the
  same text.
- ``dependencies``: the dependency trees of module-level names bound to a call
  result of installed code (``binding``, ``module:name``, with ``bound_to``, the
  text of the expression it is bound to) and of installed callables named in the
  package (``external``, a dotted name).
- ``callables``: where each installed dependency callable is defined.
- ``app_routes`` (optional; written for ``[backend] source = "capture"``): the
  route table of an app the static analysis cannot assemble, in dispatch order
  (``app_routes.py``). Each route has ``method``, ``path``, ``name`` (the
  handler's own name), ``handler`` (``module:qualname``), and ``file`` and
  ``line`` (the ``def``) only for a handler inside the repository, else null; a
  handler of installed code has ``library`` (distribution, file, line). Beside
  them: ``redirect_slashes``, ``mounts`` (each application mounted that is not a
  FastAPI app, by path and class name, and ``static_files`` when it is Starlette's
  StaticFiles keeping Starlette's ``__call__`` and ``get_response``), ``inputs``,
  the digest of everything that can change the table, which tells whether it is still fresh, with
  ``input_ids``, the git blob id of each file it reads whole, ``input_parts``,
  the other values it is built from (to say what changed), and what
  else the import read that the digest covers: ``input_files``, the repository
  files outside ``backend.root``; ``input_dirs``, the repository directories it
  listed (``.`` for the root), by the names git lists in each (``input_module_dirs``:
  those listed to discover modules, by the names that could be modules); ``entry_points``,
  the directory of each project in the repository whose installed metadata it
  read, by its static entry-point tables or else its metadata files; and
  ``input_distributions``, the installed distributions whose lock entries the
  digest reads, by normalized name.
- ``unfilled`` (optional, never empty): the gaps the capture tried and could not
  fill, or filled with something the analysis does not apply, so that
  ``capture --if-stale`` does not start the app again for them. It has
  ``includes`` (by the same file, router text and occurrence as an include) and
  ``dependencies`` (by ``binding`` with ``bound_to``, or ``external``, as a
  dependency), and only those keys: the reason the app gave can hold a path of
  the machine that captured. A gap whose identity changed is not in it.

A dependency node with ``sub`` is a callable of installed code and the capture
owns its subtree; a node without it is a callable of the backend package, whose
subtree the analysis reads from source. New top-level keys are additive within
``format: 1``; a reader ignores the ones it does not know.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, NotRequired, TypedDict

from stack_intel.file_reads import read_regular_text
from stack_intel.toolchain_pins import normalized_name

FORMAT = 1
ROUTE_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "WS")
Via = Literal["router", "route decorator"]
VIAS: tuple[Via, ...] = ("router", "route decorator")
# Every reader of a dependency tree recurses into ``sub``; a real one is a few
# levels deep, and this bound keeps a crafted file far from the recursion limit.
MAX_SUB_DEPTH = 100
Kind = Literal["http", "websocket"]
KINDS: tuple[Kind, ...] = ("http", "websocket")


class CaptureFormatError(ValueError):
    """The text is not a valid capture file; ``str()`` says where and why."""


class Location(TypedDict):
    dist: str
    file: str  # relative to the distribution's install directory
    line: int


class DepNode(TypedDict):
    id: str
    param: NotRequired[str]  # a parameter's dependency; route-level ones have none
    via: NotRequired[Via]  # route-level dependencies only, relative to the child router
    sub: NotRequired[list[DepNode]]


class CapturedRoute(TypedDict):
    method: str
    path: str  # relative to the child router
    kind: Kind
    handler_id: str
    location: Location
    route_deps: list[DepNode]
    param_deps: list[DepNode]


class CapturedInclude(TypedDict):
    file: str
    router: str  # ast.unparse of the include's router argument
    occurrence: int
    routes: list[CapturedRoute]


class CapturedDependency(TypedDict):
    id: str  # the runtime id of the callable FastAPI reads
    sub: list[DepNode]
    binding: NotRequired[str]
    bound_to: NotRequired[str]  # the expression the binding is bound to, as the analysis reads it
    external: NotRequired[str]


class UnfilledInclude(TypedDict):
    file: str
    router: str
    occurrence: int


class UnfilledDependency(TypedDict):
    binding: NotRequired[str]
    bound_to: NotRequired[str]
    external: NotRequired[str]


class Unfilled(TypedDict):
    includes: list[UnfilledInclude]
    dependencies: list[UnfilledDependency]


class AppRoute(TypedDict):
    method: str
    path: str
    name: str
    handler: str  # module:qualname
    file: str | None  # repository-relative, for a handler inside the repository only
    line: int | None
    library: NotRequired[Location]


class AppMount(TypedDict):
    path: str
    app: str  # the class name of the mounted application
    # Present (true) only for Starlette's StaticFiles that keeps its `__call__` and `get_response`.
    static_files: NotRequired[bool]


class AppRoutes(TypedDict):
    inputs: str
    # The blob id of each repository file the digest reads whole, so a stale table can say which changed.
    input_ids: NotRequired[dict[str, str]]
    # The other values `inputs` is built from (interpreter, env hashes, listings, entry points), to say what changed.
    input_parts: NotRequired[dict[str, str]]
    # Repository files outside backend.root the import read; their content is part of `inputs`.
    input_files: NotRequired[list[str]]
    # Repository directories the import listed; the names git lists in each are part of `inputs`.
    input_dirs: NotRequired[list[str]]
    # Those of input_dirs listed only to discover modules: only names that could be modules count.
    input_module_dirs: NotRequired[list[str]]
    # Directories of repository projects whose installed metadata the import read.
    entry_points: NotRequired[list[str]]
    # Installed distributions the import read, by normalized name; their lock entries are part of `inputs`.
    input_distributions: NotRequired[list[str]]
    redirect_slashes: bool
    routes: list[AppRoute]
    mounts: list[AppMount]


class LibraryCapture(TypedDict):
    format: int
    app: str
    distributions: dict[str, str]
    includes: list[CapturedInclude]
    dependencies: list[CapturedDependency]
    callables: dict[str, Location]
    unfilled: NotRequired[Unfilled]
    app_routes: NotRequired[AppRoutes]


def empty(app: str) -> LibraryCapture:
    return {"format": FORMAT, "app": app, "distributions": {}, "includes": [], "dependencies": [], "callables": {}}


# ── Include keys ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class IncludeSite:
    """One ``include_router`` call: its line span, its router argument's text and
    its 1-based ``occurrence`` among the calls of the file with that text, in source order.
    """

    line: int
    end_line: int
    router: str
    occurrence: int


def _include_calls(tree: ast.Module) -> list[tuple[ast.Call, IncludeSite]]:
    calls: list[tuple[int, int, ast.Call, ast.expr]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "include_router":
            continue
        router = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "router"), None)
        if router is not None:
            calls.append((node.lineno, node.col_offset, node, router))
    seen: dict[str, int] = {}
    found: list[tuple[ast.Call, IncludeSite]] = []
    for line, _, call, router in sorted(calls, key=lambda item: item[:2]):
        text = ast.unparse(router)
        seen[text] = seen.get(text, 0) + 1
        found.append((call, IncludeSite(line, call.end_lineno or line, text, seen[text])))
    return found


def include_sites(tree: ast.Module) -> list[IncludeSite]:
    return [site for _, site in _include_calls(tree)]


def include_site_of(tree: ast.Module, call: ast.Call) -> IncludeSite | None:
    """The site of ``call``, one of the ``include_router`` calls of ``tree``."""
    return next((site for node, site in _include_calls(tree) if node is call), None)


# ── Reading ──────────────────────────────────────────────────────────────


def _fail(where: str, reason: str) -> CaptureFormatError:
    return CaptureFormatError(f"{where}: {reason}")


def _object(value: object, where: str, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    missing = [key for key in required if key not in value]
    if missing:
        raise _fail(where, f"missing {missing[0]!r}")
    unknown = sorted(set(value) - {*required, *optional})
    if unknown:
        raise _fail(where, f"unknown key {unknown[0]!r}")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise _fail(where, "must be a non-empty string")
    return value


def _number(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _fail(where, "must be a positive integer")
    return value


def _items(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise _fail(where, "must be a list")
    return value


def _location(value: object, where: str) -> Location:
    data = _object(value, where, ("dist", "file", "line"))
    return {
        "dist": _text(data["dist"], f"{where}.dist"),
        "file": _text(data["file"], f"{where}.file"),
        "line": _number(data["line"], f"{where}.line"),
    }


def _node(value: object, where: str, required: tuple[str, ...] = (), depth: int = 0) -> DepNode:
    if depth > MAX_SUB_DEPTH:
        raise _fail(where, f"nests 'sub' more than {MAX_SUB_DEPTH} levels deep")
    data = _object(value, where, ("id", *required), ("param", "via", "sub"))
    node: DepNode = {"id": _text(data["id"], f"{where}.id")}
    if "param" in data:
        node["param"] = _text(data["param"], f"{where}.param")
    if "via" in data:
        via = data["via"]
        if via == "router":
            node["via"] = "router"
        elif via == "route decorator":
            node["via"] = "route decorator"
        else:
            raise _fail(f"{where}.via", f"must be one of {', '.join(VIAS)}")
    if "sub" in data:
        node["sub"] = [
            _node(item, f"{where}.sub[{k}]", depth=depth + 1)
            for k, item in enumerate(_items(data["sub"], f"{where}.sub"))
        ]
    return node


def _nodes(value: object, where: str, required: tuple[str, ...] = ()) -> list[DepNode]:
    return [_node(item, f"{where}[{k}]", required) for k, item in enumerate(_items(value, where))]


def _route(value: object, where: str) -> CapturedRoute:
    data = _object(value, where, ("method", "path", "kind", "handler_id", "location", "route_deps", "param_deps"))
    method = _text(data["method"], f"{where}.method")
    if method not in ROUTE_METHODS:
        raise _fail(f"{where}.method", f"must be one of {', '.join(ROUTE_METHODS)}")
    kind = data["kind"]
    if kind == "http":
        route_kind: Kind = "http"
    elif kind == "websocket":
        route_kind = "websocket"
    else:
        raise _fail(f"{where}.kind", f"must be one of {', '.join(KINDS)}")
    if not isinstance(data["path"], str):
        raise _fail(f"{where}.path", "must be a string")
    return {
        "method": method,
        "path": data["path"],
        "kind": route_kind,
        "handler_id": _text(data["handler_id"], f"{where}.handler_id"),
        "location": _location(data["location"], f"{where}.location"),
        "route_deps": _nodes(data["route_deps"], f"{where}.route_deps", ("via",)),
        "param_deps": _nodes(data["param_deps"], f"{where}.param_deps", ("param",)),
    }


def _include(value: object, where: str) -> CapturedInclude:
    data = _object(value, where, ("file", "router", "occurrence", "routes"))
    return {
        "file": _text(data["file"], f"{where}.file"),
        "router": _text(data["router"], f"{where}.router"),
        "occurrence": _number(data["occurrence"], f"{where}.occurrence"),
        "routes": [
            _route(item, f"{where}.routes[{k}]") for k, item in enumerate(_items(data["routes"], f"{where}.routes"))
        ],
    }


def _check_dependency_identity(data: dict[str, object], where: str) -> None:
    if ("binding" in data) == ("external" in data):
        raise _fail(where, "needs exactly one of 'binding' and 'external'")
    if ("bound_to" in data) != ("binding" in data):
        raise _fail(where, "missing 'bound_to'" if "binding" in data else "unknown key 'bound_to'")


def _dependency(value: object, where: str) -> CapturedDependency:
    data = _object(value, where, ("id", "sub"), ("binding", "bound_to", "external"))
    _check_dependency_identity(data, where)
    dependency: CapturedDependency = {
        "id": _text(data["id"], f"{where}.id"),
        "sub": _nodes(data["sub"], f"{where}.sub"),
    }
    if "binding" in data:
        dependency["binding"] = _text(data["binding"], f"{where}.binding")
        dependency["bound_to"] = _text(data["bound_to"], f"{where}.bound_to")
    if "external" in data:
        dependency["external"] = _text(data["external"], f"{where}.external")
    return dependency


def _unfilled_include(value: object, where: str) -> UnfilledInclude:
    data = _object(value, where, ("file", "router", "occurrence"))
    return {
        "file": _text(data["file"], f"{where}.file"),
        "router": _text(data["router"], f"{where}.router"),
        "occurrence": _number(data["occurrence"], f"{where}.occurrence"),
    }


def _unfilled_dependency(value: object, where: str) -> UnfilledDependency:
    data = _object(value, where, (), ("binding", "bound_to", "external"))
    _check_dependency_identity(data, where)
    dependency: UnfilledDependency = {}
    if "binding" in data:
        dependency["binding"] = _text(data["binding"], f"{where}.binding")
        dependency["bound_to"] = _text(data["bound_to"], f"{where}.bound_to")
    if "external" in data:
        dependency["external"] = _text(data["external"], f"{where}.external")
    return dependency


def _unfilled(value: object) -> Unfilled:
    data = _object(value, "unfilled", ("includes", "dependencies"))
    unfilled: Unfilled = {
        "includes": [
            _unfilled_include(item, f"unfilled.includes[{k}]")
            for k, item in enumerate(_items(data["includes"], "unfilled.includes"))
        ],
        "dependencies": [
            _unfilled_dependency(item, f"unfilled.dependencies[{k}]")
            for k, item in enumerate(_items(data["dependencies"], "unfilled.dependencies"))
        ],
    }
    if not unfilled["includes"] and not unfilled["dependencies"]:
        raise _fail("unfilled", "is empty; leave the key out")
    return unfilled


def _app_route(value: object, where: str) -> AppRoute:
    data = _object(value, where, ("method", "path", "name", "handler", "file", "line"), ("library",))
    method = _text(data["method"], f"{where}.method")
    if method not in ROUTE_METHODS:
        raise _fail(f"{where}.method", f"must be one of {', '.join(ROUTE_METHODS)}")
    if not isinstance(data["path"], str):
        raise _fail(f"{where}.path", "must be a string")
    file, line = data["file"], data["line"]
    if (file is None) != (line is None):
        raise _fail(where, "needs both 'file' and 'line', or neither")
    if file is not None and "library" in data:
        raise _fail(where, "has a 'file' in the repository and a 'library'")
    route: AppRoute = {
        "method": method,
        "path": data["path"],
        "name": _text(data["name"], f"{where}.name"),
        "handler": _text(data["handler"], f"{where}.handler"),
        "file": None if file is None else _text(file, f"{where}.file"),
        "line": None if line is None else _number(line, f"{where}.line"),
    }
    if "library" in data:
        route["library"] = _location(data["library"], f"{where}.library")
    return route


def _app_mount(value: object, where: str) -> AppMount:
    data = _object(value, where, ("path", "app"), ("static_files",))
    if not isinstance(data["path"], str):
        raise _fail(f"{where}.path", "must be a string")
    mount: AppMount = {"path": data["path"], "app": _text(data["app"], f"{where}.app")}
    if "static_files" in data:
        if data["static_files"] is not True:
            raise _fail(f"{where}.static_files", "must be true when present")
        mount["static_files"] = True
    return mount


def _text_map(value: object, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise _fail(where, "must map names to strings")
    return dict(value)


_READ_KEYS = (
    "input_ids",
    "input_parts",
    "input_files",
    "input_dirs",
    "input_module_dirs",
    "entry_points",
    "input_distributions",
)
# The lists of what the import read, which `--check` names the changes of.
_READ_LISTS = ("input_files", "input_dirs", "input_module_dirs", "entry_points")


def _repository_paths(data: dict, key: str) -> list[str]:
    where = f"app_routes.{key}"
    paths = [_text(item, f"{where}[{k}]") for k, item in enumerate(_items(data[key], where))]
    if paths != sorted(set(paths)) or any(PurePosixPath(p).is_absolute() or ".." in p.split("/") for p in paths):
        raise _fail(where, "must be sorted, distinct, repository-relative paths")
    return paths


def _app_routes(value: object) -> AppRoutes:
    data = _object(value, "app_routes", ("inputs", "redirect_slashes", "routes", "mounts"), _READ_KEYS)
    if not isinstance(data["redirect_slashes"], bool):
        raise _fail("app_routes.redirect_slashes", "must be true or false")
    table: AppRoutes = {
        "inputs": _text(data["inputs"], "app_routes.inputs"),
        "redirect_slashes": data["redirect_slashes"],
        "routes": [
            _app_route(item, f"app_routes.routes[{k}]")
            for k, item in enumerate(_items(data["routes"], "app_routes.routes"))
        ],
        "mounts": [
            _app_mount(item, f"app_routes.mounts[{k}]")
            for k, item in enumerate(_items(data["mounts"], "app_routes.mounts"))
        ],
    }
    if "input_ids" in data:
        table["input_ids"] = _text_map(data["input_ids"], "app_routes.input_ids")
    if "input_parts" in data:
        table["input_parts"] = _text_map(data["input_parts"], "app_routes.input_parts")
    if "input_files" in data:
        table["input_files"] = _repository_paths(data, "input_files")
    if "input_dirs" in data:
        table["input_dirs"] = _repository_paths(data, "input_dirs")
    if "input_module_dirs" in data:
        table["input_module_dirs"] = _repository_paths(data, "input_module_dirs")
    if "entry_points" in data:
        table["entry_points"] = _repository_paths(data, "entry_points")
    if "input_distributions" in data:
        where = "app_routes.input_distributions"
        names = [_text(item, f"{where}[{k}]") for k, item in enumerate(_items(data["input_distributions"], where))]
        if names != sorted(set(names)) or any(name != normalized_name(name) for name in names):
            raise _fail(where, "must be sorted, distinct, normalized distribution names")
        table["input_distributions"] = names
    return table


def _library_ids(nodes: list[DepNode]) -> set[str]:
    ids: set[str] = set()
    for node in nodes:
        if "sub" in node:
            ids.add(node["id"])
            ids |= _library_ids(node["sub"])
    return ids


def from_json(data: object) -> LibraryCapture:
    """The validated capture. Raises ``CaptureFormatError``."""
    top = data if isinstance(data, dict) else {}
    if not isinstance(data, dict) or "format" not in top:
        raise _fail("the capture", "must be an object with 'format'")
    if type(top["format"]) is not int or top["format"] != FORMAT:
        raise _fail("format", f"is {top['format']!r}; this stack-intel reads format {FORMAT}")
    for key in ("app", "distributions", "includes", "dependencies", "callables"):
        if key not in top:
            raise _fail("the capture", f"missing {key!r}")
    distributions = top["distributions"]
    if not isinstance(distributions, dict):
        raise _fail("distributions", "must be an object")
    callables = top["callables"]
    if not isinstance(callables, dict):
        raise _fail("callables", "must be an object")
    capture: LibraryCapture = {
        "format": FORMAT,
        "app": _text(top["app"], "app"),
        "distributions": {
            _text(name, "distributions"): _text(version, f"distributions.{name}")
            for name, version in distributions.items()
        },
        "includes": [_include(item, f"includes[{k}]") for k, item in enumerate(_items(top["includes"], "includes"))],
        "dependencies": [
            _dependency(item, f"dependencies[{k}]")
            for k, item in enumerate(_items(top["dependencies"], "dependencies"))
        ],
        "callables": {
            _text(callable_id, "callables"): _location(location, f"callables.{callable_id}")
            for callable_id, location in callables.items()
        },
    }
    if "unfilled" in top:
        capture["unfilled"] = _unfilled(top["unfilled"])
    if "app_routes" in top:
        capture["app_routes"] = _app_routes(top["app_routes"])
    _check_consistent(capture)
    return capture


def named_callables(includes: list[CapturedInclude], dependencies: list[CapturedDependency]) -> set[str]:
    """The ids of the installed callables the entries name; each needs a location in ``callables``."""
    named: set[str] = set()
    for include in includes:
        for route in include["routes"]:
            named |= _library_ids(route["route_deps"]) | _library_ids(route["param_deps"])
    for dependency in dependencies:
        named |= {dependency["id"], *_library_ids(dependency["sub"])}
    return named


def _check_consistent(capture: LibraryCapture) -> None:
    dists = {entry["dist"] for entry in capture["callables"].values()}
    for include in capture["includes"]:
        dists.update(route["location"]["dist"] for route in include["routes"])
    if "app_routes" in capture:
        dists.update(route["library"]["dist"] for route in capture["app_routes"]["routes"] if "library" in route)
    named = named_callables(capture["includes"], capture["dependencies"])
    missing = sorted(named - set(capture["callables"]))
    if missing:
        raise _fail("callables", f"has no location for {missing[0]!r}")
    unknown = sorted(dists - set(capture["distributions"]))
    if unknown:
        raise _fail("distributions", f"has no version for {unknown[0]!r}")


def loads(text: str) -> LibraryCapture:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise _fail("the capture", f"is not valid JSON ({exc})") from exc
    except RecursionError as exc:
        raise _fail("the capture", "is nested too deeply to parse") from exc
    return from_json(data)


def read(path: Path, root: Path | None = None) -> LibraryCapture:
    """The capture in ``path``, a file of the repository ``root``
    (``file_reads.read_regular_file``). Raises ``CaptureFormatError``, or
    ``OSError`` or ``UnicodeDecodeError`` when it cannot be read.
    """
    return loads(read_regular_text(path, root))


# ── Writing and comparing ────────────────────────────────────────────────


def dumps(capture: LibraryCapture) -> str:
    """The file's text; the same capture always gives the same bytes."""
    return json.dumps(capture, indent=1, sort_keys=True) + "\n"


def include_key(include: CapturedInclude | UnfilledInclude) -> tuple[str, str, int]:
    return include["file"], include["router"], include["occurrence"]


def dependency_key(dependency: CapturedDependency | UnfilledDependency) -> str:
    return dependency["binding"] if "binding" in dependency else f"external {dependency.get('external', '')}"


def differences(old: LibraryCapture, new: LibraryCapture) -> list[str]:
    """One line per entry that is added, removed or changed from ``old`` to ``new``."""
    lines: list[str] = []
    if old["app"] != new["app"]:
        lines.append(f"app: {old['app']} -> {new['app']}")
    for name in sorted(old["distributions"].keys() | new["distributions"].keys()):
        before, after = old["distributions"].get(name), new["distributions"].get(name)
        if before != after:
            lines.append(f"distribution {name}: {before or 'absent'} -> {after or 'absent'}")
    old_includes = {include_key(i): i for i in old["includes"]}
    new_includes = {include_key(i): i for i in new["includes"]}
    for key in sorted(old_includes.keys() | new_includes.keys()):
        label = f"include {key[0]} {key[1]} #{key[2]}"
        lines.extend(_entry_change(label, old_includes.get(key), new_includes.get(key)))
    old_deps = {dependency_key(d): d for d in old["dependencies"]}
    new_deps = {dependency_key(d): d for d in new["dependencies"]}
    for key in sorted(old_deps.keys() | new_deps.keys()):
        lines.extend(_entry_change(f"dependency {key}", old_deps.get(key), new_deps.get(key)))
    old_unfilled, new_unfilled = unfilled_of(old), unfilled_of(new)
    old_gaps = {include_key(i): i for i in old_unfilled["includes"]}
    new_gaps = {include_key(i): i for i in new_unfilled["includes"]}
    for key in sorted(old_gaps.keys() | new_gaps.keys()):
        label = f"unfilled include {key[0]} {key[1]} #{key[2]}"
        lines.extend(_entry_change(label, old_gaps.get(key), new_gaps.get(key)))
    old_gap_deps = {dependency_key(d): d for d in old_unfilled["dependencies"]}
    new_gap_deps = {dependency_key(d): d for d in new_unfilled["dependencies"]}
    for key in sorted(old_gap_deps.keys() | new_gap_deps.keys()):
        lines.extend(_entry_change(f"unfilled dependency {key}", old_gap_deps.get(key), new_gap_deps.get(key)))
    lines.extend(_app_routes_change(old.get("app_routes"), new.get("app_routes")))
    if not lines and old != new:
        lines.append("callables or entry order changed")
    return lines


def _route_label(route: AppRoute) -> str:
    return f"route {route['method']} {route['path']}"


def _by_label(routes: list[AppRoute]) -> dict[str, list[AppRoute]]:
    grouped: dict[str, list[AppRoute]] = {}
    for route in routes:
        grouped.setdefault(_route_label(route), []).append(route)
    return grouped


INPUTS_CHANGED = "app_routes inputs"


def _app_routes_change(old: AppRoutes | None, new: AppRoutes | None) -> list[str]:
    if old is None or new is None:
        return [] if old is new else [f"app_routes: {'added' if old is None else 'removed'}"]
    lines: list[str] = []
    if any(old.get(key) != new.get(key) for key in ("inputs", "input_ids", "input_parts")):
        lines.append(f"{INPUTS_CHANGED}: the code, lock, config or interpreter the table was captured from changed")
    for key in _READ_LISTS:
        was, is_ = set(_read_list(old, key)), set(_read_list(new, key))
        if was != is_:
            moved = [f"+{rel}" for rel in sorted(is_ - was)] + [f"-{rel}" for rel in sorted(was - is_)]
            lines.append(f"app_routes {key}: {', '.join(moved)}")
    if old["redirect_slashes"] != new["redirect_slashes"]:
        lines.append(f"app_routes redirect_slashes: {old['redirect_slashes']} -> {new['redirect_slashes']}")
    before, after = _by_label(old["routes"]), _by_label(new["routes"])
    lines += [f"{label}: removed" for label in before if label not in after]
    lines += [f"{label}: added" for label in after if label not in before]
    lines += [f"{label}: changed" for label, rows in before.items() if label in after and after[label] != rows]
    if not lines and old["routes"] != new["routes"]:
        lines.append("app_routes: the dispatch order changed")
    flagged = [
        (was, mount)
        for was in old["mounts"]
        for mount in new["mounts"]
        if was != mount and (was["path"], was["app"]) == (mount["path"], mount["app"])
    ]
    lines += [
        f"mount {mount['path']} ({mount['app']}): changed static_files "
        f"{was.get('static_files', False)} -> {mount.get('static_files', False)}"
        for was, mount in flagged
    ]
    same = [m for pair in flagged for m in pair]
    for mount in old["mounts"]:
        if mount not in new["mounts"] and mount not in same:
            lines.append(f"mount {mount['path']} ({mount['app']}): removed")
    for mount in new["mounts"]:
        if mount not in old["mounts"] and mount not in same:
            lines.append(f"mount {mount['path']} ({mount['app']}): added")
    return lines


def _read_list(table: AppRoutes, key: str) -> list[str]:
    paths = table.get(key, [])
    return paths if isinstance(paths, list) else []


def unfilled_of(capture: LibraryCapture) -> Unfilled:
    return capture.get("unfilled", {"includes": [], "dependencies": []})


def _entry_change(label: str, old: Mapping[str, object] | None, new: Mapping[str, object] | None) -> list[str]:
    if old is None:
        return [f"{label}: added"]
    if new is None:
        return [f"{label}: removed"]
    return [] if old == new else [f"{label}: changed"]
