# Changelog

All notable changes to this project are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Releases up to 0.2.3 were published as `code-intel`, installed from git; the names below are the ones each release used.

## Unreleased

### Added

- Install with mise: `mise use -g pypi:stack-intel`, or a `"pypi:stack-intel"` pin in a repository's `mise.toml` (see [With mise](docs/install.md#with-mise)).
- `doc-check` checks documented commands beyond npm scripts: pnpm, yarn and bun scripts, make targets and mise tasks, in code spans and shell fences. A command whose outcome the tracked files cannot settle is `not_checked` with the reason, never `missing`.
- Python 3.15 is supported and tested.
- Every `doc-check` finding names the change that fixes it: the line ends with `Fix: …`, and `--json` has `findings[].fix` (the `doc_refs` tool has `mentions[].fix`). A moved file is found from git (`renamed to <new> in <sha>` for identical content, `possibly renamed to …` below that), a removed name from the commit that removed its definition, and a misspelled heading, route, symbol, script, target or task from the closest defined name. Git only changes the text of a fix, never whether a reference fails, and a shallow clone gets the fix without git. A search that runs out of the 10 s budget keeps what it found and is not repeated until HEAD moves. The answers are cached under the user cache directory (`~/.cache/stack-intel/history`), never in the repository (see "Fixing a finding" in [the docs check](docs/docs-check.md)).

