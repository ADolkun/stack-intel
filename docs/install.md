# Install

`uvx stack-intel@latest init` sets a repository up; [Getting started](getting-started.md) walks through it. This page is the reference for what the tool needs, how the lines `init` writes run it, and the other ways to run it.

## Requirements

- **Linux (glibc 2.28 or newer) on x86_64 or arm64, or macOS on Apple silicon.** Each release checks that every dependency of its [locked set](#the-locked-extra) has a wheel on these platforms. Intel macOS is not supported: the locked `cryptography` (a dependency of `mcp`) ships no wheel for it. Windows is not supported.
- **Python 3.14 or 3.15** and [uv](https://docs.astral.sh/uv/). The backend analysis parses the analyzed code with the running interpreter, so it must be at least the version the backend declares (`backend.python_version_file`); see [Old interpreter](analysis.md#old-interpreter). The package depends on `mcp`, `markdown-it-py`, `PyYAML` and `ty`; `uv` installs them. `ty` is the engine of [`symbol_refs`](analysis.md#navigation): one binary of 15 to 18 MB to download, which makes the install about four times larger than without it. Python navigation needs no Node.js.
- **git** on `PATH`. Whether a path exists is decided by git (tracked, or untracked and not ignored), never by the filesystem, so a local checkout full of generated or ignored files answers like a clean CI checkout. Every walk (backend, frontend, symbols, docs) is limited to the same git-visible files. A git failure is reported by name; there is no filesystem fallback.
- **Node.js 18 or newer, or Bun 1.4.5 or newer**, for the frontend analysis: either one runs the TypeScript helper, and npm (with Node.js) or bun installs the helper's TypeScript. It is found on `PATH` or named by `STACK_INTEL_NODE` (a path or a command name); see [Which runtime](#which-runtime). MCP clients started from a GUI often lack the version manager's `PATH`, so set `STACK_INTEL_NODE` in the server entry's `env`. A relative `STACK_INTEL_NODE` containing a directory separator resolves against the repository root.
- **TypeScript 7.1 or newer** for the frontend analysis, installed once per machine, on first use or by [`stack-intel setup`](#the-typescript-install), into a user cache shared by every checkout and repository. The helper has its own pinned copy (`7.1.1-rc`, in the package's `ts/package.json` and lockfile) because it calls the compiler's JavaScript API, which TypeScript 7.0 does not export: 7.1 adds it at stable paths (`typescript/async`, `typescript/ast`). When 7.1 is released, the pin becomes a version bump. `STACK_INTEL_TYPESCRIPT_DIR` names another TypeScript package directory instead (a relative value resolves against the repository root). A TypeScript older than 7.1 is refused with a `typescript_unsupported` problem that names the fix.

Without a JavaScript runtime or TypeScript:

- these keep working: `di_deps` and `di_reverse` fully; `route_match` with the backend side only, marked `complete: false` with a `frontend_unavailable` diagnostic and without any orphan claim (a query lists the backend routes that fit under `Frontend not analyzed: <problem>. Fix: <fix>`, and every frontend-derived count is `null`); `symbol_resolve` with `side="backend"` (with `side="both"` the backend candidates are marked incomplete); `doc_refs` and `doc-check`, except that frontend definitions are not indexed and a bare path that only a React Router page could satisfy is `not_checked` (limitations `frontend_definitions_unavailable` and `frontend_pages_unavailable`);
- these fail with a `frontend_unavailable` error naming the missing path and the fix: `jsx_usage`, `route_unmatched` (on every side, because without the frontend every backend route would look unused) and `symbol_resolve` with `side="frontend"`.

A helper that crashes while the runtime and TypeScript are present is reported the same way with `problem: "helper_failed"`, and `status` shows the toolchain as `helper_failed` until a run in the same mode succeeds. A crash in `facts` mode (JSX usage, frontend symbols, pages) and one in `routes` mode (route matching) are tracked apart.

A config without `[frontend]` never needs a JavaScript runtime or TypeScript: nothing probes or installs them, and `status` reports the toolchain as `not_configured`. Every tool that needs a table the config lacks answers with a [`not_configured`](tools.md#response-contract) error instead (see [Partial configs](configuration.md#partial-configs)).

### Which runtime

The helper runs under the binary `STACK_INTEL_NODE` names (a `node` or a `bun`), else the first `node` on `PATH`, else the first `bun` on `PATH`. A machine with both uses Node.js, and a machine with only Bun needs no setting; [`status`](tools.md#status) shows the one that was found. A binary that is neither, or one older than the minimum, is refused with a `runtime_failed` or `runtime_too_old` problem that names it.

Bun reads settings from the directory it is started in, and some of them run code. So under either runtime the helper, the `verify` oracles and the version probe are started in the filesystem root, never in the analyzed repository or the caller's directory, and every path they are given is absolute. Under Bun they are also started with `--no-env-file`, `--no-install`, and `--config` and `--tsconfig-override` pointing at empty files that ship with the tool. Bun then never runs the `preload` scripts of the repository's `bunfig.toml`, never loads its `.env` files, never follows the `paths` of its `tsconfig.json` or `jsconfig.json` (which can name another file to run in place of the helper, also when the tool is installed in a `.venv` inside the repository), and never downloads a package an import does not find. The results are the same under either runtime.

Bun installs TypeScript into a package cache of its own, new and empty for each install and deleted afterwards. Bun checks the lockfile's hashes only on what it downloads and takes a package already in its cache unchecked, so with the shared cache a changed lockfile hash would go unnoticed. Each install therefore downloads TypeScript again (about 11 MB, 33 MB unpacked), by design, and the packaged lock's hashes are always checked. The install must hold the compiler package for the runtime's platform (`@typescript/typescript-<platform>-<arch>`); a `bunfig.toml` of yours that turns optional dependencies off (`optional = false`), sets `dryRun = true` or names another `os` or `cpu` leaves it out, and the install fails saying so. A Bun reached through a link or a wrapper script named `node` installs as the binary it reports itself to be.

## How `init` runs it

Nothing is installed. `uvx stack-intel@latest init` runs the newest release with current dependencies, and every line it writes runs the release that ran it, with the dependencies that release was built and tested with:

```sh
uvx -p 3.14 'stack-intel[locked]@<version>' <command>
```

- **`[locked]`** pins each dependency to the version the release was tested with ([the locked extra](#the-locked-extra)), so every caller on every machine runs the same set, online and offline.
- **`-p 3.14`** asks uv for the Python the release supports, which uv downloads when none is installed. When the backend's `.python-version` names a newer Python, the lines ask for that one, so the analyzer can parse the backend's syntax.
- **`<version>`** is the release that ran `init`, recorded in `.stack-intel/init.toml`. Running `uvx stack-intel@latest init` again moves it in every line at once ([Upgrade](getting-started.md#5-upgrade)), so a new release reaches CI and the hooks in a commit of its own, never unannounced.

The same launcher is `[agents] launcher` in the config, which the routing block and the cards name, so an agent runs `uvx -p 3.14 'stack-intel[locked]@<version>' doc-check` from any directory. Each caller runs it its own way:

| Caller | How it runs | Without uv, or before the release is in uv's cache |
| --- | --- | --- |
| Claude Code hooks | from uv's cache (`uvx --offline …`), never downloading inside a hook ([Claude Code hooks](agents.md#claude-code-hooks)) | print nothing and exit 0; SessionStart fetches the release in the background |
| MCP server | from uv's cache, after one download the first time ([MCP client entry](#mcp-client-entry)) | downloads it once |
| git hooks | from uv's cache, after one download the first time ([Git hooks](agents.md#git-hooks-lefthook)) | pass with a note: CI is the gate |
| CI | after `astral-sh/setup-uv` ([CI](agents.md#ci)) | uv is installed by the job |
| an agent's shell | the launcher as written | uv's own message |

Before it writes a line, `init` runs the launcher once (`--version`), which also puts the release into uv's cache, so the hooks work from the first edit. When that fails (no network on a new machine, a uv setting that contradicts a pin), it writes no such line and prints uv's first error line. `init` started from a checkout or a git URL, rather than a release, writes none either: no line could run what it is.

### The locked extra

Every release after 0.3.0rc5 carries an extra, `locked`, that pins each of its runtime dependencies to the exact version the release was built and tested with (the `uv.lock` of its tag, with each package's platform marker):

```sh
uvx 'stack-intel[locked]@<version>' <command>
```

Without it, `uvx stack-intel@<version>` pins only stack-intel and resolves its dependencies again: an online run can install newer ones with no change in the repository, and an offline run fails once uv has seen newer versions elsewhere (`Failed to download … Network connectivity is disabled`). With it, online and offline runs use the same set on every machine. The extra exists for this `uvx` form. Do not install it into an application's environment, where its exact pins would conflict with the application's own dependencies. When a pinned version is yanked from PyPI, uv refuses it even under `==`, and the locked form of that release no longer installs; a patch release carries a fresh set.

The extra is generated when the release is built and is not in the repository's `pyproject.toml`.

### When the locked set cannot be installed

The locked form stops installing when uv refuses one of its pins: a pinned version was yanked from PyPI (uv refuses a yanked version even under `==`), or uv's settings on one machine contradict a pin, such as a `UV_CONSTRAINT` file or a `UV_EXCLUDE_NEWER` date in the environment or in `uv.toml`. A constraint that refuses one pin leaves the same release with current dependencies installable; a `UV_EXCLUDE_NEWER` date before the release's own upload usually does not, since the release pins `ty` exactly and sets lower bounds for the rest, so then nothing below starts, the MCP server included. `init` runs the launcher once before it writes a line that uses it, so on such a machine it writes none and says why, with uv's first error line. On a machine where it stops later, each caller does this:

| Caller | What it does |
| --- | --- |
| Claude Code hooks | nothing; they print nothing and exit 0 |
| MCP server | serves the same release with current dependencies, with a warning on standard error |
| git hooks | pass, with a note that names `uvx stack-intel@latest init` |
| CI | runs the same release with current dependencies and a warning annotation; it fails only on findings, or when that cannot start either |
| the routing block and the cards (an agent's shell) | fail with uv's message, which names the package |

For a yanked pin, the fix is a patch release with a fresh set: run `uvx stack-intel@latest init` once it is out. For your own uv settings, leave stack-intel out of them, or unset them where the hooks run.

## MCP client entry

`init` registers the server in the repository's `.mcp.json` (Claude Code, Copilot CLI), creating the file when there is none, and in `.github/mcp.json` (Copilot CLI) and `.vscode/mcp.json` (VS Code, as `servers` with `"type": "stdio"`) when they exist. It adds the entry to the file as text, so the rest of the file keeps its bytes; a file with comments or trailing commas is left as it is and the entry printed to paste. By hand, with your release in place of `0.3.0`:

```json
{
  "mcpServers": {
    "stack-intel": {
      "command": "sh",
      "args": [
        "-c",
        "m=\"${STACK_INTEL_CACHE_DIR:-$HOME/.cache/stack-intel}/latest-unlocked\"; if v=$(cat \"$m\" 2>/dev/null); then set -- uvx --offline -p 3.14 stack-intel==$v; else v=; set -- uvx --offline -p 3.14 'stack-intel[locked]'; fi; \"$@\" --version >/dev/null 2>&1 || { { v=$(uvx -p 3.14 stack-intel@latest --version) && v=${v#stack-intel } && if uvx -p 3.14 'stack-intel[locked]=='$v --version >/dev/null; then rm -f \"$m\"; else mkdir -p \"${m%/*}\" && echo \"$v\" > \"$m\"; fi; } >/dev/null 2>&1; if v=$(cat \"$m\" 2>/dev/null); then set -- uvx --offline -p 3.14 stack-intel==$v; else v=; set -- uvx --offline -p 3.14 'stack-intel[locked]'; fi; \"$@\" --version >/dev/null 2>&1; } && { ({ v=$(uvx -p 3.14 stack-intel@latest --version) && v=${v#stack-intel } && if uvx -p 3.14 'stack-intel[locked]=='$v --version >/dev/null; then rm -f \"$m\"; else mkdir -p \"${m%/*}\" && echo \"$v\" > \"$m\"; fi; } </dev/null >/dev/null 2>&1 &); [ -z \"$v\" ] || echo \"stack-intel $v: its locked dependencies could not be installed; running it unlocked\" >&2; exec \"$@\" mcp; }; echo 'stack-intel: no release in the cache starts; serving the latest one unlocked.' >&2; exec uvx -p 3.14 stack-intel@latest mcp"
      ]
    }
  }
}
```

The script starts the release `init` recorded with its [locked](#the-locked-extra) dependencies from uv's cache, after one download the first time (`uvx --offline … --version || uvx … --version`), so once cached the server never needs the network to start. When the locked set cannot be installed it prints a warning to standard error and serves the same release with current dependencies (`uvx -p 3.14 stack-intel@0.3.0 mcp`), since a server that does not start takes the tools from everyone ([When the locked set cannot be installed](#when-the-locked-set-cannot-be-installed)). `exec` makes the server the process the client holds. The launcher names no repository path, so it works from any subdirectory the client starts it in. Running `init` again with a newer release moves the version in the entry, whatever shape you gave it.

The server serves the repository that contains the current directory; `--repo-root PATH` names another. Clients show the tools as `mcp__stack-intel__<tool>` (Claude Code) or under the server name `stack-intel`. Claude Code starts a server from a project's `.mcp.json` only once you approve it, which it asks for at the first session in the repository; until then `claude mcp list` shows it as pending approval.

MCP clients do not reliably pass your shell environment to the servers they start; the Python SDK's stdio client passes only a minimal default set. To point the server at a Node.js or Bun that is not on the client's `PATH`, or at a TypeScript outside the cache, add an `env` object to the entry:

```json
"env": {
  "STACK_INTEL_NODE": "/absolute/path/to/node",
  "STACK_INTEL_TYPESCRIPT_DIR": "/absolute/path/to/node_modules/typescript"
}
```

`status` shows the runtime and TypeScript the server actually found.

**After a new release, restart the MCP server in your client**; see [Freshness and the restart rule](analysis.md#freshness-and-the-restart-rule).

## The TypeScript install

A command or tool that needs the frontend and finds no TypeScript installs it itself the way `stack-intel setup` does: it copies the packaged `ts/package.json` and `ts/package-lock.json` to `${STACK_INTEL_CACHE_DIR:-~/.cache/stack-intel}/ts/<lock digest>/` and runs the installer there: `npm ci --ignore-scripts` where a Node.js can run npm, else `bun install --frozen-lockfile --ignore-scripts` (the installer is the only code it runs). Both check each download against the hashes in the packaged lockfile. It needs npm with Node.js, or bun, on `PATH`, and network access to the npm registry, once. It does not run when the cache directory, `STACK_INTEL_CACHE_DIR` or the default `~/.cache/stack-intel` (inside the repository when `~` is itself a git repository), is inside the analyzed repository: the install would add untracked files to it, and a TypeScript a checkout planted there would run. The toolchain problem is then `cache_dir_inside_repository`, which names `STACK_INTEL_CACHE_DIR` and `STACK_INTEL_TYPESCRIPT_DIR` as the fixes (an explicit `STACK_INTEL_TYPESCRIPT_DIR` is still used), and `stack-intel setup` run inside the repository refuses with the same message.

- A **command** installs first, printing one line to standard error (`stack-intel: installing TypeScript into … (first use, one time)`), and then runs. `stack-intel refs` is the exception: it answers within its 10 s deadline, so it installs nothing, and a question that needs TypeScript says `not proven: engine_unavailable` (or, when Python answers it, `not checked: TypeScript: …`) with `stack-intel setup` as the fix.
- The **MCP server** installs in a background thread and does not block the reply. Until the install finishes, a frontend answer carries `problem: "frontend_provisioning"` (an error body, or the `frontend_unavailable` diagnostic of a partial answer, plus a `frontend_provisioning` [limitation](tools.md#limitation-kinds)) saying TypeScript will be ready shortly; backend tools are unaffected. The next call after the install finishes answers in full.
- The install is built in a staging directory and renamed into place under a lock file (`ts/.<digest>.lock`, `flock`), so a failed or killed run leaves nothing half-installed, and several servers (worktrees) and commands at once take turns: the one that waits finds the winner's install and does not call the installer.
- A process makes one attempt per lock digest. When it fails (no runtime or installer, the registry out of reach), the answer is the usual `frontend_unavailable`, and its fix names the cause and says to run `stack-intel setup` to retry.
- `STACK_INTEL_TYPESCRIPT_DIR` is an explicit TypeScript location and is never provisioned over: with it set, nothing is installed. `STACK_INTEL_NODE` only picks the runtime, so a missing TypeScript is still installed. The installer is the `npm` in the same directory as a Node.js named there (with the directory first on `PATH`), else `npm` on `PATH` when `PATH` also has the `node` that npm starts, else Bun: the runtime itself, or `bun` on `PATH`. The install directory's `install.json` records the installer and its version. `STACK_INTEL_NO_AUTO_SETUP=1` restores the earlier behaviour, a missing TypeScript being reported with the `setup` fix.

**Prewarming.** `stack-intel setup` does the same install on demand, for CI or a machine that is about to go offline. It needs no repository and no config, and a second run finds the install and does not call the installer (`ok: typescript 7.1.1-rc already installed at … with npm 11.21.3 (runtime: node 26.13.0)`). Every checkout, worktree and repository shares the install; the tool needs no `npm ci` per worktree.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `STACK_INTEL_NODE` | The JavaScript runtime: a `node` or `bun` binary (a path or a command name). Default: the first `node` on `PATH`, else the first `bun` ([Which runtime](#which-runtime)). The [automatic TypeScript install](#the-typescript-install) uses the `npm` beside a Node.js named here. |
| `STACK_INTEL_TYPESCRIPT_DIR` | A TypeScript package directory used instead of the cache install. Setting it turns off the automatic install. |
| `STACK_INTEL_CACHE_DIR` | Where the automatic install and `setup` put TypeScript, and where parsed facts are kept between runs ([the fact store](analysis.md#the-fact-store)). Default: `~/.cache/stack-intel`. |
| `STACK_INTEL_NO_AUTO_SETUP` | Set to `1` to turn off the automatic TypeScript install: a missing TypeScript is reported as `frontend_unavailable`, as before 0.2.1. |
| `STACK_INTEL_REQUIRE_TOOLCHAIN` | Set to `1` in the test suite: a test that needs a JavaScript runtime, TypeScript, git or FastAPI fails instead of skipping when it is missing. |
| `STACK_INTEL_TEST_BUN` | In the test suite, the path of a Bun binary: the tests that install and analyze with a real Bun run only when it is set, as in the CI job that has Bun and no Node.js. |
| `STACK_INTEL_TEST_WHEEL_DIR` | In the test suite, a directory holding one wheel `scripts/build_locked.py` built: `tests/test_launch_lines.py` runs only when it is set, and runs the hook and MCP lines `init` writes through `sh` with real uv against that wheel (it needs network access to PyPI). |

## Worktrees

The MCP server answers for the checkout it was started in; `status` shows it as `repo_root`. An agent working in another worktree of the same repository still gets that checkout's answers from it, so:

- run the commands from the worktree instead (`dump di`, `dump routes`, `dump jsx`, `dump symbols`, `doc-check`), with the same launcher. Each run starts cold, a few seconds on a large repository (see [Performance](analysis.md#performance));
- or start the client session in the worktree: the `.mcp.json` entry then starts a server of its own there.

`doc_refs` has no command equivalent yet, so the docs lookup is available only from a server started in the worktree.


## Running it another way

A repository that already says how it runs stack-intel keeps working, and `init` leaves it alone: it writes the config and the routing block with the launcher `[agents] launcher` names, adds no MCP entry, hook, git hook or workflow beside it, and prints each file that showed it, which are:

- `.stack-intel/requirements.txt`, or `tools/stack-intel/pyproject.toml`;
- a mise file (`mise.toml`, `.mise.toml`, `.config/mise.toml`, `.tool-versions`) that names `stack-intel`;
- a `stack-intel` requirement in a `pyproject.toml` or `requirements*.txt`;
- an MCP server entry or a Claude Code hook that runs stack-intel without `init`'s launcher;
- any other file git tracks, outside the docs and the tests, that names a stack-intel release, such as a Makefile, a script, a `package.json` or a workflow;
- an `[agents] launcher` in another form than `init`'s.

Removing them and running `init` again moves the repository to `init`'s launcher. The ways below remain for a repository that wants them.

### A command on your PATH

```sh
uv tool install stack-intel             # the stack-intel command
mise use -g pypi:stack-intel            # the same, managed by mise
uvx stack-intel@latest <command>        # one run, nothing installed
```

An install is shared by every repository on the machine, so it runs whatever version was installed last; the lines `init` writes never use it.

### A requirements file

A repository pins the version in one file, `.stack-intel/requirements.txt`:

```
stack-intel==<version>
```

A commit not yet released is pinned by its full SHA instead: `stack-intel @ git+https://github.com/ADolkun/stack-intel@<full commit sha>`. A full SHA is immutable, so `uv` serves later launches from its cache without fetching. Hashes in this file would give no protection: `uv run --with-requirements` installs from it without verifying `--hash` lines (checked with uv 0.13.9).

Every caller (the MCP client, CI, a git hook) uses the same launcher from the repository root:

```sh
uv run --no-project --python 3.14 --with-requirements .stack-intel/requirements.txt stack-intel <command>
```

`--no-project` keeps the launch independent of whatever project the directory belongs to; `--python 3.14` is needed because `uv` only finds a repository's `.python-version` when it runs inside it; name the backend's version instead (`--python 3.15`) when it is newer, or the backend analysis is refused as `runtime_incompatible`.

Its MCP client entry is:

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

That entry runs the server through a git shell alias because git runs a shell alias from the top level of the work tree on every platform, while a client started in a subdirectory (for example in `frontend/`) can load the root file and then starts the server from that subdirectory, where the relative requirements path does not exist. Claude Code hooks cannot use this launcher; [Claude Code hooks](agents.md#claude-code-hooks) gives the lines for a repository that pins its own way.

### A uv project

A repository can pin it in a small uv project of its own, for example `tools/stack-intel/pyproject.toml` (with `stack-intel` as its dependency) and its `uv.lock`, and start every caller with `uv run --project tools/stack-intel --frozen stack-intel <command>`, which syncs that project's virtual environment first:

```sh
uv init --bare --no-workspace --name stack-intel-pin --python 3.14 tools/stack-intel &&
  uv add --project tools/stack-intel stack-intel
```

Commit `tools/stack-intel/pyproject.toml` and `uv.lock`; uv keeps the `.venv` out of git. The project's name must differ from `stack-intel`, which uv refuses as a dependency of itself. The [Claude Code hooks](agents.md#claude-code-hooks) for such a repository run its virtual environment, and its MCP entry's git alias runs `uv run --project tools/stack-intel --frozen stack-intel mcp`. The MCP server watches the `stack-intel` entry of that `uv.lock` for a bump, as it watches `.stack-intel/requirements.txt` (see [the restart rule](analysis.md#freshness-and-the-restart-rule)).

### With mise

[mise](https://mise.jdx.dev/) installs PyPI packages through its `pypi:` backend, which installs with `uv` when `uv` is available. A repository that manages its tools with mise can pin the release in its `mise.toml` instead of a requirements file:

```toml
[tools]
"pypi:stack-intel" = "<version>"
```

`mise install` installs it. Callers run `mise exec -- stack-intel <command>`, or `stack-intel <command>` in a shell where mise is activated. A commit not yet released is pinned by its full SHA: `"pypi:ADolkun/stack-intel" = "<full commit sha>"`.

mise finds `mise.toml` from any subdirectory, so the MCP client entry needs no git alias:

```json
{
  "mcpServers": {
    "stack-intel": {
      "command": "mise",
      "args": ["exec", "--", "stack-intel", "mcp"]
    }
  }
}
```

A client started from a GUI may not have mise on its `PATH`; give `command` the absolute path that `which mise` prints. The [requirements](#requirements) are the same: Python 3.14 or 3.15 for the installed tool, and Node.js or Bun for the frontend analysis.
