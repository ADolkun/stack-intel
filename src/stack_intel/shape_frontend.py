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
the path. Each is proposed as a ``call`` client when it has calls of its own (the outermost wrapper of a chain); a
function that passes a parameter on in a form no config expresses leaves every client out. An instance or a wrapper
that may send to another service than the backend is left out. Any request a config cannot express (another library
or browser API, an instance whose ``baseURL`` is computed or set elsewhere, a generated client, Svelte, Vue or
Astro components the route analysis does not read) leaves every client out, since a partial list would show the
routes the missing client reaches as unreached. The rest go through the route analysis against the backend model,
which must read every call. Counting calls in tracked files only, a client is written when one matches a route
exactly (not only a catch-all or path parameters), at least 90% do, and each of the rest fetches a file under
``public_dir``, possibly matches, or has no route that the route tools keep unconfirmed because of a gap in the
backend analysis. A global ``fetch`` or bare ``axios`` whose calls match nothing is dropped; any other leaves every
client out. So does an instance or a wrapper whose calls match as well without its ``base_path`` (a proxy that
strips it); for one added only to a URL that lacks it, a single call that matches only as given is enough. The
entry with ``base_path = ""`` is then printed to paste, not written: only the proxy's own config shows that it
strips.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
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


def _place_clients(config: Config, clients: tuple[ClientSpec, ...]) -> Config:
    assert config.frontend is not None
    return replace(config, frontend=replace(config.frontend, clients=clients))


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


def _stripped_offer(clients: Sequence[tuple[str, str, _Tally, _Tally]], entries: Sequence[ClientSpec]) -> Item:
    """``entries`` to paste where a proxy removes a path before the backend. ``clients``: each that adds it, by name,
    with that ``base_path`` and its calls read with and without it. The calls alone do not show a proxy, so ``init``
    writes nothing.
    """
    bases = _names(sorted({base for _name, base, _given, _bare in clients}))
    calls = sum(bare.calls for *_, bare in clients)
    with_base = sum(given.exact for _name, _base, given, _bare in clients)
    without = sum(bare.exact for *_, bare in clients)
    return Item(
        f"{_names(name for name, *_ in clients)}: without {bases}, {without} of {calls} calls match a route, against "
        f"{with_base} with it. init writes nothing, since only a proxy that removes {bases} before the backend makes "
        f"that right: where one does, add this to {CONFIG_REL}:",
        block=tuple(config_text.render_clients(entries).splitlines()),
    )


