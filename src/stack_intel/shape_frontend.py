"""``[frontend]`` detection, and the ``[[frontend.clients]]`` ``init`` can prove against the proven backend.

The frontend is the one directory with a ``package.json`` and a ``tsconfig.json`` that owns TypeScript source
(files under a deeper such directory are that one's; ``*.d.ts`` and ``*.config.ts`` are tooling, not source).
Its ``tsconfig`` is ``tsconfig.json`` with compiler options and no ``references`` but to tool config projects,
or ``tsconfig.app.json`` of a Vite solution file; any other ``references`` leaves it out. The lockfile is the one in the nearest directory at
or above it that has any, picked by ``packageManager`` when there are several. Next.js ``app/`` pages and a
``public/`` directory go into ``[frontend.pages]``.

Clients are proposed only beside a proven ``[backend]``, with a JavaScript runtime to confirm them. From the
source text: the global ``fetch``, bare ``axios`` and each top-level ``axios.create`` instance whose ``baseURL``
is a path literal or absent. Any HTTP client a config cannot express (another library, an instance whose
``baseURL`` comes from the environment or is set elsewhere, a generated client, Svelte, Vue or Astro components
the route analysis does not read) leaves every client out, since a partial list would show the routes the
missing client reaches as unreached. The rest go through one route-map run against the backend model, which
must read every call (a URL it cannot evaluate leaves every client out, for the same reason): a client is
written when at least one of its calls matches a route. An instance whose calls match only without its
``baseURL`` (a proxy that strips it) leaves every client out.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from stack_intel import code_paths, provision, route_map, ts_bridge
from stack_intel.agent_json import strip_jsonc
from stack_intel.app_runs import NOT_RUN_DIRS
from stack_intel.backend_model import BackendModel
from stack_intel.config import BackendConfig, ClientSpec, Config, FrontendConfig, PagesConfig
from stack_intel.definition_files import Unreadable
from stack_intel.file_reads import read_regular_file
from stack_intel.package_manifest import package_manager_field

if TYPE_CHECKING:
    from stack_intel.repo_shape import Row, Survey

LABEL = "frontend"
CLIENTS_LABEL = "clients"

_LOCKFILES = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}
_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts")
_TOOL_CONFIG = re.compile(r"\.config\.[mc]?[jt]s$")
_TOOLING = re.compile(r"\.d\.[mc]?ts$|\.config\.[mc]?ts$")
_PAGE_FILE = re.compile(r"(?:^|/)page\.(?:tsx|ts|jsx|js)$")
# A TypeScript project here is an example, a script or vendored code, not the repository's frontend.
_AUXILIARY_DIRS = NOT_RUN_DIRS | {"scripts", "script", "tools", "tool"}
_SOLUTION_APP = "tsconfig.app.json"
_PROXY_NOTE = "a dev proxy or gateway may rewrite the path"

_FETCH = re.compile(r"(?<![\w$.])fetch\s*\(")
_MEMBER_FETCH = re.compile(r"\b(?:window|globalThis|self)\s*\.\s*fetch\s*\(")
_AXIOS_DEFAULT = re.compile(
    r"""\bimport\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\}\s*)?from\s*['"]axios['"]"""
    r"""|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*require\s*\(\s*['"]axios['"]\s*\)"""
)
_AXIOS_NAMESPACE = re.compile(r"""\bimport\s+\*\s+as\s+[\w$]+\s+from\s*['"]axios['"]""")
_INSTANCE_VERBS = "get|post|put|patch|delete|head|options|request"
_BASE_URL = re.compile(r"\bbaseURL\b")
_LITERAL_PATH = re.compile(r"""(['"`])((?:/[^'"`$\\\n]*)?)\1""")
_OTHER_CLIENTS = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*)['"]"""
    r"""(ky|ofetch|got|superagent|wretch|openapi-fetch|@hey-api/[\w./-]+)['"]"""
)
_COMPONENT_SUFFIXES = (".svelte", ".vue", ".astro")
_GENERATED_DIRS = frozenset({"generated", "openapi"})
_REQUESTS = re.compile(r"\bfetch\s*\(|\baxios\b|\brequest\s*\(")


# ── [frontend] ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Reading:
    """What one TypeScript project directory gives: its config, or why it gives none and the configs a
    person may pick from."""

    directory: str
    config: FrontendConfig | None
    why_not: str = ""
    choices: tuple[FrontendConfig, ...] = ()
    notes: tuple[str, ...] = ()


