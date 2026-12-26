"""``stack-intel runtime-check``: the static route analysis against the running app.

Imports the configured app with a Python that has the app's dependencies
installed (``--python``, else ``[backend.capture] python``), through the
packaged FastAPI oracle, and compares what FastAPI built with the
dependency map: routes, handlers and their ``def`` locations, dispatch order,
route-level and parameter dependencies, dependency closures and
``redirect_slashes``.

The app is imported by ``runner.run_oracle``: from an empty temporary working
directory and with a clean environment, so a local ``.env``, a stray file or an
ambient variable cannot change the routes. Give every setting the routes depend
on with ``[backend.capture] env``, ``--set`` and ``--env-file``.

Some differences are known blind spots of a static analysis. They are listed
as explained, each with its reason, and do not fail the check:

- a route the runtime serves from an installed library (the oracle attributes
  its handler to a distribution), when the analysis reported a limitation that
  can hide routes (an ``unresolved_include``, an ``opaque_router_call``, a
  ``library_capture_stale``, ...): the analysis could not see inside that call;
- a route registered in a loop, under a branch or with a path the analysis
  could not evaluate: the analysis lists the registering call once. What the
  call registered and the app serves is compared with that row, and a branch or
  loop that did not run is named (see ``classify``);
- the handler and ``def`` location of a route whose endpoint the analysis
  reads to no function or class (``unresolved:``, as a callable object or a
  ``partial``): it names the endpoint as written, at the registering call. The
  route's dependencies must still agree;
- a dependency difference located at a dependency the analysis cannot see
  into (``external``: a module-level name bound to a call result such as
  ``fastapi_users.current_user(...)``; ``unresolved``) and the library capture
  does not fill: the runtime dependency standing in its place, and everything
  beneath it, is explained. Every other dependency of the route must still agree.

The library capture (``stack-intel capture``) removes most of these: routes and
dependencies it fills are compared like any other, an analyzer dependency the
capture filled standing for the id FastAPI reports (``runtime_id``), and an
installed handler's location compared as (distribution, file in it, line).

Exit codes: 0 no unexplained difference, 1 an unexplained difference, 2 the
check could not run (no usable ``--python``, the app did not import, or the
analysis is incomplete, which is found before the app is imported). A captured app (``[backend] source = "capture"``) has
no static analysis to compare with, so the check does not run on one;
``capture --check`` compares the running app with its captured table.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from stack_intel import problems, runner
from stack_intel.config import BackendConfig
from stack_intel.oracles import fastapi_oracle
from stack_intel.terminal import printable, printable_lines

if TYPE_CHECKING:
    from stack_intel.cli import Context

SHOWN = 20
SHOWN_EXPLAINED = 5
CLIP = 200
OPAQUE_KINDS = frozenset({"external", "unresolved"})
DEPENDENCY_CLASSES = ("route_deps_mismatch", "param_deps_mismatch", "closure_mismatch")
HANDLER_CLASSES = ("handler_mismatch", "location_mismatch")

Node = Mapping[str, Any]


@dataclass(frozen=True)
class Classified:
    difference: fastapi_oracle.Difference
    reason: str | None  # why it is explained; None when it is not


def opaque_ids(di: Mapping[str, Any]) -> frozenset[str]:
    """The dependency ids the analysis cannot see into: the library capture has no entry for them."""
    return frozenset(
        dep_id
        for dep_id, entry in di["dependency_functions"].items()
        if entry["kind"] in OPAQUE_KINDS and "runtime_id" not in entry
    )


def runtime_id(functions: Mapping[str, Any], dep_id: str) -> str:
    """The id FastAPI reports for the analyzer's ``dep_id``."""
    return functions.get(dep_id, {}).get("runtime_id", dep_id)


def subtree(node: Node) -> set[str]:
    """The node's id and the ids of everything beneath it."""
    ids = {node["id"]}
    for child in node.get("sub", ()):
        ids |= subtree(child)
    return ids


@dataclass(frozen=True)
class Pairing:
    """How dependencies line up with the runtime's.

    ``covered`` holds the runtime ids standing in the place of a dependency the
    analysis cannot see into. ``agrees`` is False when some other dependency
    differs.
    """

    covered: frozenset[str]
    agrees: bool