def _refused_row(
    survey: Survey,
    frontend: FrontendConfig,
    model: BackendModel | CapturedApp,
    toolchain: ts_bridge.Toolchain,
    found: Sequence[_Client],
    scan: route_map.FrontendScan,
    read: Mapping[ClientSpec, route_map.InstanceServer],
) -> Row[tuple[ClientSpec, ...]] | str:
    """``_refusal_row`` with each client's own calls counted beside the wrappers init proved, and without the
    wrappers that may reach another service or whose calls match only without the ``base_path`` they add; or why the
    calls could not be read.
    """
    # A client that goes through a replaced `fetch` would be read wrong, so none is offered beside one.
    proved = [] if any(r.replaced for r in scan.refused_wrappers) else list(scan.wrappers)
    specs = [client.spec for client in found if client.spec is not None]
    every = [*specs, *map(_wrapper_spec, proved)]
    counted = _scan(survey, frontend, every, toolchain) if proved else scan
    if isinstance(counted, str):
        return counted
    tallies = _tallies(survey, frontend, model, counted)
    without = _without_bases(survey, frontend, every, model, toolchain) if proved else {}
    if isinstance(without, str):
        return without
    labelled = list(zip(proved, counted.client_names[len(specs) :], strict=True))
    offered = {_wrapper_spec(wrapper): wrapper for wrapper in proved}
    exact = dict(zip(every, (tallies.get(label, _Tally()).exact for label in counted.client_names), strict=True))
    others = _other_servers(
        {spec for spec, label in zip(every, counted.client_names, strict=True) if label in tallies},
        {spec for spec in every if exact[spec]},
        offered,
        read,
        dict(zip(specs, scan.client_names, strict=True)),
    )
    stripped = {
        wrapper.base_path
        for wrapper, label in labelled
        if wrapper.base_path
        and _matches_as_given(
            tallies.get(label, _Tally()), without.get(label, _Tally()), where_missing=wrapper.where_missing
        )
    }
    notes = [
        f"{label} left out: {others[spec]}"
        for spec, label in zip(every, counted.client_names, strict=True)
        if spec in others
    ]
    # With it, a wrapper it goes through, which has no calls of its own to be judged by.
    gone = {(w.server_env, w.server_origin) for spec, w in offered.items() if spec in others and w.server_env}
    offers: list[Item] = []
    for base in sorted(stripped):
        here = [
            (w, label, tallies.get(label, _Tally()), without.get(label, _Tally()))
            for w, label in labelled
            if w.base_path == base and _wrapper_spec(w) not in others and (w.server_env, w.server_origin) not in gone
        ]
        if not here:
            continue
        names = _names(label for _w, label, *_ in here)
        if any(given.proven - bare.proven for _w, _label, given, bare in here):
            notes.append(
                f"{names}: adds {base}, and some calls match routes only without it, others only with it, so no one "
                "entry is right for all of them"
            )
            continue
        # Written `""`, a call that already carries the path keeps it, where the proxy would remove it.
        if any(w.where_missing and bare.wrong for w, _label, _given, bare in here):
            notes.append(
                f"{names}: adds {base} only to a URL that lacks it, and some calls match no route without it, so no "
                "entry is offered"
            )
            continue
        offers.append(
            _stripped_offer(
                [(label, base, given, bare) for _w, label, given, bare in here],
                [replace(_wrapper_spec(w), base_path="") for w, *_ in here],
            )
        )
    row = _refusal_row(
        found,
        scan,
        {
            name: tallies.get(label, _Tally())
            for name, label in zip(scan.client_names, counted.client_names[: len(specs)], strict=True)
        },
        [
            spec
            for spec, w in offered.items()
            if spec not in others and w.base_path not in stripped and (w.server_env, w.server_origin) not in gone
        ],
        notes,
    )
    return replace(row, blocks=(*row.blocks, *offers))


def _refusal_row(
    found: Sequence[_Client],
    scan: route_map.FrontendScan,
    tallies: dict[str, _Tally],
    proved: list[ClientSpec],
    notes: Sequence[str],
) -> Row[tuple[ClientSpec, ...]]:
    """The row for a frontend where a function passes its parameter on to a client init does not prove, or replaces
    ``fetch``: why every client is left out, each client and refusal it found, and the TOML to start the list a person
    writes by hand, the clients init proved and an entry for each refused method that only lacks its ``base_path``.
    """
    from stack_intel.repo_shape import LeftOut, Row

    refused = scan.refused_wrappers
    replaced = any(r.replaced for r in refused)
    entries: list[route_map.RefusedWrapper] = [] if replaced else [r for r in refused if r.entry is not None]
    ending = "complete the list below" if proved or entries else "write the list by hand"
    reasons = []
    if others := [r for r in refused if not r.replaced]:
        if all(r.hand for r in others):
            reason = "init cannot prove every client, and a partial list would leave their callers' routes unreached"
            reasons.append(reason if replaced else f"{reason}; {ending}")
        else:
            reasons.append(
                "a function passes its parameter to a client in a way no client config expresses, so any list leaves "
                "its callers' routes unreached"
            )
    if replaced:
        reasons.append(
            "a replacement of the global `fetch` does not send what its callers give it, so their calls would be "
            "read wrong"
        )
    reason = "; and ".join(reasons)
    specs = [client.spec for client in found if client.spec is not None]
    labels = dict(zip(specs, scan.client_names, strict=True))
    lines = []
    for client in (c for c in found if c.where):
        calls = tallies.get(labels[client.spec] if client.spec is not None else "", _Tally()).calls
        note = f"{_calls(calls)} of its own{'' if replaced else '; add it too'}" if calls else "no calls of its own"
        lines.append(f"{client.text()}{'; ' if client.why else ', '}{note}")
    lines += (
        f"Found {r.name} in {r.file}:{r.line}, {r.why}"
        f"{', which a hand-written entry can name' if r.hand and r.entry is None else ''}"
        for r in refused
    )
    lines += notes
    see = f"See {docs_url('configuration.md#frontendclients')}"
    if not proved and not entries:
        return Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, lines=(*lines, see))
    toml = config_text.render_clients(proved).splitlines() if proved else []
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
        toml += (
            ["", *config_text.render_clients([spec]).splitlines()]
            if toml
            else config_text.render_clients([spec]).splitlines()
        )
        toml.append(f"base_path = <the prefix {r.entry.field} holds>")
    proved_names = _names(client_labels(proved)) if proved else ""
    entry_names = _names(r.name for r in entries) if entries else ""
    if proved and entries:
        text = f"Add these clients; init proved {proved_names}, and {entry_names} needs its base_path:"
    elif proved:
        text = f"Add {proved_names}, which init proved:"
    else:
        text = f"Add {entry_names} once its base_path is filled in:"
    by_hand = ", ".join(dict.fromkeys(r.name for r in refused if r.hand and r.entry is None))
    beside = "beside them" if len(proved) + len(entries) > 1 else "beside it"
    after = f"{f'Add {by_hand} by hand {beside}. ' if by_hand else ''}{see}"
    return Row(
        CLIENTS_LABEL,
        LeftOut(reason),
        _place_clients,
        lines=tuple(lines),
        blocks=(Item(text, block=tuple(toml), after=after),),
    )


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


