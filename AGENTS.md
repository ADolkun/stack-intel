# stack-intel

Static analysis of a repository's FastAPI backend and TypeScript frontend, and a check of its docs and agent files against the code. [README.md](README.md) describes it; [docs/development.md](docs/development.md) lists the commands that check a change. A release, and a change to what the docs check reports, follow the `release` and `change-a-check` skills in `.claude/skills/`.

<!-- stack-intel:begin agents -->

## Which tool answers what

- Whether docs and agent files still match the code: `stack-intel doc-check`.
- What a change touches in docs and agent files: `stack-intel doc-impact`.
- A known identifier or literal: `rg` with a path.

<!-- stack-intel:end agents -->
