"""``[frontend]`` detection, and the ``[[frontend.clients]]`` ``init`` can prove against the backend.

The frontend is the one directory with a ``package.json`` that owns TypeScript source beside a ``tsconfig.json``
(files under a deeper such directory are that one's; ``*.d.ts`` and ``*.config.ts`` are tooling, not source), or
JavaScript source (``.js``, ``.jsx``, ``.mjs``, ``.cjs``) with no ``tsconfig.json`` and a UI framework among its
dependencies, and has no other package outside it with JavaScript, Vue, Svelte or Astro sources. Its ``tsconfig``
is ``tsconfig.json`` with compiler options and no ``references`` but to tool config projects, or
``tsconfig.app.json`` of a Vite solution file (any other ``references`` leaves it out); for a JavaScript project
it is ``jsconfig.json`` when git sees it, else none. A JavaScript project whose Vite config may set
``resolve.alias`` is left out unless a ``jsconfig.json`` has ``compilerOptions.paths``. The
lockfile is the one in the nearest directory at or above it that has any (above it only for a workspace that
holds it), and the one ``packageManager`` names when it names one. Next.js ``app/`` pages (``next`` in
``dependencies``) and a ``public/`` directory a framework serves go into ``[frontend.pages]``.

Clients are proposed only beside a proven ``[backend]`` and ``[frontend]``, or the ones an existing config has (an
existing ``[frontend]`` with clients gets none), with a JavaScript runtime to confirm them. From the source text:
the global ``fetch``, bare ``axios`` and each top-level ``axios.create`` instance whose ``baseURL`` is a path
literal or absent, or names a server the route helper reads: a value of the environment, taken to hold an origin,
or an address of this machine, and the path after it, which becomes ``base_path``. Then the route helper proves the
wrappers of those: top-level functions that pass their URL parameter on to one, directly or through another
wrapper, unchanged or behind a path, which becomes ``base_path`` (also one added only to a URL that lacks it). The
server's address before it, a value of the environment with at most a loopback origin as fallback, is no part of
the path. Each is proposed as a ``call`` client when it has calls of its own (the outermost wrapper of a chain). The
rest go through the route analysis against the backend model. Counting calls in tracked files only, a client is
written when one matches a route exactly (not only a catch-all or path parameters), at least 90% do, and each of the
rest fetches a file under ``public_dir``, possibly matches, or has no route that the route tools keep unconfirmed
because of a gap in the backend analysis.

Each client is proven by itself. What a config cannot express (another library or browser API, an instance whose
``baseURL`` is computed or set elsewhere, a generated client, a wrapper passing its parameter on in a form no
config reads), a client that fails the proof, one whose calls match as well without its ``base_path`` (a proxy that
strips it; for one added only to a URL that lacks it, a single call that matches only as given is enough) and an
instance or a wrapper that may send to another service than the backend are not written: the row names each with
why, and ``[[frontend.unread]]`` lists it, so that no route is reported as unused because its caller was not read.
So is a client with no counted call, unless a written wrapper makes them for it. Where most of the calls that match
routes go through clients that may reach another service, no client is written.

For a client not written because the routes speak against its ``base_path``, the row also prints the entry with
``base_path = ""`` to paste, where it would be written without that path: only the proxy's own config shows that
it strips.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import yaml

from stack_intel import (
    app_routes,
    code_paths,
    config_text,
    problems,
    provision,
    queries,
    route_map,
    route_strings,
    ts_bridge,
)
from stack_intel.agent_json import strip_jsonc
from stack_intel.app_runs import NOT_RUN_DIRS
from stack_intel.backend_model import BackendModel
from stack_intel.config import (
    CONFIG_REL,
    BackendConfig,
    ClientSpec,
    Config,
    FrontendConfig,
    PagesConfig,
    UnreadClient,
    client_labels,
)
from stack_intel.doc_rules import next_app_dir
from stack_intel.file_reads import read_regular_file
from stack_intel.init_text import Item, docs_url
from stack_intel.package_manifest import Workspaces, package_manager_field, workspaces_from_bytes
from stack_intel.repo_files import RepoFilesError
from stack_intel.result_types import MatchRow
from stack_intel.shape_backend import app_problem

if TYPE_CHECKING:
    from pathlib import Path

    from stack_intel.app_routes import CapturedApp
    from stack_intel.repo_files import RepoFiles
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
_TOOL_DIRS = frozenset({"scripts", "script", "tools", "tool"})
_AUXILIARY_DIRS = NOT_RUN_DIRS | _TOOL_DIRS
_SERVED_DIRS = frozenset({"static", "templates", "public"})
_SOLUTION_APP = "tsconfig.app.json"
_PROXY_NOTE = "a dev proxy or gateway may rewrite the path"
# A backend gap (a library-built router) leaves every call with no route unconfirmed, so a wrong base_path would
# pass as unconfirmed calls alone; most of a client's calls that fetch no public file must still match exactly.
_EXACT_SHARE = 0.9
NEEDS_BACKEND = "init proposes clients only beside a proven [backend]"
_UI_PACKAGES = frozenset(
    {"react", "react-dom", "vue", "svelte", "solid-js", "preact", "next", "nuxt", "vite", "astro", "@angular/core"}
    | {"lit", "ember-source", "mithril", "@builder.io/qwik", "@stencil/core"}
)
_UI_PREFIXES = ("@remix-run/", "@sveltejs/")
# Frameworks that serve ``public/`` at the site root.
_PUBLIC_SERVERS = frozenset({"vite", "next", "nuxt", "astro", "react-scripts", "@remix-run/dev", "@vue/cli-service"})
_JS_SOURCES = (".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte", ".astro")
_ASSET = re.compile(
    r"\.(?:json|png|jpe?g|gif|svg|webp|avif|ico|txt|xml|webmanifest|css|js|woff2?|ttf|mp3|mp4|pdf|csv)$"
)
_TOOL_FILE = re.compile(r"\.config\.[mc]?[jt]sx?$|\.d\.[mc]?ts$")
# Committed build output and vendored code: JavaScript, but not the frontend's own source.
_BUILT_DIRS = frozenset(
    {"dist", "build", "out", ".next", ".output", "vendor", "vendors", "third_party", "node_modules"}
)
_MINIFIED = re.compile(r"\.min\.[mc]?js$")

# The global fetch, by its name or as a global object's member, called directly or through `.call`.
_GLOBAL = r"(?:(?:window|globalThis|self)\s*\??\.\s*)?"
_FETCH = re.compile(rf"(?<![\w$.]){_GLOBAL}fetch\s*(?:\(|\??\.\s*call\s*\()")
# The global fetch as the fallback of an injected one (`deps?.fetch ?? fetch`) or a value given to a name
# (`let impl = fetch`) or a property (`{ fetch }`): a fetch the frontend may call under another name.
_FETCH_FALLBACK = re.compile(rf"(?:\?\?|\|\||(?<![=!<>])=)\s*{_GLOBAL}fetch(?![\w$])|[{{,:]\s*fetch\s*[,}}]")
_AXIOS_DEFAULT = re.compile(
    r"""\bimport\s+([A-Za-z_$][\w$]*)\s*(?:,\s*\{[^}]*\}\s*)?from\s*['"]axios['"]"""
    r"""|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*require\s*\(\s*['"]axios['"]\s*\)"""
)
_AXIOS_NAMESPACE = re.compile(r"""\bimport\s+\*\s+as\s+[\w$]+\s+from\s*['"]axios['"]""")
_INSTANCE_VERBS = "get|post|put|patch|delete|head|options|request|postForm|putForm|patchForm"
_BASE_URL = re.compile(r"\bbaseURL\b")
# The mentions of ``baseURL`` that give no request another base, each in a capture group: the declaration of a variable
# of the name, its value put into a template, and a member read. The first alternative consumes a `delete`, so that the
# member it removes is no read.
_READS_BASE_URL = re.compile(
    r"\bdelete\s+[\w$.?!]*baseURL\b"
    r"|\b(?:const|let|var)\s+(baseURL)\b"
    r"|\$\{\s*(baseURL)\b"
    r"|\.\s*(baseURL)\b(?!\s*(?:!(?!=)\s*)?(?:[-+*/%&|^<>?]*=(?![=>])|\+\+|--|[\]}]\s*=(?![=>])))"
)
_READ_BY_HELPER = "baseURL is not a path literal, an environment value or an address of this machine"
_REPLACED = (
    "a replacement of the global `fetch` does not send what its callers give it, so their calls would be read wrong"
)
_THIS_MACHINE = re.compile(r"(?:[^@]*@)?(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?P<port>:\d*)?", re.IGNORECASE)
# A comment, or a string, template or regular expression literal, which may hold what looks like one. A regular
# expression is told from a division by what comes before it; the `//` of a URL in JSX text starts no comment.
_COMMENT_OR_LITERAL = re.compile(
    r"""(?P<comment>(?<!:)//[^\n]*|/\*.*?(?:\*/|\Z))"""
    r"""|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`"""
    r"""|(?:[(,=:\[!&|?{};]|=>|\breturn)\s*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/""",
    re.DOTALL,
)
_LITERAL_PATH = re.compile(r"""(['"`])((?:/[^'"`$\\\n]*)?)\1""")
_OTHER_CLIENTS = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s*)['"]"""
    r"""(ky|ofetch|got|superagent|wretch|openapi-fetch|@hey-api/[\w./-]+|@angular/common/http|cross-fetch"""
    r"""|node-fetch|isomorphic-fetch|undici|graphql-request|swr)['"]""",
    re.MULTILINE,
)
# Outside files named one by one in a row's reason.
_NAMED = 10
# Requests no config expresses: other browser APIs, jQuery, ofetch's global, and a query function whose URL is
# the query key (TanStack Query's default ``queryFn``).
_OTHER_CALLS = re.compile(
    r"\bnew\s+(XMLHttpRequest|EventSource|WebSocket)\b|\b(navigator\s*\.\s*sendBeacon)\s*\("
    r"|(?<![\w$.])((?:\$|jQuery)\s*\.\s*(?:ajax|get|post|getJSON))\s*\(|(?<![\w$.])(\$fetch)\s*\("
    r"|\b(queryFn)\s*:\s*(?:async\s*)?\(?\s*\{\s*queryKey\b"
)
_PLAIN_JS = (".js", ".jsx", ".mjs", ".cjs")
_ALIAS = re.compile(r"\balias\b")
_VITE_CONFIGS = tuple(f"vite.config.{suffix}" for suffix in ("ts", "mts", "cts", "js", "mjs", "cjs"))
_VITE_TIMEOUT_S = 30.0
_SHELL_BREAKS = re.compile(r"&&|\|\||[;|&\n]")
_VITE_BIN = re.compile(r"vite(?:\.m?js)?")
_VITE_VALUE_OPTIONS = frozenset({"--mode", "-m", "--base", "--logLevel", "-l", "--target", "--assetsDir"})
_VITE_SCHEMA = 1
_TEMPLATES = (".html", ".htm", ".jinja", ".jinja2", ".j2", ".hbs", ".ejs", ".njk")
_COMPONENT_SUFFIXES = (".svelte", ".vue", ".astro")
_TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
SCRIPT_SUFFIXES = (*_PLAIN_JS, *_TEMPLATES, *_COMPONENT_SUFFIXES, *_TYPESCRIPT)
_GENERATED_DIRS = frozenset({"generated", "openapi"})
_REQUESTS = re.compile(r"\bfetch\s*\(|\baxios\b|\brequest\s*\(")
# An `actions/github-script` module: the one export is a function of what the action hands it.
_GITHUB_SCRIPT = re.compile(
    r"(?:\bexport\s+default|\bmodule\.exports\s*=)\s*(?:async\s+)?(?:function\b[\s\w$]*)?"
    r"\(\s*\{(?P<given>[\s\w,]*)\}\s*(?::\s*(?:[\w$.]+|\{[^(){}]*\})\s*)?\)"
)
_HANDED = frozenset({"context", "core", "github", "glob", "io", "octokit"})
# Another way out of such a script than a GitHub route: a module, a sender built in or of the runner, or a
# `request` or `paginate` that is not of a route written out or of `github.rest`.
_OTHER_WAY_OUT = re.compile(
    r"\b(?:__original_require__|baseUrl|Bun|Deno|eval|EventSource|exec|fetch|Function|getBuiltinModule"
    r"|getExecOutput|import|require|WebSocket|XMLHttpRequest)\b|\$\s*[`(.]|[{,]\s*(?:url|request|paginate)\s*[:,}]|\.\s*url\s*=|[\"']url[\"']"
    r"|\.\s*(?:request|paginate)\b(?!\s*\(\s*(?:[\"'`](?:DELETE|GET|HEAD|PATCH|POST|PUT) /|(?:github|octokit)\.rest\.))"
    r"|(?<![.\w$])(?:request|paginate)\s*\("
)


