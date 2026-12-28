# Getting started

Setting stack-intel up in a repository is one command, `init`. This page says what it does, the few things it leaves to you, and what teammates and new releases need. Run every command from the repository root, in a git repository, and check the [requirements](install.md#requirements) first: uv and git, and Node.js or Bun for a TypeScript frontend.

1. [Run `init`](#1-run-init)
2. [Fix the first findings](#2-fix-the-first-findings)
3. [What `init` leaves to you](#3-what-init-leaves-to-you)
4. [For teammates](#4-for-teammates)
5. [New releases](#5-new-releases)
6. [When the routes are built at run time](#6-when-the-routes-are-built-at-run-time)

## 1. Run `init`

```sh
uvx stack-intel@latest init --dry-run   # what it would write, and the first problems
uvx stack-intel@latest init             # set it up
```

`init` reads the repository and prints what it found, one section after another:

- **Detected**, or `Using .stack-intel/config.toml` when a config is already there. The tables it proved: the FastAPI app (`[backend]`), the TypeScript or JavaScript frontend (`[frontend]`) and how it calls the API (`[[frontend.clients]]`), the docs (`[docs]`). A backend proven here ends its line with what runs the app, such as `(run by Procfile:1)`: the first such place; on a first run `--verbose` lists them all. The analyzers themselves are the proof: a backend is written only when its routes resolve and nothing seen contradicts it, such as a second app or a doc naming a route it does not serve. With a frontend, the calls decide where that proof is missing: the app that answers most of them, while no other answers a tenth as many, is written with the numbers, when a server command names it (with no server command in the repository, when it is the only app), it is not under `scripts/`, `examples/` or the like, and at most a tenth of its routes, and no route the docs name that it lacks, is declared by a route decorator elsewhere (a mock, an old copy or an app that cannot be read). Such a row, and a comment above the written `[backend]`, name what else the repository's commands run: check the pick against them. With a config in place, the section shows what that config checks, and `init` suggests only the tables it lacks. A registry (`[[registries]]`) for each Protocol of the application whose classes a name string tells apart: a `str` member whose name ends in `name`, `key`, `id`, `code`, `slug`, `label`, `kind`, `type` or `format`, read by [the registry analysis](analysis.md#registries) from at least two of its implementers, each a string with no space in it that no other implementer holds. A Protocol of that member alone also needs a class that names it as a base. Test, example and vendored code is left out. A binding whose key cannot be read is counted on the row, and `registry_lookup` lists it with why; above ten such bindings for each class read, the row says the counts and no entry is proposed. The entry is named from the Protocol's class in kebab case, with its module before it or a number after it where two would read alike. A config that has a `[[registries]]` entry is offered no other.
- **Left-out rows.** A table it could not prove stays in this section as `left out`, with the reason and its numbered candidates. On a terminal `init` asks a numbered question for each choice, "none" included; a backend or frontend picked there gets the frontend clients proven against it in the same run. With `--yes` it leaves each one out, writes the candidates into the config as comments, and Next says which to uncomment. Where the choice is between FastAPI apps, a line for each app the repository names says which lines name its file (none where more than ten apps are open) (`pkg.demo:main`, `python -m pkg.demo`, its path, or its own `uvicorn.run`), test files, lock files, links, files over 500 KB and commented-out lines left out; it says where to look, not what runs.
- **Not set up.** Each piece of wiring that is not in the repository and that this run leaves out, with the reason, and the command to add it yourself where there is one. A piece that is in the repository and that this run leaves as it is (left out with `--skip`, or its launcher did not start) is under **Left as it is**, with its reason. `--skip` removes nothing, so a skipped piece that is there says that, and names its hook or workflow file.
- **The files.** `Would write` with `--dry-run` and when there is no terminal, `Will write` when it asks you first, `Wrote` after writing. Only `.stack-intel/` is grouped on one line; `--verbose` lists its files too. When there is nothing to write, one line says `Already set up: …` and names the pieces that need nothing.
- **Docs check**, **Worth a look** and **Next**: the first `doc-check` (see [2](#2-fix-the-first-findings)), facts about the repository worth checking, and one action for each item with its command.

For a repository with two FastAPI services and a React `web/`, `uvx stack-intel@latest init --yes` prints:

```
stack-intel <version> · ~/shop

Detected
  docs      README.md, docs/**/*.md
  backend   left out: 2 FastAPI apps or import roots fit, and nothing shows which is the backend
              1. main:app in services/billing/
              2. main:app in services/shop/
  frontend  web/
  clients   left out: init proposes clients only beside a proven [backend]
            Found fetch in web/src/api.ts:1, not proposed: its calls were not matched to routes

Wrote 13 files
  .stack-intel/                      config.toml, init.toml, agent-card.md,
                                     agent-card-subagent.json, generated.toml, mcp.sh, lefthook.yml
  AGENTS.md                          new, with the routing block
  .mcp.json                          new, with the stack-intel MCP server
  .claude/settings.json              new, with 4 agent hooks
  .lefthook/pre-push/stack-intel-doc-check
    new
  lefthook.yml                       new
  .github/workflows/stack-intel.yml  new
The git hooks are on in this clone (init ran lefthook install).

Docs check: no problems (2 docs, 2 agent files)

Worth a look
  Markdown outside the docs scope: notes/
  Add any that is documentation to [docs] scope.

Next
  1. Choose the backend: uncomment one of its 2 candidates in .stack-intel/config.toml, then run:
       uvx stack-intel@latest init
     Until then, the docs check does not check route mentions and no frontend client is proven.
  2. Review and commit what init wrote:
       git status
  3. In GitHub Copilot CLI, trust this folder when it asks at the start of a session.
     It then runs the agent hooks (release 1.0.115 or later) and starts the stack-intel MCP server.
  4. In Claude Code, approve the stack-intel MCP server when it asks.
     Until then, claude mcp list shows it as pending.
```

`--verbose` adds what detection read, each candidate as TOML, every file and the reference counts of the check.

Then, without `--yes`, it lists the files it will write and asks `Write these files? [Y/n]`. With `--yes` it asks nothing and leaves every choice out; an agent or a script runs that. Without a terminal and without `--yes` it writes nothing and exits 2. The options and exit codes are in [Commands](commands.md).

What it writes, each a piece `--skip` leaves out (`--skip mcp,ci`):

| Piece | Files | What |
| --- | --- | --- |
| (always) | `.stack-intel/config.toml`, `.stack-intel/init.toml` | The config it detected, with the left-out candidates as comments at the end, and the release that last ran `init`, which no line runs. An existing config is kept as it is but for `[agents]`: `init` adds that table when there is none, and moves the `launcher` of one it wrote when an earlier release's spelling or the backend's Python changes. |
| `agents` | `AGENTS.md`, `CLAUDE.md`, `.stack-intel/agent-card.md`, `.stack-intel/agent-card-subagent.json` | The [routing block](agents.md#the-routing-block), in the instruction files the repository has (`AGENTS.md`, and `CLAUDE.md` or `.claude/CLAUDE.md` unless it imports `AGENTS.md`), and the [agent cards](agents.md#the-agent-cards). It creates `AGENTS.md` only when there is none of them, and never creates `CLAUDE.md` or adds an `@AGENTS.md` import: Claude Code reads `AGENTS.md` itself when there is no `CLAUDE.md`. |
| `mcp` | `.mcp.json`, `.stack-intel/mcp.sh`, and `.github/mcp.json` and `.vscode/mcp.json` when they exist | The [MCP server](install.md#mcp-client-entry). Beside a `.github/mcp.json` it creates no `.mcp.json`, which would hide that file from Copilot CLI; Next then says how each person adds the server to Claude Code. |
| `hooks` | `.claude/settings.json` | The four [Claude Code hooks](agents.md#claude-code-and-copilot-cli-hooks). |
| `git-hooks` | `.stack-intel/lefthook.yml`, `.lefthook/pre-push/stack-intel-doc-check`, `lefthook.yml`, or `.pre-commit-config.yaml` | The [git hooks](agents.md#git-hooks-lefthook): `doc-impact` before a commit, `doc-check` before a push. It then runs `lefthook install` when `lefthook` is on `PATH` and no other hook would be switched off. With a `.pre-commit-config.yaml` and no lefthook config, it adds [an entry there](agents.md#git-hooks-pre-commit) instead. Not set up beside husky or a `core.hooksPath`. |
| `ci` | `.github/workflows/stack-intel.yml` | The [CI job](agents.md#ci), for a repository with `.github/workflows/` or a github.com remote. |

A file it adds to keeps the rest of its bytes. A JSON file with comments or trailing commas, or a lefthook config it cannot extend, is left as it is, and the entry to add is printed. No line it writes names a version: each runs the latest release, with the dependencies that release was tested with, as `uvx -p 3.14 'stack-intel[locked]@latest'` in an agent's shell and from uv's cache in the hooks ([how `init` runs it](install.md#how-init-runs-it)); before writing one, `init` fetches the latest release once, which also downloads it. A repository that already runs stack-intel its own way keeps it: `init` writes the config and the block with that launcher, adds no MCP entry, hook or workflow beside it, and names what it found ([Running it another way](install.md#running-it-another-way)).

Review the changes with `git status` and commit them.

## 2. Fix the first findings

`init` ends with the first `doc-check` and prints its problems, each a `path:line: message. Fix: …` line, for example:

```
docs/api.md:6: route not found: GET /api/orders (not in the analyzed backend routes). Fix: remove the mention, or add the route
```

Fix each problem in the doc, or, when the doc is right and the check cannot know it (a route another service serves, an example path), add a [`[[docs.ignore]]`](configuration.md#docs) entry with its `reason`. Never silence a problem that is true. Old findings do not stop a push or a pull request: the pre-push hook and the CI job fail only on what [the push or the pull request brought](docs-check.md#what-a-change-brought), so you can fix the old ones when you like. With no remote branch yet, the first push fails on every finding. A doc whose content should only have working links (a changelog, imported material) gets a [`[[docs.rules]]`](configuration.md#docs) entry. Run the check again with the launcher `init` wrote into `[agents] launcher` until it exits 0:

```sh
uvx -p 3.14 'stack-intel[locked]@latest' doc-check
```

With `[frontend]`, the first run installs TypeScript into a per-user cache, once per machine.

Two things decide how much a mention proves:

- **Symbols.** A CamelCase name or a call form (`get_current_user()`) fails when the code no longer defines it; a bare lowercase name (`get_current_user`) is only `unresolved`, so a rename of it is not a finding. Write the names that must stay true in a failing form; see [Symbol tiers](docs-check.md#symbol-tiers).
- **Commands.** `npm run X`, `make X` and `mise run X` are checked against the scripts, targets and tasks the repository defines. `bun run X` and `bun X` are not, because Bun also runs a file or binary of that name; see the `command` row of the [reference kinds](docs-check.md).

Informational limitations (`ⓘ`), such as `[not_configured]` for a table the config leaves out, do not fail the check; a `⚠ INCOMPLETE` banner does, and says what the check could not see. The exit codes are in [Commands](commands.md), and what each finding means in [Docs check](docs-check.md).

## 3. What `init` leaves to you

`init` writes only what it proved. What it left out is in its output with the reason; add it to `.stack-intel/config.toml` by hand or fix the cause, then run `init` again, which brings the routing block, the cards and the other generated text up to date with the config: a config committed alone fails the docs check as `stale`. A later run keeps the config's tables as they are, so it prints a table it can now prove, to paste. That includes the `[[frontend.clients]]` entries it proves against a `[backend]` or `[frontend]` you added by hand, when the config has no client yet.

- **A frontend client it could not prove.** The route tools need at least one [`[[frontend.clients]]`](configuration.md#frontendclients) entry: without one, no API call is found. `init` writes a client only when its calls match the backend's routes. Each one it does not write is named under the row with the reason and listed in [`[[frontend.unread]]`](configuration.md#frontendclients), so route answers say which routes it may call. A top-level function that passes its URL parameter on to `fetch` or an axios instance unchanged, directly or through another such wrapper, or to a `fetch` its callers may inject for tests (`deps?.fetch ?? fetch`, when no non-test call injects one), is written as a `call` client when the TypeScript program proves it and its callers' calls match: the outermost wrapper that still takes a URL, with a path it puts in front of the URL as `base_path`. The server's address before that path is no part of it: `process.env.X` or `import.meta.env.X`, also with `""` or a loopback origin such as `"http://localhost:8000"` as fallback and with its trailing slashes replaced away; a path in such an origin is part of `base_path`. A server address may be that of another service than the backend. Two variables are taken for two servers unless both fall back to the same port, or to `""`. Which of them are left out is the rule of the next item, shared with axios instances; a wrapper left out takes with it a wrapper under it that has no calls of its own. A wrapper left in may still reach another service, as when one variable without a fallback is all the code says, and the output names the variable. So is a path added only to a URL that lacks it (``url.startsWith("/api") ? url : `/api${url}` ``, also with `"/api/"` as the test), where the [route analysis reads it so](configuration.md#clients-without-base_path), which it does not behind a fallback origin, and no call matches only without it: where one does, a proxy may strip it, and `init` does not write that client. Where the calls match without the path a client adds, `init` prints the `[[frontend.clients]]` entry with `base_path = ""` and the two counts, where it would be written so: paste it where a proxy removes that path before the backend, and take that client out of `[[frontend.unread]]`. Where `init` writes no client, what it prints to paste, that entry or a refused method's, comes with the `[[frontend.unread]]` entries for the clients it does not add. `init` names the line and the variable of each wrapper it writes behind a server address, and says where route answers name that line as a URL the analysis cannot read. A method of a named top-level class that passes its URL parameter on the same way is written as a `method` client, its fetch possibly a readonly field `options.fetchImpl ?? fetch` when no non-test `new` passes one. The rest of the init, as in `const { skipAuth, ...rest } = options || {}`, counts as passed on when `method` is not taken out. A top-level function that reads its URL from an object it is handed (`o.url`, or `({ endpoint }) => …`) and passes it on the same way is an [`options` client](configuration.md#frontendclients), with `url_property` the name it reads and `method_property` or `default_method` as it sends the method; it is not proposed where its code does not say which. It is written where its calls match as any client's do. Where they do not prove it, but some match a route and none matches nothing, as where a caller's `method` sits inside another property (`send: { method: "POST" }`) and so reads as `UNKNOWN`, `init` prints the entry to paste. An `options` client takes no `base_path`, so one that puts a path before the URL is named and not written. Neither is one proposed that writes, assigns or hands on the init it takes from the object (`options.method = "POST"`, `sign(o.send)`), that also sends the URL another way (`XMLHttpRequest`, `navigator.sendBeacon`, `$.post`, a verb call of an HTTP library), or whose URL has a default. A helper that requests by a config object, as `axios({ url: o.url, method: o.method })` or `axios.request(…)`, gets no entry either. A wrapper that changes the URL in another way, takes the server's address from anything else (a parameter, a member, a path or another host as fallback), puts it before the URL of a client that puts something there itself (an axios instance with a `baseURL`), sets the method and takes more than the URL, writes onto its init or a copy of it (a header included), calls a client that may change the method, uses `arguments` for more than its length, or is a nested function, a generated API client or calls that match too few routes is not written, and the output names it; describe how the frontend calls the API yourself, with `base_path` for the prefix the client adds to every URL.
- **An axios instance whose `baseURL` comes from the environment.** `init` takes `process.env.X` or `import.meta.env.X` to hold an origin, also with `""` or an address of this machine such as `"http://localhost:8000/api"` as fallback, through a const, a template or a ternary whose branches agree. The path after the origin (here `/api`) is the client's `base_path`, else it is `""`. The client is written only where its calls then match the backend's routes, and `init` names the variable: if it holds a path as well in production, add that to `base_path`. An instance with a written address of another host is not written. An instance or a wrapper that may send to another service is left out and named: where the clients name more than one server (two variables that do not fall back to the same port or to `""`), one that does not fall back to `""`; else a wrapper with a fallback origin, or an instance with a written address and no variable, where other calls that match routes name no server (an instance with a variable is not left out for its fallback: a direct `fetch` of its own address is such a call). A wrapper through a client left out goes with it, and no client is written where most matching calls go through such clients.
- **Several apps or frontend projects.** A repository with two FastAPI apps or two frontends (a TypeScript project, a package beside a `tsconfig.json`, or a JavaScript one, a package that names a UI framework and holds `.js`, `.jsx`, `.mjs` or `.cjs` sources and no `tsconfig.json`) gets a question on a terminal and, with `--yes`, the candidates as tables to paste, unless the frontend's calls decide the backend (see **Detected** above) or one app is the one started: the one a server command names, else the one a README starts in a shell block or a code span. Apps under `examples/`, `demo/` and the like count only where there is no other, and two started apps, a mount, or a command or doc that speaks for another leave the choice open. Otherwise a backend whose docs name routes it does not serve is left out the same way, since it may be the wrong app; docs whose route mentions all pass without matching a route, such as one naming only the start of its routes (`/api/*`), a frontend page or a route the check skips, do not leave it out. See [`[backend]`](configuration.md#backend) and [`[frontend]`](configuration.md#frontend).
- **A directory without `__init__.py`.** When `main.py` sits beside `routers/` and a router is included from a directory without `__init__.py`, the backend is left out with `add __init__.py to <dir>`: Python imports such a directory only when no installed package has its name, which the analysis cannot see. Add the file and run `init` again; see [A flat backend](configuration.md#a-flat-backend).
- **A `src` layout.** A command that imports the app from `<project>/src` proves it through the installed project: a poe, pdm or hatch task of the project, `uv run`, `pdm run` or `hatch run` from its directory, a `[tool.fastapi]` or `[project.scripts]` entry, or an image that runs the venv a builder stage installed the project into, non-editable, copied to the same path. `init` takes it only when the build backend ships `src/` by default with no setting that moves what it ships (one that spells out the default is fine), `src/` holds one package and no module, and nothing the command runs from, nor `PYTHONPATH`, can put another package of that name first; otherwise the backend is left out with the reason.
- **An image's working directory.** A Dockerfile's command proves the app from the directory its `WORKDIR` holds, read from the `COPY` lines that place it: plain paths, wildcards matched against git's files as Docker matches them (`uv.lock*`, `requirements*.txt`), and a submodule that is not checked out, copied below `WORKDIR`. A source through a build argument, `COPY` lines that disagree, a wildcard `init` cannot match exactly or a `.dockerignore` may exclude, `COPY --parents` or `--exclude`, a `.dockerignore` that may leave out what the command imports its app from, and such a submodule copied at or above `WORKDIR` leave the directory unknown, and the command proves nothing; the output names the cause when it is a link or an ignore file. So do a source, or a wildcard match, that is a symbolic link to a directory or to a path that is not a tracked file inside the build context, copied at, above or below `WORKDIR` (`COPY` copies what it points to), a URL or git source, an `ADD` with a wildcard, and an `ADD` there of a file that may be an archive by its name or its content, or is a Git LFS pointer. The ignore file counts only against the files the command imports its app from: the module and the package `__init__.py` files on its path, the `.py` file `fastapi run` names, or for `fastapi run` alone the `pyproject.toml` with its `[tool.fastapi] entrypoint`, else the default file fastapi-cli discovers (`main.py`, `app.py`, `api.py`, `app/main.py` and so on); an entry such as `tests/` changes nothing. `init` reads git's files: a file or directory git ignores that a local build context still holds is not seen, though a `.dockerignore` on disk is read.
- **A module of one name.** The command of a Dockerfile, or of a compose service built from one, proves the app whose `module:app` it names when only one file of the repository can be that module and the image copies that file in, wherever it runs from: an image puts its code where it likes. A second file of the name asks for the directory again. A README's command proves no app by itself; it only chooses among several. Where an image proves nothing, the reason names the first of its instructions `init` could not read.
- **A JavaScript frontend with an alias.** A React app in `.jsx` gets `[frontend]` with no `tsconfig` (or its `jsconfig.json`), and its `fetch('/api/...')` calls match the backend's routes. When its Vite config may set `resolve.alias` and no `jsconfig.json` has `compilerOptions.paths`, `init` leaves the frontend out with that reason: add a `jsconfig.json` with `paths`, then set `[frontend] tsconfig` to it. See [`[frontend]`](configuration.md#frontend).
- **React Router pages.** `init` does not detect page modules. Set [`[frontend.pages]`](configuration.md#frontendpages) so that a doc's bare page paths are checked.
- **Docs and route prefixes.** `[docs] scope` covers `README.md`, the `README.md` files under `.claude/` and `.agents/` (not under their `skills/`, `plugins/`, templates, examples or submodules), and the Markdown under `docs/` (or the site's source directory). Set `route_prefixes` when docs write routes without the prefix the app mounts them under, and add [`[docs.reachability]`](configuration.md#docs) to have every doc linked from an index.

Check a config you edited with `config-check`, which prints each missing path with its fix ([`config-check`](commands.md)).

## 4. For teammates

Nothing is installed but uv. On a teammate's machine the first session, MCP server start or git hook downloads the latest release; the edit hooks stay silent until then. Each teammate, once per clone:

- runs `lefthook install` (after `uv tool install lefthook`), since git hooks are per clone and nothing committed can turn them on. `init` did it in your clone when it could, and said so. With pre-commit instead, runs `pre-commit install --hook-type pre-commit --hook-type pre-push`, since `pre-commit install` alone installs only the hook types `default_install_hook_types` names (`pre-commit` by default);
- approves the stack-intel MCP server when Claude Code asks, at the first session in the repository (until then `claude mcp list` shows it pending);
- with GitHub Copilot CLI, trusts the folder when it asks, since it runs the hooks and starts the MCP server only in a trusted folder; the hooks need Copilot CLI 1.0.115 or later.

A personal `CLAUDE.local.md` stops Claude Code from reading `AGENTS.md` for that person, so when the routing block is only in `AGENTS.md`, its owner adds a line `@AGENTS.md` to it; `init` notes such a file when it sees one.

## 5. New releases

Nothing to do. No line `init` wrote names a version, so a new release reaches the repository without a commit:

- **CI** asks the index for the newest version on every run, and runs it.
- **The hooks, the git hooks and the MCP server** run, from uv's cache, the newest release their last background fetch found, and fetch again in the background at each session start, server start and git hook run, which nothing waits for. Each run uses what the last fetch found, so a new release reaches the edit hooks within the session after it comes out (the session start fetches it), and the MCP server and the git hooks from their second start or commit after it, with no restart.
- **An agent's shell** runs `[agents] launcher`, which asks the index on every call.

A new release can report something an earlier one missed, in CI first; the [changelog](../CHANGELOG.md) names the findings each release adds. The routing block and the cards that a newer release words differently are a note, not a finding, as long as nothing in the repository changed since `doc-sync` wrote them ([across releases](docs-check.md#generated-regions)); run `doc-sync` to take the new wording.

Run `init` again when the changelog says what it writes has changed, such as a hook's shape or the workflow's action refs:

```sh
uvx stack-intel@latest init
```

It replaces an entry or workflow that an earlier release wrote and nobody edited with the current one, and keeps an edited one, moving only its launchers. It brings the routing block, every other generated region and the cards up to date, as `doc-sync` does, and runs `doc-check`. It adds no piece that is absent, so one you deleted stays deleted; it lists each under Not set up with the command that adds them, `uvx stack-intel@latest init --add <piece>`. A repository an earlier release set up with a launcher that names a version (0.3.0rc6 wrote those) moves to the current lines in this one run; commit it in one commit.

A repository only moves up: when `.stack-intel/init.toml` records a newer release than the one running, `init` writes nothing and says to run `uvx stack-intel@latest init`.

## 6. When the routes are built at run time

The backend analysis reads routes from source. Two kinds of code it cannot read, and each has a capture: stack-intel imports the app once, under an interpreter with the backend's dependencies, and records what it found in `.stack-intel/library-capture.json`, which is committed and applied without running anything.

- **The app itself is built at run time**: `app` names a factory (`app.main:create_app()`), or an installed library assembles the app. `init` does not write such a backend, and a config that names it gets `unresolved_app` from `doc-check` and no route. When the module also binds the app (`app = create_app()`), point `app` at that instance instead. Otherwise set `source = "capture"`; see [Captured route table](configuration.md#captured-route-table).
- **A library adds routers or dependencies** (`include_router(fastapi_users.get_users_router(...))`, `Depends(current_user)`): the app is read, but those routes and guards are missing, reported as `unresolved_include` or `unresolved_dependency`. See [Library routers and dependencies](analysis.md#library-routers-and-dependencies).

Both need `[backend] lock` and a `[backend.capture]` table whose `python` is the backend's virtual environment. Install the locked dependencies, capture with the launcher from `[agents] launcher`, and track the file:

```sh
(cd backend && uv sync --locked)   # in the backend's project directory
uvx -p 3.14 'stack-intel[locked]@latest' capture
git add .stack-intel/library-capture.json
```

Until git tracks the file, the routes it holds are not used and every route mention is `not_checked`. Refresh it with `capture --if-stale` (a pre-commit command can run it) and check it in CI with `capture --check`.