- `doc-check` checks the agent instruction files for references on every run, whatever `[docs]` says: `AGENTS.md` and `CLAUDE.md` at any depth, `.claude/rules`, `.claude/agents`, `.claude/commands`, `.github/agents`, `.github/instructions`, `.github/prompts`, every Markdown file inside a skill directory and every Markdown file an `@path` import names. An imported or skill file keeps the default rule of its name (a changelog is checked for links only), and a `[[docs.rules]]` entry of your own opts a vendored `AGENTS.md` out. The summary line ends with `N agent files (R references, F findings)` and `--json` has `agent_files`; with no docs in scope it counts `agent files`, not docs.
- Scripts that agent JSON launches through a project-directory variable (`$CLAUDE_PROJECT_DIR/...` or `${workspaceFolder}/...` in `.mcp.json`, `.github/mcp.json`, `.vscode/mcp.json`, `.github/hooks/*.json` and the hooks of `.claude/settings.json`) must exist, and the `Bash(...)` commands `permissions.allow` of `.claude/settings.json` names (`make`, `npm run`, `mise run`, ...) must be defined. A relative or `PATH` command is not checked, nor is a script the command tests for first (`test -x`, `[ -f`), may let fail (`|| true`), comments out or makes itself (`not_checked`, with the reason); `${CLAUDE_PROJECT_DIR:-.}` and the other shell defaults count as the variable.
- A path in a file inside a skill directory is also read from that skill directory (`scripts/run.py` in `references/guide.md`), and an agent, skill or command name the repository defines (``the `implementer` subagent``, `/deploy`) resolves instead of staying `unresolved`; a name it does not define keeps its status.
- A skill file is proven only where it is unambiguous: a link into the skill directory can fail, and every other reference in it (a path, symbol, command or route, a link that leaves the skill) is `ok` when the project has it and otherwise `not_checked` (`a skill may describe another project`). A `[[docs.rules]]` entry whose `paths` cover the skill turns every check back on. A changelog in a skill keeps its default rule in every skill root.
- In an agent file a symbol the project does not define is `unresolved`, not a finding, unless it is `Class.attr` of a project class: `WebFetch`, `PreToolUse`, `Intl.NumberFormat`, `useSonner()` and `<Toaster />` name the agent's tools or other projects. A path in a sample comment quoted in an agent file (`` `// Lock order: see docs/locks.md` ``) is not judged.
- A `[docs]` table with only `[[docs.rules]]` and `[[docs.ignore]]` entries needs no `scope` and means "agent files only".
- A symlinked `.claude/rules` is followed for references: the Markdown files under its target are checked, each real file once.
- Generated agent texts. One registry of the questions stack-intel and LSP answer renders a routing block for `AGENTS.md`, a session card and a subagent card (`.stack-intel/agent-card.md`, `.stack-intel/agent-card-subagent.json`) and the MCP server instructions, whose first 512 characters name every tool. Navigation stays with LSP, and the texts say so. See [Agents](docs/agents.md).
- `doc-sync [DOC …] [--check]` writes the text between `<!-- stack-intel:begin agents -->` and `<!-- stack-intel:end agents -->` and the two card files, atomically, and nothing else: it keeps a file's mode, BOM, line ends and final newline, and refuses a symlink that leaves the repository, a non-regular file, non-UTF-8 text and an invalid region. A second run changes nothing.
- `doc-check` reports a generated region or card file that differs from what `doc-sync` writes as `stale` (fix: `run stack-intel doc-sync`, with the `[agents] launcher` in place of `stack-intel`; blank lines do not count, so a formatter never makes a region stale), and a malformed marker pair as `invalid_region`, with the fix. References inside a region are not extracted. See [Generated regions](docs/docs-check.md#generated-regions).
- `[agents] launcher` sets the command prefix the generated texts show (default `stack-intel`).

### Changed

- The MCP server instructions are generated from the config: they open with a question to tool map, name every tool in the first 512 characters, and say what stays with LSP. Each tool description now opens with the question it answers.
- A config without `[docs]` now checks the references in its agent instruction files too, not only their structure: a stale path or command in `AGENTS.md` is a finding. The summary line counts them (`agent files (R references, F findings)`).
- The TypeScript helper uses TypeScript's async API, so it also runs under Bun. A file whose parse ends the compiler process is still `parse_failed`; its error now reads `the compiler process exited (code 2)`, with the exit code or the signal.
- The docs check `scripts` is renamed `commands`, and the reference kind `script` is renamed `command`. A config that still uses the old names fails with an error naming the new one.
- A `package.json` that cannot be read or parsed no longer adds a `parse_failed` diagnostic (which made the run incomplete): the script references that depend on it are `not_checked`, naming the file and the error. Makefiles, mise files and `.npmrc` files are treated the same way.
- The README is now an overview with a quickstart; the full reference moved to `docs/`, unchanged.
- Requires markdown-it-py 4.3.0 or newer, which fixes quadratic-time parsing of crafted Markdown that could stall `doc-check`. It also follows CommonMark more closely (code spans in link text, HTML blocks in list items, lowercase `<!doctype>`), so `doc-check` may report a reference it used to miss, or stop reporting one. PyYAML 6.0.4 or newer, the release the tests run against.
- The `not_configured` limitation message no longer repeats the config path, which is already its `file`: `no [backend] table: route references are not checked ...`.
- The app is imported with `TMPDIR`, `TMP` and `TEMP` set to a directory removed after the run, instead of the inherited `TMPDIR`, so temporary files it leaves behind do not pile up. A value in `[backend.capture] env` still wins.
- Each command imports only its own module: `stack-intel doc-check` no longer loads the MCP server and its dependencies (`doc-check --help` takes 0.13 s instead of 0.42 s), and `--help` loads none. Help text and error messages are unchanged.
- The docs check lists the repository with one `git ls-files` fewer when it has no submodule, and no longer runs a call that git 2.34 refuses.
- `schema_version` is 3: routes replies (`route_unmatched`, `route_match`, `dump routes --json`, `summary`) narrow `backend_only` to the backend-only routes no string names, and list the rest under `backend_only_string_referenced` (`summary.backend_only_string_referenced` counts them). A client that reads `backend_only` as every route with no caller should also read the new list. New limitations `string_search_unread`, `unscanned_import` and `unplaced_hole_call` keep the backend-only list from being confirmed.
- `doc-check` checks a changelog (a file named exactly `changelog`, `changes`, `releases` or `release-notes` in any letter case, or `HISTORY` or `NEWS` in capitals, with an optional version suffix, or a file under `release-notes/`; never an agent or instruction file) for links only when no `[[docs.rules]]` entry matches it, since it describes past releases. A rule of your own wins. The `--json` result lists `rule_docs` (each doc a rule narrowed, with its reason), and the summary line counts the docs under default rules. ADRs and decision logs are still checked in full.
- `doc-check` no longer fails two kinds of reference that belong to another place: a route `METHOD /path` in a section that shows requests to another host (an `http` fence with a non-local `Host:` header, a `curl` URL that is not an install or a download, or an absolute URL before the method) is `not_checked`, and so is a path that is not found in a sentence that places it in another repository (a link to another repository's page right before it, `upstream`, or `<name>'s repo`). A path this repository has or once had in git is still reported.
- A `./script.sh` that starts a command (a code span, or a line of a shell fence) is read from the doc's directory, the `cd` directories on the line and the repository root, and is `ok` when one has it. It is never reported missing, since an earlier command may create it (a download, a build output). Before, a code span was read from the doc's directory only and a fence did not check it.

### Fixed

- A command file in a subdirectory of `.claude/commands` is invoked as `/dir:name`: `.claude/commands/frontend/test.md` no longer resolves `/test`.
- `doc-check` reads `NNN` as a numbering placeholder in a path (`alembic/versions/NNN_name.py`), as it already read `NNNN`: such a path is `skipped`, not missing.
- A second script in one hook command was reported at the line of the `hooks` key; each is now at the line of its command, once per command.
- Orphan lists no longer confirm routes the frontend names by string, and path parameters holding `/` no longer match the wrong route. A backend-only route named by a string (`window.location.href`, an `<a href>` URL builder, a URL the backend hands out, a prefix constant such as `"/api/plugins/logos/"`, a `url_for("<handler>")`, a link whose last segment is a hole such as `` `/api/auth/${provider}` ``, a URL assembled with `urljoin` or `"/".join`, a second client outside the frontend root, a health check in a deployment file or Makefile) moves to a new list, `backend_only_string_referenced`, with each string's file, line and kind, and only the rest can be `backend_only_confirmed`: no analyzed call can reach the route and no searched string names it. That is evidence, not proof; the forms searched and their limits are in [Strings that name a route](docs/analysis.md#strings-that-name-a-route). A frontend call with a hole that may hold `/` and that matches no route, or a relative import of a file the routes scan does not read (a git-ignored generated client), now keeps the backend-only list from being confirmed. A template hole that fills its segment may stand for several consecutive parameter segments: `/plugins/${pluginId}/plan` now matches both `/plugins/{owner}/{name}` and `/plugins/{owner}/{name}/plan` as `possible`, with reason `multi_segment_hole`, instead of the first one exactly.
- A route mention no longer fails as `route method differs (served: GET)` because the app has a single-page catch-all (`@app.get("/{full_path:path}")`). A route that starts with a catch-all, also after a configured prefix, is matched last: `POST /printers/test` with the prefix `/api/v1` now finds `POST /api/v1/printers/test`; a mention only the catch-all could take is `not_checked`, or `route not found` when the catch-all serves another method. Routes with a literal before the catch-all (`/files/{p:path}`) are unaffected (see "Catch-all routes" in [the docs check](docs/docs-check.md)).
- `symbol_resolve` returns the whole Python declaration header as `signature`, not its first source line: `async def resolve_workspace(x_workspace_id: Optional[str], user: User, session: AsyncSession) -> WorkspaceContext:` instead of `async def resolve_workspace(`. It covers parameters, defaults, annotations, type parameters and the return annotation of a function, the bases of a class, and the value of an assignment (cut at 80 characters). It is one line of at most 300 characters, cut with ` …`, and has no decorators. Quotes are normalized (`'x'`) and comments in the parameter list are dropped.
- `symbol_resolve` returns the whole TypeScript declaration header as `signature` for variables, not their first source line. A variable's header runs through its type annotation (`export const DEFAULTS: Readonly<Settings> = { retries: 3, timeout: 1000, …`); for an arrow function or function expression it runs through the parameters and return type, up to `=>` or the body (`export const fetchPage = async <T>(url: string, options: Options = {}): Promise<Page<T>> =>`); any other value is cut at 80 characters. A class header (type parameters, `extends`, `implements`) and a function header are as before. Every TypeScript header is one line of at most 300 characters (was 200), cut with ` …`, without comments, decorators, trailing commas or padding inside parentheses (`foo(a, b)`, not `foo( a, b, )`), and text inside strings, templates and regular expressions is kept as written. Members and statements that only a newline separated get a `;` (`{ a: A; b: B }`).
- Lazy imports (Python 3.15, PEP 810) no longer count as running their module where they stand. `lazy import`, `lazy from … import` and an import of a module named in a literal `__lazy_modules__` run the module at the first use of the name they bind in code that runs at import, in their own module or in one that imports the name or reads it as an attribute (a package `__init__` that re-exports routers lazily); a module nothing uses there is listed as `deferred`, and the limitation on each of its routes names the lazy import. A `__lazy_modules__` the analysis cannot read is reported as `unresolved_lazy_modules`, and the imports after it are read as lazy. `__lazy_modules__` makes nothing lazy when `backend.python_version_file` names a Python older than 3.15. Before, the routes of a lazily imported module were listed as `static` with no limitation, although FastAPI may never serve them (see [How the backend analysis works](docs/analysis.md#how-the-backend-analysis-works)).
- An import inside a compound statement (a `with` or `try` body) after an include in the same block no longer counts as running before that include: under FastAPI before 0.137 its routes were listed although the include had already copied the router. In a loop body it still runs before the loop, since the next pass runs the include again.
- An edit to a config file the tsconfig `extends` (directly, through a chain or an array, or from a package in `node_modules`, including one installed nearer the frontend), or to the frontend's `package.json` (its `imports` field affects module resolution), now reaches the next routes call, even when it lands while the scan runs. The routes scan was keyed only by the tsconfig and the lockfile, so `route_match` and the other route tools kept answering from the old options until `refresh`.
- `doc-check` runs git with `LC_ALL=C`, so a translated git no longer hides the message the file listing reads to fall back for git versions that cannot recurse into submodules with `ls-files -s`.
- `doc-check --config <path>` no longer lets the repository's own `.stack-intel/config.toml` feed the symbol table: its ignore entries quote the names they ignore, so with the config read from elsewhere those references resolved, and the entries were reported as unused. The result no longer depends on where the config file lives.
- `doc-check` no longer reports five kinds of reference that name something the repository has:
  - A name qualified by the module or package that binds it at top level (`pkg.ProgressEvent` re-exported by `pkg/__init__.py`, `pkg.errors.AuthState` imported by `pkg/errors.py`, `test_widgets.TestWidgetLayout`), with or without `[backend]`. Star imports of tracked modules are followed (their `__all__`, else their public names; an absolute one only from the repository root, `src/`, `backend.root`, or a Python project directory (a tracked `pyproject.toml` or `setup.py`) or its `src/`). A name a module may bind at run time (a module `__getattr__`, or a star import of a module that is not tracked or builds its `__all__` at run time) is `unresolved` instead of `missing`.
  - A path written relative to a package directory whose first segment is also a top-level directory (`skills/builder.py` for `app/skills/builder.py`, and `skills/builder.run`): it now falls back to the same suffix match as other paths. The cost: a deleted root-level file whose path is the end of a deeper one now passes (`tests/conftest.py` once `backend/tests/conftest.py` exists).
  - A path that leaves the repository (`uv pip install -e ../sibling`, `../sibling/README.md` in the root README) is `not_checked`. A `..` in a command is read from the repository root and from the doc's directory, and is `missing` only when the directory it names right after the `..` is there (`../scripts/gone.sh` with `scripts/` present). After a `cd` earlier on the line, a command's paths are read from the `cd` directory and checked when their first directory is there (output the command writes is skipped), and are `not_checked` when the `cd` cannot be followed.
  - A pytest node id with a brace group (`::TestX.{test_a,test_b}` after a test file) names its file.
  - Braces in a glob (`web/**/*.{ts,tsx,mts}`) are alternatives: one match is enough, and the search stops at the first. Braces without a wildcard still need every file, also beside globbed alternatives (`web/src/{a.ts,b/*.ts}` needs `web/src/a.ts`).
- `capture`, `runtime-check` and the `library-capture` check of `verify` no longer wait out the 300 s timeout and fail with `TimeoutExpired` when the app starts a non-daemon thread or a child process at import (a background client, a helper process). The oracle writes its result atomically and exits without joining threads or running the app's exit handlers (`atexit`); the command waits for the oracle process instead of the end of its output, then kills its process group, so a child the app started does not outlive the run unless it left the group (`setsid`, `setpgid`, a double fork).
- `verify` no longer fails `docs-reference-lines` for a link whose text wraps onto a second line or a reference-style link (`[text][label]` with the definition elsewhere): doc-check reports both on the line the link opens, and the check now looks for the link there instead of its destination.
- `doc-check` and `doc_refs` no longer stall or fail on repository content built to be slow:
  - A glob in a doc or a mise `includes` entry with a dozen `*` between letters, matched against a long file name, took minutes, because it was compiled to a backtracking regex. It is matched in linear time, with the same meaning, in bounded memory, and a doc or `includes` glob over 256 characters is `not_checked`.
  - A path token that ends in a long run of colons or digits (`:1:1:1` and so on, tens of thousands of characters) is cut of its `:line` or `::node` suffix in linear time instead of quadratic.
  - A tracked code file holding a very long dotted chain (`a0.a1.a2` and so on, a thousand parts) used gigabytes of memory, since every window of the chain was kept. Windows of up to ten parts are kept, so memory grows with the file, and a longer name counts as used when each of its ten-part windows is.
  - A module with a chain of a thousand `elif` branches made `doc_refs` fail with `analysis_failed: RecursionError`; its top-level names are now read without recursion.
- The agent-file check no longer hangs or exits 2 on hostile input:
  - YAML aliases in frontmatter that loop (`paths: &a [*a]`) or expand to more than 1000 nodes in all (eight levels of ten-way aliases in a 1 KB rule held 4.7 GB) leave the frontmatter unread, as other YAML the library cannot load does, instead of exhausting memory or raising `RecursionError`.
  - A `.vscode/mcp.json` server nested deeper than Python's call stack (`env` 2,000 levels deep) is walked without recursion.
  - A line separator Markdown does not count (U+2028, form feed, `\x85`) before the instruction map's heading or an escaped `\@import` no longer shifts the lines: it reported a false "instruction map has no entry for ..." or a broken import.
- `doc-check` reads GitHub's line links to Markdown files: with `?plain=1`, `#L3`, `#L3-L4` and column forms (`#L3C2-L4C5`) name lines, not headings, and are broken only past the end of the file (`README.md?plain=1#L14`).
- `doc-check` no longer stops checking the rest of a fence after a `cd` inside a closed subshell (`(cd web && npm ci)` then `make build`): the later lines were `not_checked`.
- `doc-check` no longer carries an `export` made inside a subshell (`(export PREFIX=x)`) to later commands and fence lines: it ends with the subshell, as a `cd` does.
- `doc-check` reads a `cd` in a `{ ...; }` group, which runs in the current shell, like a `cd` outside a group; the group's first command was not read at all.
- `verify` no longer ends with a traceback when a backend module is too deeply nested to parse (a 100,000-term `+` chain): the check skips the module, as `summary` does. A check that crashes for any other reason is `ERROR` with the file, line and function of the crash.
- `doc-check` and the other commands print control characters in repository text as escapes (`\n`, `\u001b`). A doc link to `gone%0A::error::x` printed a line of its own starting `::error::x`, which GitHub Actions reads as a workflow command (a forged annotation, `::add-mask::`, `::stop-commands::`); a file name with a line break or a terminal escape did the same. The legacy `##[error]` syntax, which the runner reads anywhere in a line, is printed as `##\u005b`, and `::` at the start of a line as `\u003a:`, also when a command writes it in pieces. An internal error exits 2 with its traceback printed the same way. JSON output is unchanged in meaning; the MCP server's text replies escape the analysis limitations too.
- The repository root is found when the checkout directory's name ends in a space (it exited 2), and the `git` call that finds it has the same timeout as the other `git` calls.
- A file of the analyzed repository that is a symlink to a FIFO or a device no longer hangs or exhausts memory: a `.python-version` symlinked to a FIFO made `status` and every MCP tool hang, and a doc symlinked to `/dev/zero` grew `doc-check` by gigabytes. Every read of a repository file now takes only a regular file of at most 64 MiB, opened without blocking, and follows a symlink only to a regular file (inside the repository, through a symlinked directory too, for docs, code files, the lock, the version file and the library capture); anything else is reported as unreadable. The TypeScript helper's own reads of frontend files stay bounded by its timeout.
- `doc-check` no longer makes the run incomplete (`stat_failed`, exit 2) for a tracked symlink that is dangling, as one into a submodule that is not checked out or into ignored build output is, or that points outside the repository or at a FIFO or device: the file has no content in the checkout, so it adds no words or definitions and the references that depend on it are `not_checked`. A symlink to a regular file inside the repository is still read.
- `status` no longer fails with `internal_error`, and `di_deps` with `analysis_failed`, on a library capture or `uv.lock` nested too deeply to parse: the capture is a `parse_failed` diagnostic (so is a `sub` tree more than 100 levels deep) and the lock gives the `unknown` include model. A config nested too deeply is a config error.
- The interpreter guard reads every `.python-version` form uv and pyenv write: `3.15t`, `3.15+freethreaded`, `cpython@3.15`, `cpython-3.15`, `python3.15` and a file with a UTF-8 BOM used to fall back to 3.14, so a 3.14 server analyzed a 3.15 backend instead of refusing with `runtime_incompatible`. A version file that exists but cannot be read is named in `status` (`runtime.python_version_file`).
- Analyzing a FastAPI app whose import-time calls fan out into thousands of call chains (a function calling the next one twice, ten levels deep) no longer takes time that grows with the routes times the call depth: 2,048 routes took about 10 s and now take under 0.1 s. The result is unchanged.
- `dump routes --unmatched` no longer lists every route as backend-only when the frontend could not be analyzed: it exits 2 and says why, as the MCP `route_unmatched` tool does. Plain `dump routes` still lists the backend routes.
- `dump routes` prints the `INCOMPLETE` banner once in text mode (on stdout); stderr no longer repeats it.
- `config-check` now fails (exit 1, naming the key) when a path the config names does not exist in the checkout, such as a misspelled `[frontend] lockfile`. Before, only the keys were checked. `backend.capture.python` need not exist.
- A mise config that does not parse on Python 3.14 now says to run stack-intel with Python 3.15 in case the file uses TOML 1.1 syntax.

## 0.2.3 - 2026-11-05

### Added

- `doc-check` checks documented npm scripts (`npm run <script>`, `npm test`, `npm start`, in code spans and shell fences) against the `scripts` of the `package.json` they run in.
- `doc-check` reports skill directories without a `SKILL.md` and an `.mcp.json` that does not parse.

## 0.2.2 - 2026-11-05

### Added

- `capture --if-stale` starts the app only when the committed capture file is stale, as the analysis would report it. Gaps a capture could not fill are recorded in an optional `unfilled` key, so an attempted gap does not start the app on every run.

### Fixed

- `capture --if-stale` converges: a missing capture file is stale, entries the analysis would not apply move to `unfilled`, and the number of runs of the app is no longer capped.
- The capture file no longer holds machine-specific paths.

## 0.2.1 - 2026-11-05

### Added

- A command or MCP tool that needs the frontend and finds no TypeScript installs it the way `code-intel setup` does. Commands install before running; the MCP server installs in the background and answers with a `frontend_provisioning` problem until it is ready. `CODE_INTEL_NO_AUTO_SETUP=1` turns this off.

### Fixed

- TypeScript is provisioned when `CODE_INTEL_NODE` is set, with the `npm` beside that `node`.

## 0.2.0 - 2026-11-05

### Added

- The `capture` command and the library-capture file: what installed code contributes to the app (library routers, dependencies), recorded by running the app in a clean environment, and a `[backend.capture]` config table.
- The analysis applies the capture to routes, dependencies, route matching, `verify` (a `library-capture` check), `runtime-check`, `status` and `summary`. A capture whose distribution versions differ from the lock is applied with a `library_capture_stale` limitation.

### Changed

- `runtime-check` defaults `--python` to the config.
- Dependency floors raised to the newest stable releases.

### Fixed

- Malformed capture entries are rejected with a `parse_failed` diagnostic, and the oracle's app process is killed as a group on timeout.
- `FastAPIInstrumentor.instrument_app` is recognized under its real module, `opentelemetry.instrumentation.fastapi`, again, and the `route not found` hint no longer names one framework: it points at the limitation when the route may be mounted by code the analysis cannot see.

## 0.1.0 - 2026-11-05

### Added

- Static analysis of a FastAPI backend (routers, dependency injection) and a TypeScript frontend (API calls, JSX usage, symbols, React Router pages), served to coding agents over MCP.
- One config file in the analyzed repository and `config-check` to validate it.
- `setup`, which installs the TypeScript compiler the frontend analysis needs.
- `doc-check`, which checks the docs' paths, anchors, routes and symbols, doc reachability and agent files against the code.
- `verify`, `summary` and `runtime-check`, which check the analyzers against each other and against the running app.
- Every walk is limited to git-visible files.