def _dir(rel: str) -> str:
    return posixpath.dirname(rel)


def _join(directory: str, name: str) -> str:
    return posixpath.join(directory, name) if directory else name


def _under(rel: str, directory: str) -> bool:
    return not directory or rel.startswith(f"{directory}/")


def _shown(directory: str) -> str:
    return f"{directory}/" if directory else "the repository root"


def _read_json(survey: Survey, rel: str, *, jsonc: bool = False) -> tuple[object, str | None]:
    """The parsed file, or None and why it cannot be read."""
    try:
        text = read_regular_file(survey.root / rel, survey.root).decode("utf-8")
        return json.loads(strip_jsonc(text) if jsonc else text), None
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{rel} cannot be read as JSON ({type(exc).__name__})"


def _owners(survey: Survey, projects: Sequence[str]) -> dict[str, int]:
    """Each project directory that owns TypeScript source, with the number of files it owns."""
    deepest = sorted(projects, key=lambda d: d.count("/") + bool(d), reverse=True)
    owned: dict[str, int] = {}
    for rel in survey.files.files:
        if not rel.endswith(_SOURCE_SUFFIXES) or _TOOLING.search(rel) or code_paths.is_test_path(rel):
            continue
        owner = next((d for d in deepest if _under(rel, d)), None)
        if owner is not None:
            owned[owner] = owned.get(owner, 0) + 1
    return owned


def _auxiliary(survey: Survey, directory: str) -> str | None:
    if any(directory == path or directory.startswith(f"{path}/") for path in survey.files.submodules):
        return "in a submodule"
    if "{{" in directory:
        return "in a template directory"
    for part in directory.split("/") if directory else ():
        if part.lower() in _AUXILIARY_DIRS or code_paths.is_test_path(f"{part}/x"):
            return f"under {part}/"
    return None


def _tooling_only(survey: Survey, rel: str) -> bool:
    """Whether the tsconfig ``rel`` covers tool config files alone (create-vite's ``tsconfig.node.json``)."""
    if rel not in survey.files.files:
        return False
    data, _ = _read_json(survey, rel, jsonc=True)
    if not isinstance(data, dict):
        return False
    names = [*(data.get("include") or ()), *(data.get("files") or ())]
    return bool(names) and all(isinstance(name, str) and _TOOL_CONFIG.search(name) for name in names)


def _tsconfigs(survey: Survey, directory: str) -> tuple[list[str], str | None]:
    """The tsconfig files that may hold the project's options: one when it is proven, several for a person to
    pick from, with the reason when it is not one."""
    rel = _join(directory, "tsconfig.json")
    data, problem = _read_json(survey, rel, jsonc=True)
    if problem is not None:
        return [], problem
    if not isinstance(data, dict):
        return [], f"{rel} is not a JSON object"
    references = data.get("references")
    if references is None:
        if "compilerOptions" in data or "extends" in data:
            return [rel], None
        return [], f"{rel} has no compilerOptions"
    paths: list[str] = []
    for ref in references if isinstance(references, list) else ():
        path = ref.get("path") if isinstance(ref, dict) else None
        if isinstance(path, str):
            target = posixpath.normpath(_join(directory, path))
            paths.append(target if target.endswith(".json") else _join(target, "tsconfig.json"))
    visible = [path for path in dict.fromkeys(paths) if path in survey.files.files]
    app = _join(directory, _SOLUTION_APP)
    if data.get("files") == [] and "include" not in data and app in visible:
        return [app], None
    if "compilerOptions" in data and data.get("files") != [] and all(_tooling_only(survey, path) for path in paths):
        return [rel], None
    names = ", ".join(visible) or "none git sees"
    return visible, f"{rel} has references ({names}), and which one holds the app's options is not known"


def _lockfile(survey: Survey, directory: str) -> tuple[str | None, str | None]:
    """The lockfile of the nearest directory at or above ``directory`` that has any, or a note why none."""
    current: str | None = directory
    while current is not None:
        found = sorted(rel for name in _LOCKFILES if (rel := _join(current, name)) in survey.files.files)
        if len(found) == 1:
            return found[0], None
        if found:
            names = ", ".join(found)
            for manifest in dict.fromkeys((_join(current, "package.json"), _join(directory, "package.json"))):
                if manifest not in survey.files.files:
                    continue
                try:
                    declared = package_manager_field(manifest, read_regular_file(survey.root / manifest, survey.root))
                except OSError:
                    continue
                if isinstance(declared, Unreadable) or declared is None:
                    continue
                named = [rel for rel in found if _LOCKFILES[posixpath.basename(rel)] == declared]
                if len(named) == 1:
                    return named[0], None
                return None, f"lockfile left out: {names}, and packageManager {declared} does not pick one"
            return None, f"lockfile left out: {names}, and no packageManager says which is used"
        current = None if not current else _dir(current)
    return None, None


