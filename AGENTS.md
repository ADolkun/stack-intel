# stack-intel

Static analysis of a repository's FastAPI backend and TypeScript frontend, and a check of its docs and agent files against the code. [README.md](README.md) describes it; [docs/development.md](docs/development.md) lists the commands that check a change. Every line has to meet the strict rules, except what `pyproject.toml` leaves off, each with its reason, and the size limits, which hold on new lines; `uv run --locked python .standards/new_lines.py` checks it. A release, a change to what the docs check reports and a change to what the route scan answers follow the `release`, `change-a-check` and `change-the-route-scanner` skills in `.claude/skills/`; a change to `init` or to a hook also takes the new-user rehearsal in `release`.

A fault only a probe found (a reviewer or an agent trying odd input) that nobody has met gets an open issue with its reproduction, and no pull request until real use, a rehearsal or the corpus shows it; never close it for being rare. One that can lose or corrupt data, leak something or hang is fixed at once, and a fault a change itself brings in is fixed in that change.

When GitHub has no Mac for a run of `main` or of Dependabot, `.github/workflows/rerun-missing-mac.yml` starts the missing jobs again, up to ten attempts: leave that red commit to it, and cancel the CI run while it waits for a Mac to end the attempts. After the tenth, for a commit that is no longer the newest, or when that workflow itself failed, it needs `gh run rerun <run> --failed`.

<!-- stack-intel:begin agents -->

## Which tool answers what

- Which classes implement a Python Protocol, and the near misses: stack-intel `protocol_implementers`.
- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- Definitions, references and callers of a Python name in repository files: stack-intel `symbol_resolve`, `symbol_refs`. Rename impact, types of expressions, errors while editing, every other language and installed packages: LSP.
- LSP needs the Claude Code code-intelligence plugins for Python; confirm a no-references answer with `rg`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
