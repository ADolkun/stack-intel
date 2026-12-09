# stack-intel

stack-intel keeps a repository's docs and agent instruction files true to its code, and answers the code questions coding agents ask, over MCP, the command line and Claude Code hooks. It reads a FastAPI backend and a TypeScript frontend (run under Node.js or Bun) statically, on Python 3.14 or 3.15.

**Docs and agent files against the code.** `stack-intel doc-check` fails when a doc, `AGENTS.md`, `CLAUDE.md`, a Copilot instruction file or a skill names something the code no longer has: a link or anchor, a repository path, a backend route, a code symbol, a `package.json` script, make target or mise task. Every finding ends with its fix. `doc-impact` lists the references a change touches, `doc-sync` writes the generated parts of the docs and agent files, and recipes run the checks from a git hook, CI and Claude Code hooks.

**Code questions for agents.** It answers what general code search cannot:

- which FastAPI dependencies guard a route, and which routes a dependency reaches;
- which backend handler a frontend API call hits, and which calls a handler has;
- where a React component is rendered;
- which definition a same-name symbol means, and where a Python or TypeScript name is used;
- which docs describe a file, route or symbol;
- which routes and dependencies installed libraries add (a fastapi-users router, `current_user(...)`), through [a committed capture](https://github.com/ADolkun/stack-intel/blob/main/docs/analysis.md#library-routers-and-dependencies) of the running app.

Every repository-specific fact (the backend package and app, the frontend root, how the frontend calls the API, which docs to check) comes from one config file in the analyzed repository, `.stack-intel/config.toml`. Nothing else is assumed.

Contents: [Supported repositories](#supported-repositories) · [Install](#install) · [Quickstart](#quickstart) · [Requirements](#requirements) · [Documentation](#documentation) · [License](#license)

## Supported repositories

| Shape | Config tables | What it gets |
| --- | --- | --- |
| A FastAPI backend and a TypeScript frontend, under Node.js or Bun | `[backend]`, `[frontend]`, `[docs]` | Everything: routes matched with frontend calls, dependency guards, JSX usage, symbols, and the docs check with route mentions |
| A FastAPI service without a frontend | `[backend]`, `[docs]` | Dependency guards, Python symbols, and the docs check with route mentions; no JavaScript runtime needed |
| A TypeScript frontend without a FastAPI backend | `[frontend]`, `[docs]` | JSX usage, TypeScript symbols, frontend pages, and the docs check |
| Any repository with Markdown docs or agent files | `[docs]` | The docs check and the agent files check; nothing but Python, uv and git needed |

The backend analysis reads the app from source. An app that a factory or an installed library assembles at run time is read from a [captured route table](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md#8-when-the-routes-are-built-at-run-time) instead.

## Install

The package is `stack-intel` on PyPI. To try it, or to use it across repositories:

```sh
uvx stack-intel@latest --help            # one run, nothing installed
uv tool install stack-intel              # the stack-intel command, on PATH
mise use -g pypi:stack-intel             # the stack-intel command, managed by mise
```

A repository that uses it pins one version in `.stack-intel/requirements.txt`, and every caller (you, an MCP client, CI, a git hook) runs it through the same launcher, so all of them run the same release. The quickstart sets this up. Pinning in `mise.toml` instead, pinning a commit that is not released, the MCP server's environment and the other details are in [Install](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md).

## Quickstart

From the root of a git repository. Pin the latest release, and make `stack-intel` in this shell run the pinned one (a repository that will use the Claude Code hooks pins in a uv project instead; see [Getting started](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md#1-pin-the-version)):

```sh
mkdir -p .stack-intel && v=$(uvx stack-intel@latest --version) &&
  echo "stack-intel==${v#stack-intel }" > .stack-intel/requirements.txt
alias stack-intel='uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel'
```

Write `.stack-intel/config.toml` for your repository's shape. A FastAPI backend in `backend/` and a TypeScript frontend in `frontend/` that calls it through an axios instance:

```toml
[backend]
root = "backend"                       # import root: the directory holding the package
package = "app"
app = "app.main:app"
lock = "backend/uv.lock"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.app.json"

[[frontend.clients]]
kind = "instance"                      # api.get(url), api.post(url, …), …
module = "frontend/src/lib/api.ts"
export = "api"
base_path = "/api"

[docs]
scope = ["README.md", "docs/**/*.md"]
route_prefixes = ["/api"]
```

Leave out `[frontend]` for a backend-only service, and keep only `[docs]` for a docs-only repository. Every key, the other API client kinds and the other shapes are in [Configuration](https://github.com/ADolkun/stack-intel/blob/main/docs/configuration.md).

Check the config, then the docs:

```sh
stack-intel config-check
stack-intel doc-check
```

`doc-check` prints one `path:line: message. Fix: …` line per finding; what each command prints and its exit codes are in [Commands](https://github.com/ADolkun/stack-intel/blob/main/docs/commands.md). The first run with `[frontend]` installs the TypeScript the analysis needs, once per machine.

Give agents the tools: add the MCP server to the repository's `.mcp.json`:

```json
{
  "mcpServers": {
    "stack-intel": {
      "command": "git",
      "args": [
        "-c",
        "alias.stack-intel-mcp=!exec uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel mcp",
        "stack-intel-mcp"
      ]
    }
  }
}
```

The git alias starts the server from the top level of the work tree, wherever the client was started. Claude Code starts it once you approve it; see the [MCP client entry](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md#install-and-launch). The tools are `di_deps`, `di_reverse`, `route_match`, `route_unmatched`, `jsx_usage`, `symbol_resolve`, `symbol_refs`, `doc_refs`, `status` and `refresh`; see [Tools](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md).

[Getting started](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md) continues from here: fixing findings, the generated agents block, the pre-commit hook, CI, the Claude Code hooks and upgrades.

## Requirements

- **macOS or Linux.** Windows is not supported.
- **Python 3.14 or 3.15** and [uv](https://docs.astral.sh/uv/). The backend analysis needs an interpreter at least as new as the backend's: launch with `--python 3.15` for a backend on 3.15.
- **git** on `PATH`: only files git sees (tracked, or untracked and not ignored) count, so a local run gives CI's verdict.
- **Node.js 18 or newer, or Bun 1.4.5 or newer**, and **TypeScript 7.1 or newer** for the frontend analysis only. TypeScript is installed on first use, with npm or bun, into a cache shared by every checkout. A config without `[frontend]` never needs either.

The details, and what keeps working without a JavaScript runtime or TypeScript: [Requirements](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md#requirements).

## Documentation

The full reference lives in [`docs/`](https://github.com/ADolkun/stack-intel/blob/main/docs/README.md):

| Page | Covers |
| --- | --- |
| [Getting started](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md) | Adopting stack-intel in a repository, step by step, for each shape |
| [Install](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md) | Requirements, pinning, the launcher, the MCP client entry, the TypeScript install, environment variables, mise, worktrees |
| [Commands](https://github.com/ADolkun/stack-intel/blob/main/docs/commands.md) | Every command, its options and exit codes |
| [Configuration](https://github.com/ADolkun/stack-intel/blob/main/docs/configuration.md) | `.stack-intel/config.toml` table by table, and partial configs |
| [Tools](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md) | The MCP tools and the response contract: error codes, diagnostic and limitation kinds |
| [Docs check](https://github.com/ADolkun/stack-intel/blob/main/docs/docs-check.md) | Reference kinds, statuses, rules, ignore entries and the agent instruction files |
| [Agents](https://github.com/ADolkun/stack-intel/blob/main/docs/agents.md) | The routing block, agent cards and MCP instructions generated by `doc-sync`, and the Claude Code hooks, lefthook and CI recipes |
| [Analysis notes](https://github.com/ADolkun/stack-intel/blob/main/docs/analysis.md) | How the analyses work, the library capture, freshness and the restart rule, performance |
| [Verification](https://github.com/ADolkun/stack-intel/blob/main/docs/verification.md) | `verify`, `summary`, `runtime-check`, and the tests and oracles |
| [Development](https://github.com/ADolkun/stack-intel/blob/main/docs/development.md) | Working on stack-intel, CI and releases |

Changes are listed in the [changelog](https://github.com/ADolkun/stack-intel/blob/main/CHANGELOG.md).

## License

MIT, see [LICENSE](https://github.com/ADolkun/stack-intel/blob/main/LICENSE).