def pair_tree(node: Node, have_id: str, functions: Mapping[str, Any], opaque: frozenset[str]) -> Pairing:
    """A runtime dependency and everything beneath it against the analyzer's
    dependency ``have_id`` and its ``sub_deps``.
    """
    if have_id in opaque:
        return Pairing(frozenset(subtree(node)), agrees=True)
    if node["id"] != runtime_id(functions, have_id):
        return Pairing(frozenset(), agrees=False)
    children = list(node.get("sub", ()))
    pending: list[str] = []
    covered: set[str] = set()
    agrees = True
    for sub_id in functions.get(have_id, {}).get("sub_deps", ()):
        match = next((c for c in children if c["id"] == runtime_id(functions, sub_id)), None)
        if match is None:
            pending.append(sub_id)
            continue
        children.remove(match)
        below = pair_tree(match, sub_id, functions, opaque)
        covered |= below.covered
        agrees = agrees and below.agrees
    for sub_id in pending:
        if sub_id in opaque and children:
            covered |= subtree(children.pop(0))
        else:
            agrees = False
    return Pairing(frozenset(covered), agrees and not children)


def _merge(pairings: Iterable[Pairing]) -> Pairing:
    covered: set[str] = set()
    agrees = True
    for pairing in pairings:
        covered |= pairing.covered
        agrees = agrees and pairing.agrees
    return Pairing(frozenset(covered), agrees)


def pair_route_deps(
    runtime_nodes: Sequence[Node], analyzer_ids: Sequence[str], functions: Mapping[str, Any], opaque: frozenset[str]
) -> Pairing:
    """Route-level dependencies pair by position."""
    if len(runtime_nodes) != len(analyzer_ids):
        return Pairing(frozenset(), agrees=False)
    return _merge(
        pair_tree(node, have, functions, opaque) for node, have in zip(runtime_nodes, analyzer_ids, strict=True)
    )


def pair_param_deps(
    runtime_nodes: Sequence[Node],
    analyzer: Sequence[tuple[str | None, str]],
    functions: Mapping[str, Any],
    opaque: frozenset[str],
) -> Pairing:
    """Parameter dependencies pair by parameter name."""
    left = list(runtime_nodes)
    pairings: list[Pairing] = []
    for param, have in analyzer:
        match = next((n for n in left if n["param"] == param), None)
        if match is None:
            return Pairing(frozenset(), agrees=False)
        left.remove(match)
        pairings.append(pair_tree(match, have, functions, opaque))
    merged = _merge(pairings)
    return Pairing(merged.covered, merged.agrees and not left)


def dependency_reason(cls: str, runtime_row: Node, analyzer_row: Node, di: Mapping[str, Any]) -> str | None:
    """Why a dependency difference of one route is explained, or None."""
    functions, opaque = di["dependency_functions"], opaque_ids(di)
    deps = analyzer_row.get("deps") or []
    route_pair = pair_route_deps(
        runtime_row["route_deps"], [d["id"] for d in deps if d.get("via") != "direct"], functions, opaque
    )
    param_pair = pair_param_deps(
        runtime_row["param_deps"],
        [(d.get("param"), d["id"]) for d in deps if d.get("via") == "direct"],
        functions,
        opaque,
    )
    covered = route_pair.covered | param_pair.covered
    if cls == "route_deps_mismatch":
        ok = route_pair.agrees and bool(route_pair.covered)
    elif cls == "param_deps_mismatch":
        ok = param_pair.agrees and bool(param_pair.covered)
    else:
        runtime_closure = set(runtime_row["closure"])
        analyzer_closure = {runtime_id(functions, dep_id) for dep_id in analyzer_row.get("all_deps") or ()}
        ok = (
            route_pair.agrees
            and param_pair.agrees
            and bool(covered)
            and runtime_closure - analyzer_closure <= covered
            and analyzer_closure - runtime_closure <= opaque
        )
    return "a dependency the analysis cannot see into (external or unresolved) stands in its place" if ok else None


