<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/logo-dark.svg">
  <img src="https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/logo-light.svg" alt="stack-intel logo" width="112" height="112">
</picture>

# stack-intel

**Coding agents trust your docs and `AGENTS.md`. stack-intel checks them against your code on every edit and in CI, and answers the code questions grep and LSP can't.**

[![Version](https://img.shields.io/pypi/v/stack-intel?style=flat-square&label=version)](https://github.com/ADolkun/stack-intel/blob/main/CHANGELOG.md)
[![CI](https://img.shields.io/github/actions/workflow/status/ADolkun/stack-intel/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/ADolkun/stack-intel/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/LICENSE)
[![Platforms: Linux and Apple-silicon macOS](https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%28Apple%20silicon%29-lightgrey?style=flat-square)](#requirements)
[![MCP server](https://img.shields.io/badge/MCP-server-6d6af5?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md)
[![Releases: Sigstore attested](https://img.shields.io/badge/releases-Sigstore%20attested-2ea44f?style=flat-square)](https://github.com/ADolkun/stack-intel/blob/main/.github/workflows/release.yml)

[Get started](#get-started) · [Built for your agents](#built-for-your-agents) · [Speed](#fast-enough-to-run-on-every-edit) · [Docs](https://github.com/ADolkun/stack-intel/blob/main/docs/README.md) · [Changelog](https://github.com/ADolkun/stack-intel/blob/main/CHANGELOG.md)

</div>

![stack-intel doc-check on a small repository whose docs drifted from its code: a broken link, a stale path in AGENTS.md, a renamed symbol, an npm script and a make target that do not exist, and a dead anchor, each finding ending with its fix](https://raw.githubusercontent.com/ADolkun/stack-intel/main/docs/assets/doc-check-demo.svg)

<sub>Real `doc-check` output on a small demo repository, trimmed to the summary and the findings. Every finding ends with its fix; a rename that git remembers is named in it. The command exits 1; the CI job `init` writes fails only for what a change brought.</sub>

## Get started

You need [uv](https://docs.astral.sh/uv/) and git, and Node.js 18+ or Bun for a TypeScript frontend ([requirements](#requirements)). From the root of a git repository:

```sh
uvx stack-intel@latest init --dry-run   # preview what it writes, and the first problems
uvx stack-intel@latest init             # set it up
```

`init` reads your repository and sets up everything that applies:

- **Config.** It finds your FastAPI app, your TypeScript frontend and how it calls the API, and your docs and agent files, and writes `.stack-intel/config.toml`. Anything it cannot prove, it leaves out and tells you.
- **Your agents.** A routing block in the instruction files you already have (`AGENTS.md`, `CLAUDE.md`), or in a new `AGENTS.md` when there is none; cards for subagents; the MCP server; and the Claude Code hooks. [More below](#built-for-your-agents).
- **Your team.** Git hooks through lefthook, or through pre-commit when the repository uses it, and a GitHub Actions job.
- **One check of the app itself.** With a FastAPI backend and a `[[frontend.clients]]` entry, a push or pull request that leaves a frontend call with no backend route fails ([`route-check`](https://github.com/ADolkun/stack-intel/blob/main/docs/commands.md#route-check)). It runs by itself, compares with the base branch, fails only on what the analysis proves, and takes a reason for a call you accept.

Then it runs the first `doc-check` and prints `Docs check:` with the first 10 problems, each with its fix, and Next gives the command that lists them all. Fix them and commit; the old ones do not stop a push or a pull request meanwhile, since the git hook and the CI job `init` writes [fail only on what a change brings](https://github.com/ADolkun/stack-intel/blob/main/docs/docs-check.md#what-a-change-brought). Each teammate runs `lefthook install` once per clone (with pre-commit, `pre-commit install --hook-type pre-commit --hook-type pre-push`), and Claude Code asks each of you to approve the MCP server the first time.

- **Agents and scripts:** `uvx stack-intel@latest init --yes` asks nothing. What it could not decide alone, it leaves out; the config it writes holds the candidates as comments.
- **Leave pieces out:** `--skip agents,mcp,hooks,git-hooks,ci`, any of them.
- **New releases:** nothing to do (after one `init`, if 0.3.0rc6 set you up: its lines name `@0.3.0rc6`). CI runs the latest release on every run. The hooks, the git hooks and the MCP server run the release the last fetch recorded on your machine (the git hooks and the MCP server fetch it first when none is recorded) and fetch a newer one in the background, which the next run uses: the edit hooks move up within the session after the release, the MCP server and the git hooks from the second start or commit after it. A new release can report something an earlier one missed. A routing block or agent card unchanged since `doc-sync` wrote it, which a newer release words differently, is a note until you run `doc-sync`, never a failure; the other generated regions are not recorded, so a release that renders one differently makes it `stale`. Run `init` again when the [changelog](https://github.com/ADolkun/stack-intel/blob/main/CHANGELOG.md) says what it writes has changed.
- **Edit by hand:** every key of `.stack-intel/config.toml` is in [Configuration](https://github.com/ADolkun/stack-intel/blob/main/docs/configuration.md).

Rather have your agent do it? Give it this line:

```text
Run uvx stack-intel@latest init --yes in this repository, then fix what it reports.
```

## Fast enough to run on every edit

The checks run as an agent edits, as you commit and as you push, so they have to be quick. Warm, on an Apple M4 laptop, through `uvx` as `init` runs them, in milliseconds:

| What | ms |
| --- | --- |
| A subagent gets the tool card (SubagentStart) | **5** |
| Session start hook | **156** |
| Hook after an agent edits a file (PostToolUse) | **142** a non-doc file · **182** a code file · **409** a doc |
| Hook at the end of an agent's turn (Stop) | **116** nothing changed · **415** after a doc edit |
| Git pre-commit (`doc-impact --staged`) | **210** nothing relevant staged · **534** a doc staged |
| Git pre-push (`doc-check`) | **875** |
| MCP answer, warm server | **20**–**60**, by tool |
| Full `doc-check` | **754** this repository (17 docs and agent files) · about **770** a 1,746-file FastAPI and React app (62 docs) |

[`route-check`](https://github.com/ADolkun/stack-intel/blob/main/docs/commands.md#route-check), which a push and a pull request run too, reads both sides of the app, so it costs more: on a FastAPI and React app with 1,354 Python files, on the same laptop, about 0.2 s when the change touches no code, 3 s for a code change that leaves every call with a route, and 8 s when a call has none, since the base is then read too. A CI runner also installs TypeScript once per job (15 s in all, measured with an empty cache on the laptop). It is not an edit or Stop hook.

The first run on a machine downloads the release and builds a cache, which takes a few seconds. After that, a run re-reads only the files that changed.

## Built for your agents

An agent only uses a tool it knows about, and only trusts a doc that is true. So `init` puts stack-intel in front of your agents in four places, and `doc-check` keeps each of them current as the code changes. `--skip agents`, `--skip mcp` or `--skip hooks` leaves one out.

### A routing block in your instruction files

A short block, read at the start of every session, that says which tool answers which question. `init` puts it into the instruction files the repository already has, `AGENTS.md` and `CLAUDE.md`; when it has neither, it creates `AGENTS.md`, which Claude Code reads when there is no `CLAUDE.md`. This is the real one for a repository with a FastAPI backend, a TypeScript frontend and docs, with its `symbol_resolve` line and its LSP-plugin line shortened to `…`:

```markdown
<!-- stack-intel:begin agents -->

## Which tool answers what

- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`.
- Whether docs and agent files still match the code: `uvx -p 3.14 'stack-intel[locked]@latest' doc-check`.
- What a change touches in docs and agent files: `uvx -p 3.14 'stack-intel[locked]@latest' doc-impact`.
- …
- If uv finds no solution for `stack-intel[locked]`, use `uvx -p 3.14 stack-intel@latest`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
```

It only lists what your repository can use: a docs-only repository gets no route lines. It points to LSP where LSP is better. Edit it by hand and `doc-check` reports it as stale.

### Cards for subagents

Claude Code's Explore and Plan subagents start without `CLAUDE.md` and `AGENTS.md`. A hook hands them a card of 600 characters or fewer, in **5** ms:

```text
Use stack-intel MCP tools; commands: `uvx -p 3.14 'stack-intel[locked]@latest' <command>`:
- Frontend call to handler, orphan routes: `route_match`, `route_unmatched`.
- Route guards, routes a guard covers: `di_deps`, `di_reverse`.
- Protocol implementers: `protocol_implementers`.
- Docs and agent files vs code: `doc-check`.
- Docs a change touches: `doc-impact`.
- Definitions, references, callers (Python or TypeScript): `symbol_resolve`, `symbol_refs`.
- Else: LSP (other languages, packages); names or strings: `rg`.
```

### An MCP server

The questions grep and LSP can't answer, as tools, in **20** to **60** ms on a warm server. Results are compact, say when they are truncated, and caches refresh themselves when files change. `init` registers the server in `.mcp.json`, which Claude Code and Copilot CLI read.

| Tool | It answers |
| --- | --- |
| `route_match`, `route_unmatched` | Which backend handler a frontend call hits, and the other way round. Routes nobody calls, and calls that match no route. |
| `di_deps`, `di_reverse` | Which FastAPI dependencies guard a route, and which routes a dependency reaches. |
| `jsx_usage` | Where a React component is rendered. |
| `symbol_resolve`, `symbol_refs` | Which definition a same-name Python or TypeScript symbol means, where a name is used and who calls it. |
| `protocol_implementers` | Which classes implement a Python Protocol, and which nearly do, with the members that fail. |
| `registry_lookup` | Which class or call provides a registry key, where its value is written and where it is wired in. |
| `doc_refs` | Which docs mention a file, route or symbol, and whether each mention still holds. |
| `status`, `refresh` | Whether the analysis is complete and fresh, and a reset for troubleshooting. |

Every tool is in [Tools](https://github.com/ADolkun/stack-intel/blob/main/docs/tools.md).

### Claude Code hooks

The agent's edits are checked on the same turn, so a stale doc is fixed before the work is committed:

| Hook | When | What the agent sees | ms |
| --- | --- | --- | --- |
| SubagentStart | An Explore or Plan subagent starts | The card above. | **5** |
| PostToolUse | After a `Write` or `Edit` | The doc references that edit broke, each with its fix. At most 5, each reported once. | **142**–**409** |
| Stop | At the end of a turn | If the session broke a reference, the agent is brought back with the findings, never twice for the same ones. Claude Code runs it in the background, so the turn does not wait for it. | **116**–**415** |
| SessionStart | A session begins | It notes where the session started, and says nothing unless an earlier check was never told. | **156** |

They are built to stay out of the way:

- **Silent when clean.** Nothing printed means nothing broke.
- **Only the session's own changes count.** Breakage that was already in your work tree is never blamed on the agent.
- **They never fail a session.** A hook that errors or runs out of time exits 0, and with no uv it prints nothing. Nothing unfinished costs the agent a turn: what a Stop's check did not compare, or found after the hook left, is said at the next edit or session start. An edit hook gives up after 5 seconds, a Stop's check goes on in the background for up to 120, and the typical run is [far under it](#fast-enough-to-run-on-every-edit).
- **Easy to remove.** Delete a hook's entry from `.claude/settings.json`.

### GitHub Copilot

Copilot gets the routing block (it reads `AGENTS.md`), the MCP server (Copilot CLI reads `.mcp.json`; `init` adds the server to `.github/mcp.json` and `.vscode/mcp.json` too when they exist, and creates no `.mcp.json` beside a `.github/mcp.json`, which Copilot CLI would then ignore), and the same git hooks and CI job. `doc-check` also checks `.github/copilot-instructions.md`, `.github/instructions/` and `.github/agents/` against the code. Copilot CLI 1.0.115 or later also runs the edit-time hooks from `.claude/settings.json` once you trust the folder ([details](https://github.com/ADolkun/stack-intel/blob/main/docs/agents.md#claude-code-and-copilot-cli-hooks)).

The details of each piece are in [Agents](https://github.com/ADolkun/stack-intel/blob/main/docs/agents.md).

## What it checks

Docs and agent instruction files (`AGENTS.md`, `CLAUDE.md`, Copilot instructions, skills) say what the code is and how to run it. When a file, route, function or script is renamed, they keep naming the old one, and an agent follows them as fact: it opens a path that is gone, runs a script that no longer exists, or trusts a rule about code that moved.

**Docs and agent files against the code.** `stack-intel doc-check` fails when a doc, `AGENTS.md`, `CLAUDE.md`, a Copilot instruction file or a skill names something the code no longer has: a link or anchor, a repository path, a backend route, a code symbol, a `package.json` script, make target or mise task. Every finding ends with its fix. `doc-impact` lists the references a change touches, and `doc-sync` writes the generated parts of the docs and agent files.

**Code questions for agents.** It answers what general code search cannot:

- which FastAPI dependencies guard a route, and which routes a dependency reaches;
- which backend handler a frontend API call hits, and which calls a handler has;
- where a React component is rendered;
- which definition a same-name symbol means, and where a Python or TypeScript name is used;
- which docs describe a file, route or symbol;
- which routes and dependencies installed libraries add (a fastapi-users router, `current_user(...)`), through [a committed capture](https://github.com/ADolkun/stack-intel/blob/main/docs/analysis.md#library-routers-and-dependencies) of the running app.

Every repository-specific fact (the backend package and app, the frontend root, how the frontend calls the API, which docs to check) comes from one config file in the analyzed repository, `.stack-intel/config.toml`. Nothing else is assumed.

## Caught in the wild

Run over 42 open-source projects, `doc-check` found references that no longer resolve in their documentation. A sample, each at the commit the audit pinned (upstream may have fixed some since):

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

A docs checker that cries wolf gets switched off, so the design rule is zero false positives: a check fails only on something it has proven, and anything it cannot prove is reported as `not_checked`, with the reason.

- **A corpus audit.** The checks are measured on 44 real repositories, each pinned to a commit: 42 open-source projects and two of the author's own apps. On 0.3.0rc11, run on 2026-12-25, `doc-check` reports 139 true findings (real broken references) in 13 of them, and 7 false ones, all paths that exist only in a tool manual's own examples, such as a build output or a file the reader is told to add. [The docs check page](https://github.com/ADolkun/stack-intel/blob/main/docs/docs-check.md) gives the ignore entry for them. Three more are unclear. Of the 146 findings with a verdict, 139 are true (about 95%).
- **A release gate.** Every change to a check rule is run over the corpus with `scripts/audit-verdicts.py`, and a change that moves any reference toward a finding needs each one triaged as real. `scripts/verify-release.py` checks each published release's checksums and attestations, and runs its wheel. The corpus list itself is kept outside the repository.
- **Tests and CI.** More than 14,000 tests. Every change runs them on Linux before it merges, and the ones that depend on the operating system on macOS too; `main` runs the suite on both, and a release needs that. The runs that decide a merge cover Python 3.14 and 3.15, Node.js 26 and 24, and Bun 1.4.5 with no Node.js installed, under two FastAPI router models, with a workflow audit (zizmor), CodeQL, and `doc-check` on this repository's own docs. A weekly job runs the suite against the TypeScript beta, rc and next builds that are newer than the pinned TypeScript.
- **Attested releases.** Releases are built and published by [`release.yml`](https://github.com/ADolkun/stack-intel/blob/main/.github/workflows/release.yml) through trusted publishing, with Sigstore attestations on every file, and a GitHub ruleset makes release tags immutable.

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
## Supported repositories

| Shape | Config tables | What it gets |
| --- | --- | --- |
| A FastAPI backend and a TypeScript frontend, under Node.js or Bun | `[backend]`, `[frontend]`, `[docs]` | Everything: routes matched with frontend calls, dependency guards, JSX usage, symbols, and the docs check with route mentions |
| A FastAPI service without a frontend | `[backend]`, `[docs]` | Dependency guards, Python symbols, and the docs check with route mentions; no JavaScript runtime needed |
| A TypeScript frontend without a FastAPI backend | `[frontend]`, `[docs]` | JSX usage, TypeScript symbols, frontend pages, and the docs check |
| Any repository with Markdown docs or agent files | `[docs]` | The docs check and the agent files check; nothing but Python, uv and git needed |

The backend analysis reads the app from source. An app that a factory or an installed library assembles at run time is read from a [captured route table](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md#6-when-the-routes-are-built-at-run-time) instead.

## Requirements

- **Linux (x86_64, arm64) or Apple-silicon macOS.** Intel macOS and Windows are not supported.
- **[uv](https://docs.astral.sh/uv/).** It runs stack-intel and fetches the Python it needs.
- **git** on `PATH`: only files git sees (tracked, or untracked and in no `.gitignore` of the repository) count, so a local run gives CI's verdict.
- **Node.js 18 or newer, or Bun 1.4.5 or newer**, and **TypeScript 7.1 or newer**, for the frontend analysis only. TypeScript is installed on first use into a cache shared by every checkout. A repository without a frontend never needs either.

The details, and what keeps working without a JavaScript runtime or TypeScript: [Requirements](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md#requirements).

## Documentation

The full reference lives in [`docs/`](https://github.com/ADolkun/stack-intel/blob/main/docs/README.md):

| Page | Covers |
| --- | --- |
| [Getting started](https://github.com/ADolkun/stack-intel/blob/main/docs/getting-started.md) | Setting a repository up with `init`, the first findings, what `init` leaves to you, teammates and new releases |
| [Install](https://github.com/ADolkun/stack-intel/blob/main/docs/install.md) | Requirements, how `init` runs the tool, the MCP client entry, the TypeScript install, environment variables, other ways to run it, worktrees |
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
