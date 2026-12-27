# Agents

An agent uses the tools its context names. A tool that is only installed is rarely called, so stack-intel generates the few lines that map a question to a tool: a block for `AGENTS.md`, two cards, and the MCP server instructions. All four come from one registry of questions and tools (`src/stack_intel/agent_card.py`), so they agree, and `doc-sync` keeps the files in step with the code.

stack-intel answers what grep and the language server (LSP) cannot: which Python route a frontend call hits, which guards a route has, which routes a dependency guards, and whether docs and agent files still match the code. Navigation stays with LSP where LSP is better, and the texts say so.

## What is generated

| Text | Where | Read by | Budget |
| --- | --- | --- | --- |
| [Routing block](#the-routing-block) | the `agents` region of `AGENTS.md` | every session of an agent that reads `AGENTS.md` | 13 lines (blank lines not counted), 1,300 characters |
| [Session card](#the-agent-cards) | `.stack-intel/agent-card.md` | a repository without the block, through a session hook | 700 characters |
| [Subagent card](#the-agent-cards) | `.stack-intel/agent-card-subagent.json` | subagents that start without `AGENTS.md`, through a `SubagentStart` hook | 600 characters |
| [MCP instructions](#mcp-server-instructions) | the server's `instructions` | an MCP client | 1,500 characters, the tool map in the first 512 |

A row is rendered only when the repository can serve it: a docs-only repository gets no route lines, a repository without `[frontend]` no TypeScript, one that tracks no `.py` file (an untracked one, or one in a submodule, does not count, since a clean checkout lacks it) no Python lines (with one, the Python lines appear with or without `[backend]`, since the Python tools answer without it), one whose `[frontend]` has no `[[frontend.clients]]` entry no route-matching line, because without a client every backend route would look unused, and one without a `[[registries]]` entry no registry line.

## The routing block

`init` puts the block at the end of the instruction files the repository has: `AGENTS.md`, and `CLAUDE.md` (or `.claude/CLAUDE.md`) unless it already loads `AGENTS.md` through an import or a symlink. It creates `AGENTS.md` only when there is neither, and `doc-sync` keeps the copies equal. A block already in one of them stays where it is. Where `AGENTS.md`, a Claude file, a rule without `paths` or a file [imports](docs-check.md#imports) from one of these lead to has its own section under the block's title, `init` adds no block and says where that section is, so a question never gets two answers. A file with a section titled for searching the code (`Code search`, `Code navigation`, `Code exploration`, `Code intelligence`), or with a section under any title that sends the agent to a tool for it (a paragraph that names one of stack-intel's tools, LSP, Serena, ast-grep or a code search server, and speaks of finding something), gets no block either, and while one of these files has such a section and none holds the block, `init` adds it nowhere; `stack-intel init --add agents` adds it there all the same. By hand, put two marker lines in `AGENTS.md` where the block belongs, then run `stack-intel doc-sync`:

```markdown
<!-- stack-intel:begin agents -->
<!-- stack-intel:end agents -->
```

A `[[registries]]` entry adds a line after the Protocol line: ``- Which class provides a registry key: stack-intel `registry_lookup`.`` (with `tools = "cli"`, ``- Which class provides a registry key: `registry-lookup --key <key>`.``).

With the launcher `init` writes, the block gives its unlocked fallback before the `rg` line, for when uv finds no solution for the locked set (a yanked or refused pin): ``- If uv finds no solution for `stack-intel[locked]`, use `uvx -p 3.14 stack-intel@latest`.`` With `tools = "cli"` the sentence ends the lead line instead, which names the launcher. The cards and the MCP instructions do not carry it.

For a repository with `[backend]`, `[frontend]` and `[docs]` the block is:

```markdown
<!-- stack-intel:begin agents -->

## Which tool answers what

- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`.
- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- Definitions, references and callers of a Python or TypeScript name in repository files: stack-intel `symbol_resolve`, `symbol_refs`. Rename impact, types of expressions, errors while editing, every other language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with `rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
```

The block has a blank line around its heading and its list, the shape Prettier and markdownlint leave alone. `doc-check` ignores blank lines and trailing whitespace when it compares a region, so a formatter that spaces the block out or trims it never makes it `stale`.

Claude Code reads `AGENTS.md` by itself only when there is no `CLAUDE.md`. With one, put the block in it too, as `init` does, or import `AGENTS.md` from it, so the block reaches every session:

```markdown
@AGENTS.md
```

The block is checked like any [generated region](docs-check.md#generated-regions): a hand edit inside it makes `doc-check` fail with `stale`, and `doc-sync` restores it. A symlinked `CLAUDE.md` that points to `AGENTS.md` works too.

## The agent cards

`doc-sync` writes both cards under `.stack-intel/`, from the same rows, shorter:

- `agent-card.md`: the session card, Markdown. A repository that has no block can print it at session start.
- `agent-card-subagent.json`: the subagent card, already the JSON a `SubagentStart` hook prints (`hookSpecificOutput` with `additionalContext`), so the hook is a `cat` of the file. A hook that prints it tells a subagent the tools without relying on `CLAUDE.md` or `AGENTS.md` reaching it.

Commit them. `doc-check` compares each with what `doc-sync` would write and fails with `stale` when they differ. A card is optional: one git does not see fails neither `doc-check` nor `doc-sync --check`, and once there it must be current.

## MCP server instructions

`stack-intel mcp` sends instructions built for the repository's config. The first line says what the server is for, in at most 250 characters, because Codex lists a server whose tools are deferred by that line alone: the definitions, references and callers tools, or `doc_refs` in a repository with docs and no code those tools read. The first 512 characters map each question to a tool by its exact name, because Codex documents that the first 512 characters of server instructions matter, and a client that defers its tools leans on the start of the instructions to decide what to search for; a tool the agent never saw named is not used. The rest says what stays with LSP and warns that an orphan marked `confirmed` is evidence, not proof: check a candidate with `rg` for strings and non-call references. Each tool's description opens with the question it answers.

## Commands instead of MCP tools

With `[agents] tools = "cli"` the block and both cards name commands where they name MCP tools: the same rows in the same order, each command spelled as a tool's name with dashes. The launcher is stated once, in a lead line, instead of before every command. For a repository with `[backend]`, `[frontend]` and `[docs]` the block is:

```markdown
<!-- stack-intel:begin agents -->

## Which tool answers what

- stack-intel runs as `stack-intel <command>`; `--help` after a command lists its options.
- Which backend handler a frontend call hits, and orphaned routes: `route-match --path <path>`, `route-unmatched`.
- Which guards a route has, and which routes a dependency guards: `di-deps --path <path>`, `di-reverse <dependency>`.
- Which classes implement a Python Protocol, and the near misses: `protocol-implementers --protocol <protocol>`.
- Whether docs and agent files still match the code: `doc-check`.
- What a change touches in docs and agent files: `doc-impact`.
- Definitions, references and callers of a Python or TypeScript name in repository files: `symbol-resolve <name>`, `refs <name>`, `refs <name> --callers`. Rename impact, types of expressions, errors while editing, every other language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with `rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
```

The block shows each command with its main argument, since a command has no schema and an agent that has to guess one pays for a `--help` call. The cards show the command names only, after the same lead; the subagent card's lead is ``Use stack-intel, as `<launcher> <command>`:``. With `"mcp"` the subagent card states the launcher once too, in its lead ``Use stack-intel MCP tools; commands: `<launcher> <command>`:``, and names the commands alone; the block and the session card put the launcher before each command. The MCP instructions do not change: only an MCP client receives them, and it has the tools. The default, `"mcp"`, writes the texts above, and no value writes both forms, which would not fit the budgets.

**When to choose it.** When an agent reads `AGENTS.md` without the MCP server: another harness, a subagent, or a CI job. Every agent with a shell can run a command, so a repository whose agents use both transports picks `"cli"`. The texts are the same on every machine, so the choice is the repository's, not each client's.

**What a call costs.** A command is a new process: it reads the config and, for a route or DI question, builds the route or DI model anew on each run (about 1.5 s on a FastAPI and React repository of about 1,700 tracked files, [measured](#claude-code-and-copilot-cli-hooks) for the route-context hook), where a running server answers from memory in milliseconds after its first call. A command also runs the version the launcher pins, while a server keeps the code it started with until it restarts.

**The launcher** should work from any directory an agent may `cd` to, since the agent runs it from wherever it is: a command on `PATH` or `uv run --project <dir> --frozen stack-intel` does, a path relative to the repository root does not. A harness that asks before shell commands needs an allow rule for the launcher, or every call waits for a person to approve it.

## Navigation

stack-intel answers definitions of a Python or TypeScript name in repository files (`symbol_resolve`), and its references and callers (`symbol_refs`; see [Navigation](analysis.md#navigation)). The type at a position and errors while editing are LSP's, for every language; so are rename impact of a Python or TypeScript name (until a real rename has been checked against the `symbol_refs` list, and for Python until it tells an override from an unrelated method of the same name), everything in a language other than Python and TypeScript, and a definition inside an installed package. The texts do not route rename edits: Claude Code's LSP tool has none, so an agent renames by editing and checks the old name with `rg`. Which provider answers which question is one table in the registry (`PROVIDES`): moving a question changes the generated lines and nothing else. The block tells the agent to install the Claude Code code-intelligence plugins for the languages the config has, and to confirm a no-references answer with `rg`.

## Keeping it current

```sh
stack-intel doc-sync            # write the card files and every region
stack-intel doc-sync --check    # fail when something would change
stack-intel doc-sync --check --strict   # a CI with the full toolchain: also fail when a region cannot be generated
stack-intel doc-check           # also reports a stale region or card as `stale`
```

The output is deterministic, so a second run changes nothing.

**A new release and the generated text.** A release can word the routing block or the cards differently. `doc-sync` records what each text was generated from in `.stack-intel/generated.toml`, so a text a release wrote for exactly this config is a note under any other release, `generated text from another stack-intel release, or from before Protocol classes came or went; nothing the record holds has changed`, and not a finding: `doc-check`, `doc-impact`, the hooks and `doc-sync --check` all pass on it. Run `doc-sync` when convenient to take the new wording. A text that differs because the config changed or someone edited it is still `stale` ([Across releases](docs-check.md#generated-regions)). A repository synced before the record existed gets one note until `doc-sync` runs once. See [`doc-sync`](commands.md#doc-sync) for what it writes and refuses.

`[agents] launcher` sets the command prefix the texts show for the CLI (default `stack-intel`); see [Configuration](configuration.md#agents).

## Claude Code and Copilot CLI hooks

Claude Code hooks put the docs check where the agent acts, on the same turn:

- **SubagentStart** gives Explore and Plan the [subagent card](#the-agent-cards). They are the subagents that start without `CLAUDE.md` and `AGENTS.md`; every other subagent reads them.
- **PostToolUse** after a `Write` or `Edit` reports the doc references that edit broke, each with its fix.
- **Stop** checks what the session changed, by edits, Bash commands (`sed`, `git mv`) or the agent's own commits alike, and brings the agent back once for what it found: a doc reference the session broke, or a frontend call it left with no backend route. Claude Code runs it in the background, so the turn does not wait for it ([a slow check](#when-a-stops-check-is-slow)).
- **SessionStart** records where the session started, so the work the session found in the tree is not the agent's to fix. It records `HEAD` first and the changed files after it, so a run cut at its limit still leaves a start. It prints nothing, unless the recorded release does not start from uv's cache (see the table under **The launcher**) or an earlier check was never told ([what is told later](#what-is-told-later)).

Each hook is silent when nothing broke, and capped when something did. `stack-intel init` writes them into `.claude/settings.json`, shared with the repository: it adds each one unless a hook of that event already runs stack-intel there or in `.claude/settings.local.json` (yours only), and never changes a hook it did not write. By hand, put this in either file:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "command -v uvx >/dev/null 2>&1 || exit 0; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_in=$(cat); _si_late=; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac && { [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; printf '%s\\n' \"$_si_in\" | \"$@\" hook session-start; } || { _si_late=1; [ -z \"$_si_v\" ] || echo \"stack-intel $_si_v could not run; the start of this session, where not yet recorded, is taken once a release has been fetched\"; }; ({ command -v uv >/dev/null 2>&1 && case \"$UV_OFFLINE\" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\\([0-9A-Za-z.+!-]*\\).*/\\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) case $_si_e in *\"no version of stack-intel\"*|*\"no versions of stack-intel\"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='\"$_si_v\" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *\"network was disabled\"*) false;; *\"No solution found\"*) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel==\"$_si_v\" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\\n' \"$_si_e\" >&2; false;; esac; } && { mkdir -p \"$_si_d\" && printf '%s %s\\n' \"$_si_v\" \"$_si_how\" >\"$_si_m.$$\" && mv -f \"$_si_m.$$\" \"$_si_m\" || { rm -f \"$_si_m.$$\"; false; }; } 2>/dev/null; [ -z \"$_si_late\" ] || { _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac && printf '%s\\n' \"$_si_in\" | sed '$s/}[[:space:]]*$/,\"source\":\"resume\"}/' | \"$@\" hook session-start; }; } </dev/null >/dev/null 2>&1 &); exit 0",
            "timeout": 5
          }
        ]
      }
    ],
    "SubagentStart": [
      {
        "matcher": "Explore|Plan",
        "hooks": [
          {
            "type": "command",
            "command": "cat \"$CLAUDE_PROJECT_DIR/.stack-intel/agent-card-subagent.json\" 2>/dev/null; exit 0",
            "timeout": 5
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Write|Edit",
        "hooks": [
          {
            "type": "command",
            "command": "command -v uvx >/dev/null 2>&1 || exit 0; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac || exit 0; [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; \"$@\" hook post-edit; exit 0",
            "timeout": 10
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "command -v uvx >/dev/null 2>&1 || exit 0; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac || exit 0; [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; \"$@\" hook stop --rewake; _si_rc=$?; [ $_si_rc -eq 42 ] && exit 2; [ $_si_rc -eq 0 ] || printf '{\"systemMessage\":\"stack-intel %s could not run, so what changed since the last check was not checked\"}\\n' \"$_si_v\"; exit 0",
            "asyncRewake": true,
            "timeout": 130
          }
        ]
      }
    ]
  }
}
```

**The launcher.** No line names a version: each runs the latest stack-intel release, with the dependency set that release was built and tested with ([the locked extra](install.md#the-locked-extra)), from any directory and in any worktree, so a new release reaches the repository without a commit. A hook runs `--offline`, only from uv's cache: nothing downloads inside a hook, and each line ends with `exit 0`, so a hook that cannot start blocks nothing. Only SessionStart and Stop say so on standard output (the table below). The release it runs is the one the last background fetch recorded for its Python, in `~/.cache/stack-intel/latest-3.14` (under `STACK_INTEL_CACHE_DIR` when that is set): the SessionStart hook fetches on every start, and the MCP server and the git hooks on each run. The fetch asks the index for the newest version (`uv pip compile` of `stack-intel` for the line's Python, from `/`: the name alone, so no requirement of a release can pick an older one; the highest version, whatever `UV_RESOLUTION` or a project's uv settings say; and without uv's cache, so it never drops the cached index entry an offline start of another hook is reading, as `uvx stack-intel@latest` does), downloads it with its locked set and records `1.0.1 locked`; when uv finds no solution for that set, it records `1.0.1 unlocked` instead (when uv says there is no such version, because its cached index page predates a release published in the last minutes, it first tries once more with `--refresh-package stack-intel`), and the hooks run that version with current dependencies. Any other failure leaves the record as it was: no network, a fetch under `UV_OFFLINE`, or an error under `offline = true` in `uv.toml` that says the network was disabled. Under that setting, or with an unreachable index answered from uv's cache, the record can still say `unlocked` falsely, because a locked set resolved against a cached index that does not list a version it pins finds no solution. The newest version still runs, with a wrong note. No line holds `${…}`: Claude Code, VS Code (in `.mcp.json`) and Copilot CLI replace `${VAR}` and `${VAR:-default}` in an MCP server's command and arguments before the shell reads them, and Copilot CLI also replaces a bare `$VAR` that is set, so the lines read each environment variable as a bare, quoted `"$VAR"`, and the lines an MCP client or a hook runs name each variable of their own with the prefix `_si_`, which no environment exports, so that an exported `v` or `m` does not replace theirs.

| When | What the hooks do |
| --- | --- |
| uv is not installed | nothing (`command -v uvx` fails), in about 5 ms |
| no fetch has recorded a version yet (a new machine, or one where only 0.3.0rc6 or earlier ran) | nothing runs, even when uv's cache holds a release, since it may be older than the newest; SessionStart fetches the latest release in the background and then takes the session's start with it, as a late one (the next edit or session start says once that what the session changed before was not compared), so the hooks after it run |
| uv's cache no longer holds the recorded release (a cleaned cache, or another `UV_CACHE_DIR`) | the offline start fails at once, with uv's message on standard error, which `claude --debug` shows. SessionStart says so, fetches in the background and then records the session's start, as a late one: the next edit or session start says once that what came before was not compared. A Stop that cannot start either says that what changed since the last check was not checked, which Copilot CLI shows; Claude Code drops what a background hook prints, so there SessionStart is what says it |
| the newest release's locked dependencies cannot be installed (a pinned version was yanked, has no wheel for the Python, or your own `UV_CONSTRAINT` or `UV_EXCLUDE_NEWER` contradicts a pin) | run that release unlocked, with a one-line note on standard error; see [When the locked set cannot be installed](install.md#when-the-locked-set-cannot-be-installed) |
| the recorded release cannot read the config (a key, table or value a newer release added) | nothing until a fetch records the newest release (SessionStart's, the MCP server's or a git hook's); edits before then are not reported this session, and the git hooks and CI check them |

`init` runs that fetch once before it writes a line that uses it, which also fills the cache, so the hooks work from the first edit. A later `init` moves only what changes with the repository, such as the `-p` when the backend's Python rises.

**A repository that runs stack-intel its own way** (a pin in `.stack-intel/requirements.txt`, a uv project in `tools/stack-intel/`, a mise entry or a dependency on it) gets no hooks from `init`, which says why. Its lines run the virtual environment of that pin, behind a guard, so the hooks run the version its CI and git hooks run. With a uv project for the pin, `tools/stack-intel/` holds a `pyproject.toml` with `stack-intel` as its dependency and its `uv.lock` ([A uv project](install.md#a-uv-project)), and every other caller launches with `uv run --project tools/stack-intel --frozen stack-intel`; with the repository's root uv project (`uv add --dev stack-intel`), the lines fall back to `.venv/bin/stack-intel`. A fresh worktree has no `.venv` yet, so its hooks are silent until the next `uv run --project tools/stack-intel --frozen` call creates it. Use these commands in place of the snippet's, the Stop's with `"asyncRewake": true` and `"timeout": 130`:

```sh
b="$CLAUDE_PROJECT_DIR/tools/stack-intel/.venv/bin/stack-intel"; [ -x "$b" ] || b="$CLAUDE_PROJECT_DIR/.venv/bin/stack-intel"; [ -x "$b" ] && "$b" hook session-start; exit 0
b="$CLAUDE_PROJECT_DIR/tools/stack-intel/.venv/bin/stack-intel"; [ -x "$b" ] || b="$CLAUDE_PROJECT_DIR/.venv/bin/stack-intel"; [ -x "$b" ] && "$b" hook post-edit; exit 0
b="$CLAUDE_PROJECT_DIR/tools/stack-intel/.venv/bin/stack-intel"; [ -x "$b" ] || b="$CLAUDE_PROJECT_DIR/.venv/bin/stack-intel"; [ -x "$b" ] && "$b" hook stop --rewake; [ $? -eq 42 ] && exit 2; exit 0
```

A repository that pins in `.stack-intel/requirements.txt` has neither environment, so those lines never run; its fallback is a global tool install of the pinned version, `uv tool install "$(cat .stack-intel/requirements.txt)"`, with these lines. A tool install is shared by every repository on the machine and the last install wins, so install it again after each bump of the pin.

```sh
command -v stack-intel >/dev/null 2>&1 && stack-intel hook session-start; exit 0
command -v stack-intel >/dev/null 2>&1 && stack-intel hook post-edit; exit 0
command -v stack-intel >/dev/null 2>&1 && stack-intel hook stop --rewake; [ $? -eq 42 ] && exit 2; exit 0
```

The `uv run --with-requirements` launcher of [a requirements file](install.md#a-requirements-file) is not used for hooks: the first run after the pin changes installs stack-intel, which can take longer than the hook's `timeout`, and it has no file a guard can test, so a hook cannot tell a missing tool from a failing one.

**The repository analysed** is the git work tree of the directory Claude Code reports to the hook (`cwd`), which follows Claude into a worktree. `$CLAUDE_PROJECT_DIR` stays where the session started, so it only locates the card. A repository without `.stack-intel/config.toml` gets nothing. Where that file is there and refused, nothing can be checked, and the next session start or edit says so once a session.

What each hook says, and when:

| Hook | When it speaks | What it gives |
| --- | --- | --- |
| SubagentStart | an Explore or Plan subagent starts | the subagent card (600 characters at most) as `additionalContext` |
| PostToolUse | the edited file broke a reference, compared with the session's start | `additionalContext` to Claude: at most 5 findings and 1,200 characters, each reported once per session |
| Stop | a `broken` reference in what the session changed, or a frontend call it [left with no backend route](#frontend-calls-at-stop), not told before | the new findings (at most 8 lines and 1,500 characters for the docs, and as much for the calls): Claude Code is woken with them on standard error (exit 2), Copilot and settings without `asyncRewake` get `decision: "block"`; each finding is told once, and again only if it was fixed and then broke again |
| PostToolUse, SessionStart | an earlier check [found something nobody was told, or did not finish](#what-is-told-later) | `additionalContext`, at most three checks at a time |

The hooks speak only of `broken` references, one of the classes of [`doc-impact`](docs-check.md#docs-impact): a reference is `broken` only when it resolved when the session started and fails now, or when the session wrote it and it fails. Only what the session itself did counts. SessionStart keeps a copy of the docs (and of the files they are read from: link targets and `@` imports), code and definition files you had already changed, and, where room is left, other scripts a file claim can name (up to 200 files and 4 MB), and every check compares the work tree with the tree as it was then, within the same limit: in a file you had changed, only the session's own edits count. A finding in any other file you had changed, or in a file past that limit, or caused by one, is never reported. The session's commits count while git's `HEAD` reflog records every commit since its start as made in that work tree (a commit, an amend, a cherry-pick or a revert); after a branch switch, a merge, fast-forward or pull, a rebase or a reset, or in a work tree with no reflog, the hooks start again from there and say nothing for that turn. So does the first hook in a second repository or a worktree the session moves to. Where no start was recorded at all (SessionStart did not run, or ended before it read `HEAD`, also when it runs later for a resume or a compaction), the next edit or session start says once that what the session changed before was not compared, and names `doc-check`; the session is checked from there on. Where SessionStart ended before it kept the changed files, the start is `HEAD` alone: PostToolUse says nothing, and Stop says that what was not committed then is included. A PostToolUse that does not finish says nothing, since the Stop of the turn compares the same edit. A Stop with nothing changed since the last finished one ends after reading git.

#### When a Stop's check is slow

The check runs in a process of its own, which no client can end: not `/exit`, a closed terminal, or Copilot CLI ending after a silent hook. It compares the frontend calls first and the docs second, for up to 120 s, and writes each part it finishes into a record in the cache directory. Claude Code runs the hook in the background (`asyncRewake`) and is woken only for a finding: when the check ends, or once 8 s have passed and a part has found something. A finding is told only for the tree it was compared at: where the session changed files meanwhile, the part that found it is compared again, and what both comparisons found is told. A file neither comparison reads, such as a log or a database that something keeps writing, counts by its name alone. A client that sends no `permission_mode` in the hook's input, as Copilot does not, and settings written by an earlier `init` wait for the check: after 8 s they block with what the parts done by then found. Nothing that did not finish brings the agent back. Only the newest check of a session speaks, and an older one ends as soon as the newer starts; a Stop with the very same changes waits for the check that runs, and one of the two tells.

#### What is told later

What a check found or left uncompared and nobody was told is told by the next edit of the agent's own (not a subagent's) or the next session that starts (`startup` or `clear`, and Copilot CLI's `new`) in the same checkout:

- a finding of this session's last check, as found when that turn ended, and, where the files it was found in have changed since, as one that may be fixed by now, with the command that says;
- a finding an earlier session left, as one that may be fixed by now, with the command that says;
- one line naming the files a check did not compare, and why: at an edit at most once a session, for this session; for an earlier one with the commands that compare them, once to each session that asks;
- once, that what a session changed before its start was recorded was not compared.

At most three checks are told at once, and the records are kept for 7 days. An edit hook that tells something skips the check of its own edit, which the Stop compares. What is not covered: a turn interrupted before its Stop leaves no record, and the session's next Stop compares it; a Copilot CLI session that edits only through its shell or `apply_patch`, and whose checks all take more than 8 s, hears a finding at the next session start only; a session that moves to a branch or commits that are not its own starts again there, silently; and a check the machine kills before it listed the changes leaves nothing.

#### Frontend calls at Stop

With `[backend]` and `[[frontend.clients]]`, Stop also compares what the session changed with its start, as [`route-check`](commands.md#route-check) compares a branch with its base, and brings the agent back once for each call it would fail on: the method and path, the file and line, the handler that served it, and where that handler is likely served now. A call that had no route when the session started is not one of them. A session that changed backend files alone, and left every route mounted, is answered from the two backend models without reading the frontend. Where the comparison cannot be made (no app, no TypeScript toolchain, a start that does not hold code changed before it), the next edit or session start says once that the calls were not compared, and what the docs check found is told as usual. The same changes are not compared again after a check that compared everything and told it; after one that left a part uncompared, the next Stop compares them again.

The comparison reads the whole frontend once, and the [fact store](analysis.md#the-fact-store) keeps that reading, so a later hook, command or the server takes it while nothing it rests on has changed. After a change to the backend alone the calls of the start are the work tree's, so only the two backends are built and no compiler starts. After a frontend change the work tree is read again, and the start takes the reading made before the change where one is kept. A check that reaches its 120 s while reading leaves the calls uncompared, which is told later, and the next Stop of the same changes compares them again with the reading that was left behind.

Budgets, with the time measured warm on this repository and on a large FastAPI and React repository (62 docs, about 1,750 tracked files), on an Apple M-series laptop, through the snippet's lines with uv 0.13.17 (the median of five runs). `uvx` costs about 15 ms over running the virtual environment's binary; one reached through a version manager's shim (mise) costs that shim's start on top.

| Hook | Budget (warm) | This repository | Large repository |
| --- | --- | --- | --- |
| SessionStart | 200 ms | 0.16 s | 0.16 s |
| SubagentStart | 20 ms | under 0.01 s | under 0.01 s |
| PostToolUse, a file that is neither a doc nor code | 180 ms | 0.14 s | 0.14 s |
| PostToolUse, a code file, no name removed | 250 ms | 0.18 s | 0.19 s |
| PostToolUse, a code file, a documented name removed | 800 ms | n/a | 0.73 s |
| PostToolUse, a doc | 600 ms | 0.41 s | 0.33 s |
| Stop, nothing changed since the last Stop | 150 ms | 0.12 s | 0.12 s |
| Stop, after a doc edit | 1.5 s | 0.42 s | 0.33 s |
| Stop, after a route decorator changed | 4.5 s | n/a | 2.07 s |

The first time a doc edit writes a backticked name the code lacks in a clone, the PostToolUse hook costs about 2.6 s on the large repository, because it reads the git history once for the commit that removed a definition of that name, to put it in the finding's fix. That pass keeps the name of every definition the history removed in the cache directory, so a later new name that is none of them costs what a name already seen costs (about 0.6 s there), and after a commit only the commits since are read; both are inside the hook's 5 s limit.

The first hooks after uv installs a release run slower, because Python compiles the release's modules to bytecode on first use, and the standard library's too after uv downloads a Python. On the same laptop with uv 0.13.16, in a two-doc repository and with a Python uv had just downloaded, the first SessionStart took 0.56 to 0.77 s and the first PostToolUse on a doc 0.79 to 0.97 s, against 0.15 s and 0.4 s warm; with that Python already used once, the first PostToolUse after a new release took 0.77 s. On a GitHub macOS runner in its first minutes (load average above 100), the first SessionStart took up to 1.84 s of its 2 s limit, 0.85 s of it the first call since boot to Apple's git (the Xcode shim at /usr/bin/git). A SessionStart that gives up in its snapshot leaves `HEAD` as the start; one that gives up before it read `HEAD` leaves none, and the next edit or session start says once that what the session had changed was not compared.

A PostToolUse checks the change to the file just edited, and a Stop the session's whole change. When the change a hook checks is docs alone (docs written or edited, nothing deleted or renamed, no code or definition file changed), it resolves only what such a change can break: the references on the changed lines, and the links of the changed docs and of the docs that link to them. It reads the symbol index only when a changed line names a symbol and the routes only when one names a route, so it costs what those references need, and an analysis it does not read cannot stop the check: with a backend that does not build, a stale path the edit wrote is still reported. A PostToolUse on a doc works this way whatever else the session changed. A Stop does only when the session changed docs alone; after any other change it resolves every reference of the docs the change touches, which costs what [`doc-check --files`](commands.md) costs for those docs. A PostToolUse on a code or definition file resolves them too, but it reports broken references alone, and its edit breaks a route reference only by removing a route path (from a route decorator, or an `add_api_route`, `APIRouter` or `include_router` call) or by changing the decorators of a definition the file already had. When its edit does neither, it leaves the route references out and does not read the routes, so such an edit does not build the backend model, and a backend that does not build cannot stop the check; the Stop that follows reads them as before. Neither hook reads the symbol index or the code words for a doc's references when the change removed no definition and wrote no line of those docs, since no symbol reference can then be broken. PostToolUse and SessionStart run in a child process that a small parent watches; Stop's check runs in a worker forked twice with `setsid` between, which the hook only waits for. On macOS the child and the worker do their analysis at the priority of work someone waits for (user-initiated), so a busy machine cuts it less often; git and Node run at the default priority. When a child reaches its limit (5 s for PostToolUse, 2 s for SessionStart), or Claude Code cancels the hook, the parent ends it and its git processes, those that ignore SIGTERM too, and exits 0, printing nothing, before the snippet's `timeout`. If the parent itself is killed, the child ends its own git processes and itself. A Stop's hook that is cancelled or killed leaves its worker, which ends itself and every git it started after 120 s. A hook records a reply as shown only once it has printed it, so a hook that gives up records nothing as shown.

**Errors never reach the session.** A hook that fails exits 0 and prints nothing, and a Stop's check that fails, or a part of it, is told later as not compared; set `STACK_INTEL_HOOK_DEBUG=1` in Claude Code's environment to print the error to standard error, which `claude --debug` shows. The hooks never write the repository: they read git through a copy of its index, so a `git add` or `git commit` running at the same time never finds the index locked; they run git with `core.fsmonitor`, automatic gc and automatic maintenance off, so git leaves no process behind (the settings are appended to `GIT_CONFIG_PARAMETERS`, which a `git -c` from the caller's environment fills, so they win over it and over repository and user config); and they keep the session's state, the copy of your changed files included, under `~/.cache/stack-intel/hooks/`, and the records of the Stop checks under `~/.cache/stack-intel/checks/` (or `$STACK_INTEL_CACHE_DIR`; a cache directory inside the repository is not used, and the default `~/.cache/stack-intel` serves instead; when that is inside the repository too, because `~` is itself a git repository, the hooks do nothing). A session's folder is deleted 7 days after its last write.

**What outlives a hook** is Stop's check, for up to 120 s, and, where the config has `[backend]` and `[[frontend.clients]]`, the frontend's reader. SessionStart starts the reader to read the frontend and the backend into the [fact store](analysis.md#the-fact-store), and does not wait for it. PostToolUse starts one to read the frontend after an edit of a file a frontend call is read from, so that Stop finds the new state read. It does so only where the last frontend reading a reader of this work tree made or found kept took more than half of Stop's limit, on a very large frontend or a loaded machine; where none is known it starts none, and an edit of the backend starts none. Stop's check starts one after a frontend file changed, to read the frontend, and waits for it, and it reads on when the check reaches its limit. A work tree's readers read one at a time: an edit made while it reads is read after it, once, for what is there then, so a burst of edits costs one reading beyond the one under way. An edit made through the shell is read at Stop. It ends when the reading is made and after 60 seconds at the latest, together with the TypeScript compiler it started, whatever becomes of the session. It runs at a lower priority than the hooks, and where the work tree already has its reader, it leaves a mark for that one and ends at once, unless Stop started it: that one waits for its turn, and reads what the other did not. With another TypeScript than the pinned one (`STACK_INTEL_TYPESCRIPT_DIR`), or with the fact store off, no reading would be kept, so it reads nothing. Windows starts none.

**One reading of a repository at a time.** A reading of the frontend can hold several GB, so of those nobody asked for, a hook's or its reader's, one runs at a time over the work trees of a repository, and at most two for one user. Another waits within its own time limit, takes the kept reading where one was made meanwhile, and otherwise ends like any run cut at its limit: a Stop's check leaves the calls uncompared, which is told later. `route-check`, the other commands and the MCP server do not wait. A reader waiting for its turn ends where a file changed meanwhile. Windows has no such limit.

**Turning one off.** Delete its entry from the settings file; `init` run again does not add it back. `"disableAllHooks": true` in a settings file turns off every hook, and the `/hooks` menu in Claude Code lists the ones in effect.

**Experimental: route context.** `stack-intel hook route-context --experimental`, as a PreToolUse hook on `Grep` and on `rg` through Bash, adds the handler and the frontend call sites of a route path the search names (at most 600 characters); it adds nothing without `[backend]` and a `[[frontend.clients]]` entry. It builds the route model in the hook, which takes about 1.5 s on the large repository, inside the hook's own 2 s limit, so it prints there unless the machine is busy; it is not in the snippet above, and `init` does not write it:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Grep",
        "hooks": [
          {
            "type": "command",
            "command": "command -v uvx >/dev/null 2>&1 || exit 0; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac || exit 0; [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; \"$@\" hook route-context --experimental; exit 0",
            "timeout": 5
          }
        ]
      },
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "if": "Bash(rg *)",
            "command": "command -v uvx >/dev/null 2>&1 || exit 0; _si_d=\"$STACK_INTEL_CACHE_DIR\"; [ -n \"$_si_d\" ] || _si_d=\"$HOME/.cache/stack-intel\"; _si_m=\"$_si_d/latest-3.14\"; _si_v= _si_how=; { read -r _si_v _si_how <\"$_si_m\"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='\"$_si_v\";; unlocked) set -- uvx --offline -p 3.14 stack-intel==\"$_si_v\";; *) _si_v=; false;; esac || exit 0; [ \"$_si_how\" != unlocked ] || echo \"stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked\" >&2; \"$@\" hook route-context --experimental; exit 0",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

The fields used here are those of the [Claude Code hooks reference](https://code.claude.com/docs/en/hooks), checked against Claude Code 2.1.337: the input's `session_id`, `cwd`, and `tool_input.file_path`, and the outputs `hookSpecificOutput.additionalContext` (PostToolUse, SubagentStart, PreToolUse), `decision` with `reason` (a Stop without `asyncRewake`). The Stop entry runs with `asyncRewake`, tested with Claude Code 2.1.358, the oldest version supported for it; an older one that does not know the key waits for the check, up to 120 s. Claude Code caps each of those strings at 10,000 characters and ends a run of Stop blocks after 8 in a row; the budgets above stay far below both. That Explore and Plan skip `CLAUDE.md` is in [Create custom subagents](https://code.claude.com/docs/en/sub-agents).

Copilot CLI 1.0.115 or later runs the same hooks from `.claude/settings.json` (or `.claude/settings.local.json`) once you trust the folder, and passes them Claude Code's field names. Its edit tools (`edit`, `create`, `str_replace_editor`) match `Write|Edit` and name the file `tool_input.path`, so PostToolUse answers them with a top-level `additionalContext`, the form Copilot CLI reads; a `str_replace_editor` view gets nothing, and an `apply_patch` names no file, which Stop checks. What differs: Copilot CLI runs the Stop hook in the foreground, so it waits 8 s and blocks with what was found by then; Copilot's subagents get no card, and a Copilot subagent's first edit may be silent, while Stop still checks everything the session changed. Whether SessionStart's background fetch of a new release completes under Copilot CLI, and whether it shows what SessionStart and Stop say when a release cannot run, is unconfirmed; the MCP server and the git hooks fetch it too. Do not repeat these hooks in `.github/hooks/*.json`: Copilot CLI loads both and would run each twice.

## Git hooks (lefthook)

A hook stops the break before it is committed, which an agent's reminder cannot. [lefthook](https://lefthook.dev) runs a command before a commit and a script before a push, which `stack-intel init` writes into `.stack-intel/lefthook.yml`:

```yaml
# Written by stack-intel init: run uvx stack-intel@latest init to update it. Once edited, init keeps your edits and updates only its stack-intel commands.
pre-commit:
  commands:
    stack-intel-doc-impact:
      run: |
        command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0; }; _si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; _si_m="$_si_d/latest-3.14"; _si_r=; _si_v= _si_how=; { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1 || { _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1; } || { if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0; }; ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &); [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-impact --staged --fail-on-broken 2>&1); _si_rc=$?; case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "*|2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"*|2:*"stack-intel: .stack-intel/config.toml: cannot read the config"*|2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*) _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || { rm -f "$_si_m.$$.fg"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && { [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-impact --staged --fail-on-broken 2>&1); _si_rc=$?; }; else printf '%s\n' "$_si_out"; echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0; fi;; esac; [ -z "$_si_out" ] || printf '%s\n' "$_si_out"; [ $_si_rc -eq 0 ] && exit 0; case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*) echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0;; esac; exit $_si_rc
pre-push:
  commands:
    # Settings made by this name merge into this command; without a run: lefthook fails every push.
    stack-intel-doc-check:
      run: exit 0
  scripts:
    stack-intel-doc-check:
      runner: sh
```

and the pre-push script it names, `.lefthook/pre-push/stack-intel-doc-check` (under the config's `source_dir`, when it sets one), which runs [`doc-check --pushed`](commands.md) and [`route-check --pushed`](commands.md#route-check), each in its own shell, and fails the push when either does:

```sh
#!/bin/sh
# Written by stack-intel init: run uvx stack-intel@latest init to update it. Once edited, init keeps your edits and updates only its stack-intel commands.
# SC1007: `a= b=` empties both. SC2015: in `a && b || c`, c removes the file whichever step failed.
# SC2030, SC2031: the background refresh sets variables for the next run, in a subshell of its own.
# shellcheck disable=SC1007,SC2015,SC2030,SC2031
(
  command -v uvx >/dev/null 2>&1 || {
    echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'
    exit 0
  }
  _si_d="$STACK_INTEL_CACHE_DIR"
  [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"
  _si_m="$_si_d/latest-3.14"
  _si_r=
  _si_v= _si_how=
  { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null
  case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
    _si_v=
    false
    ;;
  esac && "$@" --version >/dev/null 2>&1 || {
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
      _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
        _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
          printf '%s\n' "$_si_e" >&2
          false
          ;;
        esac
      } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
      rm -f "$_si_m.$$"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && "$@" --version >/dev/null 2>&1
  } || {
    if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi
    exit 0
  }
  ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
    _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
      _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac
  } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
    rm -f "$_si_m.$$"
    false
  }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &)
  [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
  _si_out=$("$@" doc-check --pushed 2>&1)
  _si_rc=$?
  case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "* | 2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"* | 2:*"stack-intel: .stack-intel/config.toml: cannot read the config"* | 2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*)
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
      _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
        _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
          printf '%s\n' "$_si_e" >&2
          false
          ;;
        esac
      } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || {
      rm -f "$_si_m.$$.fg"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && {
      [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
      _si_out=$("$@" doc-check --pushed 2>&1)
      _si_rc=$?
    }; else
      printf '%s\n' "$_si_out"
      echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"
      exit 0
    fi
    ;;
  esac
  case $_si_rc:$_si_out in 2:*"unrecognized arguments: --pushed"*)
    _si_out=$("$@" doc-check 2>&1)
    _si_rc=$?
    ;;
  esac
  [ $_si_rc -eq 0 ] && {
    printf '%s\n' "$_si_out" | sed -n '/^doc-check: checked the work tree/p; /\. Does not fail$/p; /^doc-check: [0-9]* other new findings*, /p; /^doc-check: [0-9]* findings* w[a-z]* already at /p'
    exit 0
  }
  printf '%s\n' "$_si_out"
  case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*)
    echo "stack-intel: uv could not start stack-intel $_si_v; skipped"
    exit 0
    ;;
  esac
  exit $_si_rc
)
_si_docs=$?
(
  command -v uvx >/dev/null 2>&1 || {
    echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'
    exit 0
  }
  _si_d="$STACK_INTEL_CACHE_DIR"
  [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"
  _si_m="$_si_d/latest-3.14"
  _si_r=
  _si_v= _si_how=
  { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null
  case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
    _si_v=
    false
    ;;
  esac && "$@" --version >/dev/null 2>&1 || {
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
      _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
        _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
          printf '%s\n' "$_si_e" >&2
          false
          ;;
        esac
      } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
      rm -f "$_si_m.$$"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && "$@" --version >/dev/null 2>&1
  } || {
    if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi
    exit 0
  }
  ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
    _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
      _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
      printf '%s\n' "$_si_e" >&2
      false
      ;;
    esac
  } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || {
    rm -f "$_si_m.$$"
    false
  }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &)
  [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
  _si_out=$("$@" route-check --pushed 2>&1)
  _si_rc=$?
  case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "* | 2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"* | 2:*"stack-intel: .stack-intel/config.toml: cannot read the config"* | 2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*)
    _si_r=$_si_v
    _si_v= _si_how=
    { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy] | [Yy][Ee][Ss] | [Tt] | [Tt][Rr][Uu][Ee] | [Oo][Nn] | 1) false ;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in '' | *[!0-9A-Za-z.+!-]*) false ;; esac && {
      _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) case $_si_e in *"no version of stack-intel"* | *"no versions of stack-intel"*) {
        _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false ;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; *)
          printf '%s\n' "$_si_e" >&2
          false
          ;;
        esac
      } ;; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked ;; esac ;; *)
        printf '%s\n' "$_si_e" >&2
        false
        ;;
      esac
    } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || {
      rm -f "$_si_m.$$.fg"
      false
    }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2
    if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v" ;; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v" ;; *)
      _si_v=
      false
      ;;
    esac && {
      [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2
      _si_out=$("$@" route-check --pushed 2>&1)
      _si_rc=$?
    }; else
      printf '%s\n' "$_si_out"
      echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"
      exit 0
    fi
    ;;
  esac
  case $_si_rc:$_si_out in 2:*"invalid choice: 'route-check'"*)
    echo "stack-intel: $_si_v has no route-check; skipped"
    exit 0
    ;;
  esac
  [ $_si_rc -eq 0 ] && exit 0
  printf '%s\n' "$_si_out"
  case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*)
    echo "stack-intel: uv could not start stack-intel $_si_v; skipped"
    exit 0
    ;;
  esac
  exit $_si_rc
) || exit $?
exit $_si_docs
```

and adds that file to the `extends` of the repository's lefthook config. A repository without one gets a `lefthook.yml`:

```yaml
extends:
  - .stack-intel/lefthook.yml
output: [failure, execution_out]
```

- **Never a second config.** lefthook reads one config file, the first of `lefthook`, `.lefthook` and `.config/lefthook` with the extension `.yml`, `.yaml`, `.json`, `.jsonc` or `.toml` (extension first), so a new `lefthook.yml` would hide an existing `lefthook.toml`. To a YAML config without a top-level `extends`, `init` appends the two `extends` lines and nothing else; a config that already extends the file, or that runs `stack-intel doc-impact` itself, is kept as it is; for any other (TOML, JSON, or YAML with an `extends` of its own) it prints the entry to add. `output` is set only in a `lefthook.yml` that `init` creates.
- **Another hook manager.** A lefthook config wins. Without one, a `.pre-commit-config.yaml` gets the two hooks in an entry of its own ([pre-commit](#git-hooks-pre-commit)). With `.husky/` or `core.hooksPath` in the repository's own git config (`git config --local`), `init` writes no hook and prints the two commands to add there.
- **A script before a push, not `run:`.** lefthook skips a `run:` in `pre-push` when the current branch has nothing to push, even while another branch or a tag is being pushed; it runs a script whatever is pushed and whatever its `exclude` says. The script is under `source_dir` (`.lefthook/` unless the main config or a file it extends sets one; a `source_dir` set in a `lefthook-local` config or in a remote is not read, so there the script has to be under that directory's `pre-push/`) and not beside `.stack-intel/lefthook.yml`, since lefthook would run a path from there into `.stack-intel/` twice, once for `.lefthook-local/`. Commit it, and run `init` again after `source_dir` changes: where lefthook finds no script, a current release fails the push with `script does not exist`, and older 1.x releases such as 1.12 skip it, so the push goes through unchecked. It also runs on a push that only deletes a branch. The checks read what `HEAD` holds, not the other refs of a push; CI checks those. A setting of yours for the check, such as `skip`, goes under `pre-push: scripts: stack-intel-doc-check:`. The `run: exit 0` command of the same name is there for a setting left under `commands:`, where earlier releases had the check: without a `run:` to merge into, lefthook fails every push. Such a setting no longer reaches the check, so a `skip` there leaves the check on, and `init` says so when it is in the main config. A setting of yours for the pre-commit command goes under `pre-commit: commands: stack-intel-doc-impact:` with a `run: exit 0` (`run = "exit 0"` in TOML) beside it: `lefthook validate` reads the main config alone and fails on a command without a `run:`, the `run:` in `.stack-intel/lefthook.yml` replaces that line, and `init` says so where the line is missing. lefthook merges a file you extend over the main config, so a `run:` of your own under that name in the main config does not run, as with earlier releases; lefthook 1.0 merges it over `lefthook-local` too.
- **Both files are `init`'s** while they are as a release wrote them: a later run writes them again. One that was edited is kept, only its stack-intel commands move, with the line of a passing push where that is still the one 0.3.0rc12 wrote, and `init` says so. It also says where the hook runs `doc-check` without `--pushed`, so it refuses a push for findings that were there before, or prints another line on a passing push; where it still runs `doc-check` as a `run:`, it prints the entry to put in instead. The commands name no version, so a new release reaches them without `init`: each run starts a background fetch, and the next run uses what it found. A run with no record fetches in the foreground first, and never runs a release it merely finds in uv's cache, which may be older.
- **A uv failure is never a finding.** When the release cannot start, each command passes with a line that says why; CI is the gate. Without uv: `stack-intel: uv is not installed (…); skipped`. With no record and no fetch possible (offline, an unreachable index): `stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped`. With a record whose release uv's cache no longer holds, and no fetch possible: `stack-intel: <version>, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped`. When a fetch succeeds but the release it downloaded does not start offline: `stack-intel: <version> was fetched but does not start from uv's cache; skipped`. When uv itself fails to start the check after the release started for the probe (a fetch beside it refreshing uv's cached index page), its `error:` is shown with `stack-intel: uv could not start stack-intel <version>; skipped`; stack-intel never starts its own output with `error:`. Otherwise the commands start a background fetch, run from uv's cache (`--offline`) and exit with the check's own code.
- **A config only a newer release reads.** When the check exits 2 with `stack-intel: .stack-intel/config.toml: …`, the command looks up and downloads the newest release in the foreground, records it and runs the check again with it, so it passes or fails as CI does, whatever release the record names (0.3.0rc7 on). When the lookup names the recorded release, the error stands. An error no release can change (invalid TOML, a config that is not UTF-8 or cannot be read, no config) fails at once, as before. When the newest release cannot be learned or downloaded, the command prints the error and `stack-intel: <version>, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped`, and passes. With an index that does not answer, it first waits through uv's timeout and retries (`UV_HTTP_TIMEOUT`, `UV_HTTP_RETRIES`).
- **Pre-commit** runs [`doc-impact --staged`](docs-check.md#docs-impact). It lists the docs and agent-file references the staged change touches, and fails only on `broken` ones: a reference that resolved before the change and fails now as `doc-check` reports it, or one the change wrote that fails, with the line `Fix:` that repairs it. A broken path, symbol, route, command or file claim on [a line the change wrote](docs-check.md#names-on-lines-the-change-wrote) is listed and does not fail, unless an agent runs it: in a JSON file it takes commands or permissions from, or in a `` !`command` `` span of a slash command or a skill. A removed name the check cannot prove missing, such as a bare lowercase name ([Symbol tiers](docs-check.md#symbol-tiers)), is listed as `changed` and does not fail. A change that touches no doc ends after reading git (about 0.11 s).
- **Pre-push** runs the full [`doc-check`](docs-check.md), which also catches what a commit did not touch, on the commit being pushed ([`--pushed`](commands.md)): another session's uncommitted rename in a shared checkout does not refuse the push. It fails only on [what the push brought](docs-check.md#what-a-change-brought), so findings a remote branch already had do not stop it.
- **Silent when clean.** `output: [failure, execution_out]` prints a command's output, and nothing else, so a run that finds nothing prints nothing. `doc-impact` prints only what it found, so a commit that passes with impacts (a `changed` line, or `broken` lines it did not fail on) shows them, at most 20 lines. `doc-check` prints a summary even when clean, so the pre-push command holds its output back and prints it only when the check fails. A push that passes prints of it only what it would otherwise leave unsaid: the new findings that do not fail and have evidence, each ending `Does not fail`, how many other new ones there are, how many the remote branches already had, and that the work tree was read where no copy of `HEAD` could be. With none of these it prints nothing.
- **Unrelated work in progress cannot block a commit.** When the work tree holds a change the index lacks (unstaged or untracked) to a doc or agent file, a Python file, a frontend script, a command definition file (`package.json`, a makefile, a mise file), or a deleted or renamed path, `--staged --fail-on-broken` lists the impacts but does not fail, and says `unstaged_changes_present` on standard error: the work tree is not what the commit will hold, so the docs `doc-impact` reads are not the commit's. A commit is blocked only on breakage the staged change proves. The pre-push `doc-check` still checks what is committed.
- **Partly staged files** are fine: lefthook hides the unstaged hunks of a partly staged file while the pre-commit commands run and restores them afterwards, so `doc-impact` reads the staged content. Untracked files stay visible.

Without `init`, put the same command and script in your lefthook config with a launcher from [Running it another way](install.md#running-it-another-way), or the one `[agents] launcher` names.

Budgets, with the time measured warm on this repository (17 docs and agent files) and on a large FastAPI and React repository (62 docs, about 1,750 tracked files), on an Apple M-series laptop, through the two lines `init` writes for the two hooks, with uv 0.13.17 (the median of five runs). Each line starts the release once (`--version`) before its command, about 0.1 s of each time:

| Hook | Budget (warm) | This repository | Large repository |
| --- | --- | --- | --- |
| pre-commit, nothing staged that can matter | none: it reads git only | 0.21 s | 0.21 s |
| pre-commit, a doc staged | 1.5 s | 0.53 s | 0.56 s |
| pre-push | 2.5 s | 0.88 s | 0.90 s |

These are warm times: what each file's parse produced is kept between runs in [the fact store](analysis.md#the-fact-store), so a run parses only the files that changed. The first run on a machine fills the store (3.5 s here, about 8 s on the large repository), and so does the first run after a new stack-intel release reaches the machine or Python is upgraded. A commit that edits backend Python and touches a doc naming a route rebuilds the backend model once, which took about 1.5 s on the large repository; the next run is warm again.

**Turning the hooks on.** `init` runs `lefthook install` in the clone it sets up when all of these hold, and otherwise prints the command as a next step with the reason: `lefthook` is on `PATH`; no `core.hooksPath` is set in any git config (lefthook refuses to install then); no hook in the hooks directory is one `lefthook install` would replace; and the clone has one work tree. Lefthook replaces a hook the config names that it did not write: it renames an executable one to `<name>.old`, which switches it off, and fails when that file exists, executable or not. It overwrites a hook that mentions `LEFTHOOK`. A backup such as `post-merge.old` or `pre-commit.bak` is left alone. `init` reads the names from `lefthook dump`, and counts every hook name when `dump` fails or the config has `remotes`. Every teammate runs, once per clone:

```sh
uv tool install lefthook    # or: brew install lefthook, npm install --save-dev lefthook
                            # a repository that depends on lefthook runs its own, e.g. uv run lefthook install
lefthook install            # writes .git/hooks/pre-commit and pre-push
```

Install lefthook with `uv tool install`, not `uvx`: the hook needs a command that stays on disk, and `init` never runs `uvx lefthook install` for the same reason. Three things to know:

- **A hook that cannot find lefthook lets the commit through.** The script `lefthook install` writes looks for `lefthook` on `PATH`, then at the path of the binary that installed it, then in the package managers it knows (`node_modules`, `go tool`, `bundle`, `yarn`, `pnpm`, `uv run`, `mise`, `devbox`, and others). When no lefthook is found (the tool was uninstalled, or an upgrade moved its environment), it prints `Can't find lefthook in PATH` and exits 0, so the hooks silently stop. Reinstall lefthook and run `lefthook install` again.
- **Worktrees share the hooks.** `lefthook install` writes into the repository's common git directory, so every worktree of the clone runs the hooks. A worktree whose files have no lefthook config prints a "No config files" note and commits normally.
- **`LEFTHOOK=0 git commit`** skips the hooks for one commit, and `lefthook run pre-commit --no-auto-install` runs the hook by hand. Without `--no-auto-install`, `lefthook run` also writes the git hooks and `.git/info/lefthook.checksum`, which in a worktree turns them on for every worktree.

## Git hooks (pre-commit)

In a repository with a `.pre-commit-config.yaml` and no lefthook config, `init` adds a `repo: local` entry at the end of its `repos`, with the same two lines as lefthook's command and script:

```yaml
repos:
  - repo: local
    hooks:
      - id: stack-intel-doc-impact
        name: stack-intel doc-impact
        entry: sh -c
        args:
          - |-
            command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0; }; _si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; _si_m="$_si_d/latest-3.14"; _si_r=; _si_v= _si_how=; { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1 || { _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1; } || { if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0; }; ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &); [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-impact --staged --fail-on-broken 2>&1); _si_rc=$?; case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "*|2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"*|2:*"stack-intel: .stack-intel/config.toml: cannot read the config"*|2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*) _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || { rm -f "$_si_m.$$.fg"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && { [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-impact --staged --fail-on-broken 2>&1); _si_rc=$?; }; else printf '%s\n' "$_si_out"; echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0; fi;; esac; [ -z "$_si_out" ] || printf '%s\n' "$_si_out"; [ $_si_rc -eq 0 ] && exit 0; case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*) echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0;; esac; exit $_si_rc
        language: system
        always_run: true
        pass_filenames: false
        stages: [pre-commit]
      - id: stack-intel-doc-check
        name: stack-intel doc-check
        entry: sh -c
        args:
          - |-
            command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0; }; _si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; _si_m="$_si_d/latest-3.14"; _si_r=; _si_v= _si_how=; { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1 || { _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1; } || { if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0; }; ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &); [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-check --pushed 2>&1); _si_rc=$?; case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "*|2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"*|2:*"stack-intel: .stack-intel/config.toml: cannot read the config"*|2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*) _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || { rm -f "$_si_m.$$.fg"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && { [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" doc-check --pushed 2>&1); _si_rc=$?; }; else printf '%s\n' "$_si_out"; echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0; fi;; esac; case $_si_rc:$_si_out in 2:*"unrecognized arguments: --pushed"*) _si_out=$("$@" doc-check 2>&1); _si_rc=$?;; esac; [ $_si_rc -eq 0 ] && { printf '%s\n' "$_si_out" | sed -n '/^doc-check: checked the work tree/p; /\. Does not fail$/p; /^doc-check: [0-9]* other new findings*, /p; /^doc-check: [0-9]* findings* w[a-z]* already at /p'; exit 0; }; printf '%s\n' "$_si_out"; case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*) echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0;; esac; exit $_si_rc
        language: system
        always_run: true
        pass_filenames: false
        stages: [pre-push]
        verbose: true
      - id: stack-intel-route-check
        name: stack-intel route-check
        entry: sh -c
        args:
          - |-
            command -v uvx >/dev/null 2>&1 || { echo 'stack-intel: uv is not installed (https://docs.astral.sh/uv/); skipped'; exit 0; }; _si_d="$STACK_INTEL_CACHE_DIR"; [ -n "$_si_d" ] || _si_d="$HOME/.cache/stack-intel"; _si_m="$_si_d/latest-3.14"; _si_r=; _si_v= _si_how=; { read -r _si_v _si_how <"$_si_m"; } 2>/dev/null; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1 || { _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && "$@" --version >/dev/null 2>&1; } || { if [ -n "$_si_how" ]; then echo "stack-intel: $_si_v was fetched but does not start from uv's cache; skipped"; elif [ -n "$_si_r" ]; then echo "stack-intel: $_si_r, the recorded release, does not start from uv's cache and could not be fetched; one online run fetches it; skipped"; else echo "stack-intel: no release is recorded yet and the newest could not be fetched; one online run records it; skipped"; fi; exit 0; }; ({ command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$" && mv -f "$_si_m.$$" "$_si_m" || { rm -f "$_si_m.$$"; false; }; } 2>/dev/null; } </dev/null >/dev/null 2>&1 &); [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" route-check --pushed 2>&1); _si_rc=$?; case $_si_rc:$_si_out in 2:*"stack-intel: .stack-intel/config.toml: invalid TOML: "*|2:*"stack-intel: .stack-intel/config.toml: the config is not UTF-8"*|2:*"stack-intel: .stack-intel/config.toml: cannot read the config"*|2:*"stack-intel: .stack-intel/config.toml: there is none in this repository"*) ;; 2:*"stack-intel: .stack-intel/config.toml: "*) _si_r=$_si_v; _si_v= _si_how=; { command -v uv >/dev/null 2>&1 && case "$UV_OFFLINE" in [Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1) false;; esac && _si_v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $_si_v in ''|*[!0-9A-Za-z.+!-]*) false;; esac && { _si_e=$(uvx -p 3.14 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) case $_si_e in *"no version of stack-intel"*|*"no versions of stack-intel"*) { _si_e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$_si_v" --version 2>&1 >/dev/null) && _si_how=locked || case $_si_e in *"network was disabled"*) false;; *"No solution found"*) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; *) printf '%s\n' "$_si_e" >&2; false;; esac; };; *) uvx -p 3.14 stack-intel=="$_si_v" --version >/dev/null 2>&1 && _si_how=unlocked;; esac;; *) printf '%s\n' "$_si_e" >&2; false;; esac; } && { mkdir -p "$_si_d" && printf '%s %s\n' "$_si_v" "$_si_how" >"$_si_m.$$.fg" && mv -f "$_si_m.$$.fg" "$_si_m" || { rm -f "$_si_m.$$.fg"; false; }; } 2>/dev/null; } >/dev/null || [ -z "$_si_how" ] || echo "stack-intel: could not write $_si_m; running stack-intel $_si_v without recording it" >&2; if [ "$_si_v" = "$_si_r" ]; then :; elif [ -n "$_si_how" ]; then case $_si_how in locked) set -- uvx --offline -p 3.14 'stack-intel[locked]=='"$_si_v";; unlocked) set -- uvx --offline -p 3.14 stack-intel=="$_si_v";; *) _si_v=; false;; esac && { [ "$_si_how" != unlocked ] || echo "stack-intel $_si_v: its locked dependencies could not be installed; running it unlocked" >&2; _si_out=$("$@" route-check --pushed 2>&1); _si_rc=$?; }; else printf '%s\n' "$_si_out"; echo "stack-intel: $_si_r, the recorded release, refuses .stack-intel/config.toml, and the newest release, which may read it, could not be learned or downloaded; skipped"; exit 0; fi;; esac; case $_si_rc:$_si_out in 2:*"invalid choice: 'route-check'"*) echo "stack-intel: $_si_v has no route-check; skipped"; exit 0;; esac; [ $_si_rc -eq 0 ] && exit 0; printf '%s\n' "$_si_out"; case $(printf '%s\n' "$_si_out" | sed -n '/^warning:/d; /^[[:space:]]*$/d; p; q') in error:*) echo "stack-intel: uv could not start stack-intel $_si_v; skipped"; exit 0;; esac; exit $_si_rc
        language: system
        always_run: true
        pass_filenames: false
        stages: [pre-push]
```

- **Every other byte stays**, comments included. `init` edits a block-style `repos` list only, and writes only when the file then reads as before plus the entry; for any other file (a flow-style `repos: []`, an anchor or alias on `repos`, no `repos`) it prints the entry to add.
- **The line is `sh -c`'s argument.** pre-commit splits `entry` with `shlex` and runs no shell, then appends `args`, so each line goes in a block scalar, unquoted, on one line, where a later `init` can move its launcher (the `-p` when the backend's Python rises).
- **`language`** is `unsupported` when the file's `minimum_pre_commit_version` is 4.4.0 or later (where pre-commit added it as another name for `system`), and `system` otherwise. `init` never sets the minimum. One below 3.2.0, where the stages `pre-commit` and `pre-push` got their names, skips the piece with the entry printed.
- **Already there.** `init`'s entry is found by its launcher, whatever its ids. A hook of the repository's own that runs `stack-intel doc-impact` is kept as it is, with a note. A later run moves the launchers in the file, replaces an entry an earlier release wrote, and keeps an edited one.
- **The pre-push hook** runs only where pre-commit installed it. `init` gives the step `pre-commit install --hook-type pre-commit --hook-type pre-push` (`pre-commit install` where `default_install_hook_types` lists both). The step names teammates when the run changes `.pre-commit-config.yaml`, and this clone alone when it lacks the hooks under an unchanged file; it says the hooks are on in this clone when they are. The hook also runs, before a push, every other hook whose stages include `pre-push` or are not set (in the config, the hook's own `.pre-commit-hooks.yaml`, or `default_stages`). `init` does not add `default_install_hook_types`, which would do that for every teammate unasked.

## CI

CI is the layer nobody can skip. In a GitHub repository (one with `.github/workflows/` or a github.com remote), `stack-intel init` writes `.github/workflows/stack-intel.yml`: it checks out the full history, gates on `doc-check` of [what a pull request or a push brought](docs-check.md#what-a-change-brought) and writes the change's impacts to the job summary.

```yaml
# Written by stack-intel init: run uvx stack-intel@latest init to update it. Once edited, init keeps your edits and updates only its stack-intel commands.
name: stack-intel

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

concurrency:
  group: ${{ github.workflow }}-${{ github.event_name == 'pull_request' && github.event.pull_request.number || github.sha }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  docs:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2
      - name: Docs check
        env:
          BASE: ${{ github.event_name == 'push' && github.event.before || '' }}
        run: |
          command -v uv >/dev/null 2>&1 || { echo "::error::stack-intel: uv is not on PATH"; exit 1; }
          v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $v in ''|*[!0-9A-Za-z.+!-]*) false;; esac || { echo "::error::stack-intel: could not learn the newest version from the index"; exit 1; }
          if e=$(uvx -p 3.14 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null) || { case $e in *"network was disabled"*) false;; *"no version of stack-intel"*|*"no versions of stack-intel"*) e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null);; *) false;; esac; }; then
            uvx -p 3.14 'stack-intel[locked]=='"$v" doc-check --base "${BASE:-origin/$GITHUB_BASE_REF}"
          else
            [ -z "$e" ] || printf '%s\n' "$e" >&2
            case $e in *"network was disabled"*) exit 1;; *"No solution found"*) ;; *) exit 1;; esac
            echo "::warning::stack-intel $v: its locked dependencies could not be installed; running it unlocked"
            uvx -p 3.14 stack-intel=="$v" doc-check --base "${BASE:-origin/$GITHUB_BASE_REF}"
          fi
      - name: Route check
        if: ${{ !cancelled() && github.event_name == 'pull_request' }}
        env:
          BASE_REF: ${{ github.base_ref }}
        run: |
          command -v uv >/dev/null 2>&1 || { echo "::error::stack-intel: uv is not on PATH"; exit 1; }
          v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $v in ''|*[!0-9A-Za-z.+!-]*) false;; esac || { echo "::error::stack-intel: could not learn the newest version from the index"; exit 1; }
          if e=$(uvx -p 3.14 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null) || { case $e in *"network was disabled"*) false;; *"no version of stack-intel"*|*"no versions of stack-intel"*) e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null);; *) false;; esac; }; then
            uvx -p 3.14 'stack-intel[locked]=='"$v" route-check --base "origin/$BASE_REF"
          else
            [ -z "$e" ] || printf '%s\n' "$e" >&2
            case $e in *"network was disabled"*) exit 1;; *"No solution found"*) ;; *) exit 1;; esac
            echo "::warning::stack-intel $v: its locked dependencies could not be installed; running it unlocked"
            uvx -p 3.14 stack-intel=="$v" route-check --base "origin/$BASE_REF"
          fi
      - name: Doc impact
        if: ${{ !cancelled() && github.event_name == 'pull_request' }}
        continue-on-error: true
        timeout-minutes: 2
        env:
          BASE_REF: ${{ github.base_ref }}
        run: |
          command -v uv >/dev/null 2>&1 || { echo "::error::stack-intel: uv is not on PATH"; exit 1; }
          v=$(printf '%s\n' stack-intel | uv --directory / pip compile --no-cache --no-deps --no-header --no-annotate --no-emit-index-url --no-emit-find-links --no-generate-hashes --resolution highest -q --python-version 3.14 - | sed -n 's/^stack-intel==\([0-9A-Za-z.+!-]*\).*/\1/p') && case $v in ''|*[!0-9A-Za-z.+!-]*) false;; esac || { echo "::error::stack-intel: could not learn the newest version from the index"; exit 1; }
          if e=$(uvx -p 3.14 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null) || { case $e in *"network was disabled"*) false;; *"no version of stack-intel"*|*"no versions of stack-intel"*) e=$(uvx -p 3.14 --refresh-package stack-intel 'stack-intel[locked]=='"$v" --version 2>&1 >/dev/null);; *) false;; esac; }; then
            uvx -p 3.14 'stack-intel[locked]=='"$v" doc-impact --base "origin/$BASE_REF" --format markdown >> "$GITHUB_STEP_SUMMARY"
          else
            [ -z "$e" ] || printf '%s\n' "$e" >&2
            case $e in *"network was disabled"*) exit 1;; *"No solution found"*) ;; *) exit 1;; esac
            echo "::warning::stack-intel $v: its locked dependencies could not be installed; running it unlocked"
            uvx -p 3.14 stack-intel=="$v" doc-impact --base "origin/$BASE_REF" --format markdown >> "$GITHUB_STEP_SUMMARY"
          fi
```

- **`push`** runs on the branch `origin/HEAD` named when `init` wrote the file (`main` here). Without `origin/HEAD` the workflow runs on pull requests only.
- **The latest release, unlocked only when it must be.** Each step asks the index for the newest version and runs exactly that version with its locked set, so a new release reaches CI without a commit and can report what an earlier one missed. When uv finds no solution for the locked set (a pinned package was yanked, or has no wheel), the step prints uv's error, writes a `::warning::` annotation naming the version and runs the same version with current dependencies; the job then fails only on findings. It runs no other release: a failure to learn the version, or any other failure to download it, fails the job.
- **One run per pull request, and one per pushed commit.** The `concurrency` group is the workflow plus the pull request number (the commit for a push), and `cancel-in-progress` cancels a superseded run only on a pull request. No push run is cancelled or dropped: each is judged against the tip before it, and GitHub drops a waiting run of a group when another arrives.
- **`fetch-depth: 0`** gives the history that a removed-name proof, a rename fix and the base of `doc-impact` read. A shallow clone still works: every verdict that needs history keeps the status it has without it, and `doc-impact` reports `history_unavailable` and lists nothing. So does a partial clone (`--filter=blob:none`) for a base that is not `HEAD`: stack-intel runs git with `GIT_NO_LAZY_FETCH=1` (git 2.45 or newer), so it never downloads a missing file from the remote, and a base from which a file has changed since, whose old version is not local, is reported as `history_unavailable`.
- **`doc-check` is the gate, on what a change brought.** It runs with `--base`: the pull request's target branch, or on a push the tip before it, which comes in through `env` as `BASE`. A finding the base already had fails nothing and is counted in one line, so a repository with old findings is not red; a new one fails the job where [`--base` fails it](docs-check.md#what-a-change-brought), and names its fix. Every finding counts where there is no base to read, and the run says why: the first push of a branch (GitHub gives all zeros as the tip before it), a force push whose old tip no branch holds, or a checkout without `fetch-depth: 0`. After a force push whose old tip a branch still holds, the run compares with the commit the old and new tips share, not with the old tip, so a finding that only the rewritten commits had counts as new again, and one the shared commit had passes as old even where the old tip had fixed it and the new tip does not. A push run reports only what that push brought, so a break pushed without a run (`[skip ci]`, a push made with `GITHUB_TOKEN`) is never reported later, and one a red run reported is not reported again: run plain `doc-check` now and then. A workflow you edited takes the command from a later `init` but not its `env` or its `concurrency` group: there a pull request is compared with its target branch and a push counts every finding, until you add the `env` above to the step. Change `github.ref` to `github.sha` in the group at the same time: with the branch in it, GitHub can drop the waiting run of a push that broke something, and the next run passes it. `init` prints what is missing.
- **`route-check` gates pull requests too.** It fails when the change leaves a frontend call with no backend route, compared with the pull request's base ([Route check](commands.md#route-check)). Without a `[[frontend.clients]]` entry it prints one line saying it is off and passes.
- **The impact table is advisory.** Without `--fail-on-broken` the step exits 0, `continue-on-error` keeps a failure of the step itself from blocking the pull request, and `timeout-minutes` stops a hang from failing the job through its own timeout. `!cancelled()` makes the step run after a failed check too, which is when a pull request most needs the list of what it broke; a bare `if:` carries an implicit `success() &&` and would skip it. It prints nothing when the change touches no doc, so most summaries stay empty. A pull request that renames a documented function shows the docs and agent-file lines that name it, `broken` first.
- **The base name goes through `env`**, not into the command line: a branch name is attacker-controlled text, and `${{ }}` in a `run:` line would be pasted into the shell.
- **Each action is pinned to a full commit SHA**, with the version in a comment: the ones this repository's own [workflow](https://github.com/ADolkun/stack-intel/blob/main/.github/workflows/ci.yml) uses.
- **A later `init`** replaces a workflow that equals one an earlier release wrote (compared with the branch the file names, whatever `origin/HEAD` names now) with the current template, which is how a recipe fix or newer action refs arrive. An edited workflow keeps its shape: only its stack-intel commands move, and `init` says so under Worth a look. It warns there of a workflow that runs `doc-check --pushed`, which passes in CI whatever the commit holds, since that commit is already pushed. With another workflow that already runs `stack-intel doc-check`, `init` adds none. Outside GitHub, `init` prints the command to run in your CI, `doc-check --base origin/<target branch>`, which needs the full history. It is for merge or pull request jobs: a job that runs on the target branch itself would compare the pushed commit with itself and pass every break. There, give `--base` the tip before the push (GitLab: `$CI_COMMIT_BEFORE_SHA`) or run plain `doc-check`.

## Sizes

The budgets above are tested in characters for every config shape (docs only, backend only, frontend only, both), for the launchers `stack-intel` and `uv run stack-intel`, and for each state of the provider table: navigation as it is today, references, callers and rename impact moved to stack-intel for Python, and moved for both languages. In every state the subagent card stays within 600 characters and every tool name stays within the first 512 characters of the instructions. With `tools = "cli"` the block and the cards are tested in every state with those launchers, and with the launcher `uv run --project tools/stack-intel --frozen stack-intel` in every shape and in three states of the table (no reference question at stack-intel; today's; references, callers and rename impact moved for both languages): the block stays within 1,144 characters and 12 lines, the session card within 650 and the subagent card within 528. With them moved for Python alone and TypeScript's references back at LSP, a state the table cannot reach again, a full config's CLI texts are not tested. The subagent card is the tightest: it lists only what stack-intel answers and sends everything else to LSP and `rg` in one line. They are also tested in today's state, in every shape and both `tools` forms, with and without Python files and with and without a `[[registries]]` entry, with the launcher `stack-intel init` writes, `uvx -p 3.14 'stack-intel[locked]@latest'`, and the same with `-p 3.15` (40 characters), and with the release spellings earlier releases wrote, which stay until `init` runs again: `uvx -p 3.14 'stack-intel[locked]@<version>'` and the same with `-p 3.15`, for the versions `0.3.0`, `0.3.0rc6`, `0.10.0rc10`, `0.3.0.post1` and `10.10.10rc10` (46 characters with `-p`). For each the block also gives the unlocked fallback, such as `uvx -p 3.15 stack-intel@latest`. The block stays within 1,294 characters and 13 lines, the session card within 677, the subagent card within 564 and the instructions within 1,013; with the `@latest` launchers alone, within 1,288, 671, 558 and 1,001. A launcher much longer than these grows the texts; `doc-sync` writes them anyway and warns on standard error when one goes over its budget.