@dataclass(frozen=True)
class _Reading:
    """What one TypeScript project directory gives: its config, or why it gives none and the configs a
    person may pick from.
    """

    directory: str
    config: FrontendConfig | None
    why_not: str = ""
    choices: tuple[FrontendConfig, ...] = ()
    notes: tuple[Item, ...] = ()
    kept_tsconfig_problem: str = ""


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


def _names_ui(survey: Survey, directory: str) -> bool:
    deps = _dependencies(survey, directory)
    return bool(deps & _UI_PACKAGES or any(dep.startswith(_UI_PREFIXES) for dep in deps))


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


def _javascript_sources(survey: Survey, projects: Sequence[str]) -> dict[str, int]:
    """Each JavaScript project that owns source, with the number of files it owns: not tool config, tests,
    vendored or minified code, files in an auxiliary directory or under the project's build output.
    """
    deepest = sorted(projects, key=lambda d: d.count("/") + bool(d), reverse=True)
    built: dict[str, str | None] = {}
    owned: dict[str, int] = {}
    for rel in sorted(survey.files.files):
        if not rel.endswith(_PLAIN_JS) or _TOOL_FILE.search(rel) or code_paths.is_test_path(rel):
            continue
        if _MINIFIED.search(rel) or _BUILT_DIRS.intersection(rel.split("/")[:-1]):
            continue
        owner = next((d for d in deepest if _under(rel, d)), None)
        if owner is None or _auxiliary(survey, _dir(rel)) is not None:
            continue
        if owner not in built:
            built[owner] = _build_output(survey, FrontendConfig(owner or ".", None, None, (), PagesConfig()))
        out = built[owner]
        if out is not None and _under(rel, out):
            continue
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


def _tsconfigs(survey: Survey, directory: str) -> tuple[list[str], str | None, bool]:
    """The tsconfig files that may hold the project's options: one when it is proven, several for a person to
    pick from, with the reason when it is not one, and whether that reason is about the file itself (it cannot
    be read, is not an object or has no options) rather than its references.
    """
    rel = _join(directory, "tsconfig.json")
    data, problem = _read_json(survey, rel, jsonc=True)
    if problem is not None:
        return [], problem, True
    if not isinstance(data, dict):
        return [], f"{rel} is not a JSON object", True
    references = data.get("references")
    if references is None:
        if "compilerOptions" in data or "extends" in data:
            return [rel], None, False
        return [], f"{rel} has no compilerOptions", True
    paths: list[str] = []
    for ref in references if isinstance(references, list) else ():
        path = ref.get("path") if isinstance(ref, dict) else None
        if isinstance(path, str):
            target = posixpath.normpath(_join(directory, path))
            paths.append(target if target.endswith(".json") else _join(target, "tsconfig.json"))
    visible = [path for path in dict.fromkeys(paths) if path in survey.files.files]
    app = _join(directory, _SOLUTION_APP)
    if data.get("files") == [] and "include" not in data and app in visible:
        return [app], None, False
    if "compilerOptions" in data and data.get("files") != [] and all(_tooling_only(survey, path) for path in paths):
        return [rel], None, False
    names = ", ".join(visible) or "none git sees"
    return visible, f"{rel} has references ({names}), and which one holds the app's options is not known", False


def _package_manager(survey: Survey, manifests: Iterable[str]) -> str | None:
    """The manager the first of ``manifests`` that declares ``packageManager`` names."""
    for manifest in dict.fromkeys(manifests):
        if manifest not in survey.files.files:
            continue
        try:
            declared = package_manager_field(manifest, read_regular_file(survey.root / manifest, survey.root))
        except OSError:
            continue
        if isinstance(declared, str):
            return declared
    return None


