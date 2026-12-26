# Install

`uvx stack-intel@latest init` sets a repository up; [Getting started](getting-started.md) walks through it. This page is the reference for what the tool needs, how the lines `init` writes run it, and the other ways to run it.

## Requirements

- **Linux (glibc 2.28 or newer) on x86_64 or arm64, or macOS on Apple silicon.** Each release checks that every dependency of its [locked set](#the-locked-extra) has a wheel on these platforms. Intel macOS is not supported: the locked `cryptography` (a dependency of `mcp`) ships no wheel for it. Windows is not supported.
- **Python 3.14 or 3.15** and [uv](https://docs.astral.sh/uv/). The backend analysis parses the analyzed code with the running interpreter, so it must be at least the version the backend declares (`backend.python_version_file`); see [Old interpreter](analysis.md#old-interpreter). The package depends on `mcp`, `pydantic`, `markdown-it-py`, `PyYAML`, `packaging`, `annotated-types` and `ty`; `uv` installs them. `ty` is the engine of [`symbol_refs`](analysis.md#navigation): one binary of 15 to 18 MB to download, which makes the install about four times larger than without it. Python navigation needs no Node.js.
- **git** on `PATH`. Whether a path exists is decided by git (tracked, or untracked and not ignored), never by the filesystem, so a local checkout full of generated or ignored files answers like a clean CI checkout. Every walk (backend, frontend, symbols, docs) is limited to the same git-visible files. A git failure is reported by name; there is no filesystem fallback.
- **Node.js 18 or newer, or Bun 1.4.5 or newer**, for the frontend analysis: either one runs the TypeScript helper, and npm (with Node.js) or bun installs the helper's TypeScript. It is found on `PATH` or named by `STACK_INTEL_NODE` (a path or a command name); see [Which runtime](#which-runtime). MCP clients started from a GUI often lack the version manager's `PATH`, so set `STACK_INTEL_NODE` in the server entry's `env`. A relative `STACK_INTEL_NODE` containing a directory separator resolves against the repository root.
- **TypeScript 7.1 or newer** for the frontend analysis, installed once per machine, on first use or by [`stack-intel setup`](#the-typescript-install), into a user cache shared by every checkout and repository. The helper has its own pinned copy (`7.1.2`, in the package's `ts/package.json` and lockfile) because it calls the compiler's JavaScript API, which TypeScript 7.0 does not export: 7.1 adds it at stable paths (`typescript/async`, `typescript/ast`). `STACK_INTEL_TYPESCRIPT_DIR` names another TypeScript package directory instead (a relative value resolves against the repository root). A TypeScript older than 7.1 is refused with a `typescript_unsupported` problem that names the fix.

Without a JavaScript runtime or TypeScript:

- these keep working: `di_deps` and `di_reverse` fully; `route_match` with the backend side only, marked `complete: false` with a `frontend_unavailable` diagnostic and without any orphan claim (a query lists the backend routes that fit under `Frontend not analyzed: <problem>. Fix: <fix>`, and every frontend-derived count is `null`); `symbol_resolve` with `side="backend"` (with `side="both"` the backend candidates are marked incomplete); `doc_refs` and `doc-check`, except that frontend definitions are not indexed and a bare path that only a React Router page could satisfy is `not_checked` (limitations `frontend_definitions_unavailable` and `frontend_pages_unavailable`);
- [`route-check`](commands.md#route-check) could not run (exit 2), except `route-check --pushed`, which the pre-push script runs: it says `not checked` and exits 0;
- these fail with a `frontend_unavailable` error naming the missing path and the fix: `jsx_usage`, `route_unmatched` (on every side, because without the frontend every backend route would look unused) and `symbol_resolve` with `side="frontend"`.

A helper that crashes while the runtime and TypeScript are present is reported the same way with `problem: "helper_failed"`, and `status` shows the toolchain as `helper_failed` until a run in the same mode succeeds. A crash in `facts` mode (JSX usage, frontend symbols, pages) and one in `routes` mode (route matching) are tracked apart.

A config without `[frontend]` never needs a JavaScript runtime or TypeScript: nothing probes or installs them, and `status` reports the toolchain as `not_configured`. Every tool that needs a table the config lacks answers with a [`not_configured`](tools.md#response-contract) error instead (see [Partial configs](configuration.md#partial-configs)).

### Which runtime

The runtime is the binary `STACK_INTEL_NODE` names (a `node` or a `bun`), else the first `node` on `PATH` that works, else the first `bun` on `PATH` that works. A machine with both uses Node.js whenever its `node` works, and a machine with only Bun needs no setting. A binary that is neither, or one older than the minimum, is refused with a `runtime_failed` or `runtime_too_old` problem that names it.

Each runtime is first asked for its version in the filesystem root, where the helper, the `verify` oracles and the TypeScript install run, and one that works there is used as it was found, with nothing run in the repository. Only a `node` or `bun` from `PATH` that fails there is asked again in the frontend's directory (`[frontend] root`), or in the repository root without a `[frontend]` table, as `stack-intel setup` does without a config. That covers a version manager's shim (mise, asdf, volta, proto) with no global version, which works only where a config pins one: the frontend's own pin (volta's key in its `package.json`, a `.tool-versions` or `mise.toml` there), else the repository's, since version managers apply a directory's config to the ones below it. Such a runtime reports the executable that ran (`process.execPath`, which Bun also provides), and the helper, the oracles and the install start that absolute path, never the shim. [`status`](tools.md#status) shows it. A runtime that fails in both places is skipped for the next one; when none works, the first one's `runtime_failed` problem says what was run, in which directory, and the first line it printed (a shim's own error, such as mise's `No version is set for shim: bun`).

The fallback runs your version manager with the repository's config. Every probe is run with `MISE_NOT_FOUND_AUTO_INSTALL=0`, so a mise shim never downloads a pinned version it lacks: it fails, and the runtime is skipped. The other version managers can still do what the repository's files tell them: a pin chooses which installed version starts, asdf starts a `path:` version the repository names, volta fetches a pinned Node.js it does not have, and proto, which the probe also runs with `PROTO_AUTO_INSTALL=false`, still downloads a pinned version when the repository's `.prototools` sets `auto-install = true`, and downloads and runs a plugin its `[plugins]` table names. In a repository you do not trust, set `STACK_INTEL_NODE` to an absolute `node` or `bun`: it is used exactly as it is set and asked for its version in the filesystem root only, so nothing runs in the repository, and it must work from there (a wrapper script there keeps the options it sets).

Each process asks a runtime once per directory and asks again when the binary that was found or the one it reported changes or goes away (a version manager prunes or upgrades installs while a server runs), or when one of the files `VERSION_MANAGER_FILES` in [`ts_bridge.py`](../src/stack_intel/ts_bridge.py) lists, or a `mise.<env>.toml` for the environments `MISE_ENV` names, changes in that directory, a directory above it or the home directory. A long-running MCP server so follows an edited pin in those files; a change another way, such as an environment variable, reaches a new process only. A runtime that failed is not asked again for 10 seconds, so a version installed since (`mise install`) is found within that; the `runtime_failed` fix says so.

Bun reads settings from the directory it is started in, and some of them run code. So under either runtime the helper and the `verify` oracles are started in the filesystem root, never in the analyzed repository or the caller's directory, and every path they are given is absolute. Under Bun they are also started with `--no-env-file`, `--no-install`, and `--config` and `--tsconfig-override` pointing at empty files that ship with the tool. Bun then never runs the `preload` scripts of the repository's `bunfig.toml`, never loads its `.env` files, never follows the `paths` of its `tsconfig.json` or `jsconfig.json` (which can name another file to run in place of the helper, also when the tool is installed in a `.venv` inside the repository), and never downloads a package an import does not find. The results are the same under either runtime. The version probe runs no file, and when it falls back to the frontend's directory, Node reads no settings there, and Bun gets the same flags through `BUN_OPTIONS`, with `/dev/null` for the empty files. A Bun too old to read `BUN_OPTIONS` would run the `preload` of a `bunfig.toml` there, so where there is one, a `bun` is first asked for its `--version`, which runs no code, and one older than 1.4.5 is refused. A Bun named `node` (a link or a copy) has no `--version` and is not caught this way: an old one would run that preload, so keep such a link pointing at Bun 1.4.5 or later, or set `STACK_INTEL_NODE`.

Bun installs TypeScript into a package cache of its own, new and empty for each install and deleted afterwards. Bun checks the lockfile's hashes only on what it downloads and takes a package already in its cache unchecked, so with the shared cache a changed lockfile hash would go unnoticed. Each install therefore downloads TypeScript again (about 11 MB, 33 MB unpacked), by design, and the packaged lock's hashes are always checked. The install must hold the compiler package for the runtime's platform (`@typescript/typescript-<platform>-<arch>`); a `bunfig.toml` of yours that turns optional dependencies off (`optional = false`), sets `dryRun = true` or names another `os` or `cpu` leaves it out, and the install fails saying so. A Bun reached through a link or a wrapper script named `node` installs as the binary it reports itself to be.

## How `init` runs it

Nothing is installed. `uvx stack-intel@latest init` writes lines that name no version: each runs the latest release, with the dependencies that release was built and tested with, so a new release reaches the repository, CI included, without a commit:

```sh
uvx -p 3.14 'stack-intel[locked]@latest' <command>
```

- **`@latest`** is the newest release on the index. Once a final release exists, it is the newest final release, so a release candidate reaches no one who does not ask for it by version; while every release is a pre-release, it is the newest pre-release whose locked set installs ([below](#when-the-locked-set-cannot-be-installed)).
- **`[locked]`** pins each dependency to the version the release was tested with ([the locked extra](#the-locked-extra)), so every caller on every machine runs the same set, online and offline.
- **`-p 3.14`** asks uv for the Python the release supports, which uv downloads when none is installed. When the backend's `.python-version` names a newer Python, the lines ask for that one, so the analyzer can parse the backend's syntax.
- **No line `init` writes runs an older release than the newest it can know of**, except while every release is a pre-release ([below](#when-the-locked-set-cannot-be-installed)). A line that runs online (CI) first asks the index for the newest version and runs exactly that version locked. It asks with `uv pip compile` of the name alone for the line's Python: without dependencies, so no requirement of a release picks an older one; with `--resolution highest`, whatever `UV_RESOLUTION` says; without uv's cache, which it leaves untouched; and from `/`, so a project's `[tool.uv]` settings, which `uvx` does not read, do not change the answer, while user and environment settings reach both. A release that drops support for a line's `-p` Python leaves that line on the last release that supports it. A line that runs offline (the hooks, the MCP server, the git hooks) runs the version a background fetch last recorded for its Python, in `~/.cache/stack-intel/latest-3.14` (under `STACK_INTEL_CACHE_DIR` when set); the fetch runs in the background at each session start and at each start of the server and the git hooks, and nothing waits for it; only when there is no record, or the recorded release does not start, do the MCP server and the git hooks fetch once in the foreground before they run. The git hooks also fetch in the foreground when the recorded release refuses the config, and run the check again ([Git hooks](agents.md#git-hooks-lefthook)). The record is the only thing an offline line runs by: with no record (a new machine, or one where only 0.3.0rc6 or earlier ran, which wrote none) it runs nothing it finds in uv's cache, which may be an older release. The MCP server and the git hooks then fetch in the foreground and run what the fetch recorded; the hooks print nothing, and SessionStart fetches in the background. A record whose release uv's cache no longer holds (a cleaned cache) fails to start offline: the hooks print nothing, with uv's error on standard error, and the MCP server and the git hooks fetch it again in the foreground. When that fetch fails too (offline, `UV_OFFLINE`, an unreachable index), the git hooks pass and the MCP server exits 1, after uv's error, with `stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it`, or `stack-intel: <version>, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it`, or, when the fetch succeeded but its release does not start offline, `stack-intel: <version> was fetched but does not start from uv's cache`; neither ever runs a release it finds in uv's cache without a record, nor tries `@latest`, which offline is what uv's cached index lists. When a fetch downloads the release but cannot write the record (the cache directory is not writable), the MCP server and the git hooks run that release and say `stack-intel: could not write <path>; running stack-intel <version> without recording it`, and fetch in the foreground again on the next run. A fetch under `UV_OFFLINE` does nothing. One under `offline = true` in `uv.toml` leaves the record alone when uv's error says the network was disabled. Under that setting, or with an unreachable index answered from uv's cache, a locked set that would install can still find no solution when the cached index does not list a version it pins. The record can then say `unlocked` falsely: the newest version still runs, with a wrong note.
- **`.stack-intel/init.toml`** records the release that last ran `init`; no line runs it. A later `init` moves only what changes with the repository, such as the `-p`, and the versioned launchers 0.3.0rc6 wrote; an older release refuses to run `init` in a repository a newer one set up.

Each line is spelled one of three ways, with the same `-p`:

| Spelling | Where | What it runs |
| --- | --- | --- |
| `uvx -p 3.14 'stack-intel[locked]@latest'` | `[agents] launcher`, so the routing block and the cards: an agent's shell | the latest release with its locked set; it asks the index on every call |
| `uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v"` | the Claude Code hooks, the MCP server, the git hooks | the version the last fetch recorded, from uv's cache; it never downloads |
| `uvx -p 3.14 'stack-intel[locked]=='"$_si_v"` | the fetch in those lines; CI, as `"$v"` | the newest version, which the line has just learned from the index |

When uv finds no solution for the locked set, the lines run the same version unlocked (`stack-intel=="$_si_v"`, or `stack-intel=="$v"` in CI), and the routing block gives the agent `uvx -p 3.14 stack-intel@latest` ([below](#when-the-locked-set-cannot-be-installed)).

The same launcher is `[agents] launcher` in the config, which the routing block and the cards name, so an agent runs `uvx -p 3.14 'stack-intel[locked]@latest' doc-check` from any directory. Each caller runs it its own way:

| Caller | How it runs | Without uv, or before the first fetch records a version |
| --- | --- | --- |
| Claude Code hooks | from uv's cache (`uvx --offline …`), never downloading inside a hook ([Claude Code hooks](agents.md#claude-code-and-copilot-cli-hooks)) | print nothing and exit 0; SessionStart fetches the latest release in the background |
| MCP server | from uv's cache, after one fetch in the foreground the first time ([MCP client entry](#mcp-client-entry)) | fetches it once in the foreground; without the network, exits 1 saying no release is recorded yet and one online start records it |
| git hooks | from uv's cache, after one fetch in the foreground the first time ([Git hooks](agents.md#git-hooks-lefthook)) | fetch it once in the foreground; without the network, pass with a note: CI is the gate |
| CI | after `astral-sh/setup-uv` ([CI](agents.md#ci)) | uv is installed by the job; a failure to learn the newest version fails the job |
| an agent's shell | the launcher as written | uv's own message |

Before it writes a line, `init` runs the fetch once, which also puts the latest release into uv's cache, so the hooks work from the first edit. When that fails (no network on a new machine), it writes no such line and prints uv's first error line under Not set up, or under Left as it is for a piece already in the repository, or under Worth a look when no piece is left out for it. `init` started from a checkout or a git URL writes the same lines, since they run PyPI's release, not the build that ran it.

**An agent's sandbox.** The agent's shell runs `[agents] launcher` online, so an agent's `doc-check` reports what CI will. A sandbox that limits the agent's network must allow `pypi.org` (the index) and `files.pythonhosted.org` (the downloads), or point uv at a mirror (`UV_DEFAULT_INDEX` from uv 0.4.23 on, `UV_INDEX_URL` before that); otherwise every command fails with uv's network error. A sandbox that limits where the agent's shell can write must also let it write uv's cache and `~/.cache/stack-intel`, or `UV_CACHE_DIR` and `STACK_INTEL_CACHE_DIR` must name directories inside its writable area. The hooks and the MCP server are not the agent's shell: they run from uv's cache, and only their background fetch needs those two hosts.

**uv and its settings.** uv older than 0.3.0 cannot run the lines: `uvx` takes `@latest` from 0.3.0 on, and the global `--directory` the version lookup uses arrived in 0.2.32. The lines are tested with uv 0.13. The lookup runs `uv --directory / pip compile …`, so a relative path in uv's environment resolves against `/`, not the repository: a relative `UV_CONSTRAINT`, `UV_OVERRIDE`, `UV_CONFIG_FILE` or `UV_FIND_LINKS`, or an index given as a relative `file:` URL, makes the lookup fail. CI then fails with `could not learn the newest version from the index`, and the hooks keep running the version their record names. Give those settings absolute paths. Under Git Bash on Windows, `/` is Git's install directory, so a `pyproject.toml` or `uv.toml` with uv settings in it or above it would apply to the lookup; this is not tested, and Windows is not supported.

### The locked extra

Every release after 0.3.0rc5 carries an extra, `locked`, that pins each of its runtime dependencies to the exact version the release was built and tested with (the `uv.lock` of its tag, with each package's platform marker):

```sh
uvx -p 3.14 'stack-intel[locked]@latest' <command>
```

Without it, `uvx -p 3.14 stack-intel@latest` resolves the release's dependencies again: an online run can install newer ones with no change in the repository, and an offline run fails once uv has seen newer versions elsewhere (`Failed to download … Network connectivity is disabled`). With it, online and offline runs use the same set on every machine. The extra exists for this `uvx` form. Do not install it into an application's environment, where its exact pins would conflict with the application's own dependencies. When a pinned version is yanked from PyPI, uv refuses it even under `==`, and the locked form of that release no longer installs. Until a patch release carries a fresh set, the lines run that release unlocked, with a note ([below](#when-the-locked-set-cannot-be-installed)); the patch release reaches every repository by itself, with no `init`.

The extra is generated when the release is built and is not in the repository's `pyproject.toml`.

### When the locked set cannot be installed

The locked form stops installing when uv finds no solution for one of its pins: a pinned version was yanked from PyPI (uv refuses a yanked version even under `==`), has no wheel for the Python, or uv's settings on one machine contradict it, such as a `UV_CONSTRAINT` file or a `UV_EXCLUDE_NEWER` date in the environment or in `uv.toml`. A constraint that refuses one pin leaves the same release with current dependencies installable; a `UV_EXCLUDE_NEWER` date before the release's own upload usually does not, since the release pins `ty` exactly and sets lower bounds for the rest. Left to itself, uv would then resolve a bare `'stack-intel[locked]'` to an older release whose set installs, so no line asks it that way once a fetch has run: each runs the newest version, unlocked, and says so:

| Caller | What it does |
| --- | --- |
| Claude Code hooks, MCP server, git hooks | run that version with current dependencies, with the note `stack-intel <version>: its locked dependencies could not be installed; running it unlocked` on standard error |
| CI | prints uv's error, writes the same note as a `::warning::` annotation and runs that version with current dependencies; it fails only on findings |
| the routing block and the cards (an agent's shell) | the locked launcher fails with uv's message (once a final release is out; see pre-releases below); the routing block gives the unlocked command to run instead, `uvx -p 3.14 stack-intel@latest` |

Only uv's `No solution found` counts, and not when uv's hint says the network was disabled: a network failure while fetching leaves the lines on the version they ran. One `No solution found` is retried first: the version is learned without uv's cache, but the download reads uv's cached index page, which uv keeps fresh for a while (PyPI's for 10 minutes) and which may not list a release published in that time. When uv says there is no such version of stack-intel, the download is retried once, locked, with `--refresh-package stack-intel`, which reads the page again. A refused pin is not retried: every fetch would meet it, and each refresh fetches again the page that offline starts read at that moment, which can make one of them fail. A refused pin after a retry still runs unlocked. Once a patch release carries a fresh set, or your settings change, the next fetch records the locked form again and the note stops. No `init` is needed. When even the unlocked release cannot start, the hooks print nothing, the git hooks pass with a note, the MCP server fails to start, and CI fails.

**While every release is a pre-release** (as on PyPI up to 0.3.0rc7), uv does not pin `@latest` to the newest one. `[agents] launcher`, `'stack-intel[locked]@latest'`, then resolves like the bare `'stack-intel[locked]'`: when the newest pre-release's locked set cannot be installed, it silently runs an older pre-release whose set does (measured with uv 0.13.15), so the routing block's unlocked fallback is never reached. The lines `init` writes are not affected, since they name the version they learned. They learn it from the index with no dependencies resolved, so it is the newest pre-release whatever its requirements. From the first final release on, `@latest` pins the newest final release and both fail rather than fall back.

Any `@latest` run drops uv's cached index entry for stack-intel and fetches it again: `uvx stack-intel@latest init`, `[agents] launcher` (`uvx -p 3.14 'stack-intel[locked]@latest'`), which agents run all session, and the MCP server's last fallback when it cannot learn the version. An offline line that starts in that moment, about one in forty while such runs repeat back to back, finds no release and fails once, as it does before the first download. The lines' own fetches do not do this: they learn the version without uv's cache and download only the version they name.

A release that uvx started from its cache some other way (an agent's shell, an old cached tool) reads the record for its Python when it starts, and when the record names a newer release than the one running, prints one line of information on standard error, such as `stack-intel 0.3.0rc7 is running; the newest release is 0.3.0rc8: uvx -p 3.14 'stack-intel[locked]==0.3.0rc8'`. A hook and the MCP server, which run the recorded release, a local or dev build, and stack-intel from a project's virtual environment, a pip install or a checkout say nothing. It reads `UV_CACHE_DIR`, `XDG_CACHE_HOME` and uv's default locations to tell, not a `cache-dir` in `uv.toml`.

## MCP client entry

`init` registers the server in the repository's `.mcp.json` (Claude Code, Copilot CLI), and in `.github/mcp.json` (Copilot CLI) and `.vscode/mcp.json` (VS Code, as `servers` with `"type": "stdio"`) when they exist; `.github/mcp.json` only where no `.mcp.json` sits beside it. Copilot CLI reads `.mcp.json` and `.github/mcp.json` from the working directory up to the repository root, not `.vscode/mcp.json`, and only once you trust the folder; where a directory has a `.mcp.json`, it ignores that directory's `.github/mcp.json` (`copilot help mcp` says so). So `init` creates `.mcp.json` only when there is no `.github/mcp.json`: creating it beside one would take every server the team keeps there away from Copilot CLI. Claude Code reads only `.mcp.json`, so whenever a `.github/mcp.json` is there and `.mcp.json` ends up without the server (`init` created none, or could not edit one of the two files), Next gives the line that adds it to Claude Code, once per clone, from the repository root. Where `.github/mcp.json` holds the entry, the line reads it from there, so a teammate who runs it later gets the launcher committed then:

```sh
e="$(uv run --no-project python -c 'import json; print(json.dumps(json.load(open(".github/mcp.json"))["mcpServers"]["stack-intel"]))')" && { claude mcp remove -s local stack-intel 2>/dev/null; claude mcp add-json -s local stack-intel "$e"; }
```

(with `["stack-intel"]` alone for a file that is a bare map of servers). Where neither file holds it, the line carries the entry below inline, as one JSON string quoted for `sh`:

```sh
e='<the stack-intel entry below, as one line of JSON>' && { claude mcp remove -s local stack-intel 2>/dev/null; claude mcp add-json -s local stack-intel "$e"; }
```

The line reads the entry before it removes anything, so run outside the repository root or without uv it fails and leaves Claude Code's server as it was. The `remove` then makes it safe to run again after the launcher moves: `add-json` refuses a name it already has, and `remove` of one that is not there fails, silenced. A `.mcp.json` or `.github/mcp.json` that keeps its servers under VS Code's `servers` key gets nothing: neither Claude Code nor Copilot CLI loads a server from it, so `init` says so under Next, with the way back (put its servers in an `mcpServers` object, then `uvx stack-intel@latest init --add mcp`). Copilot CLI reads a `.github/mcp.json` without `mcpServers` as a bare map when a top-level value is a server (an object with a `command` or a `url`); then it loads those and skips `servers`. So a `stack-intel` that an earlier release wrote beside a `servers` object works and stays, and Next says to rename `servers` to `mcpServers` and move any other top-level server into it; Copilot CLI then reads only `mcpServers`, and the run with `--add mcp` moves `stack-intel` under it. In a file with comments or trailing commas, which `init` does not edit, Next asks for that move by hand. A `servers` that is not an object is left alone there, since `mcpServers` must be one. A `.github/mcp.json` beside a `.mcp.json`, whatever it holds, is left as it is: Copilot CLI ignores it there, so `init` says so under Worth a look, and when it holds a server that is not `init`'s, Next says to move its servers into `.mcp.json` and delete `.github/mcp.json`. A `.mcp.json` that is a symlink to `.github/mcp.json`, or the reverse, is one file, which `init` writes once, through `.mcp.json`. A `.mcp.json` symlink that leads nowhere is no `.mcp.json` to Copilot CLI, which then reads `.github/mcp.json`, so `init` writes the server there and says so under Worth a look; one that leads outside the repository is read through, and `init`, which does not write through it, leaves the MCP files alone.

`init` adds `stack-intel` at the top level only of a file Copilot CLI reads as a bare map; any other file gets it under `mcpServers`, which `init` adds when missing (Copilot CLI ignores the other top-level keys there, where in a bare map it warns about each one that is not a server). A `.mcp.json` that is a bare map keeps its servers where Copilot CLI loads them and gets `stack-intel` beside them, but Claude Code loads none of them: Next says so and gives the line above, reading the entry from `.mcp.json`, or the way that serves both, putting its servers in an `mcpServers` object and running `uvx stack-intel@latest init --add mcp`. That run puts `stack-intel` under `mcpServers` if it is not there, removes the one it left at the top level, which neither reads beside `mcpServers`, and gives the step to approve the server in Claude Code. In a bare map with comments or trailing commas, the entry to paste goes at the top level. Next also offers to move the servers of `.github/mcp.json` into a `.mcp.json` under `mcpServers`, which both read, delete `.github/mcp.json`, and run `uvx stack-intel@latest init --add mcp`: a later run adds a piece only where `--add` names it, so a plain `init` would not add the server. Where `init` cannot edit a `.mcp.json` (comments or trailing commas), the way back is to fix the file and run the same command. `init` adds the entry to a file as text, so the rest of the file keeps its bytes; a file with comments or trailing commas is left as it is and the entry printed to paste. By hand:

```json
{
  "mcpServers": {
    "stack-intel": {
      "command": "sh",
      "args": [
        "-c",
        "command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/)' >&2; exit 1; }; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_r=; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac && \"$@\" --version >/dev/null 2>&1 || { _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case \"$UV_OFFLINE\" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\\([0-9A-Za-z.+!-]*\\).*/\\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) case $_si_e in *\"no version of stack-intel\"*|*\"no versions of stack-intel\"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; } && { mkdir -p \"$_si_d\" && printf '%s %s\\n' \"$_si_v\" \"$_si_how\" >\"$_si_m.$$\" && mv -f \"$_si_m.$$\" \"$_si_m\" || { rm -f \"$_si_m.$$\"; false; }; } 2>/dev/null; } >/dev/null || [ -z \"$_si_how\" ] || echo \"stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it\" >&2; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac && \"$@\" --version >/dev/null 2>&1; } && { ({ command -v uv >/dev/null 2>&1 && case \"$UV_OFFLINE\" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\\([0-9A-Za-z.+!-]*\\).*/\\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) case $_si_e in *\"no version of stack-intel\"*|*\"no versions of stack-intel\"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; } && { mkdir -p \"$_si_d\" && printf '%s %s\\n' \"$_si_v\" \"$_si_how\" >\"$_si_m.$$\" && mv -f \"$_si_m.$$\" \"$_si_m\" || { rm -f \"$_si_m.$$\"; false; }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &); [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; exec \"$@\" mcp; }; { if [ -n \"$_si_how\" ]; then echo \"stack-intel: $_si_v was fetched but does not start from uv's cache\"; elif [ -n \"$_si_r\" ]; then echo \"stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it\"; else echo \"stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it\"; fi; } >&2; exit 1"
      ]
    }
  }
}
```

The script starts, from uv's cache, the version the last fetch recorded in `latest-3.14`, with its [locked](#the-locked-extra) dependencies or, when they cannot be installed, without them and with a note on standard error ([When the locked set cannot be installed](#when-the-locked-set-cannot-be-installed)). When there is no record yet, or the recorded version does not start (a cleaned cache), it fetches once in the foreground, so once cached the server never needs the network to start; each start also fetches in the background for the next one. When that fetch fails as well, it exits 1 after one attempt, with uv's error and the reason on standard error: no other attempt could run the newest release where the fetch could not, and an offline `@latest` would serve whatever older release uv's cached index lists. `exec` makes the server the process the client holds. The launcher names no repository path, so it works from any subdirectory the client starts it in. A new release reaches the server at its next start, with no change to the entry. When the recorded release cannot read the config, the server exits 2 at its start with that error, and its background fetch records the newest release, so restarting it in the client runs it.

The server serves the repository that contains the current directory; `--repo-root PATH` names another. Clients show the tools as `mcp__stack-intel__<tool>` (Claude Code) or under the server name `stack-intel`. Claude Code starts a server from a project's `.mcp.json` only once you approve it, which it asks for at the first session in the repository; until then `claude mcp list` shows it as pending approval.

MCP clients do not reliably pass your shell environment to the servers they start; the Python SDK's stdio client passes only a minimal default set. To point the server at a Node.js or Bun that is not on the client's `PATH`, or at a TypeScript outside the cache, add an `env` object to the entry:

```json
"env": {
  "STACK_INTEL_NODE": "/absolute/path/to/node",
  "STACK_INTEL_TYPESCRIPT_DIR": "/absolute/path/to/node_modules/typescript"
}
```

`status` shows the runtime and TypeScript the server actually found.

**A new release needs no restart.** A running server keeps the release it started with; its next start, such as your next session, runs the newest release its background fetch found. Restart it in your client when `init` moves `[agents] launcher` (from an earlier release's versioned spelling, or to a new `-p`): until then every reply says so. See [Freshness and the restart rule](analysis.md#freshness-and-the-restart-rule).

## What the CI job downloads

For a self-hosted runner behind a proxy or an allowlist, the [workflow](agents.md#ci) `init` writes fetches:

- the two actions it uses, `actions/checkout` and `astral-sh/setup-uv`, from GitHub;
- uv itself, which `setup-uv` (v10.4.2) downloads with its version list from `releases.astral.sh`, falling back to `raw.githubusercontent.com` and `github.com`;
- a managed CPython 3.14 (or the `-p` Python) when the runner has none, which uv downloads from `releases.astral.sh`, falling back to `github.com` (uv 0.13.15; `UV_PYTHON_INSTALL_MIRROR` names another place);
- the index on every run, since each step asks it for the newest version (`pypi.org`), and on a cold cache the release and its locked dependencies, about 30 packages with `ty` among them, from `files.pythonhosted.org` (`UV_DEFAULT_INDEX` names a mirror from uv 0.4.23 on, `UV_INDEX_URL` before that);
- with `[frontend]`, on the first frontend analysis, TypeScript and the helper's dependencies, which `npm ci` (or `bun install`) downloads from the npm registry ([the TypeScript install](#the-typescript-install); npm's `registry` setting names a mirror, or `STACK_INTEL_TYPESCRIPT_DIR` a TypeScript already on the runner). Node.js 18 or newer, or Bun, must already be on the runner.

uv honours `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `UV_TLS_CA_STORE` and `UV_SYSTEM_CERTS`; npm reads its own `proxy`, `https-proxy` and `cafile` settings.

## The TypeScript install

A command or tool that needs the frontend and finds no TypeScript installs it itself the way `stack-intel setup` does: it copies the packaged `ts/package.json` and `ts/package-lock.json` to `${STACK_INTEL_CACHE_DIR:-~/.cache/stack-intel}/ts/<lock digest>/` and runs the installer there: `npm ci --ignore-scripts` where a Node.js can run npm, else `bun install --frozen-lockfile --ignore-scripts` (the installer is the only code it runs). Both check each download against the hashes in the packaged lockfile. It needs npm with Node.js, or bun, on `PATH`, and network access to the npm registry, once. It does not run when the cache directory, `STACK_INTEL_CACHE_DIR` or the default `~/.cache/stack-intel` (inside the repository when `~` is itself a git repository), is inside the analyzed repository: the install would add untracked files to it, and a TypeScript a checkout planted there would run. The toolchain problem is then `cache_dir_inside_repository`, which names `STACK_INTEL_CACHE_DIR` and `STACK_INTEL_TYPESCRIPT_DIR` as the fixes (an explicit `STACK_INTEL_TYPESCRIPT_DIR` is still used), and `stack-intel setup` run inside the repository refuses with the same message.

- A **command** installs first, printing one line to standard error (`stack-intel: installing TypeScript (first use, one time)…`), erased when done on a terminal, and then runs. `stack-intel refs` is the exception: it answers within its 10 s deadline, so it installs nothing, and a question that needs TypeScript says `not proven: engine_unavailable` (or, when Python answers it, `not checked: TypeScript: …`) with `stack-intel setup` as the fix.
- The **MCP server** installs in a background thread and does not block the reply. Until the install finishes, a frontend answer carries `problem: "frontend_provisioning"` (an error body, or the `frontend_unavailable` diagnostic of a partial answer, plus a `frontend_provisioning` [limitation](tools.md#limitation-kinds)) saying TypeScript will be ready shortly; backend tools are unaffected. The next call after the install finishes answers in full.
- The install is built in a staging directory and renamed into place under a lock file (`ts/.<digest>.lock`, `flock`), so a failed or killed run leaves nothing half-installed, and several servers (worktrees) and commands at once take turns: the one that waits finds the winner's install and does not call the installer.
- A process makes one attempt per lock digest. When it fails (no runtime or installer, the registry out of reach), the answer is the usual `frontend_unavailable`, and its fix names the cause and says to run `stack-intel setup` to retry.
- `STACK_INTEL_TYPESCRIPT_DIR` is an explicit TypeScript location and is never provisioned over: with it set, nothing is installed. `STACK_INTEL_NODE` only picks the runtime, so a missing TypeScript is still installed. The installer is the `npm` in the same directory as the Node.js that runs (for one found on `PATH`, the executable the probe reported), or as a Node.js `STACK_INTEL_NODE` names (with that directory first on `PATH`), else `npm` on `PATH` when `PATH` also has the `node` that npm starts, else Bun: the runtime's executable, or `bun` on `PATH`. The install runs in the cache, where a version manager's `npm` or `bun` shim would find no version, which is why the one beside the executable comes first. The install directory's `install.json` records the installer and its version. `STACK_INTEL_NO_AUTO_SETUP=1` restores the earlier behaviour, a missing TypeScript being reported with the `setup` fix.

**Prewarming.** `stack-intel setup` does the same install on demand, for CI or a machine that is about to go offline. It needs no repository and no config, and a second run finds the install and does not call the installer (`ok: typescript 7.1.2 already installed at … with npm 11.21.3 (runtime: node 26.13.0)`). Every checkout, worktree and repository shares the install; the tool needs no `npm ci` per worktree.

## Environment variables

| Variable | Meaning |
| --- | --- |
| `STACK_INTEL_NODE` | The JavaScript runtime: a `node` or `bun` binary (a path or a command name), used exactly as it is set and asked for its version in the filesystem root only, so nothing runs in the repository. Default: the first `node` on `PATH`, else the first `bun` ([Which runtime](#which-runtime)). The [automatic TypeScript install](#the-typescript-install) uses the `npm` beside a Node.js named here. |
| `STACK_INTEL_TYPESCRIPT_DIR` | A TypeScript package directory used instead of the cache install. Setting it turns off the automatic install. |
| `STACK_INTEL_CACHE_DIR` | Where the automatic install and `setup` put TypeScript, and where parsed facts are kept between runs ([the fact store](analysis.md#the-fact-store)). Default: `~/.cache/stack-intel`. |
| `STACK_INTEL_NO_AUTO_SETUP` | Set to `1` to turn off the automatic TypeScript install: a missing TypeScript is reported as `frontend_unavailable`, as before 0.2.1. |
| `STACK_INTEL_REQUIRE_TOOLCHAIN` | Set to `1` in the test suite: a test that needs a JavaScript runtime, TypeScript, git or FastAPI fails instead of skipping when it is missing. |
| `STACK_INTEL_TEST_BUN` | In the test suite, the path of a Bun binary: the tests that install and analyze with a real Bun run only when it is set, as in the CI job that has Bun and no Node.js. |
| `STACK_INTEL_TEST_WHEEL_DIR` | In the test suite, a directory holding one wheel `scripts/build_locked.py` built: `tests/test_launch_lines.py` runs the hook and MCP lines `init` writes through `sh` with real uv against that wheel only when it is set (it needs network access to PyPI); its stand-in cases, on a local index, run without it. |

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

That entry runs the server through a git shell alias because git runs a shell alias from the top level of the work tree on every platform, while a client started in a subdirectory (for example in `frontend/`) can load the root file and then starts the server from that subdirectory, where the relative requirements path does not exist. Claude Code hooks cannot use this launcher; [Claude Code hooks](agents.md#claude-code-and-copilot-cli-hooks) gives the lines for a repository that pins its own way.

### A uv project

A repository can pin it in a small uv project of its own, for example `tools/stack-intel/pyproject.toml` (with `stack-intel` as its dependency) and its `uv.lock`, and start every caller with `uv run --project tools/stack-intel --frozen stack-intel <command>`, which syncs that project's virtual environment first:

```sh
uv init --bare --no-workspace --name stack-intel-pin --python 3.14 tools/stack-intel &&
  uv add --project tools/stack-intel stack-intel
```

Commit `tools/stack-intel/pyproject.toml` and `uv.lock`; uv keeps the `.venv` out of git. The project's name must differ from `stack-intel`, which uv refuses as a dependency of itself. The [Claude Code hooks](agents.md#claude-code-and-copilot-cli-hooks) for such a repository run its virtual environment, and its MCP entry's git alias runs `uv run --project tools/stack-intel --frozen stack-intel mcp`. The MCP server watches the `stack-intel` entry of that `uv.lock` for a bump, as it watches `.stack-intel/requirements.txt` (see [the restart rule](analysis.md#freshness-and-the-restart-rule)).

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
