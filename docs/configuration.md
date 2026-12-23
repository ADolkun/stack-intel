# Configuration

The analyzed repository carries `.stack-intel/config.toml`, which [`init`](getting-started.md#1-run-init) writes from what it proves about the repository. `init` keeps an existing config as it is but for `[agents]`: it adds that table when there is none, and moves the `launcher` of one it wrote when an earlier release's spelling or the backend's Python changes. This page is the reference for every key, to fill in what `init` left out or to write the file by hand. Every path in it is relative to the repository root, uses forward slashes and has no `..`. Unknown keys, unknown `kind`s and missing required keys are errors that name the key and the file. The file is read again on every call and is part of every cache's fingerprint, so a config edit needs no restart.

`[backend]`, `[frontend]`, `[docs]`, `[agents]` and `[[registries]]` are each optional, but the config must have at least one of them (`[symbols]` alone does nothing): otherwise `config-check` fails with `the config configures nothing: add at least one of [backend], [frontend], [docs], [agents] or [[registries]]`. The full example:

```toml
[backend]
root = "backend"                       # import root: the directory holding the package
package = "app"
app = "app.main:app"                   # module:attribute, or module:factory() for an app factory
lock = "backend/uv.lock"               # the locked FastAPI decides the include model
python_version_file = "backend/.python-version"

[backend.capture]                      # optional: the library capture and runtime-check's defaults
python = "backend/.venv/bin/python"    # an interpreter with the app's dependencies installed
env = { FEATURE_FLAG = "true" }        # synthetic values only: the app is imported with nothing else

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.app.json"   # options only; the file set is the walk
lockfile = "frontend/package-lock.json"

[[frontend.clients]]
kind = "instance"                      # <export>.get/post/put/patch/delete/head/options(url, ...)
module = "frontend/src/lib/api.ts"     # and <export>.request({url, method})
export = "api"
base_path = "/api"                     # the axios baseURL, prepended to every URL

[[frontend.clients]]
kind = "instance"                      # a package's export: import axios from "axios"; axios.get("/api/…")
package = "axios"

[[frontend.clients]]
kind = "global"                        # a global function, here fetch(url, init)
name = "fetch"
url_arg = 0
init_arg = 1
same_origin_only = true                # an absolute URL is another service: no call, no diagnostic

[[frontend.clients]]
kind = "method"                        # a method of a class: this.request(url, init) inside ItemsClient
module = "frontend/src/api/items.ts"
export = "ItemsClient"                 # the class
member = "request"                     # the method; "#request" for an ECMAScript private one

[frontend.pages]
kind = "react-router"                  # next-app | react-router | none
modules = ["frontend/src/App.tsx"]     # <Route path> literals, nested paths joined
public_dir = "frontend/public"

[symbols]
primary_prefixes = ["frontend/src/components/", "frontend/src/lib/", "backend/app/"]

[docs]
scope = ["docs/**/*.md", "AGENTS.md"]
route_prefixes = ["/api"]              # a mention may add or omit any of these

[docs.reachability]                    # optional table; without it there is no orphan check
root = "docs/README.md"
include = ["docs/**/*.md"]
exclude = []

[[docs.rules]]
paths = ["docs/imported.md"]
checks = ["links"]
reason = "Imported material: only its links must resolve."

[[docs.ignore]]
file = "docs/guide.md"
kind = "route"
text = "/api/external"
reason = "Served by another service."

[agents]
skill_dirs = ["skills"]
strict = true
instruction_map = { file = "AGENTS.md", heading = "Scoped instruction map" }

[[registries]]
name = "plugin"                        # letters, digits, '-', '_' and '.'; unique
constructor = "PluginSpec"             # the values of name= passed to PluginSpec(...)
key = "name"

[[registries]]
name = "exporter"
protocol = "Exporter"                  # the format of each class implementing the Protocol Exporter
key = "format"
```

## Partial configs

A config may leave out `[backend]`, `[frontend]` or both. Each tool and command then answers exactly for the tables it has, and nothing that needs a missing table reports success: it answers [`not_configured`](tools.md#response-contract), is skipped, or carries a `not_configured` limitation.

```toml
# a backend-only API service
[backend]
root = "."
package = "app"
app = "app.main:app"

[docs]
scope = ["README.md", "docs/**/*.md"]
```

```toml
# docs only
[docs]
scope = ["README.md", "docs/**/*.md"]
```

```toml
# a frontend only
[frontend]
root = "web"
tsconfig = "web/tsconfig.json"

[docs]
scope = ["docs/**/*.md"]
```

| Tool | No `[backend]` | No `[frontend]` | No `[docs]` |
| --- | --- | --- | --- |
| `di_deps`, `di_reverse` | `not_configured` (`["backend"]`) | answers | answers |
| `route_match`, `route_unmatched` | `not_configured`, naming each missing side | same | answers |
| `jsx_usage` | answers | `not_configured` (`["frontend"]`), even with an explicit `root` | answers |
| `symbol_resolve` | answers: `side="backend"` searches the Python of the whole repository, and `side="both"` searches both sides | `side="frontend"`: `not_configured`; `side="both"`: Python only, with a `not_configured` limitation and no `frontend_unavailable` | answers |
| `doc_refs` | answers; route mentions are `not_checked` unless a frontend page matches; a `route` query has `definitions: null` and says `Routes not analyzed: no [backend] table in <config>.`; a `not_configured` limitation | answers; no frontend pages or TypeScript definitions; a `not_configured` limitation | `not_configured` (`["docs"]`) |
| `status` | answers: the analyzers that need the table are `not_configured` | answers; `toolchain.state` is `not_configured` and nothing is probed | answers |
| `refresh` | drops the caches; nothing to rebuild, so `complete` is `null` | rebuilds DI only; the routes counts are `null` | answers |

A `[backend]` added only to get Python symbols (with a placeholder `app`) can be deleted: Python definitions are indexed without it, and the placeholder caused `unresolved_app`. A `not_configured` answer describes the config, not the machine: it never sets `complete: false` and is not worth retrying. Every tool checks its arguments first, then its tables, then the interpreter floor.

Without `[backend]` the interpreter floor is the tool's own (Python 3.14): docs that name Python files still have their code words parsed, and a file needing a newer Python is an `unparsable_code_file` limitation, whose words the docs check reads as plain text ([docs check](docs-check.md#docs-check)).

## `[backend]`

Optional ([Partial configs](#partial-configs)); without it there is no DI, route matching or runtime check. The Python symbol index needs no table: it covers every tracked `.py` file, and `[backend] root` only decides the module names under it.

| Key | Required | Meaning |
| --- | --- | --- |
| `root` | yes | The import root: the directory holding the package. `.` when the package sits at the repository root. |
| `package` | no | The Python package to analyze, without importing it. Without it, the backend is every top-level module (`main.py`) and regular package (a directory with `__init__.py`) under `root`, the layout run as `uvicorn main:app` from `root` ([flat backend](#a-flat-backend)). |
| `app` | yes | The FastAPI app as `module:attribute`, or `module:factory()` for an app factory. A factory validates but is not analysed yet: it is reported as `unresolved_app`, and `runtime-check` can still import it. The analysis does follow a factory the code calls at import, so bind its app at module level (`app = create_app()`) and point `app` at that name, or use `source = "capture"` with `lock`. With `source = "capture"` the app is imported instead of read. |
| `source` | no | Where the routes come from: `static` (default) reads them from the source, `capture` from the route table `stack-intel capture` records by importing the app (see [Captured route table](#captured-route-table)). Needs `[backend.capture]`. |
| `lock` | no | A `uv.lock` (or any file in that format) whose locked `fastapi` version picks the [include model](analysis.md#how-the-backend-analysis-works). Without it the model is `unknown`. `stack-intel capture` needs it, to check the installed versions against it, so a config with `[backend.capture]` or `source = "capture"` sets it. |
| `python_version_file` | no | A `.python-version` file. `config-check` fails when it is missing. Backend analysis is refused (`runtime_incompatible`) on an interpreter older than the version it names. Its first line that is not a comment counts, in any form uv or pyenv writes (`3.15`, `3.15.2`, `3.15t`, `3.15+freethreaded`, `cpython@3.15`, `cpython-3.15`, `python3.15`, with or without a UTF-8 BOM); only the major and minor version matter. A missing or unparseable file leaves the floor at the tool's own 3.14, and one that exists but cannot be read (a symlink to a FIFO, a device or a file outside the repository, say) does too, with the reason in `status` (`runtime.python_version_file`). |

### A flat backend

```toml
[backend]
root = "."                             # main.py, dependencies.py and routers/__init__.py sit here
app = "main:app"
```

Python finds a top-level module or regular package in `root` before anything installed, since the server puts `root` first on `sys.path`. Two kinds of name are not the backend:

- A directory without `__init__.py`: Python makes it a namespace package only when no installed package has its name, which the analysis cannot see. Nothing in it is analyzed, and an include of a router from it is an `unresolved_include` limitation whose message says to add `__init__.py` to the directory. It never gives a route.
- A module or package named like one of the standard library (`queue.py`; a directory without `__init__.py` of such a name is the standard library's, since Python takes a regular package over it): Python runs the local file only when the interpreter and the server have not imported the standard one first, which differs by module and server version. An import of it is unresolved, and the limitation says the file shadows the standard library module and to rename it. The list is the one of the Python running stack-intel, which can differ from the app's by a module another version added or removed.
- A test file (`test_*.py`, `*_test.py`, `conftest.py`, or under a `test`, `tests`, `e2e`, `__tests__` or `__mocks__` directory): no app imports one, and its `TestClient(app)` would read as a call that may change the app. An import of one is unresolved.

A top-level name that the walk does not reach at all is read as an installed library, as any name outside the backend is: a symlinked module or package, one in a directory the walk skips (`dist`, `venv`, `node_modules`, `__pycache__` and every dot directory) and one git ignores.

Nothing in these modules adds a route. Each is still parsed on its own, and when it may change the app's routes, that is an `unread_router_change` limitation with its reason, whatever imports the module (`importlib`, `exec`, a library that imports a dotted name from a string): route references are then `not_checked` rather than findings. A test file nothing imports may: when it registers on a router or app it imports from the analyzed modules (`@router.get(...)`, `router.add_api_route(...)`, `app.include_router(...)`, `app.mount(...)`); a `TestClient(app)` or a fixture is not a registration. Any other such module, a test-named one an analyzed module imports included, may: when it registers, or changes a `routes` list, on anything it cannot be shown to own. It owns a name bound only to a call of a class imported from outside the backend (a capitalized `Name()` or `module.Name()`: `app = FastAPI()`, `session = requests.Session()`) with no argument naming anything of the backend, never a parameter, so a mock server with its own app or a script mounting an adapter on its own session changes nothing, while `def setup(app): @app.get(...)` counts even if nothing calls it. A module that cannot be read, or is over the parse limit, is a `read_failed` diagnostic or an `oversized_code_file` limitation, as an analyzed one is, and one that spells a registration but does not parse (it may on the backend's newer Python) is `parse_failed`, unless it is a test file nothing imports. For a directory named like a package the backend's `lock` installs, the reason says that package is the one Python imports, instead of suggesting `__init__.py`.

A relative import in a top-level module (`from . import items` in `main.py`) climbs above any package, as it does in Python, and is unresolved.

## `[backend.capture]`

Optional. Its presence turns on the [library capture](analysis.md#library-routers-and-dependencies): the analysis applies the capture file, and `capture`, `verify`'s `library-capture` check and `runtime-check` can start the app.

| Key | Required | Meaning |
| --- | --- | --- |
| `python` | yes | An interpreter with the app's dependencies installed (a virtual environment's, for example). Repository-relative; it need not exist for `config-check`. |
| `file` | no | The capture file. Default `.stack-intel/library-capture.json`. |
| `env` | no | Environment variables the import sees besides `PATH`, `HOME`, `LANG`, `LC_ALL` and the run's `TMPDIR`, `TMP` and `TEMP`; a value here wins. Synthetic values only: the file is committed and shown in messages. |

## Captured route table

Some apps are built at run time by code the static analysis cannot follow: a factory that hands the repository's routers to an installed library, which builds the FastAPI app and adds routes of its own. Static analysis reports such an app as `unresolved_app` and finds no live route. With `source = "capture"`, `stack-intel capture` imports the app once, the way `runtime-check` does (an empty working directory, a clean environment plus `[backend.capture] env`, its own process group and a timeout), and writes its whole route table to the capture file's `app_routes` key:

```toml
[backend]
root = "service"                      # the directory that holds the app's code, not the repository root
package = "service"
app = "service.server:create_app()"   # a factory the served app is built by too
lock = "uv.lock"
source = "capture"

[backend.capture]
python = ".venv/bin/python"           # a virtual environment's interpreter: its pyvenv.cfg gives the version
env = { SERVICE_OFFLINE = "1" }       # build the app without network or credentials
```

Each route is recorded in dispatch order with its method, path, handler (`module:qualname`) and, for a handler inside the repository, its `def` file and line; a handler of installed code records its distribution, file and line instead. An application mounted that is not a FastAPI app is recorded by path and reported as `asgi_mount`. A route mention that fails (`missing`, `method_differs`, `weak_param`, `unmounted`, or an `ambiguous` tail that catch-alls or pages share) is `not_checked` when such a mount covers it, since that application may serve it: the mention's path is at or under the mount's exact path (a `{param}` in the mount's path matches any segment), and a `.../tail` is covered too. For `missing`, `unmounted`, an `ambiguous` tail and a `weak_param` that only a frontend page decided, a mention that starts the mount's path (without a method) or that could be the end of a longer route is covered as well, unless the mount's path starts with the mention's own route root; a `weak_param` that a live route decided, or a `method_differs`, keeps its status outside the mount's path. A `StaticFiles` mount (Starlette's class, or a subclass of any name that keeps its `__call__` and `get_response`) adds no route and serves any file in its directory, which the check cannot list. For it only a mention with the method `GET` or `HEAD` (or none) that the mount covers is `not_checked` (`missing`, `method_differs` or `weak_param`, with the same cover, an unknown path covering every such mention); every other method keeps its failing status, since the mount answers 405 to it, and so do `unmounted` and `ambiguous`. An SPA served from `/` therefore leaves a `GET` mention that no route matches `not_checked`.

The table also records `inputs`, a digest of everything that can change it: the content of every file git lists (tracked, or untracked and not ignored; read from the work tree, so an unstaged edit counts) that the import read (`input_files`: a module of the package, one reached through `PYTHONPATH`, a data file the build opens), each by the blob id git would store for it (`git hash-object`, after the path's eol, clean-filter and LFS attributes), so a clean checkout in CI, a CRLF checkout and an unstaged change of mode alone give the same digest; the names of what the import system could load (module files: `.py`, `.pyc` and extension modules), so a module added or removed counts, including one an optional import missed or one that would shadow a library: every module file git lists under `root`/`package` (or the package's own module file), and, in the import root and in each directory the import read a module from (a sibling package, one on `PYTHONPATH`), the module files and the directories whose name is an identifier (a namespace package needs no `__init__.py`); the names git lists in every repository directory the import listed (`input_dirs`: a plugin loader's `os.listdir`, a `glob`, `os.walk`, `pathlib` or `pkgutil.iter_modules`; the import system's own search of `sys.path` is not one; in a listing made to discover modules, through `pkgutil` or `importlib.resources`, only names that could be modules count, and in any listing the operating system's and editors' leftovers do not: `__pycache__`, `.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini`, `.*.swp`, `.*.swo`, `.*.swx`, `*~`, `.#*` and `#*#`), for the backend's own project (the nearest directory at or above `root` that is a project: a `pyproject.toml` with `[project]` or `[build-system]`, or a `setup.cfg` or `setup.py`, so the tool settings of an app installed from a requirements file are not one; always, since whether the import finds its installed metadata or an ignored `.egg-info` a local build left depends on the machine) and for each other project in the repository whose installed metadata or `.egg-info` the import read (`entry_points`: an app that finds its routers through entry points, installed editable by `uv sync` or `poetry install`; importing FastAPI reads every installed distribution's entry points, for pydantic's plugins, so this is every such project installed with an `entry_points.txt`, a console script's included), its entry points: the tables its `pyproject.toml` declares statically (`[project.entry-points]`, `[project.scripts]`, `[project.gui-scripts]`), each one `[project]` does not declare taken from `[tool.poetry.plugins]` or `[tool.poetry.scripts]` in a Poetry project, as poetry-core builds it; when `[project]` lists them in `dynamic`, `setup.cfg`'s `[options.entry_points]` and the whole `setup.py`; otherwise the whole of its `pyproject.toml`, `setup.cfg` and `setup.py`, so any edit to those makes the table stale, what of the lock can change what the import builds (below), `app`, `package`, the `[backend.capture] env` names and values, the `major.minor` version the interpreter's `pyvenv.cfg` records, and the table's schema version. Every analysis compares it with the inputs now. A path is the repository's by its realpath, so a link in the repository to a file elsewhere is outside it. When the import read installed metadata (an editable install's or a `.egg-info`) of a project whose static `[project]` tables declare other entry points than that metadata holds, `capture` exits 2 (`the installed metadata of <project> is stale; run uv sync`): a leftover `.egg-info` could otherwise put a plugin's routes in the table that a fresh install lacks. When the import reads or lists something git ignores (a `.env`, or a name that counts in a directory it lists), or something outside the repository (a module on a `PYTHONPATH` elsewhere, an editable package outside it, a config file in the home directory), no digest could see it change, so `capture` exits 2 and names each one: make the build independent of it, for example through `[backend.capture] env`. Not inputs: the capture interpreter's library directories (`sysconfig`'s `stdlib`, `platstdlib`, `purelib` and `platlib`, and `lib-dynload`: what is installed there counts through the lock, as below, and the interpreter version), an interpreter directory inside the repository (the project's `.venv`), the private temporary directory and the operating system's files (`/etc`, `/System`, `/usr/share`, `/usr/lib`, `/dev`), each matched as the path was opened or as its realpath (macOS reaches its time zones through a link). The table does not track what no audit event reports or what it leaves out on purpose: a file-existence check (`os.path.exists`, `os.stat`), an optional import that fails (`try: import x`, which leaves no trace), configuration read at import from `/etc` or `/usr/lib`, and the content of a `.egg-info` in the repository (its project's metadata sources count instead); keep the routes independent of them. Nor does it track the code of a project installed from a `directory` source that is not editable, or with `uv sync --no-editable`: the import reads an installed copy whose content the lock does not hold. The table keeps the blob id of each file it digests whole (`input_ids`) and the other values the digest is built from (`input_parts`: the interpreter version, `app`, `package`, the schema, each listing's names, the lock's path and the names it locks, each counted distribution's versions with a hash of its entries, and hashes of each env value and entry-point table), so a stale table can say what changed. When the capture file has no table, the digests differ, or (for the docs check) git does not track the capture file, there are no routes and a `routes_capture_stale` limitation says why and how to fix it (`run stack-intel capture and commit <file>`, `run git add <file>` (or, for a file git ignores, `remove the ignore rule for <file>, or run git add -f <file>`), or `run stack-intel capture` for a stale table): every route reference is `not_checked` with that reason, the full `doc-check` reports a missing or untracked table as a `routes_capture_absent` diagnostic and exits 2 (a stale one stays a limitation, since `capture --check` gates it in CI), a generated routes region is not generated, and no unmatched route or call is confirmed. A fresh table is the backend side of `route_match`, `route_unmatched` and the docs check; a route whose handler is outside the repository is listed with the library routes and is never backend-only. `di_deps` and `di_reverse` answer `not_analysed`: dependencies are not analysed for a captured app.

Of `[backend] lock`, the digest reads every package name it locks, whatever its markers or group, so a distribution added to or removed from the lock makes the table stale (an optional import may start or stop finding a module), and the entries of each counted distribution: every entry of its name (a forked lock holds several), without the requested specifiers (`metadata`) and without the `url`, `size` and `upload-time` of each artifact (an artifact without a hash keeps its `url`, which is then what says what it is). So its version, its source (a git commit, a url, an editable path), its artifact hashes, its dependency edges with their markers and extras, and `resolution-markers` count, while a change to `revision`, `[options]`, `[manifest]` or where an artifact is downloaded from does not. Counted are the workspace's own projects (entries whose source is `editable` or `virtual`, since they root what is installed) and each distribution installed in `purelib` or `platlib` that the import ran a module of or opened a file of (by its `RECORD`; a module run from its `__pycache__` counts by its source, even when its import raised, as the path was opened or as its realpath, so a virtual environment uv installed in symlink mode matches), read metadata of other than `entry_points.txt` (through `version()`, `files()`, `packages_distributions()` or `direct_url.json`), that owns a `.pth` file (every interpreter start runs it), or that holds a file in or below a library directory the import listed itself (`pkgutil.iter_modules` over a namespace package). The table records them in `input_distributions`. Reading entry points counts no distribution, since importing FastAPI reads those of every one; loading an entry point runs its code, which counts. An app that reads every distribution's metadata at import (`pkg_resources`, `packages_distributions()`, `distributions()` with `.metadata`) counts every installed distribution, so for it every version bump makes the table stale. A bump of a distribution the import never touched, such as a type-stub package, leaves the table fresh. Markers and sync groups are never evaluated, so the digest is the same on every machine for the same table.

`capture` exits 2, and writes nothing, when a counted distribution is not in the lock (`the import read X 1.0, which uv.lock does not lock`: run `uv sync --locked`, which removes what the lock does not install, or add it to the project's dependencies and run `uv lock`), when its installed version is none of the lock's versions for its name (run `uv sync --locked` and capture again; a workspace project is exempt, since its code counts from the repository, and an entry without a version accepts any), and when it cannot tell which installed distribution `fastapi`, or a distribution a handler belongs to, owns the files the import loaded: a table that could not see a lock change to it is refused, never written fresh.

A lock change can still change what the import builds without making the table stale; keep the routes independent of these:

- a new version of a distribution the import did not count adds or changes something the import looked for and did not find or load there: a module an optional import tried, an entry point in a group it reads, a `.pth` file, a namespace portion it lists, or a dependency on a locked package this environment did not hold;
- a new version of a distribution the import only found a module of (`importlib.util.find_spec`) without loading it removes or moves that module;
- a distribution the import reads only in another environment than the one that captured (a platform marker, as SQLAlchemy's `greenlet`, or a sync group) is not counted by a table captured without it.

`capture --check` imports the app again and compares the routes, so such a change fails it on the same pull request; keep it in CI.

Only what the import read counts by content, so an edit to a test, a script or a module of the package the app never imports leaves the table fresh, even with `root = "."`; adding or removing a module where the import would find it does not. `capture --check`, `capture --if-stale` and the stale limitation name what changed: the first three files (marked `(untracked)` or `(removed)`) and how many more, the interpreter version, an env name, `app`, `package`, the schema (alone, when it changed), a listed directory's added and removed names, a project's entry points, or of the lock: a counted distribution's versions (`uv.lock: httpx 0.27.0 -> 0.27.2`), a change to its source, artifacts or dependencies, one it no longer locks (the first three and how many more), the names it locks (`+orjson, -ujson`), or the lock's path.

Commit the capture file, refresh it with `stack-intel capture --if-stale` (it imports the app only when the digest differs) and check it in CI with `capture --check` ([verification](verification.md#captured-route-table)). A [lefthook](agents.md#git-hooks-lefthook) pre-commit command refreshes it on every commit that changes its inputs and stages the result. `--if-stale` decides against the index, the commit being made: when the table matches the digest of the staged files (an untracked file does not count), it exits 0 whatever else the work tree holds. When it is stale, it captures again only if every file the digest reads whole, and every file and directory listing the import reads, is the same in the work tree as in the index, every module it reads by name only is there on both sides (an unstaged edit to one does not count), and the import read no untracked file; the digest it writes is then the index's, so CI's `capture --check` of the commit agrees. Otherwise it exits 2 and names the files (an unstaged edit, a partly staged file, an untracked file the import read): stage or stash them first. It also exits 2 for a stale table when a source under `root` lies in a submodule, a digested file is a staged symbolic link, or one is unmerged, since it cannot read their staged bytes; in a repository with code in a submodule under `root`, use plain `capture` in the hook instead (it captures the work tree and warns about anything not staged). A plain `capture` still captures the work tree and warns on standard error when the table reflects changes the index does not hold.

```yaml
pre-commit:
  commands:
    stack-intel-capture:
      run: uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel capture --if-stale && git add .stack-intel/library-capture.json
```

## `[frontend]`

Optional ([Partial configs](#partial-configs)); without it there is no route matching, JSX usage, TypeScript symbol index or frontend pages, and a JavaScript runtime (Node.js or Bun) and TypeScript are never needed.

| Key | Required | Meaning |
| --- | --- | --- |
| `root` | yes | The frontend directory. JSX and symbol scans default to it. |
| `tsconfig` | no | The tsconfig whose options (paths, base URL, JSX) the routes analysis uses. Only the options matter; the file set is the walk. Without it the analysis uses TypeScript's defaults and reads JavaScript (`.js`, `.jsx`, `.mjs`, `.cjs`), with no path aliases; navigation (`symbol_refs`) answers `not checked` for every file, since no tsconfig project includes it. For a JavaScript frontend, a `jsconfig.json` with `compilerOptions.paths` serves as the tsconfig. |
| `lockfile` | no | The frontend lockfile; part of the routes fingerprint. |
| `clients` | no | The calls that count as API calls; see below. Without any, no frontend call can be found, so route matching treats the frontend as not analyzed: `route_match` answers the backend side with no orphan claim, `route_unmatched` and `dump routes --unmatched` refuse (`problem: "no_clients"`), the routing block, the agent cards and the MCP instructions name no route tool, and `summary` and `verify` skip route matching. JSX usage and TypeScript symbols still work. |
| `pages` | no | The frontend pages the docs check knows; see below. |

`init` detects a JavaScript frontend as it does a TypeScript one: a package directory that names a UI framework and holds `.js`, `.jsx`, `.mjs` or `.cjs` sources and has no `tsconfig.json` gets `[frontend] root` and no `tsconfig` (its `jsconfig.json` when git sees one). Only a Vite alias is checked: when the directory's `vite.config.*` may set `resolve.alias` and no `jsconfig.json` has `compilerOptions.paths` (any pattern), the frontend is left out with that reason. A webpack `resolve.alias`, a babel `module-resolver` alias or a Next.js alias is not read; an import through one that the route analysis cannot resolve is a `client_not_resolved` diagnostic (or an untied JSX site), which shows the call that needs a `paths` mapping. A kept config is never changed: add `[frontend]` by hand, with no `tsconfig` needed.

## `[[frontend.clients]]`

A call is a frontend API call when its callee resolves, through the TypeScript checker, to a configured client. `kind` is required and decides the other keys; a key that does not belong to the kind is an error. `module` is a path from the repository root, not from `frontend.root`: `frontend/src/lib/api.ts`, not `src/lib/api.ts`.

| `kind` | Keys | Recognizes |
| --- | --- | --- |
| `call` | `module`, `export`, `url_arg` (0), `init_arg` (1), `default_method` (`GET`), `base_path` | A function exported from `module`: `export(url, init)`. The method is the init object's `method` property, else `default_method`. `base_path` (starting with `/`) is prepended to every URL, for a wrapper that puts a path in front of the URL it is given (``fetch(`/api${path}`)``). Without it, the URL is read as the client is given it: see [Clients without `base_path`](#clients-without-base_path). |
| `options` | `module`, `export`, `options_arg` (0), `url_property` (`url`), `method_property`, `default_method` (`GET`) | A function taking one options object that carries the URL: `export({ url: … })`. The method is `default_method`: an options object that sets a `method` (or spreads one that may) makes the method `UNKNOWN`, since the client may ignore it. Set `method_property` to the name of the property the client reads its method from (`"method"`) to read it. |
| `instance` | `module` + `export`, **or** `package` (+ optional `export`, default `"default"`); `base_path` | A client instance: `<export>.get/post/put/patch/delete/head/options(url, …)`, and axios's `postForm`, `putForm` and `patchForm`, with the method taken from the member name, and `<export>.request({ url, method })` and `<export>({ url, method })`. Where the instance is `axios`'s or `ky`'s own, or one that `create` or `extend` makes of it, held by `const`s and exports, also with the URL first, `<export>(url, { method })` and `<export>.request(url, { method })`, as those packages take them. An instance the program writes itself (an object, a class, a function) reads its arguments its own way, so such a call of it is an `options_not_object` diagnostic. There an argument alone is the URL where it is a string or the URL parameter of the client around it, and always for the package `ky`. A member named by a key, `<export>[method](url)`, is read where the key is a constant; else the method is `UNKNOWN`. A request member read without being called (`const { get } = <export>`, `const { post } = require("axios")`, `.map(<export>.get)`) is `client_reference_not_called`. For a `package` instance, `require()` of the package (also where it is called), its `.default`, `import * as` of `axios` or `ky`, and a `const` that hands the instance on are read too; the whole instance passed to other code (`axiosRetry(axios)`, `useSWR(key, axios)`) is not followed. With `package = "axios"`, `axios.create().get(url)` is a call of it; where the options there may give a `baseURL`, it is an `unparsed_frontend_callsite` diagnostic instead. An instance kept in a local variable (`const c = axios.create()`) is not followed: export it and configure it by `module`. `….interceptors.request` and `.response` are setup, whatever a client is called. `base_path` (starting with `/`) is prepended to every URL. `module` and `package` are exclusive: `module` names a file in the repository that exports the instance, `package` an npm package whose export is the instance (a bare `import axios from "axios"`). |
| `global` | `name`, `url_arg` (0), `init_arg` (1), `same_origin_only` (false), `default_method` | A global function such as `fetch(url, init)`. With `same_origin_only`, an absolute URL is another service: it yields no call and no diagnostic. A local function or import that shadows the name is not the global. A configured `fetch` gives a row where the call can reach nothing else: `fetch`, `window.fetch`, `globalThis.fetch`, `self.fetch` and `global.fetch`; `.call`, `.apply` or `.bind` of these; and a `const` or default export that holds one of these, in its own file, imported or through a namespace, or a `const` that takes `fetch` from a global object by destructuring. A guard with nothing else to call (`cond && window.fetch`, `typeof window !== "undefined" ? window.fetch : undefined`) counts as `fetch` where it is what is called. Anything else that may hold `fetch` (an object member, a class field, a parameter or its default, a `let` or `var`, `??`, `\|\|` or a condition with something else to call) is an `unparsed_frontend_callsite` diagnostic, reason `fetch_uncertain`. Inside a configured client it is not reported where the URL carries the client's URL parameter. Not followed: a bare `export default fetch`, `fetch` handed to other code (`useSWR(key, fetch)`, `createClient({ fetch })`), a member of an object that a parameter carries, `fetch` returned by a function or a getter, kept in an array or under a computed key (`{ [KEY]: fetch }`), or reached through a variable that holds a global object (`const g = typeof window !== "undefined" ? window : globalThis`), and `Reflect.apply(fetch, …)`. `init` does not propose a wrapper that requests through `fetch.apply`. A request in a helper that a configured client calls is read in the helper, where a URL made of the helper's parameter is reported (`url_not_static`, or `fetch_uncertain`) although the client's callers are read. |
| `method` | `module`, `export`, `member`, `url_arg` (0), `init_arg` (1), `default_method` (`GET`), `base_path` | A method of a class: `export` is the class, exported or declared at the top level of `module`, and `member` is the method, `request` or `#request` for an ECMAScript private one. A call of the member is a call wherever the checker resolves its callee to it: `this.request(url, init)` inside the class, and `client.request(…)` where the checker types the instance. The URL, the method and `base_path` are read as for `call`, with `url_arg` and `init_arg` the positions in the member's parameters. See [Method clients](#method-clients). |

A `call`, `options`, `instance` or `method` client given a URL of another host with its scheme (`https://…`) requests another service: no call and no diagnostic. One written `//host/path` is a call with that path. An absolute URL of a loopback host (`localhost`, `127.0.0.1`, `0.0.0.0`, `[::1]`), where an app's own backend is developed, is an `unresolved_frontend_path` diagnostic, reason `url_not_path`.

Replies name a call's client by its `export` (a `method` client's `export.member`, a package instance's package, a global's `name`). Where two different functions go by one, as the default exports of two modules do, each is named with its module: `default (frontend/src/lib/items.ts)`. Entries for one function, such as its module and a barrel that re-exports it, are one client with one name. A `base_path` that one of them sets, `""` included, holds for all, and so does any other option that one sets to other than its default, such as `default_method = "PUT"`. The order of the entries changes nothing: where two set an option differently, or name the function differently, the first by name, then by module, counts.

**A replaced `fetch`.** A function assigned to the global `fetch` (by `=`, `Object.defineProperty`, `Object.assign` or `Reflect.set`, directly, by name, or made by a call) replaces it. What it passes its own arguments on to, as they were given (`orig(input, init)`, `orig(input.url)`, `orig(new Request(input))`, `orig.apply(this, arguments)`), also through a variable or a function of the program that only the replacement gives them to, is not a call: those URLs are read where `fetch` is called. Every other request it makes is a call, and one with a prefix or a rewrite of the argument is read like any other. `init` leaves every client out, and says why, only where such a function certainly sends another method than its caller gave (`{ ...init, method: "PUT" }`, `{ method: "PUT", ...init }`, `init.method = "PUT"`, also on a copy), sends the request without the caller's init (`orig(input)`, `orig(input, undefined)`, `orig(input, { headers })`), or puts a path before or after the URL it was given (`"/proxy" + input`, `"http://localhost:8000/v1" + input`, `input + "/json"`; a scheme and host alone leave the path as it was). Certain is what it does on every call: under no test or loop, in no `try` that catches and after nothing that can pass over it (a `return`, a `throw`, a `break`), itself or in a function it calls that way. A change beside a request that passes the caller's on unchanged, such as `orig("/log?u=" + input)`, is only named. Where a change is not proven either way, it proposes the clients and names the file and line under Worth a look: an init that a helper or a package returns, a request made in a function of its own, a choice, a destructured parameter, an init held by a `let`, a method made of anything else the caller gave (`init.body ? "POST" : "GET"`, a lookup), a replacement none of whose requests for its caller is found (one made by a function that calls what it was given, as `wrap(window.fetch)`, one that calls `window._fetch`, one that never calls the original), all the arguments handed to other code (also `args.splice(…)` and a helper that writes `args[1].method`), a method forced or an init dropped under a test (`init ? orig(input, init) : orig(input)`), and a URL rewritten (`input.replace(…)`), given another path in a branch, or not read by the analysis. A `method` made from the caller's own is taken as the caller's, with a default too (`init.method || "GET"`), and so is a default of the init parameter (`init = { method: "POST" }`). A query added to the URL (`input + "?t=1"`) leaves the path as it was and is not mentioned, nor is `new Request(request, { headers })` where `request` was made from the caller's arguments. What `init` cannot read or match of the requests such a function makes with its argument does not count against a client; their diagnostics stay in the replies. None of this applies where the app requests only through other clients, such as an axios instance, or calls `fetch` only for another host: a replacement is then not mentioned. A request for a URL that does not come from the argument is a call of that URL and nothing more. What a package does with an init it is handed is not read. A replacement with no body to read, such as a `declare function`, an abstract method or one that only a declarations file declares, is not mentioned either; of one with overloads, the implementation is read. The route scan itself reads the method of such a call as its caller wrote it.

`default_method` is one of `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`. Aliases are followed: renamed, default and namespace imports and re-exports for every kind, and for function clients also `await import()`, `require()`, destructuring and `const f = client`. A missing client module, or a module that no longer declares the export, is a `frontend_client_module_missing` diagnostic (naming the repository-relative path when `module` names a file under `frontend.root`); the other clients are still analyzed. A reference to a client that is not a readable call is an `unparsed_frontend_callsite` diagnostic.

**What a load must prove.**

- **Loads.** `require()` is followed where `require` is undeclared, declared only ambiently, or a `const require = createRequire(…)`. What another `require` or a function returns for a specifier is not taken as that module. Where the named file has a client as its `default` member, or one the analysis cannot read, such a load can be a `client_not_resolved` diagnostic: a `require` that is assigned again, a variable that holds `require` or what `createRequire(…)` made, or a function parameter called with a relative path.
- **Unreadable members.** A use of a client's name, such as a call, a write or passing it on, can be a `client_not_resolved` diagnostic on a CommonJS module whose member of that name the checker cannot read.
- **Writes.** A client held by a member that something writes ([Written values](#written-values)) gives no row, and possibly a `client_not_resolved` diagnostic.
- **Exports of a CommonJS file.** `exports.f = client` counts where it is written once and loading the file runs it: in a statement of the file; in a function called where it is written, before any `await` of that function; or under a test that names only the module system, such as `typeof module !== "undefined"`. An export written twice, under any other condition (a constant one such as `if (true)` included), in another function, by another file, or called at the top level above its definition gives a `client_not_resolved` diagnostic, however it is read, which names the write, or the export that may not run before the call. Where every value written is plainly the file's own, such as a function or a literal written there, it is no client and gives none. `exports.f = void 0` at the top level before any value, as `tsc` and Babel write it, is a placeholder. A member added to the object `module.exports` holds counts (`module.exports.f = client`, or `exports.f = client` once the two names are joined). Where the file passes `module` or `exports` to other code, such an added member and a literal assigned to `module.exports` are not followed. A write whose key cannot be read, such as `Object.assign(m, other)`, counts for every member; the file's own `exports[key] = …` counts only for calls in that file, not for files that load it.
- **Names.** `exports.send = client`, `module.exports = client`, and `Object.defineProperty(exports, "send", …)` with a `value` or a getter that returns one export the client under that name, like `export { client as send }`. A call of that name on a receiver the checker cannot type is then a `client_not_resolved` diagnostic.
- **A client in `module.exports = { … }`.** In the client's own module, `export` names a member of that literal, such as `api` in `{ api: (url) => … }`, `{ api(url) { … } }` or `{ api: send }`. A function that is the whole `module.exports` cannot be configured. `init` proposes a wrapper written once as `exports.api = …` or `exports["api"] = …`, also after `module.`, in a statement of a CommonJS file that does not assign `module.exports` whole. For one written inside a function or a block that loading the file runs, or in this literal, it says that a hand-written entry can name it.
- **`default` members.** A default import of a `module.exports = …` file is that value, as `require()` gives it, unless the file marks itself `__esModule`. `m.default`, `m["default"]` and a file's own `exports.default` are read where some file of the repository has a client as its default: `export default`, `export { … as default }`, TypeScript's `export =`, `exports.default = client` or `module.exports = { default: client }`. `module.exports = client` alone is not one. Elsewhere a call of one gives no row and no diagnostic. A `default` destructured under a client's name, as in `const { default: requestJson } = m`, is read without such a file, and is a `client_not_resolved` diagnostic where the CommonJS file it comes from writes no `default`.
- **`exports.default = …`.** Where such a `default` is read, `require()` reads the member, as does a call of the file's own `exports.default`: expect a row where it holds a `module` client. `import * as` and `import()` read it where the writing file marks itself `__esModule`; otherwise `default` is the whole `module.exports`, and the call can be a `client_not_resolved` diagnostic instead of a row.
- **Not reported.** A read of a `.default` that is only tested or discarded, such as `if (m.default)` or `typeof m.default`. These calls get neither a row nor a diagnostic at the call, though the line that names the client is usually reported as `client_reference_not_called`: a client chosen by a condition (`exports.fire = mock ? fake : requestJson`, `o.send || requestJson`) or kept in an object under another name; an instance client that is a file's whole `module.exports`, taken from another module's `default`, and called straight on a `require()`, `import()` or `import * as` result; and, under Bun, a default import of a `module.exports = require(m)` file where `m` is an ES module.

#### Clients without `base_path`

The URL of a `call` or `method` client is read as its callers give it. Where the client puts a path in front of it, set `base_path`. Where something strips that path before the backend, such as a dev proxy or a gateway, set `base_path = ""`: the URLs are matched as the client is given them, and the scan does not ask for a `base_path`. `"/"` says the same.

The scan says so with an `unresolved_frontend_path` diagnostic, reason `base_path_missing`, at the client. It does where every request the client sends its URL to gets a path before it, as in ``fetch(`/v1${url}`)``: from a string or a `const`, a helper of the program, or a client or axios instance under it. This does not depend on `fetch` being configured.

The message names the `base_path` where the whole path is known. That is what the client adds and what everything under it adds: a configured client's `base_path`, what another client or a helper puts on the URL, and the `baseURL` that `axios.create` is given. So a client that adds `/admin` over one that adds `/api` is asked for `/api/admin`. The message asks for the whole path and names none where part of it is not known: a `baseURL` cannot be read or names another host, the program writes a `baseURL` somewhere (`axios.defaults.baseURL = …`), or the client under it is an `options` client, or an instance that is neither axios's nor written as an object. Where the client's ways to a request put different paths before the URL, as `/admin` or `/api` by a condition, its own or that of a client under it, no one value fits all of its requests: the message says so, and to give each path a client of its own or to set `base_path = ""`.

It says nothing, and the calls are listed as given, where no path is certain: one way adds nothing or cannot be told from the parameter (`url + query`, a choice between `"/mock" + url` and `url`), or the only path comes from a package's function, from a client made by `createClient("/v1")`, or from one of the unknown parts above. An interceptor that rewrites a request's `url` is not read.

A client call inside a configured client's own declaration, or inside the function that the client's maker returns, whose URL is that client's URL parameter alone, or, for a `call` client, that parameter after its `base_path` (the `fetch(url, init)` inside a configured `apiFetch(url, init)`), is the enclosing client's own request: it is not a call, since its URLs are read where the enclosing client is called. A client that takes a method from its caller (a `call` or `method` client's init, an `options` client's `method_property`, an `instance` object's `request`) may make it with any init the analysis can read, passed on, changed or new. Any other client makes it with no init, or one that sets its `default_method`. The URL parameter is `url_arg` of a `call` or `method` client, the `url_property` of an `options` client's object, and the first parameter of each request member (`get`, `post`, …) of an `instance` written as an object. A URL parameter the client assigns again, other than to add a query (`path += "?" + query`), or a destructured URL with a default, is not the client's URL. Every other client call inside it, such as a token refresh or a fallback to another path, is a call like any other. So is a `HEAD` or `OPTIONS` request to the same URL that the client does not return, beside another request: it does not change the callers' method.

**The caller's method.** A caller's method is stated only where the client requests with it. A request that adds a query to the client's URL, in place or in a new variable (`fetch(url + "?v=1", init)`), is a request to that URL. Inside a client the built-in `fetch` is such a request whether or not a `global` client names it, also as `window.fetch`, `globalThis.fetch` or `self.fetch`, through `.call` or `.bind`, under a name or a fallback that may hold it, and with a `Request` made there; outside a client only a configured `fetch` gives rows. A client may request with another: by a write on the init, on a copy of it or on a `...rest` of an object built from its members (`init.method = "PUT"`), by `{ ...init, method: "PUT" }`, by an init of its own, through a configured client it hands the init to, through a helper of the program that writes the init or that sends `fetch(url, init)` with its own first two parameters (the helper's default for the second counts as the client's own would), by a spread that may give a `method`, by handing `arguments` on, or by a choice that may leave the init out: `flag && init`, `flag ? init : {}`, `flag || init`, or a variable given the init only under a flag, through any names, spreads and helpers of the program. A choice made on the init itself (`init || {}`, `init ? init : {}`, `init !== undefined`, `typeof init === "object"`) keeps the caller's method. What a destructuring assignment takes is read as a declaration of the same pattern is (`let method; ({ method } = init)`) where it is what the variable is first given, on every run before the variable is read; a later assignment counts as one to a declared name does (`method = method || 'GET'`). An array or object written out in the assignment gives each target its value (`[init] = [{ ...init, method: "PUT" }]`). A declaration that takes a written-out array or object apart (`const [o] = [{ ...init, method: "PUT" }]`) is not read that way: its call keeps its caller's method. Its callers' method is then `UNKNOWN`, and the limitation names the line: the init is changed there, or the client does not pass it, or its `method`, on. The caller's method stays where the client only recases or defaults it (also through a helper with one return, `async` or not), sets one only for a caller that passes none (and this caller passes one), sets it only where the init has a member this caller's init lacks (`if (o.body) o.method = "POST"`), takes it out for a caller that passes none (`delete o.method`), or sets the method the caller states. Where the client tests the init (`o.method === "POST"`, `o.body !== undefined`, `!`, `&&`, `||`, `typeof`, `instanceof`, `in`, a `switch`, a list it `includes`), in place or held in a `const`, a caller whose init decides the test is read along its branch. A test sees the method as it is where it stands: after the client fills, recases or replaces it, only a value that can be worked out decides, and an inner client sees what the outer one passes it. A list that is changed later decides nothing. A method is compared with a written string or with a constant that holds one, as `Method.GET` of a `const` object or an enum; a test through a `Set`, `indexOf`, a regular expression or a helper function that returns it is not decided. Some clients that keep the caller's method still read `UNKNOWN`, with the line that stands in the way: one that tests an object it puts together from a spread and members of its own (`{ ...others, method }` of a destructured init), one that tests a member it builds from the init's other than by copying it (`{ method: init.method?.toUpperCase() }`), tests a copy that `Object.assign` or a helper makes or names an instance's member by its method (`http[config.method](url, config)`), gives a variable a new copy of itself (`o = { ...o, method }`), or takes the method from a helper that is handed the whole init. A caller that passes no method states the client's `default_method`, so a client that always sends `PUT` keeps those rows with `default_method = "PUT"`. A default of the init parameter is asked what a spread of it would be: where a default kept in a constant, or made by a call or a spread, may name a method, a caller that gives no init is `UNKNOWN`. A spread is read through the variables and the functions of the program behind it, every `return` of them: it changes nothing where no object it can give has a `method`, and may change it where one cannot be read, such as `...getDefaults()` of a package. A helper's fallback to an empty object, as `...(extra || {})`, is read as `...extra`. A member of an object the program writes out, as `...app.defaults`, may change the method where the program writes that object under a key that cannot be read (`app[k] = v`). An object the client builds and spreads, as `{ ...config, signal }`, a `...rest` of one or what a helper builds from the init, is read as the request would read it: it keeps the caller's method where `config` does. After the caller's init it then makes the method `UNKNOWN`; before it, as in `{ ...getDefaults(), ...init }`, only for a caller that passes none. Each variable a client builds its init in is read once. A client can still be past what is read, at 20,000 values and methods: its variables take the init from each other in a circle, each assigned many times, or a method is handed on through several variables that each name their own. Its callers' method is then `UNKNOWN`, with the line of its call or of its init parameter. So it is where what the client requests with is more than 64 copies deep, from the caller's init or not: a spread, an `Object.assign`, a branch of a choice, a helper that is handed the value and a `let` or `var` given another variable add one each (`const b = { ...a }` is one).

**A class client's defaults.** A class client that spreads defaults written out in the class, as `{ ...this.defaults, ...init }`, keeps its caller's method where every value the program writes for `defaults` is written out without a `method` (an object literal in a field, in a getter with one `return` or in an assignment, or a `||` or `??` of such literals, which may spread `this.defaults` itself), and the program only spreads or copies the member, reads a member of it, writes another one (`this.defaults.headers = …`), compares it or tests it. Otherwise the method may change: a call that names no method is then listed as `UNKNOWN`. It still matches its route by path, and calls that name a method are not affected. This is so where:

- the value is given to a constructor or a maker, or comes from a call, a variable or its type alone, or the field is `declare`d, abstract or decorated;
- the member is handed to a function, aliased, destructured or returned, or its `method`, or a key that cannot be read, is written;
- the instance is handed on whole, so that anything may be written on it: `this` used as more than `this.m`, a spread, a value read by a key, `return this` or a `const` alias used for `alias.m` (as in `_.extend(this, options)`), or an instance passed to a call beside other arguments (`configure(client, options)`);
- a value is taken from the instance by no name, as `client[k]` or `Object.values(client)`, and not only read, or a write under a key that cannot be read or an `Object.assign` is made on what may hold the member;
- another use of the same name that may be this member does one of these. A use in an unrelated class, on an object of another declared type or on what a package exports (`axios.defaults`) is not this member, unless an object of another type has the `method` written onto it. A use the analysis cannot resolve, as `props.defaults.map(…)` in untyped JavaScript, counts. Of a `private` field, or a `protected` one of a class nothing extends, only the uses inside the class, those that name it and those through a cast count.

Not seen: a function handed an instance alone that writes it under a key, or copies onto it, where the program does not give its parameter the class's type; and an alias of the member taken under another type (`const q = o.defaults; q.method = "PUT"`, where `o` is declared as `{ defaults: RequestInit }`).

Callers are still read with the method they pass, though these can change it: an init made by a function not declared in the program (`init = withAuth(init)`), or by one that returns no copy of the init it is passed; a `request` method of a class instance; a new init on a request whose URL cannot be traced to the client's URL parameter; a request made by a helper that is not a configured client, unless it is the `fetch(url, init)` the helper returns, or the only request the helper makes, made by itself and under no test, with its own first two parameters as they are; a request made by a package's client that no config names (`axios.put(url, …)`), by `XMLHttpRequest`, by `fetch.apply` or with spread arguments; a second init beside a `Request` (`fetch(request, { method: "PUT" })`); an init that none of the caller's goes into and that cannot be read (`fetch(url, window.defaults)`); a choice kept in an array or in a member written later (`o.init = flag && init`); and a client whose function is not written where the client is: one made of another function (`wrap(fetch)`), or by a maker with more than one return. A client written as a call is read through the one function given to the call (`cache(async (url, init) => …)`; where that function takes nothing and returns a function, as in `useMemo(() => (url, init) => …, [])`, through the one it returns), or through the one the called function returns (`createClient(defaults)`, or a function called where it is written), and a spread of one of that function's parameters is read as what the call passes for it, also of a name or a `...rest` that an object pattern takes from it, in the parameter list (`({ baseUrl, ...defaults } = {})`) or in the body (`const { baseUrl, init } = options`); a member the call leaves out takes the pattern's default. A default of the parameter says nothing of what a call passes, and a rest of the client's own third parameter is not known, since what a caller passes there is not read.

### Written values

A URL, a method and a client are read from what the code writes: a literal, a `const`, a member of an object. A member that something writes after the object is made is not read as it was set, wherever in the frontend the write is:

- a URL that starts with it is an `unresolved_frontend_path` diagnostic, reason `url_written`, which names the member and the file and line of the write; further into a URL it is a hole, such as `/api/items/{E.id}`;
- a method is `UNKNOWN`, with an `unresolved_http_method` limitation that names the write;
- a client gives no row, and possibly a `client_not_resolved` diagnostic, which names the member or binding and the file and line of the write.

**A write** is an assignment, a `delete`, a destructuring or loop target, or a call of `Object.assign`, `Object.defineProperty`, `Object.defineProperties` or their `Reflect` forms. A key that cannot be read counts for every member of the program's own objects; on what a package gives (`axios[name] = …`) a write counts only for a member its key is known to name: written there, held by a constant, or one of a written-out list (`for (const m of ["get", "post"]) axios[m] = …`). A key that is the variable of a loop over a list of names written out (`for (const k of ["json", "timeout"]) delete o[k]`, or the list's `forEach`) counts for those names, and a `delete` under `if (o[k] === undefined)`, or after `o[k] === undefined &&`, takes nothing away.

**It counts** under the object's own name and under every other one the analysis follows: a variable declared with it, an import of it (of a package too), a member that holds it (`box.init`), `this` in its own functions, a branch of `? :`, `||`, `??` or `&&`, an `await`, a parameter default, `arguments[n]`, `rest[n]` of a rest parameter, and the parameter of a frontend function that a call hands it to, `f.call(…)` and a function called where it is written included.

**Not counted:** writes of other members; writes in test files; a value given only where the object lacks the member, when it has it (`o.method = o.method || "GET"`, `||=`, `??=`, `if (!o.method) …`); `o.f = o.f.bind(o)`; a write of the method the object already gives, such as upper-casing it; and a write on a literal frozen where it is made (`Object.freeze({ … })`), though its nested objects stay writable and a write before a later freeze counts. Handing the object to a function that does not write the member, or to a package, changes nothing.

**A member given later.** A request member of an `instance` client that the object is made without (`const api = {}`, a function, an object literal that spells other members) and that the program writes in one place only is defined there, not rewritten: `api.get = …` is a row at `api.get(url)`, also where the write is under a condition or in a function, since a call before it requests nothing. A second write, a write over a member the object is made with or may be (a spread, a computed key, a class instance, what a call gives) or over a package's member counts as above.

Values that take each other in a circle are read until nothing more is found. One case is not read to the end: a loop that follows a link through more than about 120 nested objects, as `node = node.next` would. What is left unread may be any object, so a write then makes a method `UNKNOWN`.

**Parameters and variables.** A parameter that its function assigns again is read as its argument with what the assignments put around it: `p += "?" + query`, `` p = `${p}/${id}` `` and `p = "/v2" + p`. An assignment counts only where it may run before the read: not after it, not under an `if` that another argument, left out or written out, keeps from running (`if (id) …` without `id`), not in a branch that returns, and not where a test of the parameter itself says no (`p.startsWith("/")`, `p[0] !== "/"`, `p.endsWith("/")`, `p.includes("?")`; `p = p || v` and `if (!p) p = v` for an argument that is not empty). Where a test is not decided, an addition gives both readings, and one in a loop or a callback is a hole after the argument. A URL is `url_assigned`, a diagnostic that names the assignment, where the assignment may give a value the old one is no part of (`p = p.replace(…)`), or puts a prefix on it that may not run or runs in a loop. Only parameters are read this way: a `let` that is added to is a hole. A member is not read through a variable that may hold another object by then (`let E = A; E = B; fetch(E.url)`). A function's `return` that the arguments of a call keep from running gives that call no URL.

**Global scripts** share one scope. A name that several of them declare with different values is read from the file's own `const`, `let` or `class`, and is not read in a file without one.

**Not followed.** The value is then read as it was set, so a row can be wrong:

- a write through an array, a loop variable, a callback's parameter, what a function returns, a constructor argument, a class field, a destructured parameter, `...arguments` or a rest handed on whole, a member of a parameter's member (`p.v1.a = …`), or a variable assigned after its declaration;
- a write by `eval`, through a computed `import()` or a name published on the global object, or by code outside the frontend;
- outside strict mode, an assignment to `arguments[n]`, which changes the parameter;
- a `readonly` field written through another instance, or an enum member written (TypeScript refuses both);
- a global `fetch` that the page replaces, which is still read as `fetch`: what the replacement does to the URLs and methods it is given is not applied to them.

### Method clients

A `method` client names one method of a class, for a class whose methods build a path and hand it to one request method:

```toml
[[frontend.clients]]
kind = "method"
module = "frontend/src/api/items.ts"
export = "ItemsClient"
member = "request"
```

```ts
export class ItemsClient {
  private readonly itemsUrl: string;
  constructor(options: { projectId: string }) {
    this.itemsUrl = `/projects/${options.projectId}/items`;
  }
  getItem(id: string) {
    return this.request(`${this.itemsUrl}/${id}`);
  }
  private request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
```

The route analysis reads the calls of `request` inside the class, so `getItem` is one call, `GET /projects/{param}/items/{param}`, read where `getItem` builds the URL, not where its callers pass `id`. A caller of `getItem` is still found as a consumer of that call. What it reads:

- **Fields.** `this.itemsUrl` in a URL is the value its one write gives, here the constructor's template, with `options.projectId` a hole. A field is read when it is `readonly` or `#private`; it is written once, by its initializer or by one top-level statement `this.f = …;` of the constructor; nothing can read it before that write (no `return` before it, and `this` is only assigned to a field, never read, in what runs before it); and its class has no `extends` clause, no non-test subclass (one that extends it through a `const` alias counts, and so does any other use of the class as a value when a non-test class extends a base the analysis cannot name, such as a mixin's parameter: see `client_subclassed` below), and no use of `this` other than `this.name` (`this.constructor`, `this[key]`, `f(this)` and `K.prototype` are others). A `#private` field is also refused when the class writes it through another instance (`other.#itemsUrl = …`). A parameter property (`constructor(private readonly base: string)`) is a hole. A field that fails any rule is a hole, so a URL that starts with it is `url_not_static`.
- **Private forwarders.** A client call inside a private method (`private` or `#name`) whose URL or init comes from that method's parameters is read at each call of the method inside the class, with the location and callee of that call, and the URL and method as they are there. A private method that is never called makes no request. The method is not followed, and its inner call is `url_not_static`, when it is also used as a value (`.then(this.send)`), reassigns the parameter, or sits in a class that lets `this` escape. This holds for every client kind: see [How the frontend analysis works](analysis.md#how-the-frontend-analysis-works).
- **Public forwarders.** A public method that passes its URL on (`get(url) { return this.request(url) }`) is not followed, since its callers are outside the class. Configure it as a `method` client too: its inner call is then its own request, and each call of `get` is read.
- **Private members.** TypeScript refuses a call of a `private` member and `#name` cannot be written outside its class, so a call of that name outside the class through a receiver TypeScript types (not `any` or `unknown`, and with no string index signature) that the checker cannot resolve is taken to be some other object's, not a `client_not_resolved` diagnostic; so is a call on a platform value (`new URLSearchParams(q).get("x")`, `res.headers.get("x")` of a `fetch` response, `new Map().get(k)`). A public member keeps that diagnostic, and through `any`, `unknown` or an index signature a private one gets it too, since TypeScript refuses nothing there: give the receiver a type that lacks the member (or is the client class), or rename the private member so no other object's method shares its name. In a JavaScript file nothing refuses the call, and nothing checked a type, so there a call of a method client's member counts only through the `this` of its class, `new` of the class (`new Api().get(url)`) or a `const` made by it, or a default export that is one. The class is named by itself or as a member of a module (`new lib.Api()`), imported or `require()`d, and not through a copy (`const K = Api`) or an export that is written a second time. Write `const api = new Api(); api.get(url)` with `Api` as imported; any other receiver is a `client_not_resolved` diagnostic, and so is a call of a member that JSDoc marks `@private`. JSDoc proves nothing in a JavaScript file: not `@type`, `@param`, `@typedef`, `@private` or `@readonly`.
- **Typed receivers.** In TypeScript the checker's type proves a receiver, and TypeScript types are structural: a value of another class with the same members can be given that type (`const c: ItemsClient = new Other()`), and its calls are read as the client's. A receiver written as one of several classes (`new (c ? ItemsClient : Other)()`, `c ? new ItemsClient() : new Other()`) is a `client_not_resolved` diagnostic.

It refuses, with an `unparsed_frontend_callsite` diagnostic (`unresolved_frontend_path` where the reason is about the URL), when a class or a call cannot be read:

| Reason | When |
| --- | --- |
| `client_subclassed` | A non-test class extends the client's class, at its `extends` expression: a subclass may override the member. No call of the client is read. When a non-test class extends a base the analysis cannot name (a parameter, a `let`, a call, an element access: a mixin `class extends Base`, `extends base()`), any use of the client's class as a value other than `new K`, `export default K`, `x instanceof K` and `export { K }` is reported instead, at that use, since the class may reach that base. An `extends` of a class imported from a package (`React.Component`) or of a standard global (`Error` and its subtypes, the `HTML*Element` classes, `Element`, `Node`, `EventTarget`, `Event`, `CustomEvent`, `Array`, `Map`, `Set`, `WeakMap`, `WeakSet`, `Promise`, `Object`) is not such a base; any other name that nothing declares is, since a file may assign it to `globalThis`, and so is an import that no file satisfies but a `paths` pattern or a relative path names. A subclass in a test file is a test double and is ignored. |
| `dynamic_member` | The class reads `this` with a computed key (`this[name](url)`), at each such access: it may call the client. The other calls are still read, and a field is not proven in that class. |
| `client_ambiguous` | The class declares both a static and an instance member named `member`, at the class name. Nothing is resolved. |
| `url_not_static` | A call's URL starts with a value the analyzer cannot read: a field that fails a rule above, a parameter of a public method that is itself the URL, or a forwarder that is not followed. |
| `url_written` | A call's URL reads a member that the program writes, for every client kind: see [Written values](#written-values). |
| `url_assigned` | A call's URL starts with a parameter that its function assigns again, so what it starts with is not known: see [Written values](#written-values). |

A `member` the class does not declare, or a class that `module` does not export or declare, is `frontend_client_module_missing`. So is a class expression (`const Api = class { … }`): write `class Api { … }`.

URL builders are found in the modules of the configured clients: exported functions whose every return is a path. A builder call outside a client call is a consumer of its path; inside a client URL it contributes to the URL.

## `[frontend.pages]`

| Key | Meaning |
| --- | --- |
| `kind` | `none` (default), `next-app` or `react-router`. |
| `modules` | Required for `react-router`, rejected otherwise: the files whose `<Route path="…">` elements define the pages. |
| `public_dir` | Every file under it is served at its path below it, and counts as a page. |

`next-app` reads pages and route handlers from the `app/` tree under `frontend.root`, or from `src/app/` when there is no `app/`, as Next.js does (with both, Next.js reads `app/` alone). The docs check counts a directory when git tracks a file in it; an `app` that is a symlink or a submodule, checked out or not, leaves the pages unread (`next_app_unread`), so a path only a page could match is `not_checked`. `init` decides from the files git sees, tracked or not, and notes when an `app/` hides pages under `src/app/` (`page.*` and `route.*` files with a `.ts`, `.tsx`, `.js` or `.jsx` suffix; `(group)` and `@slot` directories do not appear in the URL, a `_private` directory is not routable; `[id]` is a parameter, `[...rest]` and `[[...rest]]` catch the rest). `react-router` reads the string-literal `path` of every `<Route>` in `modules` through the TypeScript helper (so it needs Node.js or Bun, and TypeScript), joins nested paths onto the nearest enclosing route's, and understands `:id`, optional `:id?` (the page with and without it) and a trailing `*`. See [React Router limits](analysis.md#react-router-limits).

## `[symbols]`

`primary_prefixes`: repository-relative path prefixes whose definitions rank first in `symbol_resolve` (see [Symbols](#symbols)).

## `[docs]`

| Key | Meaning |
| --- | --- |
| `scope` | Required and non-empty, unless the table holds only `rules`, `ignore` and `home_paths` entries (no `route_prefixes`, no `reachability`): then it is omitted and only the agent files are checked. Globs of the Markdown files to check, if git sees them. The [agent instruction files](docs-check.md#references-in-agent-files) are checked as well, whatever `scope` says. |
| `route_prefixes` | Prefixes a mention may add or omit: with `["/api"]`, a doc may write `GET /items` for the route `/api/items`, or `GET /api/items` for an unprefixed one. Each starts with `/` and does not end with one. |
| `reachability` | Optional table `root`, `include`, `exclude`. Docs matching `include` (and not `exclude`) must be reachable from `root` through links, else they are `orphaned doc` findings. Without the table there is no orphan check. |
| `rules` | `[[docs.rules]]`: `paths` (globs), `checks` (a subset of `links`, `paths`, `routes`, `symbols`, `commands`; `scripts` was renamed `commands` in 0.3) and a required, non-empty `reason`. A doc gets every check unless the first rule whose `paths` match it names fewer. `checks = []` turns every check off for verbatim archives, generated docs and vendored material: such a doc is not an orphan either, while links into it still resolve and its own links still make other docs reachable ([per-directory rules](docs-check.md)). A doc none matches that is a changelog (a file named exactly `CHANGELOG`, `CHANGES`, `RELEASES` or `RELEASE-NOTES` in any letter case, `HISTORY` or `NEWS` in capitals, with an optional version suffix, or under `release-notes/`; never an agent or instruction file) gets `links` only; a rule of your own that matches it replaces that default. A rule of your own applies to an agent instruction file too: `paths = ["vendor/**"]`, `checks = ["links"]` opts a vendored or nested `AGENTS.md` out of the other checks. [Generated regions](docs-check.md#generated-regions) are not a check: a region's markers opt its doc in, whatever `checks` says. |
| `ignore` | `[[docs.ignore]]`: `file`, `kind` (`link`, `path`, `route`, `symbol`, `command` or `file_claim`; `script` was renamed `command` in 0.3), `text` and a required `reason`. Suppresses the failing references of that kind in that file whose text, as written, equals `text`. A `file_claim`'s text is the doc's own slice from the first span's opening backtick to the last span's closing one, so copy it from the doc line (`` `Settings` is defined in `./app/config.py` ``); whitespace runs count as one space, in the doc and in the entry. An entry that suppresses nothing is itself a finding. |
| `home_paths` | Optional table of `"~/prefix" = "directory"` pairs: a `~/` mention under a key is checked as the repository path under that directory, from the repository root only, the longest key first (`"~/code/sample" = "."`, `"~/.config/sample/rules" = "rules"`). A key starts with `~/`, names at least one segment, and has no empty, `.` or `..` segment, no trailing `/` and none of `$ * ? [ { \`; a value is a repository-relative directory (`.` is the root) that `config-check` finds in the checkout. A `[docs]` table that holds only `home_paths` needs no `scope`. See [Home paths](docs-check.md). |

## `[agents]`

Optional. The agent instruction files at their conventional locations are checked without it, their references too, whether or not the config has `[docs]`; the table only adds to that. See [Agent instruction files](docs-check.md#agent-instruction-files).

| Key | Meaning |
| --- | --- |
| `skill_dirs` | More Agent Skills roots, each holding `<name>/SKILL.md`, held to the Agent Skills rules; every `.md` inside such a skill directory is an agent instruction file. Repository-relative; a conventional root (`.claude/skills`, `.github/skills`, `.agents/skills`) or `.` is an error, and a directory listed twice counts once. |
| `strict` | `true` adds this repository's policy to the checks: every `.claude/rules` file is scoped (frontmatter with `paths`, no `applyTo`), the Agent Skills rules apply to every skill root, every directory under a skill root holds a `SKILL.md`, and frontmatter that is not clean YAML and repeated keys are reported. Default `false`. |
| `launcher` | The command prefix the generated [agent texts](agents.md) show before `doc-check` and `doc-impact`, default `stack-intel` (for example `uv run stack-intel`). `init` sets it to `uvx -p 3.14 'stack-intel[locked]@latest'`, the latest release with its locked dependencies, which needs no change when a release comes out; a later `init` moves it from the versioned spelling 0.3.0rc6 wrote, and to a new `-p` when the backend's Python changes ([How `init` runs it](install.md#how-init-runs-it)). One printable line without a backtick, since it is shown in a code span. A long launcher makes the cards longer; `doc-sync` warns when one goes over its budget. The MCP server watches this value: when it changes, every reply says to restart the server (see [the restart rule](analysis.md#freshness-and-the-restart-rule)). A new release changes nothing here, so it needs no restart. |
| `tools` | What the generated [routing block and cards](agents.md#commands-instead-of-mcp-tools) name: `"mcp"` (the default) names the MCP tools, `"cli"` names commands, after a line that states the launcher once. The MCP instructions are the same with either. Any other value is an error. |
| `instruction_map` | `file` and `heading`: a section whose ``- `label`: `glob`, …`` lines must equal the `.claude/rules` files' stems and their `paths` exactly. |

`rules_dir` and `skills_dir` were removed in 0.3; `config-check` says what replaces them.

## `[[registries]]`

A registry is a set of named entries the code builds by convention rather than through a framework: each call to a constructor that passes a key (`PluginSpec(name="search", …)`), or each class that implements a Protocol and holds a key value (`format = "csv"`). Each `[[registries]]` entry names one; Python files anywhere in the repository are its scope, with or without `[backend]`.

| Key | Meaning |
| --- | --- |
| `name` | Required. The registry's name: letters, digits, `-`, `_` and `.`, unique among the entries regardless of letter case. |
| `constructor` | The class whose calls are the entries; the key is an argument of the call, by keyword or by position. |
| `protocol` | The Protocol whose implementers are the entries; the key is a member of each class. |
| `key` | Required. The argument or member that holds an entry's key; a Python identifier that is not a keyword, in NFKC form (as Python reads identifiers). |

Exactly one of `constructor` and `protocol` is set. Either is a class name, the class's qualname matched anywhere in the repository (`PluginSpec`, or `Outer.Inner` for a nested class), or `module:Qualname` (`pkg.plugins:PluginSpec`), which names the module too, for a name that two classes share. A dotted name without `:` is a qualname, never a module path: to name the module, write `module:Qualname`. No segment may be a Python keyword. `config-check` reports a missing `name` or `key`, both or neither of `constructor` and `protocol`, a `name` already used (in any letter case), a `key` that is not an identifier or not in NFKC form, a target of any other form and an unknown key, each naming the key and the entry (`[[registries]] #2`). An edit to the entries alone keeps the symbol index that `symbol_resolve` and the docs check read.

`config-check` also checks what each entry means against the repository's Python classes, and exits 1 with one line per entry that fails, `<config>: [[registries]] #1 "plugin": constructor "PluginSpec" names 2 classes (a.py:3, b.py:9); write module:Qualname`: a target that names no class or several, a `protocol` that is not a Protocol, a `key` that is not a member of the Protocol (the line lists the members), and a `key` the constructor does not take. A constructor takes the parameters of the nearest `__init__` in its lineage (any key, with `**kwargs`, and a positional-only one), or the fields of a dataclass or NamedTuple, the annotated class attributes of its lineage, less each `field(init=False)`. When those come from somewhere it cannot read, such as a base outside the repository with no `__init__` in the repository or in a dataclass's lineage, a class keyword or a class decorator other than `dataclass`, the key is accepted and `config-check` prints a line, `<config>: [[registries]] #1 "plugin": not checked: PluginSpec's parameters come from pydantic.BaseModel`. The [`registry_lookup`](tools.md#registry_lookup) tool answers which class or call provides a key, by the rules in [Registries](analysis.md#registries).