def _workspace_globs(survey: Survey, top: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The workspace globs ``top`` declares in ``package.json`` or ``pnpm-workspace.yaml``, and the negated ones."""
    globs: list[str] = []
    negated: list[str] = []
    manifest = _join(top, "package.json")
    if manifest in survey.files.files:
        try:
            declared = workspaces_from_bytes(manifest, read_regular_file(survey.root / manifest, survey.root))
        except OSError:
            declared = None
        if isinstance(declared, Workspaces) and declared.globs is not None:
            globs.extend(declared.globs)
            negated.extend(declared.negated)
    pnpm = _join(top, "pnpm-workspace.yaml")
    if pnpm in survey.files.files:
        try:
            data = yaml.safe_load(read_regular_file(survey.root / pnpm, survey.root))
        except OSError, yaml.YAMLError:
            data = None
        packages = data.get("packages") if isinstance(data, dict) else None
        for entry in packages if isinstance(packages, list) else ():
            if isinstance(entry, str):
                (negated if entry.startswith("!") else globs).append(entry.removeprefix("!"))
    return tuple(globs), tuple(negated)


def _in_workspace(survey: Survey, top: str, directory: str) -> bool:
    """Whether ``directory`` is one of the workspace packages ``top`` declares."""
    rel = PurePosixPath(directory[len(top) + 1 :] if top else directory)
    globs, negated = _workspace_globs(survey, top)

    def matches(glob: str) -> bool:
        return rel.full_match(glob.removeprefix("./").rstrip("/"))

    return any(matches(glob) for glob in globs) and not any(matches(glob) for glob in negated)


def _lockfile(survey: Survey, directory: str) -> tuple[str | None, Item | None]:
    """The lockfile of the nearest directory at or above ``directory`` that has any, when it is the
    frontend's: above it only for a workspace that holds it, and the one ``packageManager`` names when it
    names one. Otherwise None, with a note why.
    """
    current: str | None = directory
    while current is not None:
        found = sorted(rel for name in _LOCKFILES if (rel := _join(current, name)) in survey.files.files)
        if found:
            names = ", ".join(found)
            if current != directory and not _in_workspace(survey, current, directory):
                return None, Item(
                    f"{names} is above {_shown(directory)} and no workspace there holds it, "
                    "so the config names no lockfile."
                )
            manifests = (_join(directory, "package.json"), _join(current, "package.json"))
            declared = _package_manager(survey, manifests)
            named = [rel for rel in found if declared is None or _LOCKFILES[posixpath.basename(rel)] == declared]
            if len(named) == 1:
                return named[0], None
            if declared is None:
                return None, Item(f"No packageManager says which of {names} is used, so the config names no lockfile.")
            return None, Item(
                f"packageManager {declared} matches none of {names} alone, so the config names no lockfile."
            )
        current = None if not current else _dir(current)
    return None, None


def _dependencies(
    survey: Survey, directory: str, keys: Sequence[str] = ("dependencies", "devDependencies")
) -> set[str]:
    data, _ = _read_json(survey, _join(directory, "package.json"))
    names: set[str] = set()
    if isinstance(data, dict):
        for key in keys:
            if isinstance(table := data.get(key), dict):
                names.update(table)
    return names


def _pages(survey: Survey, directory: str) -> tuple[PagesConfig, list[Item]]:
    deps = _dependencies(survey, directory)
    notes: list[Item] = []
    next_app = False
    if "next" in _dependencies(survey, directory, ("dependencies",)):
        files, submodules = survey.files.files, survey.files.submodules
        app = next_app_dir(directory, (*files, *submodules))
        unread = app is not None and (app in files or app in submodules)
        next_app = app is not None and not unread and any(_under(rel, app) and _PAGE_FILE.search(rel) for rel in files)
        src_app = _join(directory, "src/app")
        if unread:
            notes.append(Item(f"Next.js pages under {app}/ are not read, because it is a symlink or a submodule."))
        elif (
            app is not None and app != src_app and any(_under(rel, src_app) and _PAGE_FILE.search(rel) for rel in files)
        ):
            notes.append(
                Item(f"Next.js pages under {src_app}/ are not read, because Next.js reads only {app}/ when both exist.")
            )
    if deps & {"react-router", "react-router-dom"}:
        notes.append(
            Item(
                'init does not detect React Router pages. Add [frontend.pages] with kind = "react-router" '
                "and its modules by hand.",
                after=f"See {docs_url('configuration.md#frontendpages')}",
            )
        )
    public = _join(directory, "public")
    public_dir = None
    if any(_under(rel, public) for rel in survey.files.files):
        if deps & _PUBLIC_SERVERS:
            public_dir = public
        else:
            notes.append(Item(f"{public}/ is not read as pages, because no dependency serves it at the site root."))
    return PagesConfig(kind="next-app" if next_app else "none", public_dir=public_dir), notes


def _alias_problem(survey: Survey, directory: str, jsconfig: str | None) -> str:
    """Why a JavaScript project's imports may not be read: its Vite config may set ``resolve.alias`` and no
    jsconfig has no ``compilerOptions.paths``; empty when they may be.
    """
    for rel in (_join(directory, name) for name in _VITE_CONFIGS):
        if rel not in survey.files.files:
            continue
        try:
            text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace")
        except OSError:
            continue
        if not _ALIAS.search(text):
            continue
        data, _ = _read_json(survey, jsconfig, jsonc=True) if jsconfig is not None else (None, None)
        options = data.get("compilerOptions") if isinstance(data, dict) else None
        if isinstance(options, dict) and options.get("paths"):
            return ""
        return (
            f"{rel} may set resolve.alias, and the route analysis follows an aliased import only through a "
            "jsconfig.json that has compilerOptions.paths: add one, then set [frontend] tsconfig to it"
        )
    return ""


def _reading(survey: Survey, directory: str) -> _Reading:
    javascript = _join(directory, "tsconfig.json") not in survey.files.files
    tsconfigs, why_not, file_level = (
        (cast("list[str]", []), None, False) if javascript else _tsconfigs(survey, directory)
    )
    lockfile, lock_note = _lockfile(survey, directory)
    pages, notes = _pages(survey, directory)
    kept = survey.existing.frontend if survey.existing is not None else None
    if kept is not None and kept.pages != PagesConfig():
        notes = cast("list[Item]", [])
    if lock_note is not None and (kept is None or kept.lockfile is None):
        notes.append(lock_note)
    root = directory or "."
    if javascript:
        jsconfig = _join(directory, "jsconfig.json")
        found = jsconfig if jsconfig in survey.files.files else None
        config = FrontendConfig(root, found, lockfile, (), pages)
        if why := _alias_problem(survey, directory, found):
            return _Reading(directory, None, why, (config,), tuple(notes))
        return _Reading(directory, config, notes=tuple(notes))
    configs = tuple(FrontendConfig(root, tsconfig, lockfile, (), pages) for tsconfig in tsconfigs)
    if why_not is None:
        return _Reading(directory, configs[0], notes=tuple(notes))
    own = why_not if file_level and kept is not None and kept.tsconfig == _join(directory, "tsconfig.json") else ""
    return _Reading(directory, None, why_not, configs, tuple(notes), own)


def _place_frontend(config: Config, frontend: FrontendConfig) -> Config:
    return replace(config, frontend=frontend)


def _detail(
    frontend: FrontendConfig, toolchain: ts_bridge.Toolchain, components: Counter[str] | None = None
) -> tuple[str, ...]:
    parts = ["no tsconfig (TypeScript's defaults, JavaScript read)" if frontend.tsconfig is None else frontend.tsconfig]
    if frontend.lockfile is not None:
        parts.append(frontend.lockfile)
    if frontend.pages.public_dir is not None:
        parts.append(f"public files {frontend.pages.public_dir}/")
    if components:
        parts.append(f"{_files_named(components)} the route analysis cannot parse")
    if toolchain.available:
        parts.append(f"{toolchain.runtime_kind} {toolchain.runtime_version}")
    return (" · ".join(parts),)


def _not_the_frontend(survey: Survey, directory: str, manifests: Iterable[str]) -> str | None:
    """Why the one TypeScript project is not shown to be the frontend: no UI framework among its dependencies,
    or another package outside it with JavaScript, Vue, Svelte or Astro sources.
    """
    if not _names_ui(survey, directory):
        return f"{_join(directory, 'package.json')} names no UI framework, so it is not shown to be a frontend"
    deepest = sorted(
        (d for d in manifests if _auxiliary(survey, d) is None), key=lambda d: d.count("/") + bool(d), reverse=True
    )
    for rel in sorted(survey.files.files):
        if not rel.endswith(_JS_SOURCES) or _TOOL_FILE.search(rel) or code_paths.is_test_path(rel):
            continue
        if _auxiliary(survey, _dir(rel)) is not None:
            continue
        owner = next((d for d in deepest if _under(rel, d)), None)
        if owner is not None and owner != directory and not _under(owner, directory):
            return (
                f"{_shown(owner)} is another package with JavaScript sources ({rel}), so which is the frontend is "
                "not shown"
            )
    return None


def _component_counts(survey: Survey, manifests: Iterable[str]) -> dict[str, Counter[str]]:
    """The Vue, Svelte and Astro files outside tests and build output, counted by suffix for the deepest package
    directory that holds each.
    """
    deepest = sorted(manifests, key=lambda d: d.count("/") + bool(d), reverse=True)
    found: dict[str, Counter[str]] = {}
    for rel in survey.files.files:
        if not rel.endswith(_COMPONENT_SUFFIXES) or code_paths.is_test_path(rel):
            continue
        if _MINIFIED.search(rel) or _BUILT_DIRS.intersection(rel.split("/")[:-1]):
            continue
        if (owner := next((d for d in deepest if _under(rel, d)), None)) is not None:
            found.setdefault(owner, Counter())[posixpath.splitext(rel)[1]] += 1
    return found


def _files_named(counts: Counter[str]) -> str:
    suffixes = [suffix for suffix, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]
    named = f"{', '.join(suffixes[:-1])} and {suffixes[-1]}" if len(suffixes) > 1 else suffixes[0]
    total = counts.total()
    return f"{total} {named} file{'' if total == 1 else 's'}"


def _unread_frontends(survey: Survey, manifests: Iterable[str]) -> list[str]:
    """One line for each package that names a UI framework and holds Vue, Svelte or Astro sources, when no
    project holds frontend sources: the route analysis cannot parse those components.
    """
    found = _component_counts(survey, manifests)
    return [
        f"{_shown(directory)} holds a frontend init does not read ({_files_named(found[directory])}), "
        "which the route analysis cannot parse"
        for directory in sorted(found)
        if _auxiliary(survey, directory) is None and _names_ui(survey, directory)
    ]


def _frontend_finding(survey: Survey) -> tuple[Row[FrontendConfig], FrontendConfig | None]:
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    files = survey.files.files
    manifests = {_dir(rel) for rel in files if posixpath.basename(rel) == "package.json"}
    typescript = sorted(d for d in manifests if _join(d, "tsconfig.json") in files)
    javascript = sorted(d for d in manifests if _join(d, "tsconfig.json") not in files and _names_ui(survey, d))
    notes: list[Item] = []
    lines: list[str] = []
    kept: dict[bool, list[str]] = {True: [], False: []}
    for is_typescript, directories in ((True, typescript), (False, javascript)):
        for directory in directories:
            if (where := _auxiliary(survey, directory)) is not None:
                kind = "TypeScript" if is_typescript else "JavaScript"
                lines.append(
                    f"{kind} project {_shown(directory)} is {where}, which init does not take for the frontend"
                )
            else:
                kept[is_typescript].append(directory)
    owners = {**_owners(survey, kept[True]), **_javascript_sources(survey, kept[False])}
    if not owners:
        lines.extend(_unread_frontends(survey, manifests))
        return Row(LABEL, Absent(), _place_frontend, notes=tuple(notes), lines=tuple(lines)), None
    configured = survey.existing is not None and survey.existing.frontend is not None

    def left_out(reason: str, choices: tuple[FrontendConfig, ...]) -> tuple[Row[FrontendConfig], None]:
        # A step that asks for a frontend is moot when no candidate has a sign of a UI.
        unasked = bool(choices) and not any(_names_ui(survey, "" if c.root == "." else c.root) for c in choices)
        # A kept [frontend] names the project, so a reading left out is moot.
        finding = Absent() if configured else LeftOut(reason, choices, unasked)
        return Row(LABEL, finding, _place_frontend, notes=tuple(notes), lines=tuple(lines)), None

    readings = [_reading(survey, directory) for directory in sorted(owners)]
    if len(readings) > 1:
        shown = ", ".join(_shown(r.directory) for r in readings)
        choices = tuple(c for r in readings for c in ((r.config,) if r.config is not None else r.choices))
        if not configured:
            lines.extend(f"{_shown(r.directory)}: {r.why_not}" for r in readings if r.config is None)
        else:
            notes.extend(Item(r.kept_tsconfig_problem) for r in readings if r.kept_tsconfig_problem)
        return left_out(
            f"{len(readings)} frontend projects fit ({shown}), and nothing shows which is the frontend", choices
        )
    reading = readings[0]
    notes.extend(reading.notes)
    if reading.kept_tsconfig_problem:
        notes.append(Item(reading.kept_tsconfig_problem))
    if reading.config is None:
        return left_out(reading.why_not, reading.choices)
    why_not = _not_the_frontend(survey, reading.directory, manifests)
    if why_not is not None:
        return left_out(why_not, (reading.config,))
    return Row(LABEL, Proven(reading.config), _place_frontend, notes=tuple(notes), lines=tuple(lines)), reading.config


@dataclass(frozen=True)
class _Client:
    """A client found in the source: its spec, or None when no config can express it, and why."""

    what: str
    where: str
    spec: ClientSpec | None
    why: str = ""
    outside: bool = False  # a file outside the frontend root
    # An instance whose ``base_path`` the route helper reads from its ``baseURL``; its spec has "" until then.
    pending: bool = False
    # Where the global ``fetch`` is first handed on as a value, which no scan reads as a call.
    handed: str = ""

    def text(self) -> str:
        return f"Found {self.what} in {self.where}{', ' + self.why if self.why else ''}"

    def unmatched(self) -> str:
        """The line for a client left out before its calls were matched to routes."""
        if self.spec is None or self.why:
            return self.text()
        return f"{self.text()}, not proposed: its calls were not matched to routes"


def _calls(count: int) -> str:
    return f"{count} call{'' if count == 1 else 's'}"


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _code(text: str) -> str:
    """``text`` with its comments blanked, every position and line kept."""
    return _COMMENT_OR_LITERAL.sub(lambda m: re.sub(r"[^\n]", " ", m["comment"]) if m["comment"] else m.group(), text)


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
    rest = body[keys[0].end() :].lstrip().lstrip("'\"").lstrip()
    if not rest.startswith(":"):
        return None, _READ_BY_HELPER
    rest = rest[1:].lstrip()
    value = _LITERAL_PATH.match(rest)
    if value is None:
        return None, _READ_BY_HELPER
    after = rest[value.end() :].lstrip()
    if after and after[0] not in ",}":
        return None, "baseURL is not a literal"
    return value.group(2).rstrip("/"), ""


def _axios_clients(rel: str, text: str, accounted: set[tuple[str, int]]) -> Iterator[_Client]:
    """The axios clients one file uses; ``accounted`` gets the position of each ``baseURL`` a client's own
    options hold.
    """
    if match := _AXIOS_NAMESPACE.search(text):
        yield _Client("axios namespace import", f"{rel}:{_line(text, match.start())}", None, "not a client init reads")
    names = {m.group(1) or m.group(2) for m in _AXIOS_DEFAULT.finditer(text)}
    for name in sorted(names):
        escaped = re.escape(name)
        bound = re.compile(
            (
                r"^[ \t]*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n"
                rf"]+)?=\s*{escaped}\s*\.\s*create\s*\("
            ),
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
            spec = ClientSpec(kind="instance", module=rel, export=match.group(1), base_path=base or None)
            if why == _READ_BY_HELPER:
                yield _Client(what, where, replace(spec, base_path=""), pending=True)
            else:
                yield _Client(what, where, spec if base is not None else None, why)
        for match in re.finditer(rf"(?<![\w$.]){escaped}\s*\.\s*create\s*\(", text):
            if match.end() not in bound_at:
                where = f"{rel}:{_line(text, match.start())}"
                yield _Client(f"{name}.create(…)", where, None, "not bound to a top-level name")
        bare = re.search(rf"(?<![\w$.]){escaped}\s*(?:\.\s*(?:{_INSTANCE_VERBS})\s*)?\(", text)
        if bare is not None:
            spec = ClientSpec(kind="instance", package="axios", export="default")
            yield _Client(f"bare {name}", f"{rel}:{_line(text, bare.start())}", spec)


def _clean_word(word: str) -> str:
    return word.strip("()\"'`")


def _script_moves_the_build(command: str) -> bool:
    """Whether a script names ``--outDir``, ``emptyOutDir`` or a config file in any position (so
    ``npm run build -- --outDir x`` counts), or runs ``vite build`` with a root.
    """
    words = [_clean_word(word) for word in command.split()]
    for word in words:
        if "emptyoutdir" in word.lower().replace("-", ""):
            return True
        option = word.lower().lstrip("-").replace("-", "")
        if (
            word == "-c"
            or word.startswith("-c=")
            or (word.startswith("--") and option.partition("=")[0] in ("outdir", "config"))
        ):
            return True
    for part in _SHELL_BREAKS.split(command):
        args = [_clean_word(word) for word in part.split()]
        for at, word in enumerate(args):
            if not _VITE_BIN.fullmatch(posixpath.basename(word)) or args[at + 1 : at + 2] != ["build"]:
                continue
            rest = iter(args[at + 2 :])
            for arg in rest:
                if arg in _VITE_VALUE_OPTIONS:
                    next(rest, None)
                elif not arg.startswith("-"):
                    return True
    return False


def _vite_flags_override(survey: Survey, root: str) -> bool:
    """Whether a script in a ``package.json`` from the frontend root up to the repository root moves the build."""
    directory = root
    while True:
        rel = _join(directory, "package.json")
        if rel in survey.files.files:
            data, _ = _read_json(survey, rel)
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict) and any(
                isinstance(c, str) and _script_moves_the_build(c) for c in scripts.values()
            ):
                return True
        if not directory:
            return False
        directory = _dir(directory)


def _build_output(survey: Survey, frontend: FrontendConfig) -> str | None:
    """The directory (repository-relative) the Vite config at the frontend root writes its build to, as the
    helper reads it from the config's syntax; None whenever that is not provable, which leaves every file
    outside the root a candidate.
    """
    root = "" if frontend.root == "." else frontend.root
    configs = [rel for rel in (_join(root, name) for name in _VITE_CONFIGS) if rel in survey.files.files]
    if len(configs) != 1:
        return None
    if _vite_flags_override(survey, root):
        return None
    toolchain = provision.find_toolchain(survey.root, frontend_root=frontend.root)
    if not toolchain.available:
        return None
    try:
        text = read_regular_file(survey.root / configs[0], survey.root).decode("utf-8", errors="replace")
        answer = ts_bridge.run_helper(
            toolchain,
            "vite",
            {"name": posixpath.basename(configs[0]), "text": text},
            timeout_s=_VITE_TIMEOUT_S,
        )
    except OSError, ts_bridge.HelperError, ts_bridge.ToolchainUnavailable:
        return None
    relative = answer.get("out_dir")
    if answer.get("vite_schema") != _VITE_SCHEMA or not isinstance(relative, str):
        return None
    out = posixpath.normpath(posixpath.join(root, relative))
    if (
        out in ("", ".")
        or out.startswith("../")
        or out == ".."
        or posixpath.isabs(out)
        or out == root
        or _under(root, out)
    ):
        return None
    return out


def _outside_script(survey: Survey, rel: str) -> _Client | None:
    """Script outside the frontend root, whose requests the route analysis never reads: a JavaScript file, or a
    template with a ``<script>`` element.
    """
    if _auxiliary(survey, _served_dir(rel)) is not None or _TOOL_FILE.search(rel) or _asks_only_github(survey, rel):
        return None
    why = "whose requests the route analysis does not read"
    if rel.endswith(_PLAIN_JS):
        return _Client("JavaScript outside the frontend root", rel, None, why, outside=True)
    if rel.endswith(_TEMPLATES):
        try:
            text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace")
        except OSError:
            return None
        if (pos := text.lower().find("<script")) >= 0:
            what = "<script> in a template outside the frontend root"
            return _Client(what, f"{rel}:{_line(text, pos)}", None, why, outside=True)
    return None


def _asks_only_github(survey: Survey, rel: str) -> bool:
    """Whether ``rel`` is a workflow's ``github-script`` module that can ask nothing but GitHub."""
    if not rel.startswith(".github/") or not rel.endswith((*_PLAIN_JS, *_TYPESCRIPT)):
        return False
    try:
        text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace")
    except OSError:
        return False
    if len(re.findall(r"\bexport\b|\bmodule\.exports\b|\bexports\.", text)) != 1:
        return False
    script = _GITHUB_SCRIPT.search(text)
    given = set(re.findall(r"\w+", script["given"])) if script else set()
    if not given & {"github", "octokit"} or not given <= _HANDED:
        return False
    return not _OTHER_WAY_OUT.search(text)


def _found_clients(survey: Survey, frontend: FrontendConfig) -> list[_Client]:
    """Every client the frontend's non-test source names, the first site of each."""
    root = "" if frontend.root == "." else frontend.root
    built: list[str | None] = []

    def in_build_output(rel: str) -> bool:
        if not built:
            built.append(_build_output(survey, frontend))
        return built[0] is not None and _under(rel, built[0])

    found: dict[ClientSpec | str, _Client] = {}
    accounted: set[tuple[str, int]] = set()
    base_urls: list[tuple[str, int, int]] = []
    handed = ""

    def add(client: _Client) -> None:
        found.setdefault(client.spec if client.spec is not None else client.what, client)

    for rel in sorted(survey.files.files):
        component = rel.endswith(_COMPONENT_SUFFIXES)
        if code_paths.is_test_path(rel) or code_paths.under_skip_dir(rel):
            continue
        if not _under(rel, root):
            if (outside := _outside_script(survey, rel)) is not None and not in_build_output(rel):
                add(outside)
            continue
        # The route scan does not walk it, so a client named there is one it cannot find.
        if rel[len(root) + 1 if root else 0 :].partition("/")[0] in code_paths.FRONTEND_GENERATED_DIRS:
            continue
        if component:
            what = f"{posixpath.splitext(rel)[1]} components"
            add(_Client(what, rel, None, "the route analysis reads no such file, so calls in them are not seen"))
            continue
        if not rel.endswith(code_paths.TS_SUFFIXES):
            continue
        try:
            text = _code(read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace"))
        except OSError:
            continue
        if match := _FETCH.search(text) or _FETCH_FALLBACK.search(text):
            add(
                _Client(
                    "fetch",
                    f"{rel}:{_line(text, match.start())}",
                    ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True),
                )
            )
        if not handed and (match := _FETCH_FALLBACK.search(text)):
            handed = f"{rel}:{_line(text, match.start())}"
        for client in _axios_clients(rel, text, accounted):
            add(client)
        for match in _OTHER_CLIENTS.finditer(text):
            add(_Client(match.group(1), f"{rel}:{_line(text, match.start())}", None, "a client init does not write"))
        for match in _OTHER_CALLS.finditer(text):
            what = re.sub(r"\s+", "", next(group for group in match.groups() if group))
            add(_Client(what, f"{rel}:{_line(text, match.start())}", None, "requests no client config expresses"))
        parts = rel.split("/")[:-1]
        if any(part.lower() in _GENERATED_DIRS for part in parts) and "export" in text and _REQUESTS.search(text):
            add(_Client(f"generated client {_dir(rel)}/", rel, None, "a generated client init does not write"))
        read_at = {m.start(m.lastindex) for m in _READS_BASE_URL.finditer(text) if m.lastindex}
        base_urls.extend(
            (rel, m.start(), _line(text, m.start())) for m in _BASE_URL.finditer(text) if m.start() not in read_at
        )
    clients = [replace(c, handed=handed) if c.spec and c.spec.kind == "global" else c for c in found.values()]
    elsewhere = next((f"{rel}:{line}" for rel, pos, line in base_urls if (rel, pos) not in accounted), None)
    if elsewhere is None:
        return clients
    why = f"a baseURL is set outside axios.create at {elsewhere}, so the base its calls get is not known"
    return [
        replace(client, spec=None, why=why, pending=False) if client.spec and client.spec.kind == "instance" else client
        for client in clients
    ]


def _read_servers(
    found: Sequence[_Client], specs: Sequence[ClientSpec], servers: Sequence[route_map.InstanceServer | None]
) -> tuple[list[_Client], dict[ClientSpec, route_map.InstanceServer]]:
    """``found`` with each pending instance given the ``base_path`` its ``baseURL`` names, or why it gets none, and
    what was read for each. ``servers`` is aligned with ``specs``.
    """
    by_spec = dict(zip(specs, servers, strict=True))
    clients: list[_Client] = []
    read: dict[ClientSpec, route_map.InstanceServer] = {}
    for client in found:
        if not client.pending or client.spec is None:
            clients.append(client)
            continue
        server = by_spec[client.spec]
        if server is None:
            clients.append(replace(client, spec=None, why=_READ_BY_HELPER))
        elif elsewhere := [host for host in server.hosts if host and not _THIS_MACHINE.fullmatch(host)]:
            clients.append(replace(client, spec=None, why=f"baseURL names another host, {elsewhere[0]}"))
        else:
            spec = replace(client.spec, base_path=server.path)
            read[spec] = server
            clients.append(replace(client, spec=spec))
    return clients, read


def _address_notes(read: Mapping[ClientSpec, route_map.InstanceServer], reached: Iterable[ClientSpec]) -> list[Item]:
    return [
        Item(
            f"{spec.export} ({spec.module}): its address comes from {_names(server.variables)}, which init took to "
            f'hold an origin, so it has base_path = "{spec.base_path or ""}".'
        )
        for spec in reached
        if (server := read.get(spec)) is not None and server.variables
    ]


def _place_clients(config: Config, clients: tuple[ClientSpec, ...], unread: tuple[UnreadClient, ...] = ()) -> Config:
    assert config.frontend is not None
    return replace(config, frontend=replace(config.frontend, clients=clients, unread=unread))


@dataclass(frozen=True)
class _Tally:
    """One client's calls in tracked files, by what the route tools would say of each: a route proves it
    (``exact``), it fetches a public file, it ``possible``-ly matches, it has no route but a gap in the
    analysis keeps that unconfirmed, or a claim that may be wrong (a match through a catch-all or path
    parameters alone, or a confirmed call to nothing). Two of these are counted again: ``unknown_method`` among the
    ``possible``, whose path is known in full but whose method the analysis cannot read, and ``broad`` among the
    ``wrong``, which reach a catch-all or path parameters.
    """

    calls: int = 0
    exact: int = 0
    assets: int = 0
    possible: int = 0
    unconfirmed: int = 0
    wrong: int = 0
    unknown_method: int = 0
    broad: int = 0
    # ``(file, line, method)`` of each call a route proves.
    proven: frozenset[tuple[str, int, str]] = frozenset()


def _proves(match: MatchRow) -> bool:
    """Whether a match row shows the call reaches the route: exact, and the route is not a catch-all (a
    ``{x:path}`` segment) or made of path parameters alone.
    """
    path = match["backend"]["path"]
    segments = [segment for segment in path.split("/") if segment]
    has_literal = any("{" not in segment for segment in segments)
    return match["confidence"] == "exact" and has_literal and ":path}" not in path


def _tallies(
    survey: Survey, frontend: FrontendConfig, model: BackendModel | CapturedApp, scan: route_map.FrontendScan
) -> dict[str, _Tally]:
    result = route_map.build_routes(model, scan)
    gaps = queries.orphan_gaps(result)
    tracked = survey.files.tracked
    matches: dict[tuple[str, int, str, str], list[MatchRow]] = {}
    for match in result["matches"]:
        side = match["frontend"]
        matches.setdefault((side["file"], side["line"], side["method"], side["path"]), []).append(match)
    public = frontend.pages.public_dir
    counts: dict[str, Counter[str]] = {}
    proven: dict[str, set[tuple[str, int, str]]] = {}
    for row in result["frontend_calls"]:
        if row["file"] not in tracked:
            continue
        path = row["path"]
        found = matches.get((row["file"], row["line"], row["method"], path), [])
        if any(_proves(match) for match in found):
            kind = "exact"
            proven.setdefault(row["client"] or "", set()).add((row["file"], row["line"], row["method"]))
        elif any(match["confidence"] == "possible" for match in found):
            kind = "possible"
        elif public is not None and "{" not in path and _ASSET.search(path) and _join(public, path[1:]) in tracked:
            kind = "assets"
        elif found:
            kind = "wrong"
        else:
            confirmed = gaps.narrowed({"frontend_only": [path]}, {}).confirmed("frontend_only", 1)
            kind = "wrong" if confirmed else "unconfirmed"
        tally = counts.setdefault(row["client"] or "", Counter())
        tally.update(("calls", kind))
        # A hole or a prop value leaves open whether the path reaches the route at all.
        if kind == "possible" and row["method"] == "UNKNOWN" and row["confidence"] == "exact" and "{" not in path:
            tally["unknown_method"] += 1
        elif kind == "wrong" and found:
            tally["broad"] += 1
    return {label: _Tally(**tally, proven=frozenset(proven.get(label, ()))) for label, tally in counts.items()}


def _scan(
    survey: Survey,
    frontend: FrontendConfig,
    specs: Sequence[ClientSpec],
    toolchain: ts_bridge.Toolchain,
    *,
    propose_wrappers: bool = False,
) -> route_map.FrontendScan | str:
    """The route helper's scan with ``specs`` as the clients, or why it did not run or a client is wrong."""
    scan = route_map.scan_frontend(
        survey.root,
        replace(frontend, clients=tuple(specs)),
        toolchain,
        propose_wrappers=propose_wrappers,
        set_aside_replaced=True,
    )
    if isinstance(scan, route_map.FrontendUnavailable):
        return f"the frontend scan did not run: {scan.message}"
    missing = [p.message for p in scan.problems if p.kind == "frontend_client_module_missing"]
    if missing:
        return f"the route analysis does not find a client where init found it: {missing[0]}"
    return scan


def _matches_as_given(tally: _Tally, without: _Tally, *, where_missing: bool) -> bool:
    """Whether the routes speak against a client's ``base_path``: its calls match as well ``without`` it, or, where
    it is added only to a URL that lacks it, some call matches only as given.
    """
    if where_missing:
        return bool(without.proven - tally.proven)
    return bool(without.exact) and without.exact >= tally.exact


def _without_bases(
    survey: Survey,
    frontend: FrontendConfig,
    specs: Sequence[ClientSpec],
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
) -> dict[str, _Tally] | str:
    """The tallies of ``specs`` with no ``base_path``, or why they could not be read."""
    if not any(spec.base_path for spec in specs):
        return {}
    scan = _scan(survey, frontend, [replace(spec, base_path="") for spec in specs], toolchain)
    return scan if isinstance(scan, str) else _tallies(survey, frontend, model, scan)


def _wrapper_spec(wrapper: route_map.Wrapper) -> ClientSpec:
    if wrapper.url_property is not None:
        return ClientSpec(
            kind="options",
            module=wrapper.module,
            export=wrapper.export,
            options_arg=wrapper.url_arg,
            url_property=wrapper.url_property,
            method_property=wrapper.method_property,
            default_method=wrapper.default_method,
            base_path=wrapper.base_path or None,
        )
    return ClientSpec(
        kind="method" if wrapper.member else "call",
        module=wrapper.module,
        export=wrapper.export,
        member=wrapper.member,
        url_arg=wrapper.url_arg,
        init_arg=wrapper.init_arg,
        default_method=wrapper.default_method,
        base_path=wrapper.base_path or None,
    )


def _wrapper_client(wrapper: route_map.Wrapper) -> _Client:
    spec = _wrapper_spec(wrapper)
    return _Client(spec.label, f"{wrapper.module}:{wrapper.line}", spec)


def describe(config: Config) -> str | None:
    frontend = config.frontend
    if frontend is None:
        return None
    text = "the repository root" if frontend.root == "." else f"{frontend.root}/"
    if frontend.pages.kind == "react-router":
        return f"{text} · React Router pages"
    if frontend.pages.kind == "next-app":
        return f"{text} · Next.js app pages"
    return text


def describe_clients(config: Config) -> str | None:
    if config.frontend is None:
        return None
    return ", ".join(client_labels(config.frontend.clients)) or None


def _place(spec: ClientSpec, wrapper: route_map.Wrapper | None) -> str:
    """Where a client is defined, for the summary: its module, base path and the clients a wrapper goes through."""
    if spec.module is None:
        return ""
    parts = [spec.module, *([spec.base_path] if spec.base_path else [])]
    if wrapper is not None:
        parts.append(f"via {' → '.join(wrapper.via)}")
    return f" ({', '.join(parts)})"


def _reached(tally: _Tally) -> str:
    """What to say of the calls that reach a route's path when none is proven, or ``""`` when no call does."""
    said = []
    if tally.unknown_method:
        verb = "reaches" if tally.unknown_method == 1 else "reach"
        said.append(f"init cannot read the method of {tally.unknown_method} that {verb} a route's path")
    if maybe := tally.possible - tally.unknown_method:
        said.append(f"{maybe}{' more' if tally.unknown_method else ''} may match")
    if tally.broad:
        verb = "matches" if tally.broad == 1 else "match"
        said.append(f"{tally.broad} {verb} only a catch-all or path parameters")
    return "; ".join(said)


def _names(names: Iterable[str]) -> str:
    listed = list(names)
    return f"{', '.join(listed[:-1])} and {listed[-1]}" if len(listed) > 1 else listed[0]


@dataclass(frozen=True)
class _Address:
    """The server a client sends to: the environment variables it is read from, and the origins written as their
    fallback or in their place, "" for the page's own.
    """

    variables: tuple[str, ...]
    origins: tuple[str, ...]

    def text(self) -> str:
        written = [origin for origin in self.origins if origin]
        if not written:
            return f"the server {_names(self.variables)} names"
        said = _names(written)
        return f"{said} where {_names(self.variables)} is not set" if self.variables else said


def _addresses(
    wrappers: Mapping[ClientSpec, route_map.Wrapper], read: Mapping[ClientSpec, route_map.InstanceServer]
) -> dict[ClientSpec, _Address]:
    addresses = {
        spec: _Address((wrapper.server_env,), () if wrapper.server_origin is None else (wrapper.server_origin,))
        for spec, wrapper in wrappers.items()
        if wrapper.server_env is not None
    }
    for spec, server in read.items():
        origins = tuple(f"http://{host}" if host else "" for host in server.hosts)
        if server.variables or any(origins):
            addresses[spec] = _Address(server.variables, origins)
    return addresses


def _port(origin: str) -> str:
    """The server a fallback origin names: init reads only loopback ones past, so the port, or "" for the page's own."""
    return origin and str(urlsplit(origin).port or urlsplit(origin).scheme)


def _other_servers(
    calling: set[ClientSpec],
    matching: set[ClientSpec],
    wrappers: Mapping[ClientSpec, route_map.Wrapper],
    read: Mapping[ClientSpec, route_map.InstanceServer],
    proposing: Mapping[ClientSpec, str],
) -> dict[ClientSpec, str]:
    """Why each instance or wrapper may send to another service than this backend, and so each wrapper through it.
    Two variables are two servers unless both fall back to the same port, or to the page's own. A client in
    ``matching`` whose URLs stay with the page speaks against a written origin: a wrapper's, or that of an instance
    with no variable. Not against the fallback of an instance's variable: a direct ``fetch`` of the instance's own
    address is such a client. ``calling`` are those with calls, ``proposing`` what a wrapper's ``via`` names a
    client by.
    """
    # An instance may have calls only inside wrappers.
    through = {wrapper.via[-1] for spec, wrapper in wrappers.items() if spec in calling}
    sending = calling | {spec for spec, name in proposing.items() if name in through}
    addresses = {spec: address for spec, address in _addresses(wrappers, read).items() if spec in sending}
    # The variables and ports of each server: either one in common makes two clients' servers one.
    servers: list[tuple[set[str], set[str]]] = []
    for address in addresses.values():
        variables, ports = set(address.variables), {_port(origin) for origin in address.origins}
        for server in [each for each in servers if each[0] & variables or each[1] & ports]:
            servers.remove(server)
            variables |= server[0]
            ports |= server[1]
        servers.append((variables, ports))
    away = {spec for spec, address in addresses.items() if set(address.origins) != {""}}
    away_names = {proposing[spec] for spec in away if spec in proposing}
    relative = any(
        spec not in away and (spec in addresses or spec not in wrappers or wrappers[spec].via[-1] not in away_names)
        for spec in matching
    )
    written = [spec for spec, address in addresses.items() if any(address.origins)]
    if len(servers) > 1 or len({_port(origin) for spec in written for origin in addresses[spec].origins if origin}) > 1:
        why = "the frontend names more than one server"
        left = [spec for spec in addresses if spec in away]
    elif relative:
        why = "other calls that match routes name no server"
        left = [spec for spec in written if spec in wrappers or not addresses[spec].variables]
    else:
        return {}
    said = {spec: f"it sends to {addresses[spec].text()}, and {why}, so it may be another service" for spec in left}
    gone = {proposing[spec]: reason for spec, reason in said.items() if spec in proposing}
    return said | {spec: gone[wrapper.via[-1]] for spec, wrapper in wrappers.items() if wrapper.via[-1] in gone}


def _unread_clients(
    found: Sequence[_Client], unwritten: Iterable[ClientSpec], refused: Iterable[route_map.RefusedWrapper]
) -> tuple[UnreadClient, ...]:
    """The ``[[frontend.unread]]`` entries for what no client entry reads. ``found``: every client, with ``fetch``
    placed. ``unwritten``: those of them not written. ``refused``: the functions no entry names.
    """
    where = {client.spec: client for client in found if client.spec is not None}
    # A `fetch` with no call read and handed to nothing is another function of the name, or none.
    places = {spec: client.where or client.handed for spec, client in where.items()}
    return tuple(
        dict.fromkeys(
            (
                *(UnreadClient(c.what, _file(c.where)) for c in found if c.spec is None and not c.outside and c.where),
                *(UnreadClient(where[spec].what, _file(places[spec])) for spec in unwritten if places[spec]),
                *(UnreadClient(r.name, r.file) for r in refused),
            )
        )
    )


def _pasted_offer(
    stripped: Sequence[tuple[str, str, _Tally, _Tally]],
    helpers: Sequence[tuple[ClientSpec, route_map.Wrapper]],
    entries: Sequence[ClientSpec],
    unread: Sequence[UnreadClient],
    *,
    beside_written: bool,
) -> Item:
    """``entries`` to paste. ``stripped``: each that adds a path a proxy may remove before the backend, by name, with
    that ``base_path`` and its calls read with and without it; the calls alone do not show a proxy, so ``init`` does
    not write them. ``helpers``: those that take their URL inside an object. ``unread``: to paste with them where the
    config does not hold it.
    """
    said = []
    for spec, wrapper in helpers:
        method = (
            f", and a call that gives `{spec.method_property}` reads its method as UNKNOWN"
            if wrapper.nested_method
            else ""
        )
        said.append(f"{spec.label} takes its URL inside an object, in `{spec.url_property}`{method}.")
    remove = " and take the same clients out of [[frontend.unread]]" if beside_written else ""
    add = f"add this to {CONFIG_REL}{remove}:"
    if stripped:
        bases = _names(sorted({base for _name, base, _given, _bare in stripped}))
        calls = sum(bare.calls for *_, bare in stripped)
        with_base = sum(given.exact for _name, _base, given, _bare in stripped)
        without = sum(bare.exact for *_, bare in stripped)
        said.append(
            f"{_names(name for name, *_ in stripped)}: without {bases}, {without} of {calls} calls match a route, "
            f"against {with_base} with it. init does not write this, since only a proxy that removes {bases} before "
            f"the backend makes that right: where one does, {add}"
        )
    else:
        said.append(add[0].upper() + add[1:])
    return Item(" ".join(said), block=tuple(config_text.render_clients(entries, unread).splitlines()))


def _refused_line(refused: route_map.RefusedWrapper) -> str:
    by_hand = ", which a hand-written entry can name" if refused.hand and refused.entry is None else ""
    return f"Found {refused.name} in {refused.file}:{refused.line}, {refused.why}{by_hand}"


def _refusal_reason(refused: Sequence[route_map.RefusedWrapper]) -> str:
    """Why no client is written where a function passes its parameter on to one in a way init does not prove."""
    if all(r.hand for r in refused):
        ending = "complete the list below" if any(r.entry for r in refused) else "write the list by hand"
        return f"init cannot prove a client; {ending}"
    return "a function passes its parameter to a client in a way no client config expresses"


def _refusal_blocks(
    refused: Sequence[route_map.RefusedWrapper], unread: Sequence[UnreadClient] = ()
) -> tuple[Item, ...]:
    """The TOML of each refused method that only lacks its ``base_path``, for a person to fill in."""
    entries = [r for r in refused if r.entry is not None]
    if not entries:
        return ()
    toml: list[str] = []
    for r in entries:
        assert r.entry is not None
        spec = ClientSpec(
            kind="method",
            module=r.file,
            export=r.entry.export,
            member=r.entry.member,
            url_arg=r.entry.url_arg,
            init_arg=r.entry.init_arg,
            default_method=r.entry.default_method,
        )
        toml += [*([""] if toml else []), *config_text.render_clients([spec]).splitlines()]
        toml.append(f"base_path = <the prefix {r.entry.field} holds>")
    if unread:
        toml += ["", *config_text.render_clients([], unread).splitlines()]
    by_hand = ", ".join(dict.fromkeys(r.name for r in refused if r.hand and r.entry is None))
    see = f"See {docs_url('configuration.md#frontendclients')}"
    after = f"Add {by_hand} by hand beside it. {see}" if by_hand else see
    text = f"Add {_names(r.name for r in entries)} once its base_path is filled in:"
    return (Item(text, block=tuple(toml), after=after),)


def _placed_fetch(
    survey: Survey, frontend: FrontendConfig, found: list[_Client], toolchain: ts_bridge.Toolchain
) -> list[_Client]:
    """``found`` with ``fetch`` placed in the file that calls it most, as the route helper reads the calls: the first
    text match may be a comment, a string or another function of that name. With no call read, ``fetch`` has no place
    and is not named.
    """
    fetch = next((c for c in found if c.spec is not None and c.spec.kind == "global"), None)
    if fetch is None or fetch.spec is None or not toolchain.available:
        return found
    scan = _scan(survey, frontend, [fetch.spec], toolchain)
    if isinstance(scan, str):
        return found
    read = [site for site in scan.fetch_sites if site[0] in survey.files.files and not code_paths.is_test_path(site[0])]
    certain = [site for site in read if not site[2]]
    lines: dict[str, set[int]] = {}
    for rel, line, _unsure in certain or read:
        lines.setdefault(rel, set()).add(line)
    most = min(lines, key=lambda rel: (-len(lines[rel]), rel), default=None)
    where = "" if most is None else f"{most}:{min(lines[most])}"
    return [replace(client, where=where) if client is fetch else client for client in found]


def answered_calls(survey: Survey, models: Sequence[BackendModel]) -> tuple[list[int], int] | None:
    """For each model, how many of the frontend's calls a route of it answers, and how many calls there are;
    None when no frontend is detected or its calls cannot be read.
    """
    from stack_intel.repo_shape import Proven

    frontend = survey.existing.frontend if survey.existing is not None else None
    if frontend is None:
        finding = _frontend_finding(survey)[0].finding
        if not isinstance(finding, Proven):
            return None
        frontend = finding.value
    # A pending instance's address is not read here, so its calls would be matched at its own paths, wherever it sends.
    specs = [
        client.spec for client in _found_clients(survey, frontend) if client.spec is not None and not client.pending
    ]
    toolchain = provision.find_toolchain(survey.root, frontend_root=frontend.root)
    if not specs or not toolchain.available:
        return None
    scan = _scan(survey, frontend, specs, toolchain, propose_wrappers=True)
    if not isinstance(scan, str) and scan.wrappers:
        specs = [*specs, *(_wrapper_spec(wrapper) for wrapper in scan.wrappers)]
        scan = _scan(survey, frontend, specs, toolchain)
    if isinstance(scan, str):
        return None
    tallies = [_tallies(survey, frontend, model, scan).values() for model in models]
    calls = max((sum(t.calls - t.assets for t in each) for each in tallies), default=0)
    return [sum(t.exact for t in each) for each in tallies], calls


def _none_written(
    survey: Survey,
    frontend: FrontendConfig,
    toolchain: ts_bridge.Toolchain,
    found: list[_Client],
    reason: str,
    *more: str,
    line: Callable[[_Client], str] = _Client.unmatched,
    blocks: tuple[Item, ...] = (),
) -> Row[tuple[ClientSpec, ...]]:
    from stack_intel.repo_shape import LeftOut, Row

    placed = [client for client in _placed_fetch(survey, frontend, found, toolchain) if client.where]
    lines = (*map(line, placed), *more)
    return Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, lines=lines, blocks=blocks)


