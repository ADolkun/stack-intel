# Agents

An agent uses the tools its context names. A tool that is only installed is rarely called, so stack-intel generates the few lines that map a question to a tool: a block for `AGENTS.md`, two cards, and the MCP server instructions. All four come from one registry of questions and tools (`src/stack_intel/agent_card.py`), so they agree, and `doc-sync` keeps the files in step with the code.

stack-intel answers what grep and the language server (LSP) cannot: which Python route a frontend call hits, which guards a route has, which routes a dependency guards, and whether docs and agent files still match the code. Navigation stays with LSP where LSP is better, and the texts say so.

## What is generated

| Text | Where | Read by | Budget |
| --- | --- | --- | --- |
| [Routing block](#the-routing-block) | the `agents` region of `AGENTS.md` | every session of an agent that reads `AGENTS.md` | 12 lines (blank lines not counted), 1,200 characters |
| [Session card](#the-agent-cards) | `.stack-intel/agent-card.md` | a repository without the block, through a session hook | 700 characters |
| [Subagent card](#the-agent-cards) | `.stack-intel/agent-card-subagent.json` | subagents that start without `AGENTS.md`, through a `SubagentStart` hook | 500 characters |
| [MCP instructions](#mcp-server-instructions) | the server's `instructions` | an MCP client | 1,500 characters, the tool map in the first 512 |

A row is rendered only when the config can serve it: a docs-only repository gets no route lines, and a repository without `[frontend]` no TypeScript.

## The routing block

Put two marker lines in `AGENTS.md` where the block belongs, then run `stack-intel doc-sync`:

```markdown
<!-- stack-intel:begin agents -->
<!-- stack-intel:end agents -->
```

For a repository with `[backend]`, `[frontend]` and `[docs]` the block is:

```markdown
<!-- stack-intel:begin agents -->

## Which tool answers what

- Which backend handler a frontend call hits, and orphaned routes: stack-intel `route_match`, `route_unmatched`.
- Which guards a route has, and which routes a dependency guards: stack-intel `di_deps`, `di_reverse`.
- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- Definitions of a Python or TypeScript name in repository files: stack-intel `symbol_resolve`. References, callers, rename impact, types of expressions, errors while editing, every other language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python and TypeScript; confirm a no-references answer with `rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
```

The block has a blank line around its heading and its list, the shape Prettier and markdownlint leave alone. `doc-check` ignores blank lines and trailing whitespace when it compares a region, so a formatter that spaces the block out or trims it never makes it `stale`.

Claude Code reads `AGENTS.md` by itself only when there is no `CLAUDE.md`. With one, import it, so the block reaches every session:

```markdown
@AGENTS.md
```

The block is checked like any [generated region](docs-check.md#generated-regions): a hand edit inside it makes `doc-check` fail with `stale`, and `doc-sync` restores it. A symlinked `CLAUDE.md` that points to `AGENTS.md` works too.

## The agent cards

`doc-sync` writes both cards under `.stack-intel/`, from the same rows, shorter:

- `agent-card.md`: the session card, Markdown. A repository that has no block can print it at session start.
- `agent-card-subagent.json`: the subagent card, already the JSON a `SubagentStart` hook prints (`hookSpecificOutput` with `additionalContext`), so the hook is a `cat` of the file. A hook that prints it tells a subagent the tools without relying on `CLAUDE.md` or `AGENTS.md` reaching it.

Commit them. `doc-check` compares each with what `doc-sync` would write and fails with `stale` when they differ.

## MCP server instructions

`stack-intel mcp` sends instructions built for the repository's config. The first 512 characters map each question to a tool by its exact name, because Codex documents that the first 512 characters of server instructions matter, and a client that defers its tools leans on the start of the instructions to decide what to search for; a tool the agent never saw named is not used. The rest says what stays with LSP and warns that an orphan marked `confirmed` is evidence, not proof: check a candidate with `rg` for strings and non-call references. Each tool's description opens with the question it answers.

## Navigation

References, callers, rename impact, the type at a position and errors while editing are LSP's, for every language; so is everything in a language other than Python and TypeScript, and so is a definition inside an installed package. stack-intel answers definitions of a name in repository files (`symbol_resolve`). The texts do not route rename edits: Claude Code's LSP tool has none, so an agent renames by editing and checks the old name with `rg`. Which provider answers which question is one table in the registry (`PROVIDES`): moving a question changes the generated lines and nothing else. The block tells the agent to install the Claude Code code-intelligence plugins for the languages the config has, and to confirm a no-references answer with `rg`.

## Keeping it current

```sh
stack-intel doc-sync            # write the card files and every region
stack-intel doc-sync --check    # fail when something would change
stack-intel doc-check           # also reports a stale region or card as `stale`
```

Run `doc-sync` after upgrading stack-intel: a new version can change the text, and the check then says `stale` with that fix. The output is deterministic, so a second run changes nothing. See [`doc-sync`](commands.md#doc-sync) for what it writes and refuses.

`[agents] launcher` sets the command prefix the texts show for the CLI (default `stack-intel`); see [Configuration](configuration.md#agents).

## Sizes

The budgets above are tested in characters for every config shape (docs only, backend only, frontend only, both), for the launchers `stack-intel` and `uv run stack-intel`, and for each state of the provider table: navigation as it is today, references, callers and rename impact moved to stack-intel for Python, and moved for both languages. In every state the subagent card stays within 500 characters and every tool name stays within the first 512 characters of the instructions. The subagent card is the tightest: it lists only what stack-intel answers and sends everything else to LSP and `rg` in one line. A launcher much longer than `uv run stack-intel` grows the texts; `doc-sync` writes them anyway and warns on standard error when one goes over its budget.