def route_gaps(di: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [lim for lim in di["analysis_limitations"] if lim["kind"] in problems.BACKEND_ROUTE_GAP_KINDS]


def missing_route_reason(row: Node, di: Mapping[str, Any]) -> str | None:
    """Why a route the analysis lacks is explained, or None."""
    if row.get("library") is None:
        return None
    gaps = route_gaps(di)
    if not gaps:
        return None
    where = ", ".join(sorted({f"{g['kind']} at {g['file']}:{g['line']}" for g in gaps}))
    return f"the handler is defined in installed code and the analysis reported {where}"


def handler_reason(analyzer_row: Node) -> str | None:
    """Why a handler or location difference of one route is explained, or None."""
    if not str(analyzer_row.get("handler_id")).startswith("unresolved:"):
        return None
    return "the analysis reads the endpoint to no function or class (unresolved:), so it has no def to compare"


Site = tuple[str, int]  # repository-relative file, line


@dataclass(frozen=True)
class Listed:
    """An analyzer route whose registration runs under a loop or a branch, or has a path the analysis
    could not evaluate: the runtime may serve it any number of times, or not at all.
    """

    row: Node
    site: Site  # the registering call
    unresolved: bool  # the analysis reported ``unresolved_route_path`` there
    calls: tuple[Site, ...] = ()  # the calls the registering one runs in, innermost first
    loop: Site | None = None  # the outermost loop around any of those calls


_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def listed_routes(
    repo_root: Path, di: Mapping[str, Any], registered: Sequence[tuple[Site, tuple[Site, ...]]]
) -> list[Listed]:
    """``registered`` holds the registering call of each route of ``di`` and the calls it runs in, in
    dispatch order.
    """
    unresolved = {
        (lim["file"], lim["line"]) for lim in di["analysis_limitations"] if lim["kind"] == "unresolved_route_path"
    }
    spans: dict[str, list[tuple[int, int]]] = {}

    def loop_of(chain: Sequence[Site]) -> Site | None:
        for file, line in reversed(chain):
            if file not in spans:
                tree = ast.parse((repo_root / file).read_bytes())
                spans[file] = [(n.lineno, n.end_lineno or n.lineno) for n in ast.walk(tree) if isinstance(n, _LOOPS)]
            if around := [start for start, end in spans[file] if start <= line <= end]:
                return (file, min(around))
        return None

    rows = sorted(di["routes"], key=lambda r: r.get("order", 0))
    return [
        Listed(row, site, site in unresolved, calls, loop_of((site, *calls)))
        for row, (site, calls) in zip(rows, registered, strict=True)
        if row.get("mount") == "conditional" or site in unresolved
    ]


def _deciding_sites(row: Node) -> list[Site]:
    """The lines that decide whether a conditional route exists."""
    if row.get("mount") != "conditional":
        return []
    return [(site["file"], site["line"]) for site in row.get("mount_sites") or ()]


def watched_sites(listed: Iterable[Listed]) -> list[Site]:
    """The lines the runtime has to report on to explain ``listed``."""
    return sorted({site for item in listed for site in (item.site, *item.calls, *_deciding_sites(item.row))})


def _did_not_run(item: Listed, unran: AbstractSet[Site]) -> list[Site]:
    """The lines that did not run among those ``item``'s registration needs, when it is conditional."""
    if item.row.get("mount") != "conditional":
        return []
    return [site for site in dict.fromkeys((*_deciding_sites(item.row), *item.calls)) if site in unran]


def _fits(item: Listed, route: Node) -> bool:
    """Whether the listed route's registering call, reached through the calls the analysis followed, made
    the runtime ``route``: its path is the analyzed prefix and the path the call gave, and its handler the
    listed one. The outermost analyzed call is module code; what lies beyond it only imported that module.
    """
    row, made = item.row, route.get("registration")
    if made is None:
        return False
    chain = (item.site, *item.calls)
    stack = made["stack"]
    if len(stack) < len(chain) or not stack[len(chain) - 1][3]:
        return False
    if not all(
        file == caller[0] and caller[1] <= line <= caller[2] for (file, line), caller in zip(chain, stack, strict=False)
    ):
        return False
    path = row["path"]
    if item.unresolved:
        path = path.partition("<unresolved:")[0] + made["path"]
    return (row["method"], row["kind"], path, row["handler_id"]) == (
        route["method"],
        route["kind"],
        route["path"],
        route["handler_id"],
    )


def _call(made: Mapping[str, Any]) -> tuple[Any, ...]:
    """What tells one registering call, and the path it gave, from another."""
    return (tuple(tuple(caller) for caller in made["stack"]), made["path"])


def _standing(runtime: Mapping[str, Any], listed: Sequence[Listed]) -> dict[int, list[Listed]]:
    """For each runtime route (by index) the listed rows that may stand for it. A route served more often
    than its call registered it was included in a way the analysis did not see: none stands for it.
    """
    routes = runtime["routes"]
    registered = Counter((_call(made), made["method"]) for made in runtime.get("registrations") or ())
    served = Counter((_call(r["registration"]), r["method"], r["path"]) for r in routes if "registration" in r)
    out: dict[int, list[Listed]] = {}
    for k, route in enumerate(routes):
        if (made := route.get("registration")) is None:
            continue
        call = _call(made)
        if served[(call, route["method"], route["path"])] <= registered[(call, route["method"])]:
            out[k] = [item for item in listed if _fits(item, route)]
    return out


def _methods_lost(runtime: Mapping[str, Any]) -> list[fastapi_oracle.Difference]:
    """A registering call whose route is served, but not by every method it was registered with."""
    served: dict[tuple[Any, ...], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for route in runtime["routes"]:
        if "registration" in route:
            served[_call(route["registration"])][route["path"]].add(route["method"])
    out: list[fastapi_oracle.Difference] = []
    for made in runtime.get("registrations") or ():
        if not made["at"]:
            continue
        file, line = made["at"][0]
        for path, methods in served.get(_call(made), {}).items():
            if made["method"] not in methods:
                text = f"{path}: {file}:{line} registers {made['method']}, which the route does not serve"
                out.append(fastapi_oracle.Difference("route_missing", None, text))
    return out


def _reordered(
    runtime_rows: Mapping[Any, Node],
    analyzer_rows: Mapping[Any, Node],
    stood: Mapping[Any, Listed],
    listed: Sequence[Listed],
) -> list[fastapi_oracle.Difference]:
    """A route a listed row stands for is served on the same side of every other route as that row is,
    save the routes of the same loop, which interleave.
    """
    loops = {id(item.row): item.loop for item in listed}
    served: list[tuple[Any, int, Site | None]] = []
    for key in runtime_rows:
        row = stood[key].row if key in stood else analyzer_rows.get(key)
        if row is not None:
            served.append((key, row["order"], loops.get(id(row))))
    for k, (key, order, loop) in enumerate(served):
        if key not in stood:
            continue
        for j, (_, other, other_loop) in enumerate(served):
            if other != order and (loop is None or loop != other_loop) and (k < j) != (order < other):
                method, path, _ = key
                text = f"{method} {path}: not served in the order its registering call has among the other routes"
                return [fastapi_oracle.Difference("order_mismatch", None, text)]
    return []


def _classified(
    difference: fastapi_oracle.Difference, runtime_row: Node | None, analyzer_row: Node | None, di: Mapping[str, Any]
) -> Classified:
    reason: str | None = None
    if difference.cls == "route_missing" and runtime_row is not None:
        reason = missing_route_reason(runtime_row, di)
    elif difference.cls in HANDLER_CLASSES and analyzer_row is not None:
        reason = handler_reason(analyzer_row)
    elif difference.cls in DEPENDENCY_CLASSES and runtime_row is not None and analyzer_row is not None:
        reason = dependency_reason(difference.cls, runtime_row, analyzer_row, di)
    return Classified(difference, reason)


def classify(runtime: Mapping[str, Any], di: Mapping[str, Any], listed: Sequence[Listed] = ()) -> list[Classified]:
    """Every difference between the runtime dump and the DI JSON, each with its explanation if it has one.

    A conditional route whose branch or loop the runtime did not run is left out of the comparison, so
    the route of the branch that did run is compared with its own. A runtime route that the call of a
    route in ``listed`` registered is compared with that route.
    """
    unran = {(file, line) for file, line in runtime.get("unran") or ()}
    did_not_run = [(item.row, lines) for item in listed if (lines := _did_not_run(item, unran))]
    skipped = [row for row, _ in did_not_run]
    kept = {**di, "routes": [row for row in di["routes"] if row not in skipped]}
    runtime_rows = fastapi_oracle.keyed(runtime["routes"])
    analyzer_rows = fastapi_oracle.keyed(sorted(kept["routes"], key=lambda r: r.get("order", 0)))
    runtime_ids = {
        dep_id: entry["runtime_id"] for dep_id, entry in di["dependency_functions"].items() if "runtime_id" in entry
    }
    differences = fastapi_oracle.differences(dict(runtime), kept)
    candidates = _standing(runtime, [item for item in listed if item.row not in skipped])
    index = {key: k for k, key in enumerate(runtime_rows)}
    stood: dict[Any, Listed] = {}
    used: list[Node] = []
    out: list[Classified] = []
    done: list[fastapi_oracle.Difference] = []
    for difference in differences:
        if difference.cls != "route_missing" or difference.key is None:
            continue
        items = candidates.get(index[difference.key])
        if not items:
            continue
        # Alike rows each stand for a share: take one no route has taken, while there is one.
        item = next((i for i in items if i.row not in used), items[0])
        runtime_row = runtime_rows[difference.key]
        stood[difference.key] = item
        used.append(item.row)
        done.append(difference)
        where = f"{item.site[0]}:{item.site[1]}"
        out.append(Classified(difference, f"registered at {where}, a loop or branch the analysis lists once"))
        out.extend(
            _classified(found, runtime_row, item.row, di)
            for found in fastapi_oracle.compare_route(difference.key, runtime_row, cast("Any", item.row), runtime_ids)
        )
    for difference in differences:
        if difference in done:
            continue
        key = difference.key
        runtime_row = None if key is None else runtime_rows.get(key)
        analyzer_row = None if key is None else analyzer_rows.get(key)
        item = next((i for i in listed if i.row is analyzer_row and i.unresolved), None)
        if difference.cls == "route_extra" and item is not None and analyzer_row in used:
            reason = f"its path is not evaluated; it stands for the routes of {item.site[0]}:{item.site[1]}"
            out.append(Classified(difference, reason))
        else:
            out.append(_classified(difference, runtime_row, analyzer_row, di))
    out.extend(Classified(d, None) for d in _reordered(runtime_rows, analyzer_rows, stood, listed))
    out.extend(Classified(d, None) for d in _methods_lost(runtime))
    for made in runtime.get("lost") or ():
        file, line = made["at"][0]
        text = f"{made['path']}: registered at {file}:{line}, then taken out of its router"
        out.append(Classified(fastapi_oracle.Difference("route_missing", None, text), None))
    for made in runtime.get("moved") or ():
        file, line = made["stack"][0][:2]
        text = f"{made['path']}: registered at {file}:{line}, then served in another order than its router added them"
        out.append(Classified(fastapi_oracle.Difference("order_mismatch", None, text), None))
    for row, lines in did_not_run:
        where = ", ".join(f"{file}:{line}" for file, line in lines)
        difference = fastapi_oracle.Difference("route_extra", None, f"{row['method']} {row['path']}")
        out.append(
            Classified(
                difference,
                f"a line that registers it did not run ({where}): an untaken branch, an empty loop or an import that failed",
            )
        )
    return out


def unexplained(classified: Iterable[Classified]) -> list[Classified]:
    return [c for c in classified if c.reason is None]


def _clip(text: str) -> str:
    return text if len(text) <= CLIP else text[: CLIP - 1] + "…"


def render(classified: Sequence[Classified]) -> str:
    by_class: dict[str, list[Classified]] = {name: [] for name in fastapi_oracle.CLASSES}
    for item in classified:
        by_class[item.difference.cls].append(item)
    lines: list[str] = []
    for name, items in by_class.items():
        explained = [i for i in items if i.reason is not None]
        lines.append(f"{name}: {len(items)}" + (f" ({len(explained)} explained)" if explained else ""))
        left = [i for i in items if i.reason is None]
        lines.extend(f"  ! {i.difference.text}" for i in left[:SHOWN])
        if len(left) > SHOWN:
            lines.append(f"  ! ... {len(left) - SHOWN} more")
        reasons: dict[str, list[str]] = defaultdict(list)
        for i in explained:
            if i.reason is not None:
                reasons[i.reason].append(i.difference.text)
        for reason, texts in reasons.items():
            lines.append(f"  explained ({len(texts)}): {reason}")
            lines.extend(f"    ~ {_clip(text)}" for text in texts[:SHOWN_EXPLAINED])
            if len(texts) > SHOWN_EXPLAINED:
                lines.append(f"    ~ ... {len(texts) - SHOWN_EXPLAINED} more")
    total = len(classified)
    open_count = len(unexplained(classified))
    lines.append(f"runtime-check: {total} differences, {total - open_count} explained, {open_count} unexplained")
    return printable_lines(lines)


def version_note(runtime: Mapping[str, Any], di: Mapping[str, Any]) -> str | None:
    ran, locked = runtime.get("fastapi_version"), (di.get("app") or {}).get("fastapi_version")
    if ran and locked and ran != locked:
        return (
            f"note: the app ran on FastAPI {ran}, but the analysis follows the locked {locked} "
            f"(include model {di['app'].get('include_model')}); install the locked version for an exact comparison"
        )
    return None


def oracle_arguments(
    repo_root: Path, backend: BackendConfig, settings: Sequence[str], env_file: Path | None
) -> list[str]:
    arguments = [
        "--import-root",
        str(repo_root / backend.root),
        "--repo-root",
        str(repo_root),
        *(["--package", backend.package] if backend.package is not None else ["--flat"]),
        "--app",
        backend.app,
    ]
    for item in settings:
        arguments += ["--set", item]
    if env_file is not None:
        arguments += ["--env-file", str(env_file)]
    return arguments


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--python", type=Path, help="a Python with the app's dependencies (default: [backend.capture] python)"
    )
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="set an environment variable")
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE lines to load (an existing variable wins)")