def _confirming_model(survey: Survey, backend: BackendConfig) -> BackendModel | CapturedApp | tuple[str, ...]:
    """The routes the calls are matched against, or the reason there are none and the lines that go with it."""
    display = survey.existing.display if survey.existing is not None else CONFIG_REL
    try:
        model = route_map.build_backend_model(survey.root, backend)
    except (RepoFilesError, OSError) as exc:
        if backend.source == "capture":
            return (f"the captured route table could not be loaded ({type(exc).__name__}: {exc})",)
        return (
            f'[backend] app = "{backend.app}" in {display} did not build ({type(exc).__name__}: {exc})',
            "stack-intel dump routes prints the full error.",
        )
    if isinstance(model, BackendModel):
        # shape_backend proves a backend it detects this way; a hand-written [backend] has had no such proof.
        if (problem := app_problem(model, backend.app)) is not None:
            return (f'[backend] app = "{backend.app}" in {display}: {problem.message}',)
        return model
    capture_file = backend.capture.file if backend.capture is not None else ""
    # The docs check treats a capture file git does not track as no table (CI's checkout has none).
    if capture_file and capture_file not in survey.files.tracked and (survey.root / capture_file).is_file():
        model = app_routes.stale(backend, *app_routes.untracked_reason(capture_file, survey.files.files))
    if model.stale is not None:
        return (f"the captured route table cannot prove the clients: {model.stale}",)
    return model