def _dependencies(survey: Survey, directory: str) -> set[str]:
    data, _ = _read_json(survey, _join(directory, "package.json"))
    names: set[str] = set()
    if isinstance(data, dict):
        for key in ("dependencies", "devDependencies", "peerDependencies"):
            if isinstance(table := data.get(key), dict):
                names.update(table)
    return names


def _pages(survey: Survey, directory: str) -> tuple[PagesConfig, list[str]]:
    deps = _dependencies(survey, directory)
    notes: list[str] = []
    next_app = False
    if "next" in deps:
        app = _join(directory, "app")
        if any(_under(rel, app) and _PAGE_FILE.search(rel) for rel in survey.files.files):
            next_app = True
        elif any(_under(rel, _join(directory, "src/app")) and _PAGE_FILE.search(rel) for rel in survey.files.files):
            notes.append("Next.js pages under src/app/ are not read: kind next-app reads app/ under the root")
    if deps & {"react-router", "react-router-dom"}:
        notes.append(
            'React Router pages are not detected: add [frontend.pages] kind = "react-router" with its modules '
            "by hand (docs/configuration.md#frontendpages)"
        )
    public = _join(directory, "public")
    public_dir = public if any(_under(rel, public) for rel in survey.files.files) else None
    return PagesConfig(kind="next-app" if next_app else "none", public_dir=public_dir), notes


def _reading(survey: Survey, directory: str) -> _Reading:
    tsconfigs, why_not = _tsconfigs(survey, directory)
    lockfile, lock_note = _lockfile(survey, directory)
    pages, notes = _pages(survey, directory)
    if lock_note is not None:
        notes.append(lock_note)
    root = directory or "."
    configs = tuple(FrontendConfig(root, tsconfig, lockfile, (), pages) for tsconfig in tsconfigs)
    if why_not is None:
        return _Reading(directory, configs[0], notes=tuple(notes))
    return _Reading(directory, None, why_not, configs, tuple(notes))


def _place_frontend(config: Config, frontend: FrontendConfig) -> Config:
    return replace(config, frontend=frontend)


def _detail(frontend: FrontendConfig, toolchain: ts_bridge.Toolchain) -> str:
    parts = [f"{frontend.root}/" if frontend.root != "." else "./", frontend.tsconfig]
    if frontend.lockfile is not None:
        parts.append(frontend.lockfile)
    pages = frontend.pages
    shown: list[str] = [pages.kind] if pages.kind != "none" else []
    if pages.public_dir is not None:
        shown.append(f"public {pages.public_dir}/")
    if shown:
        parts.append(f"pages: {', '.join(shown)}")
    if toolchain.available:
        parts.append(f"runtime: {toolchain.runtime_kind} {toolchain.runtime_version}")
    return " · ".join(parts)


def _frontend_finding(survey: Survey) -> tuple[Row[FrontendConfig], FrontendConfig | None]:
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    files = survey.files.files
    manifests = {_dir(rel) for rel in files if posixpath.basename(rel) == "package.json"}
    projects = sorted(d for d in manifests if _join(d, "tsconfig.json") in files)
    notes: list[str] = []
    kept: list[str] = []
    for directory in projects:
        if (where := _auxiliary(survey, directory)) is not None:
            notes.append(
                f"TypeScript project {_shown(directory)} is {where}, which init does not take for the frontend"
            )
        else:
            kept.append(directory)
    owners = _owners(survey, kept)
    if not owners:
        return Row(LABEL, Absent(), _place_frontend, notes=tuple(notes)), None
    readings = [_reading(survey, directory) for directory in sorted(owners)]
    if len(readings) > 1:
        shown = ", ".join(_shown(r.directory) for r in readings)
        choices = tuple(c for r in readings for c in ((r.config,) if r.config is not None else r.choices))
        notes.extend(f"{_shown(r.directory)}: {r.why_not}" for r in readings if r.config is None)
        reason = f"{len(readings)} TypeScript projects ({shown}); pick one"
        return Row(LABEL, LeftOut(reason, choices), _place_frontend, notes=tuple(notes)), None
    reading = readings[0]
    notes.extend(reading.notes)
    if reading.config is None:
        return Row(LABEL, LeftOut(reading.why_not, reading.choices), _place_frontend, notes=tuple(notes)), None
    return Row(LABEL, Proven(reading.config), _place_frontend, notes=tuple(notes)), reading.config


