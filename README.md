<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/logo-dark.svg">
  <img src="https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/logo-light.svg" alt="stack-intel logo" width="112" height="112">
</picture>

# stack-intel

**Coding agents trust your docs and `AGENTS.md`. stack-intel fails CI when they go stale, and answers the code questions grep and LSP can't.**

[![PyPI](https://img.shields.io/pypi/v/stack-intel?style=flat-square)](https://pypi.org/project/stack-intel/)
[![Python](https://img.shields.io/pypi/pyversions/stack-intel?style=flat-square)](https://pypi.org/project/stack-intel/)
[![CI](https://img.shields.io/github/actions/workflow/status/ADolkun/stack-intel/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/ADolkun/stack-intel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/LICENSE)
[![Platforms: macOS and Linux](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux-lightgrey?style=flat-square)](#requirements)
[![MCP server](https://img.shields.io/badge/MCP-server-6d6af5?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md)
[![Releases: Sigstore attested](https://img.shields.io/badge/releases-Sigstore%20attested-2ea44f?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/.github/workflows/release.yml)

[Install](#install) · [Quickstart](#quickstart) · [Docs](https://github.com/ADolkun/stack-intel/blob/main/docs/README.md) · [Changelog](https://github.com/ADolkun/stack-intel/blob/main/CHANGELOG.md)

</div>

![stack-intel doc-check on a small repository whose docs drifted from its code: a broken link, a stale path in AGENTS.md, a renamed symbol, an npm script and a make target that do not exist, and a dead anchor, each finding ending with its fix](https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/doc-check-demo.svg)

<sub>Real `doc-check` output on a small demo repository, trimmed to the summary and the findings. Every finding ends with its fix; a rename that git remembers is named in it. The command exits 1, so CI fails.</sub>

## The problem

Docs and agent instruction files (`AGENTS.md`, `CLAUDE.md`, Copilot instructions, skills) say what the code is and how to run it. When a file, route, function or script is renamed, they keep naming the old one, and an agent follows them as fact: it opens a path that is gone, runs a script that no longer exists, or trusts a rule about code that moved. Nothing fails until someone, or something, acts on the stale line.

## What it catches and answers

**Docs and agent files against the code.** `stack-intel doc-check` fails when a doc, `AGENTS.md`, `CLAUDE.md`, a Copilot instruction file or a skill names something the code no longer has: a link or anchor, a repository path, a backend route, a code symbol, a `package.json` script, make target or mise task. Every finding ends with its fix. `doc-impact` lists the references a change touches, `doc-sync` writes the generated parts of the docs and agent files, and recipes run the checks from a git hook, CI and Claude Code hooks.

**Code questions for agents.** It answers what general code search cannot:

- which FastAPI dependencies guard a route, and which routes a dependency reaches;
- which backend handler a frontend API call hits, and which calls a handler has;
- where a React component is rendered;
- which definition a same-name symbol means, and where a Python or TypeScript name is used;
- which docs describe a file, route or symbol;
- which routes and dependencies installed libraries add (a fastapi-users router, `current_user(...)`), through [a committed capture](https://github.com/ADolkun/stack-intel/blob/main/docs/analysis.md#library-routers-and-dependencies) of the running app.

Every repository-specific fact (the backend package and app, the frontend root, how the frontend calls the API, which docs to check) comes from one config file in the analyzed repository, `.stack-intel/config.toml`. Nothing else is assumed.

## Caught in the wild

Run over 42 open-source projects, `doc-check` found references that no longer resolve in documentation people read every day. A sample, each at the commit the audit pinned (upstream may have fixed some since):

| Project | Document | Stale reference |
| --- | --- | --- |
| [GitHub CLI](https://github.com/cli/cli) | `docs/release-process-deep-dive.md` | names `./script/sign.ps`; the file is `script/sign.ps1` |
| [htop](https://github.com/htop-dev/htop) | `docs/styleguide.md` | names the macro `__GNU_SOURCE`; it is `_GNU_SOURCE` |
| [fd](https://github.com/sharkdp/fd) | `README.md` | sample output names `src/fshelper/mod.rs`; the module was renamed |
| [Universal Ctags](https://github.com/universal-ctags/ctags) | `docs/README.md` | names `man/Makefile.am`; it was renamed to `man/GNUmakefile.am` |
| [Polar](https://github.com/polarsource/polar) | `.claude/commands/create-changelog.md`, an agent command file | names `clients/packages/email`, which no longer exists |
| [direnv](https://github.com/direnv/direnv) | `README.md` | links to an anchor whose heading slug changed |
| [Vite](https://github.com/vitejs/vite) | `docs/blog/announcing-vite5.md` | links to `/guide/migration#deprecate-cjs-node-api`, an anchor that no longer exists |
| [asdf](https://github.com/asdf-vm/asdf) | `docs/contribute/core.md` | names `test/list_commands.bash`; the file is `test/list_command.bats` |
| [pyenv](https://github.com/pyenv/pyenv) | `README.md` | a link with doubled parentheses that never resolves |

## Why trust its findings

A docs checker that cries wolf gets switched off, so the rule is zero false positives: a check fails only on something it has proven, and anything it cannot prove is reported as `not_checked`, with the reason.

- **A corpus audit.** The checks are measured on 44 real repositories, 42 of them public open-source projects pinned to a commit. On 0.3.0rc5, `doc-check` reports 139 true findings (real broken references) in 13 of them, and 7 false ones, all of one kind: build-output paths that a tool's manual tells its reader to create. [The docs check page](https://github.com/ADolkun/stack-intel/blob/main/docs/docs-check.md) gives the ignore entry for them. Four more findings are unclear. That is 139 of 146 findings true, about 95%.
- **Numbers that moved.** An earlier commit produced 7,531 false findings on the same corpus, mostly docs-site conventions (VitePress and Starlight root links, `{#id}` anchors, site slug rules). The 0.3.0rc4 and 0.3.0rc5 releases removed 7,524 of them and kept every one of the 139 true findings.
- **A release gate.** Every change to a check rule is run over the corpus with `scripts/audit-verdicts.py`, and a change that moves any reference toward a finding needs each one triaged as real. `scripts/verify-release.py` checks a published release's checksums and attestations against what PyPI serves, and runs its wheel. The corpus list is your own file; the repository ships the scripts, not the list.
- **Tests and CI.** 11,301 tests. Every pull request runs on macOS and Linux, Python 3.14 and 3.15, Node.js 24, and Bun 1.4.5 with no Node.js installed, under two FastAPI router models, with a workflow audit (zizmor), CodeQL, and `doc-check` on this repository's own docs. A weekly job runs the suite against TypeScript beta, rc and next builds.
- **Attested releases.** Releases are published to PyPI by trusted publishing from [`release.yml`](https://github.com/ADolkun/stack-intel/blob/main/.github/workflows/release.yml), with Sigstore attestations on every file, and a GitHub ruleset makes release tags immutable.

The current release is a release candidate, 0.3.0rc5. 0.3.0 waits for TypeScript 7.1 stable.

## How it compares

It does not replace these tools. It checks what they do not.

| Question | Link checker | grep or ripgrep | Language server (LSP) | stack-intel |
| --- | --- | --- | --- | --- |
| Do the local file links and anchors in a doc resolve? | Yes | By hand | No | Yes |
| Do external URLs resolve? | Yes | No | No | No: external links are skipped |
| Does a repository path in a code span exist? | No | By hand, per path | No | Yes |
| Does a code symbol a doc names still exist? | No | By hand, per name | In code, not in docs | Yes |
| Is an `npm run`, `make` or `mise run` command in a doc defined? | No | By hand | No | Yes |
| Are `AGENTS.md`, `CLAUDE.md` and skills checked against the code? | Links only | No | No | Yes |
| Which FastAPI dependencies guard a route? | No | Text matches | No | Yes |
| Which backend handler does a frontend call hit? | No | Text matches | No | Yes |
| Where is a symbol used, and which of two same-name definitions is it? | No | Text matches | Yes, exact references | Yes, for Python and TypeScript |
| Which docs describe a file, route or symbol? | No | Text matches | No | Yes |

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

[Getting started](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md) continues from here: fixing findings, the generated agents block, the pre-commit hook, CI, the Claude Code hooks and upgrades.

## Using it with coding agents

Everything beyond `doc-check` is opt-in:

- **MCP server.** Gives an agent the code questions above as tools: `di_deps`, `di_reverse`, `route_match`, `route_unmatched`, `jsx_usage`, `symbol_resolve`, `symbol_refs`, `doc_refs`, `status` and `refresh`. See [Tools](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md).
- **A routing block in `AGENTS.md`.** `doc-sync` writes a short block that tells an agent which tool answers which question, and `doc-check` fails when it goes stale.
- **Claude Code hooks.** Report a doc reference an edit broke on the same turn. See [Agents](https://github.com/ADolkun/stack-intel/blob/main/docs/agents.md).

To have your agent set it up, give it this line:

```text
Set up stack-intel in this repository following https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md
```

<details>
<summary>The MCP client entry for <code>.mcp.json</code></summary>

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

The git alias starts the server from the top level of the work tree, wherever the client was started. Claude Code starts it once you approve it; see the [MCP client entry](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md#install-and-launch).

</details>

## Supported repositories

| Shape | Config tables | What it gets |
| --- | --- | --- |
| A FastAPI backend and a TypeScript frontend, under Node.js or Bun | `[backend]`, `[frontend]`, `[docs]` | Everything: routes matched with frontend calls, dependency guards, JSX usage, symbols, and the docs check with route mentions |
| A FastAPI service without a frontend | `[backend]`, `[docs]` | Dependency guards, Python symbols, and the docs check with route mentions; no JavaScript runtime needed |
| A TypeScript frontend without a FastAPI backend | `[frontend]`, `[docs]` | JSX usage, TypeScript symbols, frontend pages, and the docs check |
| Any repository with Markdown docs or agent files | `[docs]` | The docs check and the agent files check; nothing but Python, uv and git needed |

The backend analysis reads the app from source. An app that a factory or an installed library assembles at run time is read from a [captured route table](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md#8-when-the-routes-are-built-at-run-time) instead.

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