@dataclass(frozen=True)
class _Proposal:
    """The clients to judge, and what the reading that proposed them says of the rest."""

    found: list[_Client]  # with the wrappers proven over them
    wrappers: dict[ClientSpec, route_map.Wrapper]
    proposing: dict[ClientSpec, str]  # what a wrapper's ``via`` names a client by
    read: dict[ClientSpec, route_map.InstanceServer]
    refused: tuple[route_map.RefusedWrapper, ...]
    unproven_patches: tuple[tuple[str, int], ...]

    @property
    def replaced(self) -> bool:
        return any(refused.replaced for refused in self.refused)

    @property
    def by_hand(self) -> list[route_map.RefusedWrapper]:
        return [refused for refused in self.refused if not refused.replaced]

    def blocks(self, unread: Sequence[UnreadClient] = ()) -> tuple[Item, ...]:
        return () if self.replaced else _refusal_blocks(self.by_hand, unread)


def _propose(
    survey: Survey, frontend: FrontendConfig, toolchain: ts_bridge.Toolchain, found: list[_Client]
) -> _Proposal | str:
    """``found`` with each instance's server read and the wrappers over them, or why the frontend was not read."""
    specs = [client.spec for client in found if client.spec is not None]
    scan = _scan(survey, frontend, specs, toolchain, propose_wrappers=True)
    if isinstance(scan, str):
        return scan
    read: dict[ClientSpec, route_map.InstanceServer] = {}
    if any(client.pending for client in found):
        found, read = _read_servers(found, specs, scan.instance_servers)
        specs = [client.spec for client in found if client.spec is not None]
        if not specs:
            return _Proposal(found, {}, {}, {}, (), ())
        # A wrapper takes the path of the instance it goes through.
        if len(specs) < len(scan.client_names) or any(server.path for server in read.values()):
            scan = _scan(survey, frontend, specs, toolchain, propose_wrappers=True)
            if isinstance(scan, str):
                return scan
    proposing = dict(zip(specs, scan.client_names, strict=True))
    proven = scan.wrappers
    # A client that goes through a replaced `fetch` would be read wrong.
    if any(refused.replaced for refused in scan.refused_wrappers):
        found = [
            replace(client, spec=None, why=_REPLACED) if client.spec and client.spec.kind == "global" else client
            for client in found
        ]
        proven = tuple(wrapper for wrapper in proven if "fetch" not in wrapper.via)
    proposed = [_wrapper_client(wrapper) for wrapper in proven]
    wrappers = {client.spec: wrapper for client, wrapper in zip(proposed, proven, strict=True) if client.spec}
    return _Proposal([*found, *proposed], wrappers, proposing, read, scan.refused_wrappers, scan.unproven_patches)


