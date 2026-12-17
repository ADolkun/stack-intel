# stack-intel documentation

The reference for stack-intel. The [project README](../README.md) has the overview and the one command that sets a repository up.

- [Getting started](getting-started.md): setting a repository up with `init`, fixing the first findings, what `init` leaves to you, teammates and new releases.
- [Install](install.md): requirements, how the lines `init` writes run the tool, the MCP client entry, the automatic TypeScript install, environment variables, worktrees, and the other ways to run it (a requirements file, a uv project, mise).
- [Commands](commands.md): every command, `init` included, its options and exit codes, and running the TypeScript helper by hand.
- [Configuration](configuration.md): `.stack-intel/config.toml`, table by table, and partial configs.
- [Tools](tools.md): the MCP tools, their arguments and output, and the response contract with every error code, diagnostic kind and limitation kind.
- [Docs check](docs-check.md): what `doc-check` checks, how to fix a finding, the generated regions, and the agent instruction files.
- [Agents](agents.md): the routing block, agent cards and MCP instructions that tell an agent which tool answers which question, how to generate them, and the lefthook and CI recipes that run the checks.
- [Analysis notes](analysis.md): how the backend and frontend analyses work, the library capture, matching, JSX usage, symbols, freshness and the restart rule, and performance.
- [Verification](verification.md): `verify`, `summary`, `runtime-check`, and the tests and oracles.
- [Development](development.md): working on stack-intel itself, CI and releases.

Changes are listed in the [changelog](../CHANGELOG.md).
