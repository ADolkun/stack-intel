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

Check the [requirements](install.md#requirements) first.

## 1. Pin the version

Pin one release so that every caller (you, an MCP client, CI, a git hook, an agent) runs the same one, in one of two places:

- **A uv project, `tools/stack-intel/`**, for a repository that will use the Claude Code hooks of step 6. Its virtual environment is a binary on disk the hooks can run, and it belongs to this repository alone, so it never runs another repository's version:

  ```sh
  uv init --bare --no-workspace --name stack-intel-pin --python 3.14 tools/stack-intel &&
    uv add --project tools/stack-intel stack-intel
  alias stack-intel='uv run --project tools/stack-intel --frozen stack-intel'
  ```

  Commit `tools/stack-intel/pyproject.toml` and `uv.lock`; uv keeps the `.venv` out of git. The project's name must differ from `stack-intel`, which uv refuses as a dependency of itself.
- **`.stack-intel/requirements.txt`**, without Claude Code hooks: the pin and launcher of [Install and launch](install.md#install-and-launch).

Use `--python 3.15` when the backend needs Python 3.15. The commands below assume the alias. Pinning in `mise.toml` and pinning an unreleased commit are in [Install and launch](install.md#install-and-launch).

## 2. Write the config

`.stack-intel/config.toml` names the parts of the repository stack-intel reads. Start from the full example in [Configuration](configuration.md) or the example for your shape in [Partial configs](configuration.md#partial-configs), then adjust:

- **Backend.** `root` is the directory that holds the package (`.` when the package is at the repository root), `package` the package, and `app` the FastAPI instance as `module:attribute`. Leave out `package` when `main.py` sits in `root` beside its routers and the app runs as `uvicorn main:app` ([a flat backend](configuration.md#a-flat-backend)). Add `lock` (the backend's `uv.lock`): it decides how FastAPI includes routers, and the capture in step 8 needs it. When the backend declares its Python version in a `.python-version`, name it in `python_version_file`. See [`[backend]`](configuration.md#backend).
- **Frontend.** `root` and `tsconfig` are required. Without at least one `[[frontend.clients]]` entry no API call is found: describe how the frontend calls the API (an axios instance, a `fetch` wrapper, a generated client), and set `base_path` to the prefix the client adds to every URL. Name the lockfile in `lockfile` (`frontend/package-lock.json`, or `frontend/bun.lock` with Bun). See [`[frontend]`](configuration.md#frontend) and [`[[frontend.clients]]`](configuration.md#frontendclients).
- **Docs.** `scope` lists the Markdown files to check. Set `route_prefixes` when docs write routes without the prefix the app mounts them under (`GET /items` for `/api/items`). Add [`[docs.reachability]`](configuration.md#docs) to have every doc linked from an index. The [agent instruction files](docs-check.md#agent-instruction-files) Claude Code and GitHub Copilot load (`AGENTS.md`, `CLAUDE.md`, and those under `.claude/` and `.github/`) are checked without being in `scope`.

Then check it:

```sh
stack-intel config-check
```

What it prints, and its exit codes: [`config-check`](commands.md).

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

Informational limitations (`ⓘ`), such as `[not_configured]` for a table the config leaves out, do not fail the check; a `⚠ INCOMPLETE` banner does, and says what the check could not see. The exit codes are in [Commands](commands.md), and what each finding means in [Docs check](docs-check.md).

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

The block names the command as `stack-intel doc-check`, which an agent's shell does not have: set [`[agents] launcher`](configuration.md#agents) to the command your agents should run, before `doc-sync`. With the uv project of step 1, that is the binary the Claude Code hooks run:

```toml
[agents]
launcher = "tools/stack-intel/.venv/bin/stack-intel"
```

The path is relative to the repository root, and the binary exists once that environment is synced: a fresh clone or worktree has it after its first launcher call, or at once with `uv sync --project tools/stack-intel --frozen`.

A longer launcher, such as the `uv run` launcher of the requirements file, makes the cards longer, and `doc-sync` can warn that a card is over its budget. What the block, the cards and the server instructions say: [Agents](agents.md).

## 5. Check every commit and pull request

The recipes, and the MCP entry of step 6, launch the requirements-file pin. With the uv project of step 1, put `uv run --project tools/stack-intel --frozen stack-intel` in place of `uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel` in each.

- **Before each commit and push**: the [lefthook recipe](agents.md#git-hooks-lefthook) runs `doc-impact --staged --fail-on-broken` before a commit, which blocks a commit that breaks a reference, and `doc-check` before a push. Install lefthook once (`uv tool install lefthook`), put the recipe in `lefthook.yml` and run `lefthook install` once per clone.
- **On every pull request**: the [CI recipe](agents.md#ci) gates on `doc-check` and writes the docs a change touches to the job summary. It needs only uv, and GitHub's Ubuntu runners have the Node.js a frontend needs.

## 6. Give agents the tools

- **MCP server.** Add the [MCP client entry](install.md#install-and-launch) to the repository's `.mcp.json`, and approve it in Claude Code as that section says. A client started from a GUI may not see the Node.js or Bun of your shell; set `STACK_INTEL_NODE` in the entry's `env` then. `status` shows what the server found.
- **Claude Code hooks.** The [hooks](agents.md#claude-code-hooks) report a doc reference an edit broke on the same turn. Add the snippet to `.claude/settings.json`. Its lines run `tools/stack-intel/.venv/bin/stack-intel`, the uv project's environment from step 1; [the launcher](agents.md#claude-code-hooks) says how to sync it at once, and what to do with a requirements-file pin.

## 7. Upgrade

Move the pin: `uv lock --project tools/stack-intel --upgrade-package stack-intel` for the uv project, or change the version in `.stack-intel/requirements.txt`. Then:

```sh
stack-intel doc-sync
stack-intel doc-check
```

A new version can change the generated text, so commit what `doc-sync` writes. Restart the MCP server in your client ([the restart rule](analysis.md#freshness-and-the-restart-rule)). The next `stack-intel` command syncs the uv project's environment, which the hooks run. The [changelog](../CHANGELOG.md) lists what changed.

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