# ── [[frontend.clients]] ─────────────────────────────────────────────────


@dataclass(frozen=True)
class _Client:
    """A client found in the source: its spec, or None when no config can express it, and why."""

    what: str
    where: str
    spec: ClientSpec | None
    why: str = ""

    def text(self) -> str:
        return f"{self.what} ({self.where}{', ' + self.why if self.why else ''})"


def _calls(count: int) -> str:
    return f"{count} call{'' if count == 1 else 's'}"


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _arguments(text: str, start: int) -> str | None:
    """The text between the parenthesis before ``start`` and its match, or None when it does not close."""
    depth, quote, index = 1, "", start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "'\"`":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
            if depth == 0:
                return text[start:index]
        index += 1
    return None


def _base_path(arguments: str) -> tuple[str | None, str]:
    """The ``base_path`` of ``axios.create(arguments)``, or None and why no config expresses it."""
    body = arguments.strip().rstrip(",").strip()
    if not body:
        return "", ""
    if not (body.startswith("{") and body.endswith("}")):
        return None, "its options are not an object literal"
    if "..." in body:
        return None, "its options spread another object"
    keys = list(_BASE_URL.finditer(body))
    if not keys:
        return "", ""
    if len(keys) > 1:
        return None, "baseURL is named more than once"
    rest = body[keys[0].end() :].lstrip()
    if not rest.startswith(":"):
        return None, "baseURL is not a literal"
    value = _LITERAL_PATH.match(rest[1:].lstrip())
    if value is None:
        return None, "baseURL is not a path literal (an environment value or a full URL)"
    return value.group(2).rstrip("/"), ""


def _axios_clients(rel: str, text: str, accounted: set[tuple[str, int]]) -> Iterator[_Client]:
    """The axios clients one file uses; ``accounted`` gets the position of each ``baseURL`` a client's own
    options hold."""
    if match := _AXIOS_NAMESPACE.search(text):
        yield _Client("axios namespace import", f"{rel}:{_line(text, match.start())}", None, "not a client init reads")
    names = {m.group(1) or m.group(2) for m in _AXIOS_DEFAULT.finditer(text)}
    for name in sorted(names):
        escaped = re.escape(name)
        bound = re.compile(
            rf"^[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*{escaped}\s*\.\s*create\s*\(",
            re.MULTILINE,
        )
        bound_at = set()
        for match in bound.finditer(text):
            bound_at.add(match.end())
            where = f"{rel}:{_line(text, match.start())}"
            what = f"{match.group(1)} = {name}.create(…)"
            arguments = _arguments(text, match.end())
            if arguments is None:
                yield _Client(what, where, None, "its arguments do not close")
                continue
            base, why = _base_path(arguments)
            for key in _BASE_URL.finditer(arguments):
                accounted.add((rel, match.end() + key.start()))
            spec = ClientSpec(kind="instance", module=rel, export=match.group(1), base_path=base or "")
            yield _Client(what, where, spec if base is not None else None, why)
        for match in re.finditer(rf"(?<![\w$.]){escaped}\s*\.\s*create\s*\(", text):
            if match.end() not in bound_at:
                where = f"{rel}:{_line(text, match.start())}"
                yield _Client(f"{name}.create(…)", where, None, "not bound to a top-level name")
        bare = re.search(rf"(?<![\w$.]){escaped}\s*(?:\.\s*(?:{_INSTANCE_VERBS})\s*)?\(", text)
        if bare is not None:
            spec = ClientSpec(kind="instance", package="axios", export="default")
            yield _Client(f"bare {name}", f"{rel}:{_line(text, bare.start())}", spec)


