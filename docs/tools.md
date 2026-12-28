# Tools

| Tool | Use it for | Default `limit` |
| --- | --- | --- |
| `di_deps` | The dependency chain of a route: app, router and include guards, route-decorator guards, handler parameters and the transitive closure. With no `handler` or `path`, every dependency target. | 50 |
| `di_reverse` | Blast radius of a dependency: every route using it, labelled `direct`, `route decorator`, `router`, `app` or `transitive`, in compact rows grouped by router (`detail=true` gives a full line per route). | 50 (across groups) |
| `route_match` | Frontend call to backend handler, or the reverse. With no arguments, a coverage summary. Falls back to the orphan lists when the handler, function or path exists but is unmatched. `consumers=true` adds who uses the function around each matched call. | 50 |
| `route_unmatched` | Backend routes with no frontend caller, and frontend calls with no backend route. | 50 per side |
| `jsx_usage` | Every JSX render site of a component. | 50 |
| `symbol_resolve` | Ranked definitions of a same-name symbol across the repository's Python and frontend TypeScript/JavaScript. | 20 |
| `symbol_refs` | Where a Python, TypeScript or JavaScript name is used, who calls it, and what a rename would touch: the sites `ty` or the TypeScript compiler proves, then every other place that spells the name. | 12 files |
| `protocol_implementers` | Which classes implement a Python Protocol, as ty decides assignability: explicit and structural implementers, Protocols extending it, undecided classes and near misses with the members that fail. With no `protocol`, every Protocol and its members. | 20 per list |
| `registry_lookup` | Which class or call provides a key of a configured [`[[registries]]`](configuration.md#registries) entry, where its value is written and where the provider is wired in, with every binding whose key is not proven. With no `key`, each registry's counts, or one registry's entries. | 50 per list |
| `doc_refs` | Docs that mention a file, route or symbol, each mention with its line and docs-check status; or, for a doc, its links, code references, the docs linking to it and whether the reachability root reaches it. | 50 per list |
| `status` | Health: completeness, cache freshness, stale analyzer code, git SHA, Python, the config, the frontend toolchain (the JavaScript runtime and TypeScript), diagnostics, limitations; `load_counts=true` adds DI and routes counts. | |
| `refresh` | Drop every cache and rebuild DI and routes. Troubleshooting only: caches refresh themselves, and refresh does not reload analyzer code. | |

Every tool returns text by default and accepts `output_format: "json"`. Tools are registered with `structured_output=False`, so clients get one text result, not a second `structuredContent` copy. An error body (see [Response contract](#response-contract)) is sent with the MCP result's `isError: true`; the text is the full error body in the requested format.

**Arguments** are typed: the input schema lists every accepted value of `match` (`exact`, `suffix`, `contains`, `auto`), `side` (`backend`, `frontend`, `both`), `method` (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`, `TRACE`, `WS`), `kind` and `output_format`, and the bounds of `limit` (an integer `>= 0`, or `null` for every row) and of the required names (non-empty). The tools repeat these checks before any analysis, together with three a schema cannot express, in this order: a whitespace-only name, `method` without `handler` or `path` (`method needs handler or path`), and a `root` outside the repository.

**Argument names are checked too.** A name a tool does not declare (`hanlder=`) is an `invalid_argument` (`Unknown argument 'hanlder' for di_deps. Allowed: …`) listing the tool's arguments in `allowed`, instead of being dropped and answered as if it were absent. A value the schema refuses (`limit=-1`, an enum value it does not list, a missing required argument) gets the same `invalid_argument` body, in the requested `output_format` and with `isError`.

**Line numbers.** A backend `file:line` is the handler's `def` line, never a decorator. A frontend call shows `[file def D · call C]`: the start of the enclosing function and the call inside it, collapsed to `[file:C]` when they coincide or when the call is not inside a named function. All paths are repository-relative POSIX paths. Lines break at `\r\n`, `\r` and `\n` only, as editors and `rg` count them, and columns are 1-based code points.

**Files.** Walks use git-visible files only and skip `node_modules`, `__pycache__`, `.next`, `dist`, `.venv`, `venv`, `.tox`, `.nox`, `.yarn`, `.git` and symlinks at any depth. Every other dot directory is read like any directory, except by the route scan, which reads no dot directory: agent skills, CI scripts and Storybook make none of the app's requests. Build output (`coverage`, `out`, `build`, `playwright-report`, `test-results`, `storybook-static`) is skipped only directly under the frontend root, so a route segment like `app/build/` or a backend `coverage` package is still analyzed. Every file of the repository that is read must be a regular file of at most 64 MiB. A symlink is followed only to a regular file, and for docs, code files, the lock, the version file and the library capture only to one inside the repository, through a symlinked directory too (the config and the version pin the server watches may point anywhere), so one that is dangling or names a FIFO, a device or a file outside the repository is never opened and counts as unreadable, as a larger file does. The TypeScript helper reads frontend sources and tsconfig files itself, bounded only by its timeout.

**Truncation** is always stated, with the way to see the rest: `… 136 more routes; pass limit=186 (or null) to see all, or narrow with path, handler or frontend_func`. Every JSON reply that lists rows carries `omitted` (0 when nothing was cut), and the full count of each list `X` sits beside it as `X_count` in the singular (`match_count`, `usage_count`, `candidate_count`, `dependency_function_count`, `backend_only_count`); `di_reverse` counts its routes across groups as `route_count`.

**Output budgets.** A reply that leaves a row out says so, and a default reply fits a text budget as well as the row limit. While `limit` is the tool's default, the text stops adding rows once it would pass its budget, and ends with the note above. An explicit `limit` returns exactly that many rows (even `limit=50` when 50 is the default: only a call that gave no `limit` is budgeted), and `limit=null` returns every row. The JSON is capped by `limit` only.

| Tool | Default `limit` | Text budget (characters) |
| --- | --- | --- |
| `route_match` | 50 | 3,000 |
| `route_unmatched` | 50 per list | 4,000, shared by the lists |
| `di_deps` | 50 | 4,000 |
| `di_reverse` | 50 | 6,000 |
| `jsx_usage` | 50 | 3,000 |
| `symbol_resolve` | 20 | 2,000 |
| `symbol_refs` | 12 files, or 12 callers | 2,000; 1,500 for `view="callers"` |
| `protocol_implementers` | 20 per list | 3,000, shared by the lists |
| `registry_lookup` | 50 per list | 4,000, shared by the lists |
| `doc_refs` | 50 per list | 5,000 |
| `status` | | 3,000 |

**JSON keys are stable per tool.** Every reply of a tool has the same keys whichever way it was answered; a key that is not part of the answer is `null` (or `[]` for a list such as `matches`, `hints` or `suggestions`). The exceptions are the modes a tool switches into when called without a query: `di_deps` with no `handler` or `path` lists dependency targets (`dependency_functions`, `dependency_function_count`), `route_match` with no `path`, `handler` or `frontend_func` returns the coverage `summary`, and `protocol_implementers` with no `protocol` lists every Protocol (`protocols`, `protocol_count`).

**Name matching is exact.** A name that matches nothing gets up to three close-name suggestions; nothing is matched fuzzily.

## Commands for the tools

`route_match`, `route_unmatched`, `di_deps`, `di_reverse`, `symbol_resolve`, `protocol_implementers` and `registry_lookup` are also [commands](commands.md), for an agent without the MCP server: `stack-intel di-reverse get_db` prints what `di_reverse` with `dep_function="get_db"` returns. A command is the tool's name with dashes, and its options come from the tool's arguments: a required argument is positional, an optional one is `--its-name` (`--file-hint`), a boolean is a switch (`--consumers`), `limit` takes a number or `all` (for `null`), and `--json` is `output_format="json"`. An option left out gets the tool's default, so a default `limit` keeps its text budget. Standard output is the reply, with control characters escaped as for [every command](commands.md); `--help` lists the options. The exit code is 0 for a reply and 2 for an error body (the reply the server sends with `isError`) or a usage error. Each run starts a new process, so a route or DI command builds its model anew every time (seconds on a backend of a few hundred routes), where the server answers from its cache. `symbol_refs` already has a command, [`refs`](commands.md).

## `di_deps` / `di_reverse`

`handler` matches a handler's short name or its exact `module:qualname` id. `di_deps` lists each route's dependencies per layer (`App deps`, `Router deps`, `Route deps`, `Direct deps`) and the closure (`All deps`). When a handler or path exists but not for the requested `method`, the reply says which methods exist (`list_items exists for GET; none for PUT.`). With no arguments it lists every dependency target, sorted by name and module, with the full id where two targets share a name.

```
DELETE /api/items/{item_id}  →  delete_item()  [backend/shop/main.py:20]
  App deps:     (none)
  Router deps:  current_user
  Route deps:   require_role(admin)
  Direct deps:  get_session
  All deps:     current_user, get_session, require_role
```

`di_reverse` matches `dep_function` against, in order, an exact `module:qualname` id, an exact short name (for a factory call written `name(arguments)`, the name: `require_role("admin")` matches `require_role`, and arguments are not filtered), and an exact guard alias. Text with a `(` that is not a whole `name(arguments)` call (`get_db(x`) is an `invalid_argument`. When `limit` cuts a group, the note names the limit that shows every group, because the limit is shared. When several definitions share the name, the reply has one group per definition, each with its own file, line and routes; nothing is merged. A route that gets the dependency in several ways is labelled with the first that applies, in the order `direct`, `route decorator`, `router`, `app`, and otherwise `transitive`.

With a [library capture](analysis.md#library-routers-and-dependencies), a dependency of installed code is a target of kind `library`, shown with its distribution and the definition (`OAuth2PasswordBearer  [fastapi 0.162.0 fastapi/security/oauth2.py:536]`), and an external binding the capture filled shows the expression it is bound to and its captured sub-dependencies (`current_active_user (external) … = fastapi_users.current_user(active=True)`). The route a library defines shows its handler as `me()  [backend/app/main.py:170 · fastapi-users 15.0.5 fastapi_users/router/users.py:46]`: the repository `include_router` that mounts it, then where the library defines the handler. An instance of a FastAPI security class (`Security(HTTPBearer())`, or a module-level `bearer = HTTPBearer()`) needs no capture: it is a `library` target or an `external` binding with no sub-dependencies and no limitation; without the distribution and definition a capture adds, a `library` target shows the module that defines it (`HTTPBearer (library)  [installed fastapi.security.http]`) ([which classes](analysis.md#how-the-backend-analysis-works)).

```
get_session  [backend/shop/deps.py:4]  shop.deps:get_session
  Kind: function
  Sub-deps: (none)
  Transitive: (none)
  Routes using it (4: 3 direct, 1 transitive):
    /api/items  (4)
      GET /api/items  ← direct
      GET /api/items/{item_id}  ← direct
      DELETE /api/items/{item_id}  ← via require_role
    … 1 more routes; pass limit=4 (or null) to see all, or narrow with dep_function (an id, or a more specific name)
```

The rows are compact: `METHOD /path  ← <how>`, under a line per router with the path prefix its routes share and their count. `<how>` is `direct`, `route decorator: <as declared>`, `router: …`, `app: …`, or, for a dependency a route reaches through another, `via a → b`: the dependencies from one the route declares to the one before the target (`via_path` in JSON, empty for a use the route declares itself, with `router`, the id of the router that registers the route). `detail=true` gives one line per route instead, with the handler and its `def` line: `GET /api/items  →  list_items()  [backend/shop/main.py:10]  (direct)`.

## `route_match` / `route_unmatched`

The summary reports `Backend routes`, `Frontend calls` (non-test, with the number of test-file calls skipped), `Matched routes` (backend routes with at least one caller), `Matched calls` (frontend calls with a backend route), `Match rows` (route/call pairs) and `Coverage` (matched routes over backend routes; `n/a` while the analysis is incomplete). A `possible` match is marked `(possible: <reason>)` in text; see [Matching](analysis.md#matching).

**Library routes** (routes installed code adds, known through a [library capture](analysis.md#library-routers-and-dependencies)) match calls like any route, but are kept out of `backend_routes`, `backend_only` and coverage: the repository neither owns them nor decides whether they are called. The summary counts them apart (`Library routes: 8 (3 matched)`; `library_routes`, `matched_library_routes`) and the JSON lists them under `library_routes`; every route row has `library`, `null` or `{dist, version, file, line}`. For such a row `file` and `line` are the repository's `include_router` call.

`path` matching for these lookups:

| `match` | Rule |
| --- | --- |
| `exact` (default) | Equal after dropping the query string and replacing every parameter with `{}`, so `/items/{id}` finds `/items/{item_id}`. A trailing slash is significant when the app sets `redirect_slashes=False`; the reply says when the other spelling exists. |
| `suffix` | Exact, or the candidate's last path segments equal the query's segments: `/roles` finds `/api/auth/roles` but not `/userroles`. |
| `contains` | Substring of the backend path, the frontend path or the frontend source text, with every parameter in both written as `{}`. The query string is kept. |
| `auto` | Exact or suffix. |

```
GET /api/items
  Backend:  list_items()  [backend/shop/main.py:10]
  Frontend: GET "/items"  loadItems()  [frontend/components/ItemList.tsx:3] via api
```

When nothing matches but the handler, function or path exists, the reply falls back to the unmatched entries that fit the query, under the same JSON keys as `route_unmatched` (`backend_only`, `backend_only_count`, `backend_omitted`, `backend_only_confirmed`, `backend_only_gaps`, `backend_only_string_referenced` and their `frontend_` counterparts). In JSON, `frontend_calls` has one row per call and URL variant (a call whose URL has two evaluated variants gives two rows), while `summary.frontend_calls` counts distinct calls. Calls in test files are left out of `frontend_calls` and matching, and counted in `summary.test_calls_skipped`.

**Every route figure says how far it can be trusted.** Some findings mean the analysis may differ from the app, and each kind of finding has a known effect on the figures:

| Effect | Findings | Can move |
| --- | --- | --- |
| Calls missed | frontend `list_failed`, `stat_failed`, `read_failed`, `decode_failed`, `parse_failed`, `analysis_failed`, `frontend_client_module_missing`, `unparsed_frontend_callsite`, `unresolved_frontend_path`, `typescript_syntax_error` (the recovered tree can swallow the rest of a file), `unscanned_import` | calls and matches up, backend-only down, frontend-only up |
| URL variants dropped | `url_variants_truncated` | matches up, backend-only down, frontend-only up |
| Calls misread | frontend `decode_failed`, `typescript_syntax_error` | every match and orphan figure, either way |
| Routes missed | backend `list_failed`, `stat_failed`, `read_failed`, `decode_failed`, `parse_failed`, `analysis_failed`, `unresolved_app`, `routes_capture_stale`, `unresolved_include`, `unread_router_change`, `unresolved_route_router`, `opaque_router_call`, `asgi_mount`, `unsupported_route_registration`, `unsupported_router_argument`, `router_include_cycle` | routes, matched calls and backend-only up, frontend-only down; matched routes, match rows and coverage either way |
| Calls unplaced | `unplaced_hole_call` (a frontend-only call whose hole may hold `/`) | matched routes, calls, rows and coverage up; backend-only and frontend-only down |
| Strings unread | `string_search_unread` | backend-only down |
| Callers unread | `unread_caller` | backend-only down; matched routes and coverage up |
| Clients unread | `unread_client` | what calls missed moves |
| Named apart | the routes listed under `backend_only_string_referenced` (some may be unused) | backend-only up |
| Routes misplaced | `unresolved_route_path`, `unresolved_route_prefix`, `unresolved_include_prefix`, `unresolved_mount_path` (the route is kept under an `<unresolved: …>` path that matches no call) | matched calls up, frontend-only down; the rest either way |
| Routes changed | `opaque_router_change`, `custom_router_class`, `recursive_router_call`, `router_call_limit`, `unimported_router_change`, `unresolved_lazy_modules`, `library_capture_stale` | every route-based figure, either way |
| Calls caught by a mount | every routes-missed finding but `unresolved_route_router` and `router_include_cycle`, `unresolved_mount_path`, and `mount_shadows_route` | matches and coverage down, backend-only and frontend-only up: a mount takes every request under its path |

Not counted: `unresolved_http_method` (an unknown method matches any route), `unresolved_prop_value` (kept as a possible variant), routes judged not live (`unmounted_router`, `deferred_router_mount`, `deferred_route_registration`), routes kept although they may not run (`conditional_router_mount`, `conditional_import`), `unresolved_route_methods` (ANY), `unresolved_redirect_slashes` (True) and DI-only findings.

A figure is then `exact`, `at_least`, `at_most` or `unbounded`, and never past its ends: a count cannot fall below 0 and coverage cannot pass 100%. The summary's JSON carries `summary_bounds` for `backend_routes`, `frontend_calls`, `matched_routes`, `matched_calls`, `match_rows`, `backend_only`, `frontend_only` and `coverage_pct`; text marks each figure that is not exact `(at least; see below)`, `(at most; see below)` or `(not bounded; see below)` and names the findings below, one line per effect.

**Orphans are confirmed or not, complete or not.** An orphan list is *confirmed* when no finding can take an entry off it (a missed or misread call, or a route at another path, can give a backend-only route a caller), and *complete* when no finding can add one. Every `route_unmatched` reply, every `route_match` orphan fallback and the summary carry `backend_only_confirmed`, `backend_only_count_bound` and `backend_only_gaps` (the findings that can move the list, as `{"kind", "file", "line", "message"}`) and their `frontend_only_` counterparts. Text heads such a list `Backend-only routes, not confirmed (N):`, `…, may be incomplete (N):` or `…, not confirmed and may be incomplete (N):`. Matched pairs are always kept. An `unresolved_include` with a known `prefix` is named in these notes, in the flags and in the `…_gaps` lists only for what it could affect. For a path-specific `route_match` (the not-found text included), the asked path or the paths found must be under the prefix, by the rule above. For `route_unmatched`, the frontend-only list names it when one of its calls is under the prefix (it could have a route there), or when any call the scan found is (it could catch a call that matches now); the backend-only list always names it, because a route it hides may sit anywhere under the prefix. An include with no known prefix is named everywhere. The leftover gaps decide the flags: a frontend-only list with no include left to name is `confirmed`.

**A backend-only route is confirmed when no analyzed call can reach it and no string in any searched file that could send a request names it** (the whole path, the base-relative path, a prefix, an assembled URL or a `url_for`; the forms and their limits are in [Strings that name a route](analysis.md#strings-that-name-a-route)). A place that only mentions the route, such as a doc, a test or a comment ([which](analysis.md#strings-that-name-a-route)), is no caller: the route stays on the list, with those places in the row's `mentions`. This is evidence, not proof: a URL computed at run time in a way the search does not model can leave a used route confirmed. A route some string names is listed apart, under `backend_only_string_referenced` (count `backend_only_string_referenced_count`, cut rows `backend_string_referenced_omitted`), with each string's `{"file", "line", "kind"}` (`kind` is `path`, `prefix`, or `name` for a `url_for("<handler>")`) in `strings`; text heads it `Backend only, but named by a string (N):` and names up to three strings per route. It is a candidate: the string may be a URL the browser follows, or an unrelated mention. In the summary, `summary.backend_only` leaves these routes out, and `backend_only_string_referenced_count` counts them (`Backend-only, named by a string: N` in text). A route that only a call with a hole over several segments reaches (`multi_segment_hole`) is matched, as `possible`, and not backend-only. `backend_only_string_referenced` is `null` when the reply does not cover the backend side.

Without the frontend (see [Requirements](install.md#requirements)), or with a `[frontend]` that has no `[[frontend.clients]]` entry, the reply makes no orphan claim and `route_unmatched` returns a `frontend_unavailable` error, since every route would look unused:

```
⚠ INCOMPLETE — the frontend was not analyzed, so frontend-derived results are n/a.

Frontend not analyzed: neither node nor bun found on PATH. Fix: install Node.js 18+ or Bun 1.4.5+ and put it on PATH, or set STACK_INTEL_NODE to its binary
No frontend consumer can be confirmed or ruled out until the frontend is analyzed.

Backend routes that fit the query (1):
  GET /api/items  →  list_items()  [backend/shop/main.py:10]
```

### Consumers

`consumers=true` follows each matched call to the code that uses it: the frontend function around the call (its *wrapper*), known by where its name is written, is asked for its callers through the TypeScript helper, all wrappers in one `nav` request under the 10 s deadline of [`symbol_refs`](#symbol_refs). The reply first decides which pairs fit its budget, the possible pairs below included, counting each `Used by` line at its most (200 characters); then it follows the wrappers those pairs name, at most 10, in order, and shows those pairs. Each pair gains a line:

```
GET /api/items/{item_id}
  Backend:  get_item()  [api/app/main.py:31]  (mounted only when ITEMS_ENABLED)
  Frontend: GET `/items/${id}`  getItem()  [web/lib/calls.ts def 3 · call 4] via api
  Used by:  2 sites in 2 files: showItem() web/pages/a.ts:4, refresh() web/pages/b.ts:4
```

The sites are the wrapper's proven references outside import statements, and the callers (at most 3, tests last) are named at their first call. Sites that are not proven are counted after them, with the `symbol_refs` call that lists them; a wrapper the helper could not prove reads `Used by:  not checked: <cause>: <detail>. Fix: <fix>`. A call at module level, in an `export default` function, in a function assigned to a member or to a name declared elsewhere (`client.list = () => …`, which the checker cannot take as a definition), or on a line where calls of the same path sit in two functions reads `Used by:  not followed: <why>`. A `Used by` line names fewer callers rather than pass 200 characters. When the cap leaves shown pairs without the line, the reply ends with `Used by: followed for the first 10 functions the pairs name; N more pairs not followed; narrow with path, handler or frontend_func.` A batch the deadline stops keeps the wrappers it finished; the rest are `not checked`. Without the TypeScript helper the match rows are unchanged and one line follows them: `not checked: consumers need the TypeScript helper (<cause>)`. An answer with no matched call says `Consumers: no matched frontend call in this answer to follow.`

A call whose hole can hold a route's literal segment matches a parameter route exactly, and the pairs keep only that reading. Yet when the hole holds the literal, Starlette sends the request to the first route, in registration order, whose path, convertors and method fit, and that can be the literal's route: `` api.post(`/items/${action}`) `` reaches a `POST /items/copy-month` registered before `POST /items/{item_id}`, or after `POST /items/{item_id:int}`, which refuses `copy-month`. Such a reading is kept only when the literal's route is the one the filled-in request reaches first; a literal route behind a `{item_id}` that takes every value is shadowed, and when an earlier route takes the filled-in request (`/s/{kind}/copy-month` before `/s/items/copy-month`) the reading is that route's. With `consumers=true` the pairs that fit the query follow the matches, under `Possible callers of a route their call reaches when a hole holds the route's literal segment:`, each `possible`, with its mount condition and its wrapper's consumers, as many as the budget leaves and then `… N more possible pairs`. The routes JSON lists these pairs as `earlier_matches`; they are in no figure and in no orphan list.

JSON gains `consumers`: `followed` (wrappers followed), `earlier_matches` (every one that fits the query), `wrappers` (`function`, `file`, `line` and `column` of its name, `status`, `cause`, `detail`, `fix`, `sites`, `files`, `callers`, `not_proven`) and `not_checked`. Without `consumers` the reply is byte for byte what it is without the argument. The reply keeps the 3,000-character budget; the helper is one process per call, about 0.3 s for one wrapper and 1 s for six on a frontend of a few hundred files.

## `jsx_usage`

Returns `file`, `line`, `column`, `snippet`, `parent_function`, `tag_kind` (`open` or `self_close`) and `is_test` for every `<Component …>` and `<Component … />` whose tag equals `component_name` exactly (member tags such as `Ctx.Provider` included). `root` (default: the frontend root) must be a directory inside the repository, or the tool returns `invalid_root`; a root inside a frontend root the checkout does not have is a `frontend_unavailable` error with `problem: "frontend_not_found"`. `include_self_close` (default true) and `include_tests` (default false: test, spec and mock files are not product usage) filter the rows, and the text header states both filters. See [JSX usage](analysis.md#jsx-usage) for the rules.

```
Found 2 JSX usages of <Row> across 1 file(s) (test files excluded):

  frontend/components/ItemList.tsx:9:7  self_close in ItemList
    <Row onLoad={loadItems} />
  frontend/components/ItemList.tsx:10:7  self_close in ItemList
    <Row onLoad={() => removeItem(1)} />
```

## `symbol_resolve`

Returns ranked candidates with `name`, `file`, `line`, `end_line`, `kind`, `scope`, `container`, `exported`, `is_test`, `signature` (the declaration header on one line, at most 300 characters, cut with ` …`: for Python the `def`, `async def` or `class` line with parameters, defaults, annotations, type parameters, the return annotation and the bases, without decorators; for an assignment `NAME: annotation = value` with the value cut at 80 characters; for TypeScript a function's header, a class's through its type parameters, `extends` and `implements`, and a variable's through its type annotation, or through the parameters and return type up to `=>` or the body when the value is an arrow function or function expression, or else `const NAME: type = value` with the value cut at 80 characters, with no decorators or comments), `language`, `score` and `file_hint_match`, `protocol_method` and `protocols` (Python methods: the Protocols whose calls may land on the method, each with `match`, `explicit`, `structural` or `undecided`, and `confidence`; see [Calls through a Protocol](analysis.md#calls-through-a-protocol)). `kind` filters by kind (`none` means any); `file_hint` is a substring or glob of the path, and a matching candidate scores 1.0. `side` selects `backend` (Python definitions anywhere in the repository, with or without `[backend]`), `frontend` (TypeScript under `[frontend] root`) or `both`. See [Symbols](configuration.md#symbols).

```json
{
  "candidates": [
    {
      "container": null,
      "end_line": 17,
      "exported": false,
      "file": "frontend/components/ItemList.tsx",
      "file_hint_match": false,
      "is_test": false,
      "kind": "component",
      "language": "typescript",
      "line": 15,
      "name": "Row",
      "protocol_method": false,
      "protocols": [],
      "scope": "module",
      "score": 0.4,
      "signature": "const Row = (props: { onLoad: () => unknown }): JSX.Element =>"
    }
  ],
  "candidate_count": 1,
  "complete": true,
  "omitted": 0,
  "schema_version": 3,
  "side": "both"
}
```

(trimmed: the envelope fields of the [response contract](#response-contract) are left out.)

## `symbol_refs`

Where a Python, TypeScript or JavaScript name is used, who calls it, and what a rename would touch, for the whole repository with its tests. `ty` proves the sites of a Python name and the TypeScript compiler those of a frontend name; every other place that spells the name is listed with why it is not proven, and nothing that spells the name is left out. How it works: [Navigation](analysis.md#navigation), and for the frontend [TypeScript and JavaScript names](analysis.md#typescript-and-javascript-names), which also lists the limits there.

| Argument | Meaning |
| --- | --- |
| `name` | A name (`current_user`), or `Owner.member`: `Class.method`, a member of an object (`accounts.list`), a property of an interface (`Account.display_name`). A plain name means the module-level definition when there is exactly one. |
| `view` | `references` (default) or `callers`. |
| `at` | `path:line` of the definition or of one use: picks one of several same-named definitions, and reaches a nested function. For a member the symbol index does not hold (a property of an interface), the line of its owner works too. |
| `file_hint` | Part of the path of the file that defines it. |
| `side` | `backend` searches Python, `frontend` TypeScript and JavaScript, `both` (default) the two: a name both define is `ambiguous` until `side`, `at` or `file_hint` picks one. With `both`, TypeScript is asked only when a TypeScript or JavaScript file spells the name. |
| `limit` | Files listed, or callers for `view="callers"`; default 12, `null` for every site. Rename impact is `view="references"` with `limit=null`. |

```text
total_price  shop/pricing.py:5
  def total_price(items: list[int]) -> int:
9 references in 6 files (whole project, from disk; ty 1.5.0)
  other code: 5 sites, 4 files
  imports: 4 sites, 4 files
  files:
    shop/reexport_use.py: 1,5,5
    shop/local_import.py: 2,4
    … 4 more files, 4 sites (limit=null lists all)
not proven: 1 site where the receiver has no known type:
    shop/dynamic.py: 9
other definitions: 4 sites of another `total_price`: Report.total_price shop/report.py:2 (2), total_price shop/shadow.py:2 (2):
    shop/report.py: 2,7
    shop/shadow.py: 2,5
not proven: 3 strings mention `total_price` (rename by hand):
    shop/__init__.py: 3
not checked: 2 sites in 1 file with a syntax error:
    shop/broken.py: 1,4
1 comment mentions it
```

The first line names the definition the answer is about: with `at` on a line of `Other.call`, it reads `Other.call` whatever name was asked. The count leaves out the definition itself. Roles are `other code`, `tests` (a test path) and `imports` (the name on an import statement). A line number appears once per site, so two uses on line 5 read `5,5`. `view="callers"` lists each calling function with the lines of its calls (`5 callers, 6 call sites`), including a call through an import under another name, then how many references are not calls. A reference in a script without an extension is listed as not proven and counted neither as a call nor as not a call, since the engine's call hierarchy does not read such a file. A call written at a site that is not a proven reference does not count, and a caller left with none is counted in `N more callers not named`, with callers in files git does not list or that are not checked.

**What is not proven.** A reply with nothing unproven has none of these lines.

| Line | The site |
| --- | --- |
| `not proven: N sites where the receiver has no known type` | an attribute (`value.name`) for which the engine knows no definition: the value is untyped, such as an untyped pytest fixture |
| `not proven: N sites the engine names no definition for` | any other identifier without a definition, such as the capture of a `case name:` |
| `not proven: N sites that may be this or another definition` | the engine names several definitions there, this one among them: a use after a redefinition, a name imported in a `try` and defined in its `except`, a name two star imports bring, a receiver typed `A \| B`. The overloads of a function (by `typing`'s `overload`) and the accessors of a property are one definition, not several. For TypeScript also: a site of a name that merges declarations of different meanings (`const User` beside `type User` or a JSDoc `@typedef`, a function beside an interface) that the asked declaration's references do not list; every site of a global two script files declare at top level, and of a `var` beside a function of its name in one scope, since which declaration holds it depends on the order they run in |
| `not proven: N sites the engine lists and defines elsewhere` | in the engine's references, and its definition lookup there names another definition or none |
| `not proven: N sites in F files the engine's call hierarchy does not read` | `view="callers"` only: proven references in scripts without an extension. Each may be a call; the engine does not say |
| `possible overrides: N sites of … in other classes` | when the name is a method: the same-named methods of other classes and their uses. One of them may override this method or implement the same Protocol, and stack-intel does not tell which, so renaming one may break the other. Each class is named with its count, then the sites |
| `other definitions: N sites of another …` | belongs to another definition of the same name (a nested function that shadows it, a module of the same name, a definition outside the repository), named with its count, then the sites |
| `not proven: N strings mention …` | a string literal that holds the name: `getattr(module, "name")`, `mock.patch.object(module, "name")`, `__all__` |
| `not checked: N sites in F files with a syntax error` | every whole-word match in a file that does not parse on the running Python; such a file's sites are never proven, whatever the engine says |
| `not checked: N sites in F files not in UTF-8` | the file holds bytes that are not UTF-8, or declares an encoding that reads them otherwise, which the engine does not read |
| `not checked: N sites in F files that are symbolic links` | every whole-word match in a tracked symbolic link to a Python file; the engine may list the file under either path |
| `not checked: N sites in F files that are notebooks` | every whole-word match in the JSON of a tracked `.ipynb`; the line is that of the JSON file |
| `not checked: N files could not be read: …` | a listed file that could not be opened, so nobody knows whether it spells the name |
| `not checked: N sites the engine answered with an error` | the engine's lookup of that site failed |
| `not checked: N more sites (name too common; pass at=)` | past 5,000 identifiers asked, the rest are counted and not asked, including ones in the engine's references |
| `not proven: N sites the tsconfig projects that hold the file do not agree on` | TypeScript: the file is in several projects, and the name there is this definition in one and another, several or none in another (two `paths` mappings, two declarations of one module) |
| `under another name: N sites: …` | TypeScript: proven references written under an import or export alias (`import { accounts as accountsApi }`), by alias with a count. They are in the reference count, the file list and the count of identifiers below; a use of the alias that is not proven is in the line of its reason |
| `not proven: N sites in F files that replace the module with a mock` | TypeScript: the members a module mock's factory gives for the definition's module (`vi.mock`, `jest.mock`) under the definition's owner, and the uses of them: stand-ins, never references. Only the object the factory returns, or a `vi.hoisted` object it returns by name, counts; any other same-named definition in the file, an object the factory's body builds included, is an `other definition` |
| `not checked: N sites in F files no tsconfig project includes` | TypeScript: every whole-word match in a source file that is in none of the opened projects |
| `not checked: N sites in F files the engine does not read` | TypeScript: every whole-word match in a `.vue`, `.svelte`, `.astro`, `.mdx` or HTML file |
| `not checked: the packages package.json names are not installed (no node_modules)` | TypeScript: no site can be named; a reference typed through a package is among the `not proven` sites |
| `not checked: TypeScript: <cause>. Fix: <fix>` | `side="both"`, the answer is Python's (or lists Python's definitions), and TypeScript files spell the name but could not be asked whether they define it. When Python defines the name, TypeScript's index is read only as far as it is built, with no helper started: `its index is not built for N of the M files that spell <name>`, and the fix runs `stack-intel dump symbols <name> --side frontend`, which reads it without a deadline into the store the next call reads |
| `engine disagreed: N sites added from definition lookups` | proven sites the engine's reference list lacked and its definition lookup gave, as for a function with a stub beside it |
| `N more sites in files git does not list` | engine sites in ignored files (a `build/` copy); never listed |
| `N comments mention it` | a count only |

Every answer is counted before it is returned: proven + other definitions + not proven + not checked must equal the identifiers that spell the name in git-visible files, and for TypeScript the uses of its import aliases in the files that bind them (`counts` in JSON, where `strings` and `comments` are apart because they are not identifiers).

A site is proven only when the engine lists it as a reference and its definition lookup there names this definition and no other, or when the lookup alone does. `complete` in JSON is true only when every place that spells the name is a proven reference: any line of the table above, a string that mentions the name included, makes it false.

**When the engine cannot be trusted** the answer proves nothing. Its first line is `not proven: <cause>: <what happened>. Fix: <fix>.`, and it lists every identifier that spells the name as not proven, with any site the engine named where the scan found no such name, so the list is never shorter than what either side saw. In JSON `status` is `not_proven`, `cause` is the code, and `complete` is `false`. The fix says to run the call again only where a second run can differ.

| `cause` | When |
| --- | --- |
| `engine_unavailable` | ty's binary is not installed beside stack-intel; for TypeScript, no runtime or no TypeScript install (the fix names `stack-intel setup`) |
| `engine_version` | the engine reports a version other than the tested one |
| `engine_capability` | the engine does not offer references, call hierarchy or definitions, or counts columns in an encoding other than UTF-32 and UTF-16; the installed TypeScript lacks a call navigation relies on |
| `engine_timeout` | no answer by the 10 s deadline, which starts with the call; the engine is killed. For TypeScript the detail says what the killed helper last reported ([its step, the request the compiler had not answered, and whether it answered pings](analysis.md#typescript-and-javascript-names)). For TypeScript it also means: the symbol index was not read in time (the fix names `stack-intel dump symbols <name> --side frontend`, which reads it without a deadline and keeps it for the next call) |
| `scan_timeout` | the 10 s ran out while the files were read; the detail says `scanned N of M files`, and only their sites are listed |
| `engine_busy` | four other calls held ty for the whole 10 s, or two TypeScript helpers of any mode ran for the rest of the deadline, or another analysis of the repository held the server for the whole 10 s; no engine was started for this one, and the detail says how long it waited. The spelled sites are listed all the same: the files are read while the call waits. When the TypeScript symbol index waited for a helper slot, the fix names the command that reads it without a deadline |
| `engine_failed` | the engine exited, sent what is not an answer (for TypeScript: any field of another type or shape than the protocol's), answered the main request with an error, or its references lack the definition; a file changed while it was read; the definition is in a file nothing is proven in (not in UTF-8, a symbolic link, a syntax error), which the message names; no tsconfig project includes the definition's file |
| `engine_inconsistent` | the counts above do not add up, as when the engine lists a site where the name is not written, names a site twice, or reads another number of words in a file than stack-intel does |

Other `status` values: `proven`; `ambiguous` (several definitions fit: the reply lists them with their headers, and `at` or `file_hint` picks one); `not_found`. With `side="both"`, a name Python does not define while TypeScript could not be asked is `not proven` with `no definition in Python; TypeScript not checked: <cause>`.

JSON keys: `name`, `view`, `status`, `cause`, `detail`, `fix`, `engine`, `target` (`name`, `file`, `line`, `column`, `kind`, `header`), `candidates`, `reference_count`, `file_count`, `roles`, `sites` (`file`, `line`, `column` in code points, `role`, `in_string` for an annotation written in quotes or a quoted property name, `alias` for the name written there when it is another one, else `null`; the sites of the listed files), `omitted_files`, `callers` (`name`, `file`, `line`, `lines`), `caller_count`, `residuals` (`status`, `reason`, `count`, `sites`, `owners`), `counts`, `unread` (files that could not be read), `unchecked` (what else the engine could not look at, as sentences: installed packages that are missing), `framework` (see [Framework lines](#framework-lines)) and `requests` (engine requests after `initialize`; for TypeScript, the symbol requests, one per file).

### Framework lines

A proven answer says what its target is in the application, from the DI and routes models the server already caches (built on first use, like `di_reverse` and `route_match`). Each line joins the proven sites with the model's own answer, under the target's header:

```text
current_space  api/app/deps.py:4
  def current_space():
FastAPI dependency: guards 6 routes (2 direct, 3 router, 1 transitive); di_reverse "current_space" lists them
  route handlers: 2 sites, 2 routes
  dependencies using it: writable_space api/app/deps.py:8 (1 site, 2 routes)
  router or app dependencies=[…]: api/app/main.py:6
5 references in 2 files (whole project, from disk; ty 1.5.0)
```

| Target | Lines |
| --- | --- |
| A Python function or class the DI model has as a dependency | `FastAPI dependency: guards N routes (…)`, the count and the breakdown of [`di_reverse`](#di_deps--di_reverse) (`direct`, `route decorator`, `router`, `app`, `transitive`). Then its proven sites by what they are: `route handlers`, the sites at a line where the DI model has a route declare it (a handler parameter, or its decorator's `dependencies=[…]`), with those routes; `dependencies using it`, the sites in the decorators or signature of a dependency that has it as a sub-dependency, each with the routes that dependency guards; `router or app dependencies=[…]`, at a line the DI model lists for a router or the app; `aliases`, a module-level `_space = current_space` with the routes of its file that declare it through `_space`. A site elsewhere (a plain call in a handler's body, a helper) is in no group |
| A Python route handler | `FastAPI route handler: handles METHOD /path (N matched frontend calls)`: calls matched exactly, with `, K more possible` for calls that may reach it too (possible pairs, and calls whose hole holding its literal reaches it, see [Consumers](#consumers)), and its mount condition |
| A TypeScript or JavaScript function whose body holds matched calls | `calls METHOD /path → handler() file:line`, at most 3, then a count (`… 4 routes more (1 possible)`); a call belongs to the function whose name is written where the target's is, and calls of one line and path that sit in two functions belong to neither. A route a hole holding its literal reaches is `(possible: hole_on_literal)` |

A route on a conditional mount carries its condition inline, and the limitations that can change these lines join the `ⓘ` line by the [relevance rule](#which-limitations-a-reply-shows). When a model cannot be read the answer says `not checked: FastAPI lines: <cause>`, `not checked: frontend calls: <cause>` or `not checked: route lines: <cause>` and keeps its sites; a repository whose config has no backend or no frontend gets no such line. An answer that is not proven has no framework lines. JSON: `framework`, `null` or `{dependencies, handles, calls, not_checked}`. `stack-intel refs` does not print these lines: a command builds the DI model anew each run (seconds on a backend of a few hundred routes).

**Budgets.** A default reply is at most 2,000 characters (1,500 for callers): files with the most sites come first, and the lists of unproven sites shrink to counts before the reply would pass its budget. The tool's schema is at most 1,500 characters. One engine process runs per call, and at most four of ty at a time; the TypeScript helper runs at most twice at a time, whatever the mode (`facts` and `routes` wait for a turn, navigation waits until its deadline). It gets one request for the references, two more for callers (and two per stub that declares the name), one for an `at` that names a use, and one definition lookup per identifier in a file that is checked.

## `protocol_implementers`

Which classes of the repository implement a Python `typing.Protocol`, and which nearly do, by the rules in [Protocol implementers](analysis.md#protocol-implementers). Python files anywhere in the repository, tests included, with or without `[backend]`; refused on an [old interpreter](analysis.md#old-interpreter).

| Argument | Meaning |
| --- | --- |
| `protocol` | The Protocol's name (`Runner`), qualname (`Outer.Runner`) or `module:qualname` id (`pkg.run.base:Runner`). Without it, the reply lists every Protocol with its members. |
| `file_hint` | A substring or glob of the path: picks among same-named Protocols, or filters the listing. |
| `limit` | Rows per list; default 20, `null` for every row. |

The reply names the Protocol and its members, then four lists: implementers (explicit ones first, then structural ones with high confidence, then low, and the classes of test files after all of those), Protocols extending it, undecided classes with every reason, and near misses (fewest failing members first), each near miss with the members that fail. A last line states the rule in short, and, for a Protocol of two or more members, which classes it does not check. Each list cut by `limit` or the budget ends with the note that says how to see the rest. Under the budget, a list keeps room for the heading, first row and note of every list after it, so a long list can be cut to its note alone; a row is cut at 300 characters, and past eight members the member lines are cut too.

```text
Runner (Protocol)  pkg/run/base.py:7  pkg.run.base:Runner
  def run(self, request: RunRequest) -> AsyncIterator[Event]
  def stop(self) -> None
  @property name -> str
Implementers (3: 1 explicit, 2 structural):
  LocalRunner  pkg/run/local.py:7  explicit
  HttpRunner  pkg/run/local.py:19  structural
  FakeRunner  pkg/run/test_fakes.py:1  structural, low confidence  [test]
Protocols extending it (1):
  StreamingRunner  pkg/run/base.py:16
Undecided (1):
  ProxyRunner  pkg/run/local.py:29  run: decorated by @traced, whose result is not read
Near misses (2):
  TaskRunner  pkg/tasks/runners.py:4  mismatch: run: takes 2 positional parameters (context, request), protocol passes 1 (request)
  BatchRunner  pkg/tasks/runners.py:14  partial (missing: stop)
Verdicts as ty decides assignability; low confidence: no member's types were compared; classes defining fewer than 2 of its 3 members are not checked.
```

The rule the last line shortens: a class is **structural** when every member is present with a compatible kind and call shape (sync or async; parameters by position, name and default) and compatible types, as ty decides assignability; its confidence is **low** when no member's types were compared because one side leaves them unannotated or `Any`. A class is **undecided** when the static facts cannot decide it either way, and each reason says why. Classes defining fewer than the listing threshold of its members (half of them, at least 2; 1 for a one-member Protocol), including those whose other members may come from a base outside the repository, are not checked.

`status` is `found`; `ambiguous` when the name picks several Protocols (`candidates` lists them; `file_hint` or the id picks one); `not_found`, with up to three close Protocol names in `suggestions`; or `not_a_protocol` when the name is a class that is not a Protocol (`protocol` holds its location; `candidates` lists the classes of that name when there are several). Every list is empty unless the status is `found`. `protocol` carries `members`, each with `name`, `kind` (`method`, `property`, `attribute`, `classvar`, `final` or `class`), `file`, `line` and `signature` (rebuilt from the member's shape), `type_params`, and `open`: why its members may be more than those listed (a base outside the repository), in which case no class is structural. A class row carries `name`, `id`, `file`, `line` and `is_test`; an implementer adds `match` (`explicit` or `structural`), `via` (the id of the Protocol through which an explicit class names it, when not directly) and `confidence` (`high` or `low` for a structural one, `null` for an explicit one); an undecided class adds `reasons`, a near miss `kind` (`mismatch` or `partial`), `missing` (member names), and `mismatches` and `undecided`. Each reason is `{"member", "file", "line", "reason"}`, where `file` and `line` are where the class's lineage defines the member, both `null` for a member it does not define; a reason about the whole class (a base outside the repository, a class decorator) has `member` `null` and comes first.

```json
{
  "status": "found",
  "query": "Runner",
  "file_hint": null,
  "protocol": {"name": "Runner", "id": "pkg.run.base:Runner", "file": "pkg/run/base.py", "line": 7, "is_test": false,
               "type_params": [], "open": null,
               "members": [{"name": "run", "kind": "method", "file": "pkg/run/base.py", "line": 8,
                            "signature": "def run(self, request: RunRequest) -> AsyncIterator[Event]"}]},
  "candidates": [],
  "suggestions": [],
  "implementers": [{"name": "HttpRunner", "id": "pkg.run.local:HttpRunner", "file": "pkg/run/local.py", "line": 19,
                    "is_test": false, "match": "structural", "via": null, "confidence": "high"}],
  "implementer_count": 3,
  "extending": [{"name": "StreamingRunner", "id": "pkg.run.base:StreamingRunner", "file": "pkg/run/base.py", "line": 16, "is_test": false}],
  "extending_count": 1,
  "undecided": [{"name": "ProxyRunner", "id": "pkg.run.local:ProxyRunner", "file": "pkg/run/local.py", "line": 29, "is_test": false,
                 "reasons": [{"member": "run", "file": "pkg/run/local.py", "line": 33, "reason": "decorated by @traced, whose result is not read"}]}],
  "undecided_count": 1,
  "near_misses": [{"name": "BatchRunner", "id": "pkg.tasks.runners:BatchRunner", "file": "pkg/tasks/runners.py", "line": 14,
                   "is_test": false, "kind": "partial", "missing": ["stop"], "mismatches": [], "undecided": []}],
  "near_miss_count": 2,
  "omitted": 0,
  "rule": "Verdicts as ty decides assignability; …"
}
```

(trimmed: rows and the envelope fields of the [response contract](#response-contract) are left out.)

With no `protocol`, the reply is `{"file_hint", "protocols": [{"name", "id", "file", "line", "is_test", "type_params", "members": [{"name", "kind"}]}], "protocol_count", "omitted"}`, Protocols of the repository before those of tests, then by file and line. The text has one line per Protocol: `Runner  pkg/run/base.py:7  run, stop, name`.

A file the index could not parse makes `complete` false, as in `symbol_resolve`, and so does a file that changed while its members were read (`run the query again`).

## `registry_lookup`

Which class or call provides a key of a registry the config names in [`[[registries]]`](configuration.md#registries), resolved by the rules in [Registries](analysis.md#registries). Python files anywhere in the repository, tests included, with or without `[backend]`; refused on an [old interpreter](analysis.md#old-interpreter). Without a `[[registries]]` entry the reply is the `not_configured` error, with `tables: ["registries"]`.

| Argument | Meaning |
| --- | --- |
| `key` | The key (`search`). An entry holds it when its key is equal, or when its key is an f-string with unknown parts that can spell it, each part standing for any text, the empty one included (`match: "pattern"`). |
| `registry` | The `name` of one `[[registries]]` entry; any other value is an `invalid_argument` listing the names in `allowed`. Default: every registry. |
| `limit` | Rows per list; default 50, `null` for every row. |

With a `key`, the reply lists the entries holding it, each with the place and text of its provider (the class, or the call with the module-level name it is assigned to), the helper functions the key was passed through (`via`), where the value is written and the constant it comes from, and where the provider is wired in (one hop, at most three places and a count). Then the unresolved bindings of the registries searched whose key is not proven to be another, under a heading that says the key may be among them. A key only patterns can spell says so first (`pattern_only`). A key no entry holds gets up to three close keys, among the proven keys of the entries and of the classes that may not implement the Protocol (marked `(undecided)`). A registry whose entry names nothing usable (the [`config-check`](commands.md) line) is named on the first line, `Not searched: …`, and makes `complete` false; the others still answer.

```text
Entries (2):
  exporter "csv"  pkg/export/csv.py:14  CsvExporter
    pkg/export/csv.py:15  (constant CSV  pkg/export/names.py:3)  format = CSV
    wired at pkg/export/__init__.py:22, pkg/app.py:40
  plugin "csv"  pkg/plugins/builtin.py:9  CSV_PLUGIN = plugin(…)  via plugin() pkg/plugins/__init__.py:30
Unresolved (1), "csv" may be among them:
  plugin  pkg/plugins/dynamic.py:12  name is a parameter of Loader.make(), whose callers are not followed  PluginSpec(name=name)
```

An entry is one to three lines: the key (`pattern "x-{os.getpid()}"` for an f-string with unknown parts), the provider's place and the provider; then, when the value is not on the provider's line or comes through a constant, the value's place, the constant and the value's text; then the wiring. An unresolved row is its place (the file alone for a binding that stands for a whole file), the key when one is proven, `[test]`, the reason and the source text. The registry's name leads each row when more than one registry is searched, and the rows of test files come after the others. With `registry` and no `key`, the first line is the registry's counts and the lists are all its entries and all its unresolved bindings. With neither, one line per registry: `plugin (constructor PluginSpec, key name): 42 entries, 5 in tests, 3 unresolved`, or `not searched:` and why. Each list cut by `limit` or the budget ends with the note that says how to see the rest; under the budget the entries keep room for the unresolved list's heading, first row and note, and a line past 300 characters loses the end of its source text and of the provider's text first, so the places, the key and the reason stay whole.

`status` is `summary` (neither argument), `listing` (`registry` alone), `found`, `pattern_only` or `not_found`. The keys are the same in every mode: `registries` (those searched, every one for `summary`), each `{"name", "kind" (constructor or protocol), "target": {"name", "id", "file", "line"} or null, "key", "entry_count", "test_entry_count", "unresolved_count", "error", "note"}`, where `note` is what `config-check` could not check; `not_searched`, each `{"name", "error"}`; `entries`, each `{"registry", "key", "pattern", "match" (exact, pattern, or null in a listing), "is_test", "provider": {"kind" (class or call), "name", "bound", "file", "line"}, "via": [{"name", "file", "line"}], "value": {"file", "line", "text"}, "constant": {"name", "file", "line"} or null, "wiring": [{"file", "line", "text"}], "wiring_count"}`; `unresolved`, each `{"registry", "file", "line", "text", "reason", "key", "is_test"}`, where `key` is set for a class that may not implement the Protocol but holds a proven key, and `line` is 0 for a binding that stands for a whole file; `entry_count`, `unresolved_count` (both null for `summary`), `suggestions` (each `{"key", "undecided"}`), `query`, `registry` and `omitted`.

```json
{
  "status": "found",
  "query": "csv",
  "registry": null,
  "registries": [{"name": "exporter", "kind": "protocol", "target": {"name": "Exporter", "id": "pkg.export.base:Exporter", "file": "pkg/export/base.py", "line": 8},
                  "key": "format", "entry_count": 7, "test_entry_count": 1, "unresolved_count": 0, "error": null, "note": null}],
  "not_searched": [],
  "entries": [{"registry": "exporter", "key": "csv", "pattern": null, "match": "exact", "is_test": false,
               "provider": {"kind": "class", "name": "CsvExporter", "bound": null, "file": "pkg/export/csv.py", "line": 14},
               "via": [],
               "value": {"file": "pkg/export/csv.py", "line": 15, "text": "format = CSV"},
               "constant": {"name": "CSV", "file": "pkg/export/names.py", "line": 3},
               "wiring": [{"file": "pkg/export/__init__.py", "line": 22, "text": "EXPORTERS = [CsvExporter(), …]"}],
               "wiring_count": 2}],
  "entry_count": 2,
  "unresolved": [{"registry": "plugin", "file": "pkg/plugins/dynamic.py", "line": 12, "text": "PluginSpec(name=name)", "reason": "…", "key": null, "is_test": false}],
  "unresolved_count": 1,
  "suggestions": [],
  "omitted": 0
}
```

(trimmed: rows and the envelope fields of the [response contract](#response-contract) are left out.)

A file that cannot be read or parsed makes `complete` false (`parse_failed`); its bindings are unresolved.

## `doc_refs`

Takes exactly one of `file`, `route`, `symbol` or `doc`, plus `kind` (with `file` only), `limit` and `output_format`; none or two of them is an `invalid_argument`. `file` and `doc` are repository-relative paths (an absolute path inside the repository is converted, one outside it is refused, and `doc` must end in `.md`), `route` is `METHOD /path` or `/path`, and `symbol` is a name, a dotted name, or a subagent, skill or command name as an agent file writes it (`code-review`, `frontend:test`, `/deploy`). The answer comes from the [docs check](docs-check.md)'s own extraction and resolution, so a mention's `status` is the one `doc-check` gives it.

| Query | Returns |
| --- | --- |
| `file` | Every mention of the file or directory, which need not exist (so the docs still naming a deleted file are found): a link or path whose target is it or lies under it; a route mention resolved to a route defined there, with status `ok`, `method_differs`, `unmounted` or `frontend`; and a symbol mention resolved to a definition there outside a function body, or to the subagent, skill or command the file defines. `mentions` lists those that name the file itself first, then routes, then symbols. The text lists the first two as rows and counts the symbol mentions by doc (JSON `symbol_docs`: `file`, `count`, `line` of the first); `kind` (`link`, `path`, `file_claim`, `command`, `route` or `symbol`) lists the mentions of that kind alone, so `kind="symbol"` shows each symbol mention. JSON `mention_kind` is the `kind` asked for, else `null`. `ambiguous` is true when the name is also defined outside the file (text: `[also defined outside it]`). |
| `route` | The live routes the query fits (`definitions`, text `Live route:`), then every route mention whose path fits the query segment by segment, whatever the parameter syntax (`{id}`, `:id`, `[id]`, `<id>`) or names and with or without a configured route prefix. A `.../tail` mention matches a query whose path ends with its segments. A method on both sides must agree; a query or a mention without one matches any method. |
| `symbol` | The symbol-index definitions (`definitions`; for `Owner.attr`, an `attr` whose container is or ends with `Owner`; more qualifiers must match the whole container chain, and those left over the module, as the end of its path; in Python they may instead name a package whose `__init__.py` binds the next name at top level), and the subagent, skill or command the repository defines under that exact name (`kind` `subagent`, `skill` or `command`, line 1 of its file, as the check resolves an [agent file's mention](docs-check.md#agent-instruction-files) of it), then the symbol mentions. A name matches a mention that is the name, or starts or ends with it as a dotted part. `ambiguous` is true when the definitions span more than one owner or file, so the mentions may be of different symbols; the text then adds one line naming those places. |
| `doc` | The doc's `links` and code `references` (paths, routes, symbols), each with `status` and `checked`; `inbound`, the docs linking to it; `checks`, the checks its rule runs; `in_scope`, false for a doc outside the check's scope; and `reachable`, `null` for a doc outside the orphan check, which includes a doc whose rule has `checks = []`. |

Every mention row carries `file`, `line`, `kind`, `text` (as written), `target`, `status`, `detail`, `message` (the docs check's finding text for a failing status, else `null`), `fix` (the change that makes it pass, else `null`; see "Fixing a finding" in [the docs check](docs-check.md)), `checked`, `defined_in` (`file:line` of the resolved definitions) and `ambiguous`. `limit` applies to each list separately; each has its `_count` and `_omitted`, and `omitted` sums them.

```
Live route: DELETE /api/items/{item_id}  delete_item()  [backend/shop/main.py:20]

1 mention(s) of DELETE /api/items/{item_id} in 1 doc(s):
  docs/items.md:5  route  DELETE /items/{id}  ok
```

Without the frontend toolchain no frontend definitions are indexed, so a `symbol` query, and a `file` query on a file under the frontend root, may miss frontend definitions: the reply is `complete: false` with a `frontend_unavailable` diagnostic. Route, doc and backend-file queries do not depend on it.

**Blind spots.** Only a code span that is a whole name (an identifier, a dotted name, an empty call or a JSX tag) is a symbol mention; a signature or an expression inside a code span is not checked or found. A path, route or name in plain prose is not a mention, except a `METHOD /path` or `METHOD .../tail` route. Docs outside the check's scope are not indexed, and a `doc` query on one returns `in_scope: false`. A star import in a package's `__init__.py` is not followed, so a name only it re-exports is not reached through the package.

## `status`

Reports the FastAPI version `backend.lock` locks and the include model it gives (`fastapi`: `fastapi_version`, `include_model`, `include_model_reason`, `source`, `summary`), `complete`, per-analyzer state (`not_run`, `complete`, `incomplete` or `failed`, with the failed step and error, or `not_configured` when the config lacks a table the analyzer reads: `[backend]` for `di_map`, both sides for `route_map`), the configured tables (`config.tables`), cache freshness (`backend_model`, `di`, `routes`) and [the fact store](analysis.md#the-fact-store)'s state for this process (`cache.fact_store`: `path`, `state`, `reason`, `hits`, `misses`, `written`, `busy`, `resets`; the text adds a `Fact store:` line only when the store was reset or turned itself off), the navigation engine (`navigation`: `engine`, `installed`, `tested`, `usable`; read from the installed package, no process is started), the repository's Cargo and Go projects (`repo`: `cargo` with the `root` of the workspace nearest the repository root, its `members`, the `reason` they cannot be told when so, and `pins`; `go` with its `modules` (`directory`, `module`), the root `workspace` (`go.work`) and `pins`; each pin is `{"file", "kind", "value"}`, a `rust-toolchain(.toml)` channel (the legacy `rust-toolchain` wins), a `rust-version` or `workspace rust-version`, or a `go` or `toolchain` line, read as written with no range check; `repo` is `null` when the repository has neither, or the config or the git listing cannot be read), the toolchain probe, the deduplicated diagnostics and limitations of the loaded analyses and, with `[backend.capture]`, the `library_capture` block (the file, its app and distributions, how many includes, routes and dependencies it holds and, once DI is built, how many were applied, and the stale findings; the status never builds anything or starts the app). The text lists every limitation, whether or not it can affect an answer, grouped by kind with the places each sits (as many as fit the status budget; the JSON has them all). `runtime.python_version_file` is `{"file", "error"}` when `backend.python_version_file` exists but cannot be read, else `null`. A cache whose sources were modified within the last two seconds stays loaded but is not `fresh` until the window has passed (see [Freshness](analysis.md#freshness-and-the-restart-rule)).

`complete` counts only the configured analyzers, and is `null` when none is configured. The toolchain state is `ok`, `unavailable` (the probe found a problem), `helper_failed` (the probe is fine, but the last TypeScript helper run in some mode crashed) or `not_configured` (no `[frontend]`: nothing needs the toolchain, so it is never probed or installed). `helper_failures` maps each helper mode whose last run crashed (`facts`, `routes`) to its problem; an entry clears when a run in that mode succeeds. The probe itself never runs the helper:

```
Frontend toolchain: node 26.13.0 (/usr/local/bin/node, from PATH), typescript 7.1.2 (~/.cache/stack-intel/ts/<digest>/node_modules/typescript): ok
Frontend toolchain: bun 1.4.5 (/usr/local/bin/bun, from PATH; node not found), typescript 7.1.2 (~/.cache/stack-intel/ts/<digest>/node_modules/typescript): ok
Frontend toolchain: unavailable: …/node_modules/typescript/package.json not found. Fix: run "stack-intel setup" (or set STACK_INTEL_TYPESCRIPT_DIR to a typescript package directory). DI tools are unaffected; JSX usage, frontend symbols and route matching need it.
```

In JSON the `toolchain` block names the runtime that was found and how TypeScript got there: `runtime` is `{"kind", "path", "version", "source"}`, with `path` what runs the helper (the binary found, or for one from `PATH` that works only in the frontend's directory, the executable a version manager's shim started there; `STACK_INTEL_NODE` as set; [Which runtime](install.md#which-runtime)), `kind` `"node"` or `"bun"`, `version` without a leading `v` (Bun's own version, not the Node.js one it emulates) and `source` `"env"` (`STACK_INTEL_NODE`) or `"path"`; `typescript` is `{"dir", "version", "source", "lockfile_version", "installer"}`, where `installer` is `"npm"` or `"bun"` for the cache install and `null` for a TypeScript that `STACK_INTEL_TYPESCRIPT_DIR` names or an install made before the installer was recorded. See [Which runtime](install.md#which-runtime) for the order.

`load_counts=true` runs DI and routes and adds `counts: {"di": {...}, "routes": {...}}`. Each analyzer runs on its own: one that fails leaves its counts `null` with the error under `counts_errors`, and routes counts are `null` with a `frontend_unavailable` error when the frontend could not be analyzed, or with the `not_configured` error body (text: `routes: not configured: …`) when the config lacks a table the analyzer reads. With no analyzer configured, `Complete` reads `n/a (no analyzer configured)`. On an old interpreter nothing runs: `counts` is `null` and `counts_error` names the refusal.

## Response contract

Every JSON reply carries `schema_version: 3`, `analyzer_code_stale` (`true` when a loaded module file or the pin changed on disk, `null` when one cannot be compared, else `false`) and `analyzer_code_unconfirmed` (the files that cannot be compared, `[]` when none). Version 3 narrowed `backend_only` to the routes no string names, and added `backend_only_string_referenced` beside it. A field added to a row is additive and leaves `schema_version` at 3; the version changes only when a field is renamed, removed or changes its type or meaning.

**Success bodies** also carry:

- `complete`: `true` when nothing was lost; `false` when any diagnostic was reported (or, in `status`, an analyzer failed; or, in `doc-check`, route references were left unchecked because routes were not read: `routes_not_checked`); `null` in `status` while an analyzer has not run on the current sources.
- `diagnostics`: lost content or a resolver failure. Each sets `complete: false`, and text output leads with one banner grouped by step, such as `⚠ INCOMPLETE — 2 files could not be read, 1 directory could not be listed; counts may be undercounts.` A `frontend_unavailable` diagnostic gets its own sentence, because its counts are not undercounts but n/a. Shape: `{"kind", "category": "content_lost" | "resolver", "stage", "step", "file", "line", "message", "exception"?, "likely_cause"?, "missing"?, "fix"?, "problem"?}`.
- `analysis_limitations`: known blind spots that lose no data. They never change `complete`, but for the route references `doc-check` leaves unchecked. The list is always complete, and each row says whether it can affect this answer: `{"kind", "stage", "file", "line", "message", "relevant"}`, plus `may_mount` on an `opaque_router_call` whose code calls `mount` or a Starlette registration, and `fix` when one thing removes it (an `unresolved_include` of a router an installed library builds: run `stack-intel capture`), and, on an `unresolved_include`, `prefix`: the include's full static path prefix (`"/auth"`, or `"/api/v1"` inside a router mounted at `/api`), or `null` when any part of it is dynamic; an `asgi_mount` has the same `prefix` (the path it is mounted at) and `static_files: true` when the mounted app is Starlette's `StaticFiles` (or a tracked subclass that defines neither `__call__` nor `get_response`), which serves files and adds no route. Text output shows only the relevant ones, in one line of at most 200 characters (see [Which limitations a reply shows](#which-limitations-a-reply-shows)); `status` lists every limitation, by kind with its places.

Rows use `file` and `line` (frontend rows add `def_line`); route matches nest `backend` and `frontend` objects.

**Error bodies** are `{"schema_version": 3, "error": <code>, "message": …, …fields}` in JSON and the message in text, and carry the stale-code warning like any reply:

| Code | Fields | When |
| --- | --- | --- |
| `invalid_argument` | `argument`, `value`, `allowed`? | an argument fails validation, or its name is not one the tool declares; no analysis ran. `allowed` lists the accepted values (or, for an unknown name, the tool's argument names) |
| `invalid_root` | `root` | `jsx_usage` `root` is outside the repository or not a directory |
| `runtime_incompatible` | `running`, `required` | backend analysis on an interpreter older than the backend's |
| `analysis_failed` | `analyzer`, `step`, `missing` | an analyzer raised; the message names the step and the repository root |
| `frontend_unavailable` | `missing`, `fix`, `problem` | the tool needs the frontend and it could not be analyzed; `problem` names the cause (below) |
| `not_configured` | `tables`, `config`, `fix` | the tool needs config tables the config lacks: `tables` lists them in the order the tool names them (`["backend"]`, `["backend", "frontend"]`), `config` is the config file, `fix` says what to add. It describes the config, not the machine, so it is not worth retrying. Text: `di_deps needs the [backend] table, and .stack-intel/config.toml has none. Fix: add [backend] with root and app.` |
| `not_analysed` | | `di_deps` and `di_reverse` for an app with `[backend] source = "capture"`: its routes come from the [captured route table](configuration.md#captured-route-table), and its dependencies are not analysed |
| `internal_error` | `tool` | an unexpected exception in the tool itself; the message names the file, line and function that raised, and the server log has the traceback |

`frontend_unavailable` `problem` codes: `runtime_not_found` (neither `node` nor `bun` on `PATH`), `runtime_failed` (the binary could not be run in the filesystem root, nor, for one from `PATH`, in the frontend's directory or the repository root, or is neither Node.js nor Bun), `runtime_too_old` (Node.js before 18, Bun before 1.4.5), `typescript_not_found`, `typescript_unreadable`, `typescript_unsupported` (TypeScript older than 7.1), `cache_dir_inside_repository` (the cache directory is inside the analyzed repository, so no TypeScript is installed or run from it) and `toolchain_incomplete` (the probe returned no problem, yet the runtime or TypeScript is missing) from the toolchain probe; `frontend_provisioning` when the MCP server is installing TypeScript in the background and the answer will be possible shortly; `frontend_not_found` when the checkout has no frontend root; `no_clients` when `[frontend]` has no [`[[frontend.clients]]`](configuration.md#frontendclients) entry, so no call can be found (route tools only); and `helper_failed` when the runtime and TypeScript are present but the helper crashed (its message names the helper mode and the failed step; the fix is to [run the helper by hand](commands.md)). `symbol_resolve` with `side="both"` keeps its backend candidates and carries the code in its diagnostic's `problem`.

### Which limitations a reply shows

A limitation is shown with an answer only when it can affect that answer, so a reply about a route that nothing doubts is silent. The reply leads with one line:

```
ⓘ may affect this answer: conditional_router_mount at app/main.py:42 (mounted only when FEATURE_X_ENABLED); 2 more in status
```

It names each relevant kind once with its places (`unresolved_include ×3 at app/main.py:57, :61, :65`; a place is named once), at most 200 characters, and counts the rest as `N more in status` (`in output_format='json'` for `doc_refs`, whose limitations `status` does not list). No relevant limitation, no line. A limitation is relevant to an answer when any of these holds:

- Its kind can change an answer of that type. Each kind has a row in `queries.RELEVANT_KINDS`, which lists the types it changes: a found route, a route list (counts and orphan lists), a lookup that found nothing, a dependency chain, the routes that use a dependency, a symbol, a JSX usage, or a docs answer. A kind with no row is shown with every answer, so a new kind cannot make an answer look complete. Starlette serves a request from the first route that matches, so whatever can hide a route (an include that could not be resolved, a router the analysis does not follow, an ASGI mount, a registration of unknown methods, a mount that shadows a route) can answer for a route the analysis lists: those kinds belong to found routes and dependency chains too, not only to lists and lookups that found nothing.
- An `unresolved_include` is also relevant to an answer about a path, unless its `prefix` rules it out. Its routes would all start with that prefix, so a path the include could not have served leaves it out: with `include_router(auth_lib.router, prefix="/auth")`, `route_match path=/api/items` shows no line while `/auth/me` does. The paths are the asked path, the path of each route found, and each call `route_unmatched` lists. They are compared by segments: all but the last segment of the prefix must match whole, and the last must start the path's segment (FastAPI accepts a route path with no leading `/`, so `/auth` and a route `z/x` serve `/authz/x`, while `/au` is not under `/auth`). A path parameter matches any segment. A loose `match` mode (the include could serve a route the analysis cannot see, whatever the routes found say), `route_unmatched` with a backend-only list, a path with an unresolved part, an include with no `prefix` and an include whose prefix is `null` stay relevant. An include under a router whose own prefix is dynamic, a router the analysis cannot place, or an include that different mounts give different prefixes has the prefix `null`. Answers that are not about a path (`handler=`, the route summary, `di_deps`, `di_reverse`, `status`, `doc_refs`) keep the include.
- It sits on the answer's own routes: in the handler's `def` line or its decorators, at a `Depends` the route declares, at the definition of a router in its chain, or in a file the answer rests on (a dependency's definition, a symbol's or a JSX usage's file).
- It makes a route conditional or deferred, and the route lists it. A route that is not static carries `mount_sites` in the JSON: its own registration and each include along its chain, with the import of the module that holds it when that import is under a branch, each by file and line (and, for a site that defers the route, `why`). A `conditional_router_mount`, `conditional_import`, `deferred_router_mount` or `deferred_route_registration` limitation belongs to the routes that list its place. One that no route lists cannot be tied to the routes it concerns, so it is shown with any route in its state.

A route in such a state carries the reason inline: `POST /api/widgets/{widget_id}/render  [app/widgets/api/render.py:34]  (mounted only when FEATURE_X_ENABLED)`. The condition is read from the source at each of the route's sites: the environment variable the `if` reads (`os.getenv("FEATURE_X_ENABLED")`), else the test as written, cut at 60 characters; the conditions of nested branches are joined (`FEATURE_X_ENABLED and FEATURE_Z_ENABLED`), and a branch the route's own registration sits under counts (`mounted only when BETA`). It is named only from the route's own sites: when one of them could not be read, or the route is conditional through a loop, a `try` or a call chain, the row says `mounted conditionally`. A deferred route says why in the analyzer's words (`deferred: runs inside setup(), which nothing calls at import, …`).

A reply that found no route and has a relevant limitation that can hide one names it, with its fix, in place of the line: `No match found for handler=me (match=exact). 3 includes are unresolved (app/main.py:57, :61, :65), so their routes are missing. Fix: run stack-intel capture.` The fix is the limitation's own `fix`, so an include of a router the repository builds says none.

`dump` and `doc-check` print their limitations banner by the same rule, with the count of those left out (`ⓘ 3 of 31 analysis limitation(s) …`). `doc-check` shows a route limitation only when it checked a route reference.

### Diagnostic kinds

| Kind | Category | Meaning |
| --- | --- | --- |
| `list_failed` | content_lost | a directory could not be listed, so its files were not analyzed |
| `stat_failed` | content_lost | a file's metadata could not be read, so the file was not analyzed |
| `read_failed` | content_lost | a file could not be read |
| `decode_failed` | content_lost | a file's bytes could not be decoded as text |
| `parse_failed` | content_lost | a file could not be parsed (`likely_cause` names an interpreter that is too old); for TypeScript, the parser itself failed (for example a stack overflow on very deep nesting), which is not the same as a syntax error |
| `analysis_failed` | content_lost | an unexpected error stopped the analysis of one file; the `step` says which (`analyze module`, `resolve link`, `extract facts`, `extract calls`, `index symbols`) |
| `unresolved_app` | resolver | the configured app (`module:attribute`) did not resolve to exactly one FastAPI app, so no route is live; also the result of an app written as `module:factory()`, which is not analysed yet; its fix names what works: bind the factory's app at module level (`app = create_app()`) and point `app` at that name, or set `source = "capture"` and `lock` |
| `docs_scope_empty` | resolver | `[docs] scope` names files and matches none, so the full docs check checked no doc |
| `routes_capture_absent` | resolver | with `[backend] source = "capture"`, the full docs check found no captured route table in the commit (the capture file is missing, has no table, or git does not track it), so no route mention was checked; it replaces that check's `routes_capture_stale` limitation and carries its fix. `doc-check --files`, the hooks and the tools keep the limitation |
| `typescript_syntax_error` | content_lost | TypeScript reported syntax errors; results come from TypeScript's recovered tree |
| `frontend_unavailable` | content_lost | the frontend could not be analyzed (missing frontend root, JavaScript runtime or TypeScript, or a crashed helper); `problem` names the cause with the codes above |
| `frontend_client_module_missing` | content_lost | a configured API client module does not exist, or no longer declares the export, so its calls were not found |
| `unparsed_frontend_callsite` | resolver | a reference to an API client is not a call the analyzer can read (`const f = client` used indirectly, a spread argument), a call of what may be `fetch` or something else (`fetch_uncertain`) or of an instance made there with options that may set its `baseURL` (`instance_base_unknown`), or a callee named like a client whose declaration cannot be found (`client_not_resolved`); for a `method` client, a class that is extended (`client_subclassed`), that reads `this` with a computed key (`dynamic_member`) or that declares the member both static and instance (`client_ambiguous`) |
| `unresolved_frontend_path` | resolver | a frontend API call's URL does not evaluate to a path starting with `/`, or reads a member that the program writes elsewhere (`url_written`) or a parameter that its function assigns again (`url_assigned`); also a client that puts a path before its URL and sets no `base_path` (`base_path_missing`) |

### Limitation kinds

| Kind | Meaning |
| --- | --- |
| `unmounted_router` | a router with registrations is not reachable from the app; its routes are listed under `unmounted_routes`, not as live routes |
| `unimported_router_change` | a module that nothing imports when the app is imported changes another module's router; the change is not counted |
| `unresolved_include` | an `include_router` child could not be resolved to a router (for example a router built by an installed library's factory function that the [library capture](analysis.md#library-routers-and-dependencies) has no entry for; the message then says so) |
| `unread_router_change` | in a backend without `package`, a module the analysis found but does not read (a test file, a top-level directory without `__init__.py`, a module named like the standard library; [a flat backend](configuration.md#a-flat-backend)) may change the app's routes (see there); whatever imports it, the change is not counted |
| `unresolved_include_prefix` | an `include_router` `prefix=` could not be evaluated |
| `unresolved_dependencies` | a `dependencies=` value or element could not be evaluated to `Depends`/`Security` calls |
| `unresolved_route_path` | a route path could not be evaluated; the route is reported as `<unresolved: …>` and never matches |
| `unresolved_dependency` | a `Depends`/`Security` target could not be resolved to a callable, or FastAPI would reject the declaration; also the label of an `external` dependency the library capture has no entry for, whose own sub-dependencies are unknown (not one bound to an instance of a FastAPI security class) |
| `opaque_router_call` | a router or app is passed to code that may add routes or dependencies the analyzer cannot see |
| `opaque_router_change` | a router's routes, prefix or dependencies are changed in place, or its route list is handed on, so routes the analysis counts may be moved or removed |
| `asgi_mount` | `mount()` of a non-FastAPI ASGI app; its routes are not analyzed |
| `unread_caller` | scripts, templates and components outside `frontend.root` are not read, so a route with no caller may be called from one of them; the message names the first ten. Not one is an `actions/github-script` module under `.github/`: its one export is a function of `github`, `octokit`, `context`, `core`, `glob` or `io` alone, it loads no module, has no other sender (such as `fetch`, `exec` or `$`), and each `request` or `paginate` of it is of a route written out (`"GET /..."`) or of `github.rest` |
| `unread_client` | the calls of the clients [`[[frontend.unread]]`](configuration.md#frontendclients) lists are not read, so they are in no figure and a route with no caller may be called through one of them; the message names the first ten |
| `router_include_cycle` | routers include each other in a cycle; the edge closing the cycle is cut |
| `unsupported_route_registration` | a Starlette-level registration (`route`, `add_route`, `websocket_route`, `add_websocket_route`) or `host` |
| `unsupported_router_argument` | a router or app is built with `routes=` (directly or through a `**mapping`), whose routes the analyzer does not read |
| `custom_router_class` | a router subclass overrides its constructor or a registration method, so its prefix, dependencies or routes may differ |
| `conditional_router_mount` | an include runs under a branch, so it may not happen at runtime |
| `conditional_import` | a module's first import is under a branch, loop or handler (or in a conditional module), or the first use of a lazy import of it may not run, so the routes, includes and mounts it makes are marked `conditional` |
| `unresolved_lazy_modules` | a module's `__lazy_modules__` is not one literal list, tuple or set of strings that nothing changes, so its imports are read as lazy (their modules run at the first use of the name they bind); reported at each import of a package module |
| `recursive_router_call` | a function called at import calls itself, directly or through other functions; the recursive call is not followed and the routes it would add are missing |
| `router_call_limit` | a function called at import is more than 16 calls deep (one per calling function), or past the 4,096 call chains the analysis follows (one per run, with the count); it is not followed |
| `deferred_router_mount` | an include registered inside a function nothing calls at import; on a router another include already copied at import, it is left out of that include, and the message names the include |
| `deferred_route_registration` | a route registered inside a function nothing calls at import, or in code that runs lazily (a lambda, a generator expression, an annotation, a module imported only by a lazy import whose name nothing uses at import) or behind a call the analysis does not follow; it is listed with `mount: "deferred"`, except on a router an include copied at import before the function could run |
| `unresolved_route_router` | a route decorator's base may be a router but could not be resolved |
| `unresolved_route_prefix` | a router's own `prefix=` could not be evaluated |
| `unresolved_mount_path` | a `mount()` path could not be evaluated; the mounted app's routes show it as `<unresolved: …>` |
| `mount_shadows_route` | a route registered after a mount that the mount's path overlaps is not reached for those requests (Starlette dispatches to the mount first); matching still pairs calls with it |
| `unresolved_route_methods` | a `methods=` value the analysis cannot evaluate; the route is reported as `ANY`. `methods=None` is FastAPI's default `GET` and is not reported |
| `unresolved_redirect_slashes` | an app's `redirect_slashes=` could not be evaluated; it is reported as `True` |
| `library_capture_stale` | the library capture does not match the code: a captured distribution's version differs from the lock (the capture is still applied), or an entry matches nothing the analysis finds, names a callable the package lacks, is a binding captured for another expression, or is for another app (not applied); the message names it and says to run `stack-intel capture` |
| `routes_capture_stale` | with `[backend] source = "capture"`, the [captured route table](configuration.md#captured-route-table) is missing, its inputs digest differs from the code, the locked distributions the import read, the config or the interpreter now, or (for the docs check) git does not track the capture file: no route is known, and every route reference is `not_checked` with the reason. The fix is `run stack-intel capture and commit <file>` for a missing table, `run git add <file>` for an untracked one (`remove the ignore rule for <file>, or run git add -f <file>` when git ignores it) and `run stack-intel capture` for a stale one; for the first two, the full `doc-check` reports `routes_capture_absent` instead and exits 2 |
| `opaque_decorator` | a package decorator returns a wrapper that does not copy the function's metadata (`functools.wraps` or `functools.update_wrapper`), so FastAPI reads the wrapper's signature, not the function's |
| `shared_dependency_id` | callables FastAPI reads with different parameters share one dependency id (a `functools.partial` and its function, a factory and the closure it returns, two definitions of one name). The id's `dependency_functions` entry lists one form's sub-dependencies; the message names the id and both lists |
| `unresolved_http_method` | a frontend call's HTTP method could not be evaluated; it is reported as `UNKNOWN` |
| `url_variants_truncated` | a frontend URL has more variants than the evaluator keeps |
| `unresolved_prop_value` | a component prop or function parameter that feeds a URL receives a non-literal value at some call site |
| `history_too_long` | HEAD has more than 50,000 commits, so the docs check does not list the paths the history deleted and reads the history as cut off, as in a shallow clone: a removal sentence and the never-in-history rules do not apply, and a missing path stays `missing` ([paths in the reader's project](docs-check.md)) |
| `history_timeout` | the one `git log` that lists the paths the history deleted ran past 10 seconds (a hang guard), so the docs check reads the history as cut off, as for `history_too_long`; with the time limit on finding one file's rename, past which a moved file's old path still passes by its tail, a case in which the same commit can get different path verdicts on two machines. Also when `git diff-index`, which lists the deletions not yet committed, runs that long: the committed history still counts then |
| `history_unreadable` | git failed to count HEAD's commits or to list the paths the history deleted, in a clone that is not shallow; the docs check reads the history as cut off, as for `history_too_long`. Also when git fails to list the deletions not yet committed: the committed history still counts then |
| `submodule_missing` | a git submodule is not checked out (`git submodule update --init --recursive`), so documentation links and paths into it get status `not_checked`; the docs check still passes |
| `unparsable_code_file` | the docs check could not parse a tracked code file (`.py`), so it sees none of its definitions and reads every identifier-shaped word of its text, comments included; a symbol only that file uses, defines or may bind is `not_checked`, never `ok` or `missing`. One line per file. Only the docs check reports it: the backend route analysis keeps `parse_failed` for a backend file, which then replaces this line |
| `oversized_code_file` | a tracked Python file is over the 5 MiB parse limit, so the docs check does not parse it: it sees none of its definitions and reads every identifier-shaped word of its text, comments included, and every such word may be a definition or binding; a symbol only that file uses, defines or may bind is `not_checked` or `unresolved`, never `ok` or a finding. The backend route analysis lists its own line for a backend file over the limit, whose routes it does not see: a route mention only such a route could serve is `not_checked`. The symbol index and `symbol_refs` skip the file too ([docs check](docs-check.md#docs-check)) |
| `undecodable_code_file` | the docs check could not decode a tracked code file as its encoding says, so it sees none of its definitions and reads its words from the bytes decoded as UTF-8 with the undecodable ones replaced; a symbol only that file uses, defines or may bind is `not_checked`. A file with NUL bytes (UTF-16, UTF-32 or binary) is not read this way and stays a `decode_failed` diagnostic. One line per file |
| `untracked_code_file` | git does not track a code file it lists (untracked and not ignored), so the docs check reads no routes, pages, definitions or words from it, as CI's checkout would have none: a route, page or symbol reference that fails without the untracked files but passes with their routes, pages, definitions and words is `not_checked`, never a finding, and the detail names the file; one that fails either way keeps its verdict, and when the untracked files change how it fails, its detail says so (`served with POST once the untracked app/routers/c.py is read`) and its fix is `run git add <file>, then fix what still fails`. One line per file such a reference named (none for a reference an `[[docs.ignore]]` entry names); the fix is `run git add <file>`, after which the reference is checked. Only the docs check reports it, and `doc-impact` passes it on as a note; `dump di` and the route tools read untracked files |
| `frontend_definitions_unavailable` | the JavaScript runtime (Node.js or Bun) or TypeScript is unavailable, so the docs check indexes no frontend definitions: frontend symbols named in docs carry no definition location, but their existence still resolves through tracked code, so no status and no exit code changes |
| `frontend_pages_unavailable` | the frontend pages could not be read (the JavaScript runtime or TypeScript is unavailable), so a bare path that only a page could satisfy is `not_checked` |
| `next_app_unread` | the Next.js `app` directory is a symlink or a submodule (checked out or not), so its pages are not read and a bare path that only a page could satisfy is `not_checked` |
| `not_configured` | the config has no `[backend]` or no `[frontend]` table, so that side is not analyzed (Python definitions are indexed either way); `file` is the config file and the message names what the answer lacks (in `doc_refs` and `doc-check`: route references not checked against backend routes, or no frontend pages and TypeScript definitions; in `symbol_resolve` with `side="both"`: TypeScript, when there is no `[frontend]`). It never changes `complete` |
| `files_not_read` | `symbol_resolve`, `symbol_refs`, `protocol_implementers`, `registry_lookup` or `jsx_usage` found nothing, and the walk leaves some of the repository's source files out: those under a skipped directory, `.pyi` stubs, Vue, Svelte, Astro and MDX files, TypeScript and JavaScript outside the root that was read, and its build output. The message counts them and names one of each. It never changes `complete` |
| `string_search_unread` | a file the route string search covers could not be read, so a route a string in it names may be listed as backend-only |
| `unscanned_import` | a frontend file imports a file the routes scan does not read (ignored, generated or missing), so a route it calls may be listed as backend-only; the string search reads the file anyway. What such a file does with a client is read all the same (writes, renames, subclasses), but its own calls and references to the client are not, nor reported |
| `unplaced_hole_call` | a frontend call matches no route, but its hole may hold `/`, so it may reach a route listed as backend-only |
| `frontend_provisioning` | the MCP server is installing TypeScript in the background (first use), so the frontend-derived parts of this answer are n/a; it is added to a reply whose `frontend_unavailable` diagnostic has `problem: "frontend_provisioning"`, and the next call after the install finishes answers in full |

A test keeps these tables in sync with the registries in `problems.py`.
