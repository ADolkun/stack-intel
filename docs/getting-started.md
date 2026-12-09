# Getting started

One path to adopt stack-intel in a repository, from the first check to the checks that run on every change. Each step links to the reference for its details. Run every command from the repository root, in a git repository.

Which steps a repository needs depends on its shape:

| Step | FastAPI + TypeScript (Node.js or Bun) | FastAPI service, no frontend | Docs and agent files only |
| --- | --- | --- | --- |
| [1. Pin the version](#1-pin-the-version) | yes | yes | yes |
| [2. Write the config](#2-write-the-config) | `[backend]`, `[frontend]`, `[docs]` | `[backend]`, `[docs]` | `[docs]` |
| [3. Fix the first findings](#3-fix-the-first-findings) | yes | yes | yes |
| [4. Generate the agents block](#4-generate-the-agents-block) | yes | yes | yes |
| [5. Check every commit and pull request](#5-check-every-commit-and-pull-request) | yes | yes | yes |
| [6. Give agents the tools](#6-give-agents-the-tools) | yes | yes | yes; of the MCP tools, the docs and symbol tools answer |
| [7. Upgrade](#7-upgrade) | yes | yes | yes |
| [8. When the routes are built at run time](#8-when-the-routes-are-built-at-run-time) | only for such an app | only for such an app | no |

The [requirements](install.md#requirements) are Python 3.14 or 3.15, [uv](https://docs.astral.sh/uv/) and git, and for a frontend Node.js 18 or newer or Bun 1.4.5 or newer.

## 1. Pin the version

Pin one release in `.stack-intel/requirements.txt`, so every caller runs the same one, and make `stack-intel` in your shell run it:

```sh
mkdir -p .stack-intel
echo "stack-intel==$(uvx stack-intel@latest --version | cut -d' ' -f2)" > .stack-intel/requirements.txt
alias stack-intel='uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel'
```

The aliased command is the launcher every caller uses (an MCP client, CI, a git hook); the commands below assume the alias. Use `--python 3.15` when the backend needs Python 3.15. The launcher, pinning in `mise.toml` instead and pinning an unreleased commit are in [Install and launch](install.md#install-and-launch).

## 2. Write the config

`.stack-intel/config.toml` names the parts of the repository stack-intel reads. Start from the example for your shape in the [README's quickstart](../README.md#quickstart) or in [Partial configs](configuration.md#partial-configs), then adjust:

- **Backend.** `root` is the directory that holds the package (`.` when the package is at the repository root), `package` the package and `app` the FastAPI instance as `module:attribute`. Add `lock` (the backend's `uv.lock`): it decides how FastAPI includes routers, and the capture in step 8 needs it. When the backend declares its Python version in a `.python-version`, name it in `python_version_file`. See [`[backend]`](configuration.md#backend).
- **Frontend.** `root` and `tsconfig` are required. Without at least one `[[frontend.clients]]` entry no API call is found: describe how the frontend calls the API (an axios instance, a `fetch` wrapper, a generated client), and set `base_path` to the prefix the client adds to every URL. Name the lockfile in `lockfile` (`frontend/package-lock.json`, or `frontend/bun.lock` with Bun). See [`[frontend]`](configuration.md#frontend) and [`[[frontend.clients]]`](configuration.md#frontendclients).
- **Docs.** `scope` lists the Markdown files to check. Set `route_prefixes` when docs write routes without the prefix the app mounts them under (`GET /items` for `/api/items`). Add [`[docs.reachability]`](configuration.md#docs) to have every doc linked from an index. The [agent instruction files](docs-check.md#agent-instruction-files) Claude Code and GitHub Copilot load (`AGENTS.md`, `CLAUDE.md`, and those under `.claude/` and `.github/`) are checked without being in `scope`.

Then check it:

```sh
stack-intel config-check
```

It prints `ok: <path>` and the tables, or one line per problem, each naming the key: a missing path, an unknown key, a missing required key.

## 3. Fix the first findings

```sh
stack-intel doc-check
```

The summary line goes to standard error and each finding is a `path:line: message. Fix: …` line, for example:

```
docs/api.md:6: route not found: GET /api/orders (not in the analyzed backend routes). Fix: remove the mention, or add the route
```

Fix each finding in the doc, or, when the doc is right and the check cannot know it (a route another service serves, an example path), add a [`[[docs.ignore]]`](configuration.md#docs) entry with its `reason`. A doc whose content should only have working links (a changelog, imported material) gets a [`[[docs.rules]]`](configuration.md#docs) entry. Run `doc-check` again until it exits 0. With `[frontend]`, the first run installs TypeScript into a per-user cache, once per machine.

Two things decide how much a mention proves:

- **Symbols.** A CamelCase name or a call form (`get_current_user()`) fails when the code no longer defines it; a bare lowercase name (`get_current_user`) is only `unresolved`, so a rename of it is not a finding. Write the names that must stay true in a failing form; see [Symbol tiers](docs-check.md#symbol-tiers).
- **Commands.** `npm run X`, `make X` and `mise run X` are checked against the scripts, targets and tasks the repository defines. `bun run X` and `bun X` are not, because Bun also runs a file or binary of that name; see the `command` row of the [reference kinds](docs-check.md).

`doc-check` prints informational limitations above the summary (`ⓘ`), such as `[not_configured]` for a table the config leaves out. They do not change the exit code. A `⚠ INCOMPLETE` banner does: exit code 2 means the check could not see everything, and the banner says what and why. What each finding means: [Docs check](docs-check.md).

## 4. Generate the agents block

`doc-sync` writes a short block into `AGENTS.md` that tells an agent which tool answers which question, and two cards for hooks. Put the markers in `AGENTS.md` where the block belongs, then run it:

```markdown
<!-- stack-intel:begin agents -->
<!-- stack-intel:end agents -->
```

```sh
stack-intel doc-sync
```

It fills the block and writes `.stack-intel/agent-card.md` and `.stack-intel/agent-card-subagent.json`; commit them with the config. Claude Code reads `AGENTS.md` only when there is no `CLAUDE.md`, so a `CLAUDE.md` should import it with a line `@AGENTS.md`. `doc-check` fails with `stale` when the block or a card differs from what `doc-sync` would write.

The block names the command as `stack-intel doc-check`. That runs for an agent only where `stack-intel` is on `PATH`, such as with the tool install of step 6. Otherwise set [`[agents] launcher`](configuration.md#agents) to the command your agents should run (the full launcher of step 1 works, and `doc-sync` warns that it makes the subagent card longer than its budget). What the block, the cards and the server instructions say: [Agents](agents.md).

## 5. Check every commit and pull request

- **Before each commit and push**: the [lefthook recipe](agents.md#git-hooks-lefthook) runs `doc-impact --staged --fail-on-broken` before a commit, which blocks a commit that breaks a reference, and `doc-check` before a push. Install lefthook once (`uv tool install lefthook`), put the recipe in `lefthook.yml` and run `lefthook install` once per clone.
- **On every pull request**: the [CI recipe](agents.md#ci) gates on `doc-check` and writes the docs a change touches to the job summary. It runs with the same launcher, so it needs only uv; GitHub's Ubuntu runners have the Node.js a frontend needs.

## 6. Give agents the tools

- **MCP server.** Add the [MCP client entry](install.md#install-and-launch) to the repository's `.mcp.json`. Claude Code asks you to approve a project's server the first time it starts in the repository; `claude mcp list` shows it as pending until then. A client started from a GUI may not see the Node.js or Bun of your shell; set `STACK_INTEL_NODE` in the entry's `env` then. `status` shows what the server found.
- **Claude Code hooks.** The [hooks](agents.md#claude-code-hooks) report a doc reference an edit broke on the same turn. They run a `stack-intel` already on disk, not the launcher, so install the pinned version as a tool and use the snippet's `command -v stack-intel` commands:

  ```sh
  uv tool install "stack-intel==$(cut -d= -f3 .stack-intel/requirements.txt)"
  ```

## 7. Upgrade

Change the version in `.stack-intel/requirements.txt`, then:

```sh
stack-intel doc-sync
stack-intel doc-check
```

A new version can change the generated text, so commit what `doc-sync` writes. Restart the MCP server in your client ([the restart rule](analysis.md#freshness-and-the-restart-rule)), and install the new version as a tool when the hooks use one. The [changelog](../CHANGELOG.md) lists what changed.

## 8. When the routes are built at run time

The backend analysis reads routes from source. Two kinds of code it cannot read, and each has a capture: stack-intel imports the app once, under an interpreter with the backend's dependencies, and records what it found in `.stack-intel/library-capture.json`, which is committed and applied without running anything.

- **The app itself is built at run time**: `app` names a factory (`app.main:create_app()`), or an installed library assembles the app. `doc-check` then reports `unresolved_app` and finds no route. When the module also binds the app (`app = create_app()`), point `app` at that instance instead. Otherwise set `source = "capture"`; see [Captured route table](configuration.md#captured-route-table).
- **A library adds routers or dependencies** (`include_router(fastapi_users.get_users_router(...))`, `Depends(current_user)`): the app is read, but those routes and guards are missing, reported as `unresolved_include` or `unresolved_dependency`. See [Library routers and dependencies](analysis.md#library-routers-and-dependencies).

Both need `[backend] lock` and a `[backend.capture]` table whose `python` is the backend's virtual environment. Install the locked dependencies, capture, and track the file:

```sh
(cd backend && uv sync --locked)   # in the backend's project directory
stack-intel capture
git add .stack-intel/library-capture.json
```

Until git tracks the file, the routes it holds are not used and every route mention is `not_checked`. Refresh it with `capture --if-stale` (a pre-commit command can run it) and check it in CI with `capture --check`.