def _found_clients(survey: Survey, frontend: FrontendConfig) -> list[_Client]:
    """Every client the frontend's non-test source names, the first site of each."""
    root = "" if frontend.root == "." else frontend.root
    found: dict[ClientSpec | str, _Client] = {}
    accounted: set[tuple[str, int]] = set()
    base_urls: list[tuple[str, int, int]] = []

    def add(client: _Client) -> None:
        found.setdefault(client.spec if client.spec is not None else client.what, client)

    for rel in sorted(survey.files.files):
        component = rel.endswith(_COMPONENT_SUFFIXES)
        if not _under(rel, root) or code_paths.is_test_path(rel):
            continue
        if component:
            what = f"{posixpath.splitext(rel)[1]} components"
            add(_Client(what, rel, None, "the route analysis reads no such file, so calls in them are not seen"))
            continue
        if not rel.endswith(code_paths.TS_SUFFIXES):
            continue
        try:
            text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace")
        except OSError:
            continue
        if match := _FETCH.search(text):
            add(
                _Client(
                    "fetch",
                    f"{rel}:{_line(text, match.start())}",
                    ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True),
                )
            )
        if match := _MEMBER_FETCH.search(text):
            add(
                _Client(
                    "window.fetch", f"{rel}:{_line(text, match.start())}", None, "only a bare fetch( is a global client"
                )
            )
        for client in _axios_clients(rel, text, accounted):
            add(client)
        for match in _OTHER_CLIENTS.finditer(text):
            add(_Client(match.group(1), f"{rel}:{_line(text, match.start())}", None, "a client init does not write"))
        parts = rel.split("/")[:-1]
        if any(part.lower() in _GENERATED_DIRS for part in parts) and "export" in text and _REQUESTS.search(text):
            add(_Client(f"generated client {_dir(rel)}/", rel, None, "a generated client init does not write"))
        base_urls.extend((rel, m.start(), _line(text, m.start())) for m in _BASE_URL.finditer(text))
    if any(client.spec is not None and client.spec.kind == "instance" for client in found.values()):
        for rel, pos, line in base_urls:
            if (rel, pos) not in accounted:
                add(
                    _Client(
                        "baseURL set outside axios.create", f"{rel}:{line}", None, "the base a call gets is not known"
                    )
                )
                break
    return list(found.values())


def _label(spec: ClientSpec) -> str:
    """The name the route helper reports a call's client by."""
    if spec.kind == "global":
        return spec.name or ""
    if spec.package is not None and spec.export == "default":
        return spec.package
    return spec.export or ""


def _place_clients(config: Config, clients: tuple[ClientSpec, ...]) -> Config:
    assert config.frontend is not None
    return replace(config, frontend=replace(config.frontend, clients=clients))


@dataclass(frozen=True)
class _Tally:
    calls: int
    matched: int


def _tallies(model: BackendModel, scan: route_map.FrontendScan) -> dict[str, _Tally]:
    result = route_map.build_routes(model, scan)
    calls: dict[str, set[tuple[str, int]]] = {}
    for row in result["frontend_calls"]:
        calls.setdefault(row["client"] or "", set()).add((row["file"], row["line"]))
    matched: dict[str, set[tuple[str, int]]] = {}
    for match in result["matches"]:
        side = match["frontend"]
        matched.setdefault(side["client"] or "", set()).add((side["file"], side["line"]))
    return {label: _Tally(len(sites), len(matched.get(label, ()))) for label, sites in calls.items()}


def _scan(
    survey: Survey, frontend: FrontendConfig, specs: Sequence[ClientSpec], toolchain: ts_bridge.Toolchain
) -> route_map.FrontendScan | str:
    """The route helper's scan with ``specs`` as the clients, or why it did not run or a client is wrong."""
    scan = route_map.scan_frontend(survey.root, replace(frontend, clients=tuple(specs)), toolchain)
    if isinstance(scan, route_map.FrontendUnavailable):
        return f"the frontend scan did not run: {scan.message}"
    missing = [p.message for p in scan.problems if p.kind == "frontend_client_module_missing"]
    if missing:
        return f"the route analysis does not find a client where init found it: {missing[0]}"
    return scan