@dataclass(frozen=True)
class _Judged:
    """What one reading of the frontend with a list of clients says of each of them."""

    scan: route_map.FrontendScan
    kept: list[ClientSpec]
    linked: list[ClientSpec]  # kept with no call of its own
    refused: dict[ClientSpec, str]  # why the client cannot be written
    dropped: list[str]  # why a client is not written where that refuses nothing
    hidden: list[ClientSpec]  # of those, the ones whose calls the route tools would then miss
    tallies: dict[ClientSpec, _Tally]
    names: dict[ClientSpec, str]
    reached: list[ClientSpec]  # the clients the kept ones send through
    most_elsewhere: bool = False  # most matching calls go through clients that may reach another service
    # Refused for the path they add: each by name, its calls with it and without.
    as_given: dict[ClientSpec, tuple[str, _Tally, _Tally]] = field(default_factory=dict)
    # ``options`` clients whose own calls do not prove them.
    unproven: dict[ClientSpec, _Tally] = field(default_factory=dict)


_MOST_ELSEWHERE = (
    "most of the calls that match routes go through a client that may reach another service, so init cannot tell "
    "which server is this backend"
)


def _unmatched(tally: _Tally) -> str:
    said = f"none of its {_calls(tally.calls)} matches a route"
    return f"{said} for certain ({reached})" if (reached := _reached(tally)) else said


def _refusal(spec: ClientSpec, tally: _Tally) -> str | None:
    """Why the client's calls keep it from being written."""
    if not tally.calls:
        return None
    if not tally.exact:
        return _unmatched(tally) if spec.module is not None or spec.base_path else None
    if tally.wrong:
        return (
            f"{tally.wrong} of its {_calls(tally.calls)} would be reported as calls to nothing "
            "or matched only through a catch-all or path parameters"
        )
    if tally.exact < _EXACT_SHARE * (api := tally.calls - tally.assets):
        return (
            f"only {tally.exact} of its {api} API call{'' if api == 1 else 's'} match a route "
            f"exactly, under the {_EXACT_SHARE:.0%} init requires"
        )
    return None


def _within(
    wrappers: Mapping[ClientSpec, route_map.Wrapper], kept: Sequence[ClientSpec]
) -> dict[ClientSpec, route_map.Wrapper]:
    """The wrappers that are written, or that a written one goes through."""
    # By module and name: two files may name their wrappers alike.
    through = {inner for spec in kept if spec in wrappers for inner in wrappers[spec].inners}
    return {spec: wrapper for spec, wrapper in wrappers.items() if spec in kept or wrapper.key in through}


def _behind(wrappers: Mapping[ClientSpec, route_map.Wrapper]) -> dict[tuple[str, int], ClientSpec]:
    """The requests each wrapper makes behind the server's address, which the route analysis does not read."""
    return {(wrapper.module, line): spec for spec, wrapper in wrappers.items() for line in wrapper.based_lines}