def run(args: argparse.Namespace, context: Context) -> int:
    from stack_intel import di_map
    from stack_intel.repo_files import RepoFilesError

    repo_root, backend = context.repo_root, context.config.backend
    if backend is None:
        print(
            f"runtime-check: {context.config.display} has no [backend] table; there is no app to compare",
            file=sys.stderr,
        )
        return 2
    if backend.source == "capture":
        print(
            f'runtime-check: {context.config.display} sets [backend] source = "capture", so the routes come from the '
            "captured route table and there is no static analysis to compare the running app with; "
            "`stack-intel capture --check` imports the app and compares it with that table",
            file=sys.stderr,
        )
        return 2
    if (refusal := problems.runtime_refusal(repo_root, backend.python_version_file)) is not None:
        print(refusal, file=sys.stderr)
        return 2
    try:
        model = di_map.build_model(repo_root, backend)
        di = di_map.build_di(model)
        if di["diagnostics"]:
            return _refuse_incomplete(di["diagnostics"])
        python = runner.interpreter(args.python, backend.capture, repo_root)
        env_file = args.env_file.expanduser().resolve() if args.env_file is not None else None
        listed = listed_routes(
            repo_root,
            di,
            [((r.registered_file, r.registered_line), r.calls) for r in sorted(model.routes, key=lambda r: r.order)],
        )
        watch = [argument for file, line in watched_sites(listed) for argument in ("--watch", f"{file}:{line}")]
        runtime = runner.run_oracle(
            python,
            [*oracle_arguments(repo_root, backend, args.set, env_file), *watch],
            dict(backend.capture.env) if backend.capture is not None else {},
        )
    except (runner.OracleRunError, RepoFilesError) as exc:
        print(printable(f"runtime-check: {exc}"), file=sys.stderr)
        return 2
    classified = classify(runtime, di, listed)
    print(
        f"runtime-check: {backend.app} imported with {python}; {len(runtime['routes'])} runtime routes, "
        f"{len(di['routes'])} analyzed"
    )
    if (note := version_note(runtime, di)) is not None:
        print(note)
    print(render(classified))
    return 1 if unexplained(classified) else 0


def _refuse_incomplete(diagnostics: Sequence[Mapping[str, Any]]) -> int:
    print(
        "runtime-check: the check could not run, since there is no complete static analysis to compare with\n"
        + problems.incomplete_banner(diagnostics),
        file=sys.stderr,
    )
    for diagnostic in diagnostics:
        fix = f" Fix: {diagnostic['fix']}" if diagnostic.get("fix") else ""
        print(printable(f"  [{diagnostic['kind']}] {diagnostic['message']}{fix}"), file=sys.stderr)
    return 2