def _clients_row(
    survey: Survey,
    frontend: FrontendConfig,
    backend: BackendConfig,
    toolchain: ts_bridge.Toolchain,
    found: list[_Client],
    unprefixed: frozenset[str] = frozenset(),
) -> Row[tuple[ClientSpec, ...]]:
    """The clients row for ``found``. ``unprefixed``: base paths read as removed before the backend."""
    from stack_intel.repo_shape import Absent, LeftOut, Proven, Row

    given_found = found
    line = _Client.unmatched

    def placed() -> list[_Client]:
        return [client for client in _placed_fetch(survey, frontend, found, toolchain) if client.where]

    def left_out(reason: str, *more: str) -> Row[tuple[ClientSpec, ...]]:
        return Row(CLIENTS_LABEL, LeftOut(reason), _place_clients, lines=(*map(line, placed()), *more))

    def unexpressed() -> Row[tuple[ClientSpec, ...]]:
        return left_out(
            "the frontend uses a client no config can express, so a partial list would show its routes as unreached",
            f"Add every client by hand. See {docs_url('configuration.md#frontendclients')}",
        )

    if not found:
        return Row(CLIENTS_LABEL, Absent(), _place_clients, lines=("no fetch, axios or other HTTP client call found",))
    if any(client.spec is None for client in found):
        return unexpressed()
    specs = [client.spec for client in found if client.spec is not None]
    if not toolchain.available:
        problem = ts_bridge.incomplete_toolchain_problem(toolchain)
        return left_out(f"no JavaScript runtime and TypeScript to confirm the calls: {problem.message}")
    display = survey.existing.display if survey.existing is not None else CONFIG_REL
    try:
        model = route_map.build_backend_model(survey.root, backend)
    except (RepoFilesError, OSError) as exc:
        if backend.source == "capture":
            return left_out(f"the captured route table could not be loaded ({type(exc).__name__}: {exc})")
        return left_out(
            f'[backend] app = "{backend.app}" in {display} did not build ({type(exc).__name__}: {exc})',
            "stack-intel dump routes prints the full error.",
        )
    if isinstance(model, BackendModel):
        # shape_backend proves a backend it detects this way; a hand-written [backend] has had no such proof.
        if (problem := app_problem(model, backend.app)) is not None:
            return left_out(f'[backend] app = "{backend.app}" in {display}: {problem.message}')
    else:
        capture_file = backend.capture.file if backend.capture is not None else ""
        # The docs check treats a capture file git does not track as no table (CI's checkout has none).
        if capture_file and capture_file not in survey.files.tracked and (survey.root / capture_file).is_file():
            model = app_routes.stale(backend, *app_routes.untracked_reason(capture_file, survey.files.files))
        if model.stale is not None:
            return left_out(f"the captured route table cannot prove the clients: {model.stale}")
    scan = _scan(survey, frontend, specs, toolchain, propose_wrappers=True)
    if isinstance(scan, str):
        return left_out(scan)
    read: dict[ClientSpec, route_map.InstanceServer] = {}
    if any(client.pending for client in found):
        found, read = _read_servers(found, specs, scan.instance_servers)
        if any(client.spec is None for client in found):
            return unexpressed()
        specs = [client.spec for client in found if client.spec is not None]
        # A wrapper takes the path of the instance it goes through.
        if any(server.path for server in read.values()):
            scan = _scan(survey, frontend, specs, toolchain, propose_wrappers=True)
            if isinstance(scan, str):
                return left_out(scan)
    # What a wrapper's `via` names them by.
    proposing = dict(zip(specs, scan.client_names, strict=True))
    if scan.refused_wrappers:
        # Unfiltered: the row pairs every client with its name in the scan.
        placed_found = _placed_fetch(survey, frontend, found, toolchain)
        refused = _refused_row(survey, frontend, model, toolchain, placed_found, scan, read)
        return left_out(refused) if isinstance(refused, str) else refused
    patched = tuple(
        Item(f"{file}:{line} replaces `fetch` and may change what is sent; calls are read as their callers write them.")
        for file, line in scan.unproven_patches
    )
    proposed = [_wrapper_client(wrapper) for wrapper in scan.wrappers]
    wrappers = {_wrapper_spec(wrapper): wrapper for wrapper in scan.wrappers}
    if unprefixed:
        bare: dict[ClientSpec | None, ClientSpec] = {
            client.spec: replace(client.spec, base_path="")
            for client in (*found, *proposed)
            if client.spec is not None and client.spec.base_path in unprefixed
        }
        found = [replace(client, spec=bare.get(client.spec, client.spec)) for client in found]
        proposed = [replace(client, spec=bare.get(client.spec, client.spec)) for client in proposed]
        wrappers = {bare.get(spec, spec): wrapper for spec, wrapper in wrappers.items()}
        proposing = {bare.get(spec, spec): name for spec, name in proposing.items()}
        read = {bare.get(spec, spec): server for spec, server in read.items()}
    if wrappers or unprefixed:
        found = [*found, *proposed]
        specs = [client.spec for client in found if client.spec is not None]
        scan = _scan(survey, frontend, specs, toolchain)
        if isinstance(scan, str):
            return left_out(scan)
    labels = scan.client_names
    if len(set(labels)) < len(labels):
        return left_out("two clients share a name, so their calls cannot be told apart")
    # A wrapper's own request behind the server's address is one the scan reports but does not miss a call by: the
    # URLs are read where the wrapper is called.
    behind = {(wrapper.module, line): spec for spec, wrapper in wrappers.items() for line in wrapper.based_lines}
    diagnostics = [p for p in scan.problems if p.category is not None]
    own = [p for p in diagnostics if p.kind == "unresolved_frontend_path" and (p.file, p.line) in behind]
    if unread := [p for p in diagnostics if p not in own]:
        first = unread[0]
        return left_out(
            f"the route analysis cannot read all of the frontend ({len(unread)} diagnostic"
            f"{'' if len(unread) == 1 else 's'}, first: {first.message}), so the routes the calls it misses reach "
            "would show as unreached"
        )
    tallies = _tallies(survey, frontend, model, scan)
    line = _Client.text
    stripped = _without_bases(survey, frontend, specs, model, toolchain)
    if isinstance(stripped, str):
        return left_out(stripped)
    by_spec = dict(zip(specs, labels, strict=True))
    others = _other_servers(
        {spec for spec, label in by_spec.items() if label in tallies},
        {spec for spec, label in by_spec.items() if tallies.get(label, _Tally()).exact},
        wrappers,
        read,
        proposing,
    )
    # Those whose calls speak against the path they add.
    as_given = {
        spec
        for spec, label in by_spec.items()
        if spec.base_path
        and spec not in others
        and _matches_as_given(
            tallies.get(label, _Tally()),
            stripped.get(label, _Tally()),
            where_missing=spec in wrappers and wrappers[spec].where_missing,
        )
    }
    kept: list[ClientSpec] = []
    dropped: list[str] = []
    # A wrapper with no call of its own is kept only under a kept wrapper and beside the client it passes the URL to,
    # so that client's call inside it reads as the wrapper's own request rather than a URL the analysis cannot read.
    links: list[tuple[str, ClientSpec, route_map.Wrapper]] = []
    for client, spec, label in zip(found, specs, labels, strict=True):
        tally = tallies.get(label, _Tally())
        wrapper = wrappers.get(spec)
        # Where two clients share a name, what was found does not tell them apart and the label does.
        what = client.what if label == spec.label else label
        if spec in others:
            dropped.append(f"{what} left out: {others[spec]}")
            continue
        if wrapper is not None and not tally.calls:
            links.append((what, spec, wrapper))
            continue
        if spec in as_given:
            reason = (
                f"{what}: without its base_path {spec.base_path}, {stripped[label].exact} of its calls match a route, "
                f"against {tally.exact} with it, which is right only where a proxy removes {spec.base_path}"
            )
            # One removal: a second path that speaks against itself only then could bring the first back.
            if unprefixed:
                return left_out(reason)
            bases = frozenset(cast("str", other.base_path) for other in as_given)
            # What would be written there, judged as any list is, so that pasting it leaves no client out.
            removed = _clients_row(survey, frontend, backend, toolchain, given_found, unprefixed=bases)
            if not isinstance(removed.finding, Proven):
                why = cast("LeftOut[ClientSpec]", removed.finding).reason
                return left_out(
                    reason, f"With {_names(sorted(bases))} removed, init would still write no client: {why}"
                )
            offer = _stripped_offer(
                [
                    (name, cast("str", other.base_path), tallies.get(name, _Tally()), stripped.get(name, _Tally()))
                    for other, name in by_spec.items()
                    if other in as_given
                ],
                removed.finding.value,
            )
            row = left_out(reason, *removed.lines)
            return replace(row, blocks=(offer,), notes=removed.notes)
        if not tally.calls:
            # A wrapper's own request is not counted, so a client may have calls only inside wrappers.
            over = [
                name
                for other, name in zip(specs, labels, strict=True)
                if (outer := wrappers.get(other)) and outer.via[-1] == proposing.get(spec)
            ]
            dropped.append(
                f"{what}: called through {_names(over)}"
                if over
                else f"{what}: init counted no call of it in tracked non-test files, so does not propose it"
            )
        elif not tally.exact:
            unmatched = f"none of its {_calls(tally.calls)} matches a route"
            if reached := _reached(tally):
                unmatched += f" for certain ({reached})"
            if spec.module is not None or spec.base_path:
                own = "a wrapper" if wrapper is not None else "an instance"
                return left_out(
                    f"{what}: {unmatched}, and {own} with calls is the repository's own API client; "
                    "dropping it would show the routes it reaches as unreached",
                    *dropped,
                )
            # A catch-all that serves the single-page app takes a rewritten path too.
            dropped.append(f"{what} dropped: {unmatched}" + ("" if tally.possible else f"; {_PROXY_NOTE}"))
        elif tally.wrong:
            return left_out(
                f"{what}: {tally.wrong} of its {_calls(tally.calls)} would be reported as calls to nothing "
                "or matched only through a catch-all or path parameters; dropping it would show the routes its "
                "other calls reach as unreached",
                *dropped,
            )
        elif tally.exact < _EXACT_SHARE * (api := tally.calls - tally.assets):
            return left_out(
                f"{what}: only {tally.exact} of its {api} API call{'' if api == 1 else 's'} match a route "
                f"exactly, under the {_EXACT_SHARE:.0%} init requires",
                *dropped,
            )
        else:
            kept.append(spec)
    elsewhere = sum(tallies.get(by_spec[spec], _Tally()).exact for spec in others)
    if elsewhere > sum(tallies[by_spec[spec]].exact for spec in kept):
        return left_out(
            "most of the calls that match routes go through a client that may reach another service, so init cannot "
            "tell which server is this backend",
            *dropped,
        )
    kept_names = {proposing[spec] for spec in kept if spec in proposing}
    # By module and name: two files may name their wrappers alike.
    through = {inner for spec in kept if spec in wrappers for inner in wrappers[spec].inners}
    linked = [spec for _what, spec, wrapper in links if wrapper.via[-1] in kept_names and wrapper.key in through]
    dropped.extend(
        f"{what}: init counted no call of it in tracked non-test files, so does not propose it"
        for what, spec, wrapper in links
        if spec not in linked and wrapper.endpoint_calls
    )
    kept = [spec for spec in specs if spec in kept or spec in linked]
    under = {wrappers[spec].via[-1] for spec in kept if spec in wrappers}
    reached = [spec for spec in specs if spec in kept or proposing.get(spec) in under]
    if not kept:
        certain = " for certain" if any(tally.possible for tally in tallies.values()) else ""
        return left_out(f"no client's calls match a backend route{certain}", *dropped)
    shown = []
    for spec in kept:
        name = f"{spec.label}{_place(spec, wrappers.get(spec))}"
        if spec in linked:
            shown.append(f"{name}: no calls of its own; the clients that wrap it make them")
            continue
        tally = tallies[by_spec[spec]]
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
        shown.append(f"{name}: {_calls(tally.calls)}, {tally.exact} match a route{tail}")
    behind_server: list[Item] = []
    reported = {(p.file, p.line) for p in own}
    for (module, at), spec in behind.items():
        wrapper = wrappers[spec]
        # The route analysis reports the request only where the client that sends it is written too.
        said_by_routes = (module, at) in reported and wrapper.via[-1] in kept_names
        if not (said_by_routes or spec in kept or wrapper.key in through):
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
        behind_server.append(Item(said))
    notes = (*patched, *behind_server, *_address_notes(read, reached))
    return Row(CLIENTS_LABEL, Proven(tuple(kept)), _place_clients, tuple(shown), notes=notes, lines=tuple(dropped))