def _judge(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    clients: Sequence[_Client],
    proposal: _Proposal,
    callers: dict[ClientSpec, list[str]],
    offered: frozenset[ClientSpec],
) -> _Judged | str:
    """Each of ``clients`` judged by the calls the route analysis reads with all of them configured, or why it
    did not read them. ``callers``, added to: the wrappers over each client that counted no call of its own, whose
    requests count as its calls once they are refused.
    """
    specs = [client.spec for client in clients if client.spec is not None]
    scan = _scan(survey, frontend, specs, toolchain)
    if isinstance(scan, str):
        return scan
    labels = scan.client_names
    tallies = _tallies(survey, frontend, model, scan)
    stripped = _without_bases(survey, frontend, specs, model, toolchain)
    if isinstance(stripped, str):
        return stripped
    wrappers, proposing = proposal.wrappers, proposal.proposing
    shared = {label for label, count in Counter(labels).items() if count > 1}
    judged = _Judged(scan, [], [], {}, [], [], {}, {}, [])
    by_spec = dict(zip(specs, labels, strict=True))
    others = _other_servers(
        {spec for spec, label in by_spec.items() if label in tallies},
        {spec for spec, label in by_spec.items() if tallies.get(label, _Tally()).exact},
        {spec: wrapper for spec, wrapper in wrappers.items() if spec in by_spec},
        proposal.read,
        proposing,
    )
    # A wrapper with no call of its own is kept only beside the client it passes the URL to, so that client's
    # call inside it reads as the wrapper's own request rather than a URL the analysis cannot read.
    links: list[tuple[str, ClientSpec, route_map.Wrapper]] = []
    for client, spec, label in zip(clients, specs, labels, strict=True):
        tally = judged.tallies[spec] = tallies.get(label, _Tally())
        wrapper = wrappers.get(spec)
        # Where two clients share a name, what was found does not tell them apart and the label does.
        what = judged.names[spec] = client.what if label == spec.label else label
        if label in shared:
            judged.refused[spec] = f"{what}: two clients share this name, so their calls cannot be told apart"
        elif spec in others:
            judged.refused[spec] = f"{what} left out: {others[spec]}"
        elif wrapper is not None and not tally.calls:
            links.append((what, spec, wrapper))
        elif spec.base_path and _matches_as_given(
            tally,
            without := stripped.get(label, _Tally()),
            where_missing=wrapper is not None and wrapper.where_missing,
        ):
            judged.as_given[spec] = (what, tally, without)
            judged.refused[spec] = (
                f"{what}: without its base_path {spec.base_path}, {without.exact} of its calls match a route, "
                f"against {tally.exact} with it, which is right only where a proxy removes {spec.base_path}"
            )
        elif spec not in offered and (why := _refusal(spec, tally)):
            over = callers.get(spec)
            judged.refused[spec] = f"{what}: called through {_names(over)}" if over else f"{what}: {why}"
            if spec.kind == "options" and not over:
                judged.unproven[spec] = tally
        elif spec.kind == "options" and spec.base_path:
            judged.refused[spec] = (
                f"{what}: puts {spec.base_path} before the URL, which an options client does not express"
            )
        elif not tally.calls and label in {client for client, _file, _line in scan.unresolved_reads}:
            judged.dropped.append(f"{what}: the route analysis cannot read its calls, so init does not propose it")
        elif not tally.calls:
            # A wrapper's own request is not counted, so a client may have calls only inside wrappers.
            over = callers[spec] = [
                name
                for other, name in zip(specs, labels, strict=True)
                if (outer := wrappers.get(other)) and outer.via[-1] == proposing.get(spec)
            ]
            judged.dropped.append(
                f"{what}: called through {_names(over)}"
                if over
                else f"{what}: init counted no call of it in tracked non-test files, so does not propose it"
            )
        elif not tally.exact:
            # A catch-all that serves the single-page app takes a rewritten path too.
            judged.dropped.append(
                f"{what} dropped: {_unmatched(tally)}" + ("" if tally.possible else f"; {_PROXY_NOTE}")
            )
            if tally.calls > tally.assets:
                judged.hidden.append(spec)
        else:
            judged.kept.append(spec)
    elsewhere = sum(judged.tallies[spec].exact for spec in specs if spec in others)
    judged = replace(judged, most_elsewhere=elsewhere > sum(judged.tallies[spec].exact for spec in judged.kept))
    kept_names = {proposing[spec] for spec in judged.kept if spec in proposing}
    # By module and name: two files may name their wrappers alike.
    through = {inner for spec in judged.kept if spec in wrappers for inner in wrappers[spec].inners}
    judged.linked.extend(
        spec for _what, spec, wrapper in links if wrapper.via[-1] in kept_names and wrapper.key in through
    )
    judged.dropped.extend(
        f"{what}: init counted no call of it in tracked non-test files, so does not propose it"
        for what, spec, wrapper in links
        if spec not in judged.linked and wrapper.endpoint_calls
    )
    judged.kept[:] = [spec for spec in specs if spec in judged.kept or spec in judged.linked]
    under = {wrappers[spec].via[-1] for spec in judged.kept if spec in wrappers}
    judged.reached.extend(spec for spec in specs if spec in judged.kept or proposing.get(spec) in under)
    # A written wrapper's own request behind the server's address is read where the wrapper is called.
    behind = _behind(_within(wrappers, judged.kept))
    unread = {client for client, file, line in scan.unresolved_reads if (file, line) not in behind}
    for spec, label in zip(specs, labels, strict=True):
        # No call counted: a written wrapper makes them, or a wrapper has none, or some may be there unread.
        uncounted = not judged.tallies[spec].calls and spec not in judged.reached
        if (wrapper := wrappers.get(spec)) is not None and not wrapper.endpoint_calls:
            uncounted = False
        if spec not in judged.kept and spec not in judged.hidden and (uncounted or label in unread):
            judged.hidden.append(spec)
    return judged


def _settled(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    proposal: _Proposal,
    offered: frozenset[ClientSpec] = frozenset(),
) -> _Settled | str:
    """The judgement that refuses nothing more, and what the rounds before it say of the clients they refused.
    ``offered`` are not refused for what their own calls prove.
    """
    left: dict[ClientSpec, str] = {}
    as_given: dict[ClientSpec, tuple[str, _Tally, _Tally]] = {}
    unproven: dict[ClientSpec, _Tally] = {}
    callers: dict[ClientSpec, list[str]] = {}
    while clients := [client for client in proposal.found if client.spec is not None and client.spec not in left]:
        judged = _judge(survey, frontend, model, toolchain, clients, proposal, callers, offered)
        if isinstance(judged, str):
            return judged
        as_given.update(judged.as_given)
        unproven.update(judged.unproven)
        if judged.most_elsewhere:
            return _Settled(judged, left | judged.refused, as_given, unproven)
        if not judged.refused:
            return _Settled(judged, left, as_given, unproven)
        left.update(judged.refused)
    return _Settled(None, left, as_given, unproven)


@dataclass(frozen=True)
class _Settled:
    judged: _Judged | None  # None where no client is left
    left: dict[ClientSpec, str]  # why each other client was refused
    as_given: dict[ClientSpec, tuple[str, _Tally, _Tally]]
    unproven: dict[ClientSpec, _Tally]

    @property
    def written(self) -> list[ClientSpec]:
        return self.judged.kept if self.judged is not None and not self.judged.most_elsewhere else []

    @property
    def hidden(self) -> list[ClientSpec]:
        return self.judged.hidden if self.judged is not None else []


def _with_helpers(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    proposal: _Proposal,
    settled: _Settled,
) -> _Settled | None:
    """``proposal`` judged with each function that takes its URL inside an object kept where its calls do not prove it
    but read some call to a route and none to nothing, so that what it calls through is judged as once it is pasted.
    None where there is no such function.
    """
    helpers = frozenset(
        spec
        for spec, tally in settled.unproven.items()
        if not spec.base_path and not tally.wrong and (tally.exact or tally.possible)
    )
    if not helpers:
        return None
    again = _settled(survey, frontend, model, toolchain, proposal, helpers)
    return None if isinstance(again, str) else again


@dataclass(frozen=True)
class _Offer:
    """The entries to paste, and what goes with them."""

    blocks: tuple[Item, ...] = ()
    lines: tuple[str, ...] = ()
    notes: tuple[Item, ...] = ()


@dataclass(frozen=True)
class _Stripped:
    """What is offered where a proxy removes a path: the reading with the paths removed, and each client that adds one,
    by name, with that ``base_path`` and its calls read with and without it.
    """

    proposal: _Proposal
    settled: _Settled
    entries: list[ClientSpec]
    clients: list[tuple[str, str, _Tally, _Tally]]


def _stripped(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    proposal: _Proposal,
    first: _Settled,
) -> tuple[_Stripped | None, tuple[str, ...]]:
    """Every client judged again with the paths the routes speak against removed, so that the entries offered are ones
    that would be written, and pasting them takes nothing from those written; else why one is not offered.
    """
    bases = frozenset(cast("str", spec.base_path) for spec in first.as_given)
    bare = {
        client.spec: replace(client.spec, base_path="")
        for client in proposal.found
        if client.spec is not None and client.spec.base_path in bases
    }
    removed = replace(
        proposal,
        found=[
            replace(client, spec=bare.get(client.spec, client.spec)) if client.spec else client
            for client in proposal.found
        ],
        wrappers={bare.get(spec, spec): wrapper for spec, wrapper in proposal.wrappers.items()},
        proposing={bare.get(spec, spec): name for spec, name in proposal.proposing.items()},
        read={bare.get(spec, spec): server for spec, server in proposal.read.items()},
    )
    said = f"With {_names(sorted(bases))} removed,"
    settled = _settled(survey, frontend, model, toolchain, removed)
    if isinstance(settled, str):
        return None, (f"{said} {settled}",)
    settled = _with_helpers(survey, frontend, model, toolchain, removed, settled) or settled
    kept = settled.written
    written = [bare.get(spec, spec) for spec in first.written]
    lines = tuple(
        f"{said} init would still leave out {settled.left[bare[spec]]}"
        for spec in first.as_given
        if bare[spec] in settled.left
    )
    if settled.judged is None or not set(written) <= set(kept):
        return None, lines
    entries = [spec for spec in kept if spec not in written]
    clients = [
        (what, cast("str", spec.base_path), given, settled.judged.tallies[bare[spec]])
        for spec, (what, given, _without) in first.as_given.items()
        if bare[spec] in entries
    ]
    if not clients:
        return None, lines
    return _Stripped(removed, settled, entries, clients), lines


def _offer(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    proposal: _Proposal,
    first: _Settled,
) -> _Offer:
    """What to paste for the clients refused for the path they add, and for each function that takes its URL inside
    an object and whose calls read right without proving it.
    """
    stripped, lines = None, ()
    if first.as_given:
        stripped, lines = _stripped(survey, frontend, model, toolchain, proposal, first)
    if stripped:
        reading, settled, entries = stripped.proposal, stripped.settled, stripped.entries
    else:
        reading = proposal
        again = _with_helpers(survey, frontend, model, toolchain, proposal, first)
        settled = again or first
        entries = [spec for spec in again.written if spec not in first.written] if again else []
    if not entries:
        return _Offer(lines=lines)
    reached = settled.judged.reached if settled.judged is not None else []
    notes = (*_server_notes(reading, entries, set()), *_address_notes(reading.read, reached))
    # Where clients are written, the config already lists what is unread.
    unread: tuple[UnreadClient, ...] = ()
    if not first.written:
        found = _placed_fetch(survey, frontend, reading.found, toolchain)
        unwritten = [spec for spec in (*settled.left, *settled.hidden) if spec not in entries]
        unread = _unread_clients(found, unwritten, reading.by_hand)
    block = _pasted_offer(
        stripped.clients if stripped else (),
        [(spec, reading.wrappers[spec]) for spec in entries if spec.kind == "options"],
        entries,
        unread,
        beside_written=bool(first.written),
    )
    return _Offer((block,), lines, notes)


def _file(where: str) -> str:
    return re.sub(r":\d+$", "", where)