def _clients_row(
    survey: Survey, frontend: FrontendConfig, backend: BackendConfig, toolchain: ts_bridge.Toolchain
) -> Row[tuple[ClientSpec, ...]]:
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    found = _found_clients(survey, frontend)
    named = tuple(f"candidate: {client.text()}" for client in found)

    def left_out(reason: str, *more: str) -> Row[tuple[ClientSpec, ...]]:
        return Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, notes=(*named, *more))

    if not found:
        return Row(CLIENTS_LABEL, Absent(), _place_clients, notes=("no fetch, axios or other HTTP client call found",))
    if any(client.spec is None for client in found):
        return left_out(
            "an HTTP client no config expresses is used, and a partial client list would show the routes it "
            "reaches as unreached; add every client by hand (docs/configuration.md#frontendclients)"
        )
    specs = [client.spec for client in found if client.spec is not None]
    labels = [_label(spec) for spec in specs]
    if len(set(labels)) < len(labels):
        return left_out("two clients share a name, so their calls cannot be told apart")
    if not toolchain.available:
        problem = ts_bridge.incomplete_toolchain_problem(toolchain)
        return left_out(f"no JavaScript runtime and TypeScript to confirm the calls: {problem.message}")
    model = route_map.build_backend_model(survey.root, backend)
    if not isinstance(model, BackendModel):
        return left_out("the backend's routes come from a capture, which init does not run")
    scan = _scan(survey, frontend, specs, toolchain)
    if isinstance(scan, str):
        return left_out(scan)
    if unread := [p for p in scan.problems if p.category is not None]:
        first = unread[0]
        return left_out(
            f"the route analysis cannot read all of the frontend ({len(unread)} diagnostic"
            f"{'' if len(unread) == 1 else 's'}, first: {first.message}), so the routes the calls it misses reach "
            "would show as unreached"
        )
    tallies = _tallies(model, scan)
    kept: list[ClientSpec] = []
    notes: list[str] = []
    unmatched_bases: list[ClientSpec] = []
    for client, spec, label in zip(found, specs, labels, strict=True):
        tally = tallies.get(label, _Tally(0, 0))
        if tally.matched:
            kept.append(spec)
            continue
        if not tally.calls:
            notes.append(f"{client.what} dropped: the route analysis finds no call of it")
        else:
            under = f" under base_path {spec.base_path}" if spec.base_path else ""
            notes.append(
                f"{client.what} dropped: none of its {_calls(tally.calls)} matches a route{under}; {_PROXY_NOTE}"
            )
            if spec.base_path:
                unmatched_bases.append(spec)
    if unmatched_bases:
        bare = [replace(spec, base_path="") if spec in unmatched_bases else spec for spec in specs]
        rescan = _scan(survey, frontend, bare, toolchain)
        if isinstance(rescan, str):
            return left_out(rescan, *notes)
        stripped = _tallies(model, rescan)
        for spec in unmatched_bases:
            if stripped.get(_label(spec), _Tally(0, 0)).matched:
                return left_out(
                    f"{_label(spec)}'s calls match routes only without its base_path {spec.base_path}: a proxy "
                    "that strips it is not something a client expresses",
                    *notes,
                )
    if not kept:
        return left_out("no client's calls match a backend route", *notes)
    shown = []
    for spec in kept:
        tally = tallies[_label(spec)]
        place = f" ({spec.module}{', ' + spec.base_path if spec.base_path else ''})" if spec.module else ""
        shown.append(f"{_label(spec)}{place}: {_calls(tally.calls)}, {tally.matched} match a route")
    return Row(CLIENTS_LABEL, Proven(tuple(kept)), _place_clients, "; ".join(shown), tuple(notes))


def detect_frontend(survey: Survey) -> Iterable[Row[Any]]:
    """``[frontend]``, and with it and ``[backend]`` proven, the ``[[frontend.clients]]`` whose calls match the
    backend's routes."""
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    row, frontend = _frontend_finding(survey)
    if frontend is None:
        yield row
        return
    toolchain = provision.find_toolchain(survey.root)
    notes = row.notes
    if not toolchain.available:
        problem = ts_bridge.incomplete_toolchain_problem(toolchain)
        notes = (*notes, f"no JavaScript runtime and TypeScript yet: {problem.message}")
    yield replace(row, detail=_detail(frontend, toolchain), notes=notes)
    backend = next((r for r in survey.rows if r.label == "backend"), None)
    if backend is None or isinstance(backend.finding, Absent):
        return
    if isinstance(backend.finding, Proven):
        clients = _clients_row(survey, frontend, backend.finding.value, toolchain)
    else:
        found = _found_clients(survey, frontend)
        if not found:
            return
        reason = "[backend] is left out, and a client is written only beside a proven one"
        notes = tuple(f"candidate: {client.text()}" for client in found)
        clients = Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, notes=notes)
    yield clients


__all__ = ["CLIENTS_LABEL", "LABEL", "detect_frontend"]