def _clients_beside(
    survey: Survey, frontend: FrontendConfig, backend: BackendConfig, toolchain: ts_bridge.Toolchain
) -> Row[tuple[ClientSpec, ...]]:
    """The clients row, written where only files outside the frontend stand in the way and the matches prove its
    own clients: route answers then name those files as possible callers.
    """
    from stack_intel.repo_shape import LeftOut, Proven

    found = _found_clients(survey, frontend)
    row = _clients_row(survey, frontend, backend, toolchain, found)
    inside = [client for client in found if not client.outside]
    if not inside or len(inside) == len(found) or not isinstance(row.finding, LeftOut):
        return row
    offered = _clients_row(survey, frontend, backend, toolchain, inside)
    if not isinstance(offered.finding, Proven):
        return row
    sites = unread_sites(survey, frontend)
    more = f" and {len(sites) - _NAMED} more" if len(sites) > _NAMED else ""
    said = (
        f"The route analysis does not read {', '.join(sites[:_NAMED])}{more}, outside the frontend root: "
        "route answers name them as possible callers"
    )
    return replace(offered, lines=(said, *offered.lines))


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
    """``result`` with one limitation naming the files outside the frontend root that may call the backend."""
    from stack_intel.repo_shape import Survey

    sites = unread_sites(Survey(repo_root, files, (), None), config.require_frontend())
    if not sites:
        return result
    more = f" and {len(sites) - _NAMED} more" if len(sites) > _NAMED else ""
    found = problems.limitation(
        "unread_caller",
        stage=route_strings.STAGE,
        file=None,
        line=None,
        message=f"not read, outside the frontend root, and may call the backend: {', '.join(sites[:_NAMED])}{more}",
    )
    return {**result, "analysis_limitations": [*result["analysis_limitations"], found.as_limitation()]}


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
        yield _clients_beside(
            survey, frontend, existing.backend, provision.find_toolchain(survey.root, frontend_root=frontend.root)
        )
        return
    backend = next((r for r in survey.rows if r.label == "backend"), None)
    if backend is None or isinstance(backend.finding, Absent):
        return
    if isinstance(backend.finding, Proven):
        yield _clients_beside(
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