def _clients_row(
    survey: Survey, frontend: FrontendConfig, backend: BackendConfig, toolchain: ts_bridge.Toolchain
) -> Row[tuple[ClientSpec, ...]]:
    """Every client init proves, with each other one named in ``[[frontend.unread]]`` and under the row."""
    from stack_intel.repo_shape import Absent, Row

    found = _found_clients(survey, frontend)
    if not found:
        return Row(CLIENTS_LABEL, Absent(), _place_clients, lines=("no fetch, axios or other HTTP client call found",))
    none_written = partial(_none_written, survey, frontend, toolchain)
    unexpressed = (
        "the frontend uses no client a config can express",
        f"Add every client by hand. See {docs_url('configuration.md#frontendclients')}",
    )
    if all(client.spec is None for client in found):
        return none_written(found, *unexpressed)
    if not toolchain.available:
        problem = ts_bridge.incomplete_toolchain_problem(toolchain)
        return none_written(found, f"no JavaScript runtime and TypeScript to confirm the calls: {problem.message}")
    model = _confirming_model(survey, backend)
    if isinstance(model, tuple):
        return none_written(found, *model)
    proposal = _propose(survey, frontend, toolchain, found)
    if isinstance(proposal, str):
        return none_written(found, proposal)
    # Reading the servers may leave no client at all, unlike a replaced `fetch`, which is a reason of its own.
    if not proposal.refused and all(client.spec is None for client in proposal.found):
        return none_written(proposal.found, *unexpressed)
    settled = _settled(survey, frontend, model, toolchain, proposal)
    if isinstance(settled, str):
        return none_written(proposal.found, settled)
    judged, left = settled.judged, settled.left
    refusals = list(dict.fromkeys(left.values()))
    offer = _offer(survey, frontend, model, toolchain, proposal, settled)
    if judged is not None and settled.written:
        return _written_row(survey, frontend, toolchain, proposal, judged, left, offer)
    if judged is not None and judged.most_elsewhere:
        reason = _MOST_ELSEWHERE
    elif proposal.replaced:
        reason = _REPLACED
    elif proposal.by_hand:
        reason = _refusal_reason(proposal.by_hand)
    elif refusals:
        reason, *refusals = refusals
    else:
        possible = judged is not None and any(tally.possible for tally in judged.tallies.values())
        reason = f"no client's calls match a backend route{' for certain' if possible else ''}"
    dropped = judged.dropped if judged is not None else []
    blocks = proposal.blocks()
    see = (f"See {docs_url('configuration.md#frontendclients')}",) if proposal.refused and not blocks else ()
    more = (*refusals, *offer.lines, *dropped, *map(_refused_line, proposal.refused), *see)
    if blocks:
        unwritten = (*left, *((*judged.hidden, *judged.kept) if judged is not None else ()))
        by_hand = [refused for refused in proposal.by_hand if refused.entry is None]
        placed = _placed_fetch(survey, frontend, proposal.found, toolchain)
        blocks = proposal.blocks(_unread_clients(placed, unwritten, by_hand))
    blocks = (*blocks, *offer.blocks)
    return replace(none_written(proposal.found, reason, *more, line=_Client.text, blocks=blocks), notes=offer.notes)


def _server_notes(proposal: _Proposal, kept: Sequence[ClientSpec], reported: set[tuple[str, int]]) -> Iterator[Item]:
    """Each request behind a server address that a written client makes, or that the route analysis names, being one
    of ``reported`` and sent by a written client.
    """
    within = _within(proposal.wrappers, kept)
    names = {proposal.proposing[spec] for spec in kept if spec in proposal.proposing}
    for (module, at), spec in _behind(proposal.wrappers).items():
        wrapper = proposal.wrappers[spec]
        said_by_routes = (module, at) in reported and wrapper.via[-1] in names
        if not (said_by_routes or spec in within):
            continue
        env = wrapper.server_env
        said = (
            f"{module}:{at} requests behind a server address{f' read from {env}' if env else ''}, which may name "
            "another service."
        )
        if said_by_routes:
            said += (
                " The route analysis does not read past it: route answers name the line and give their counts as "
                "lower bounds."
            )
        yield Item(said)


def _written_row(
    survey: Survey,
    frontend: FrontendConfig,
    toolchain: ts_bridge.Toolchain,
    proposal: _Proposal,
    judged: _Judged,
    left: Mapping[ClientSpec, str],
    offer: _Offer,
) -> Row[tuple[ClientSpec, ...]]:
    from stack_intel.repo_shape import Proven, Row

    found = _placed_fetch(survey, frontend, proposal.found, toolchain)
    unread = _unread_clients(found, (*left, *judged.hidden), proposal.by_hand)
    lines = [client.text() for client in found if client.spec is None and not client.outside and client.where]
    lines += [*dict.fromkeys(left.values()), *offer.lines, *judged.dropped, *map(_refused_line, proposal.refused)]
    if any(client.outside for client in found):
        sites = unread_sites(survey, frontend)
        more = f" and {len(sites) - _NAMED} more" if len(sites) > _NAMED else ""
        lines.insert(
            0,
            f"The route analysis does not read {', '.join(sites[:_NAMED])}{more}, outside the frontend root: "
            "route answers name them as possible callers",
        )
    # What the route tools report is what they read with the written clients.
    scan = judged.scan
    if len(judged.kept) < len(judged.tallies):
        rescan = _scan(survey, frontend, judged.kept, toolchain)
        scan = scan if isinstance(rescan, str) else rescan
    # A wrapper's own request behind the server's address is one the scan reports but does not miss a call by: the
    # URLs are read where the wrapper is called.
    behind = _behind(proposal.wrappers)
    own = {
        (p.file, p.line)
        for p in scan.problems
        if p.kind == "unresolved_frontend_path" and p.file and p.line and (p.file, p.line) in behind
    }
    if diagnostics := [p for p in scan.problems if p.category is not None and (p.file, p.line) not in own]:
        lines.append(
            f"the route analysis cannot read all of the frontend ({len(diagnostics)} diagnostic"
            f"{'' if len(diagnostics) == 1 else 's'}, first: {diagnostics[0].message}), which the route tools report"
        )
    if unread:
        lines.append(
            "The route tools read no call of what is not written, so they say which routes it may call, and "
            "route-check does not check its calls; [[frontend.unread]] in the config lists it."
        )
    patched = tuple(
        Item(f"{file}:{line} replaces `fetch` and may change what is sent; calls are read as their callers write them.")
        for file, line in proposal.unproven_patches
    )
    said = (*patched, *_server_notes(proposal, judged.kept, own), *_address_notes(proposal.read, judged.reached))
    notes = tuple(dict.fromkeys((*said, *offer.notes)))
    place = partial(_place_clients, unread=unread)
    shown = tuple(_proven_line(spec, judged, proposal.wrappers.get(spec)) for spec in judged.kept)
    return Row(
        CLIENTS_LABEL,
        Proven(tuple(judged.kept)),
        place,
        shown,
        notes=notes,
        lines=tuple(lines),
        blocks=(*proposal.blocks(), *offer.blocks),
    )


def _proven_line(spec: ClientSpec, judged: _Judged, wrapper: route_map.Wrapper | None) -> str:
    name = f"{spec.label}{_place(spec, wrapper)}"
    if spec in judged.linked:
        return f"{name}: no calls of its own; the clients that wrap it make them"
    tally = judged.tallies[spec]
    rest = [
        f"{count} {words}"
        for count, words in (
            (tally.assets, "fetch a public file"),
            (tally.possible, "possibly match"),
            (tally.unconfirmed, "have no route the analysis can confirm"),
        )
        if count
    ]
    tail = "".join(f", {part}" for part in rest)
    return f"{name}: {_calls(tally.calls)}, {tally.exact} match a route{tail}"


def unread_sites(survey: Survey, frontend: FrontendConfig) -> list[str]:
    """Every script, template and component outside the frontend root that is no build output of it."""
    frontend = replace(frontend, root=posixpath.normpath(frontend.root))
    root = "" if frontend.root == "." else frontend.root
    outside = [
        rel
        for rel in sorted(survey.files.files)
        if rel.endswith(SCRIPT_SUFFIXES) and not code_paths.is_test_path(rel) and not _under(rel, root)
    ]
    built = _build_output(survey, frontend) if outside else None
    return [
        where
        for rel in outside
        if (built is None or not _under(rel, built)) and (where := _unread_site(survey, rel)) is not None
    ]


def _unread_site(survey: Survey, rel: str) -> str | None:
    if rel.endswith((*_COMPONENT_SUFFIXES, *_TYPESCRIPT)):
        aside = _auxiliary(survey, _served_dir(rel)) is not None or _TOOL_FILE.search(rel)
        if aside or _asks_only_github(survey, rel):
            return None
        try:
            text = read_regular_file(survey.root / rel, survey.root).decode("utf-8", errors="replace")
        except OSError:
            return None
        return f"{rel}:{_line(text, found.start())}" if (found := _REQUESTS.search(text)) else None
    client = _outside_script(survey, rel)
    return client.where if client is not None else None


def _served_dir(rel: str) -> str:
    """The directory of ``rel``, less any ``scripts`` or ``tools`` folder below one an app serves from: a
    page's ``static/scripts`` is no tooling.
    """
    parts = _dir(rel).split("/")
    served = next((at for at, part in enumerate(parts) if part.lower() in _SERVED_DIRS), None)
    if served is None:
        return _dir(rel)
    return "/".join((*parts[: served + 1], *(p for p in parts[served + 1 :] if p.lower() not in _TOOL_DIRS)))


def name_unread(result: dict[str, Any], repo_root: Path, config: Config, files: RepoFiles) -> dict[str, Any]:
    """``result`` with a limitation naming the files outside the frontend root that may call the backend, and one
    naming the clients ``[[frontend.unread]]`` lists.
    """
    from stack_intel.repo_shape import Survey

    frontend = config.require_frontend()
    sites = unread_sites(Survey(repo_root, files, (), None), frontend)
    found = []
    for kind, where, named in (
        ("unread_caller", "outside the frontend root", sites),
        ("unread_client", "as [[frontend.unread]] lists", [f"{u.client} in {u.file}" for u in frontend.unread]),
    ):
        if named:
            more = f" and {len(named) - _NAMED} more" if len(named) > _NAMED else ""
            message = f"not read, {where}, and may call the backend: {', '.join(named[:_NAMED])}{more}"
            found.append(problems.limitation(kind, stage=route_strings.STAGE, file=None, line=None, message=message))
    if not found:
        return result
    return {**result, "analysis_limitations": [*result["analysis_limitations"], *(p.as_limitation() for p in found)]}


def detect_frontend(survey: Survey) -> Iterable[Row[Any]]:
    """``[frontend]``, with what its TypeScript reading needs that is missing."""
    row, detected = _frontend_finding(survey)
    if detected is None:
        yield row
        return
    existing = survey.existing
    frontend = existing.frontend if existing is not None and existing.frontend is not None else detected
    toolchain = provision.find_toolchain(survey.root, frontend_root=frontend.root)
    notes = row.notes
    if not toolchain.available:
        problem = ts_bridge.incomplete_toolchain_problem(toolchain)
        notes = (*notes, Item(f"No JavaScript runtime and TypeScript yet: {problem.message}"))
    components = Counter[str]()
    for counts in _component_counts(survey, [frontend.root if frontend.root != "." else ""]).values():
        components.update(counts)
    yield replace(row, detail=_detail(detected, toolchain, components), notes=notes)


def detect_clients(survey: Survey) -> Iterable[Row[Any]]:
    """The ``[[frontend.clients]]`` whose calls match the backend's routes: against the existing config's
    ``[backend]`` and ``[frontend]`` where it has them, else the ones proven before (a pick at a question
    included). An existing ``[frontend]`` that has clients gets none.
    """
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    existing = survey.existing
    frontend = existing.frontend if existing is not None else None
    if frontend is None:
        row = next((r for r in survey.rows if r.label == LABEL), None)
        frontend = row.finding.value if row is not None and isinstance(row.finding, Proven) else None
    if frontend is None or frontend.clients:
        return
    if existing is not None and existing.backend is not None:
        yield _clients_row(
            survey, frontend, existing.backend, provision.find_toolchain(survey.root, frontend_root=frontend.root)
        )
        return
    backend = next((r for r in survey.rows if r.label == "backend"), None)
    if backend is None or isinstance(backend.finding, Absent):
        return
    if isinstance(backend.finding, Proven):
        yield _clients_row(
            survey, frontend, backend.finding.value, provision.find_toolchain(survey.root, frontend_root=frontend.root)
        )
        return
    found = _found_clients(survey, frontend)
    if found:
        reason = NEEDS_BACKEND
        toolchain = provision.find_toolchain(survey.root, frontend_root=frontend.root)
        lines = tuple(
            client.unmatched() for client in _placed_fetch(survey, frontend, found, toolchain) if client.where
        )
        yield Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, lines=lines)


__all__ = ["CLIENTS_LABEL", "LABEL", "describe", "describe_clients", "detect_clients", "detect_frontend"]
