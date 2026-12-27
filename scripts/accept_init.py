"""Cases on `init`, each on a fresh clone with no config, run as a person first runs it."""

from __future__ import annotations

import json
import re
import tomllib
from typing import Any

from accept_case import Env, case, clone_of, init, initialized
from accept_fixtures import text
from accept_lib import Repo, git

ROUTING = "## Which tool answers what"

# The image installs from an ARG's index, so init cannot read what it installs.
DOCKERFILE = text("""
    FROM python:3.14 AS build
    WORKDIR /app
    ARG UV_INDEX_URL
    COPY pyproject.toml uv.lock ./
    RUN uv sync --locked --no-dev
    COPY . .
    RUN uv sync --locked --no-dev

    FROM python:3.14
    WORKDIR /srv
    COPY --from=build /app/.venv /app/.venv
    COPY --from=build /app /srv
    ENV PATH=/app/.venv/bin:$PATH
    CMD ["/app/.venv/bin/uvicorn", "app_backend.main:app", "--host", "0.0.0.0"]
""")

PROVEN = {"Makefile": "dev:\n\tcd backend && uv run uvicorn app_backend.main:app --reload\n"}

TABLE = text("""
    "use client";

    import { useCallback, useEffect } from "react";

    export function BindingListTable({ load }: { load: () => Promise<void> }) {
      const fetch = useCallback(() => load(), [load]);
      useEffect(() => {
        void fetch();
      }, [fetch]);
      return null;
    }
""")

OWN_ROUTING = text("""
    # Agents

    ## Code intelligence

    Use the `code-intel` MCP server: `route_match` for a route and its callers, `doc_refs` for the docs that name a file.
""")


def config(repo: Repo) -> dict[str, Any]:
    return tomllib.loads(repo.read(".stack-intel/config.toml"))


def exports(repo: Repo) -> list[str]:
    return [str(c.get("export", c.get("name"))) for c in config(repo).get("frontend", {}).get("clients", [])]


def image(env: Env) -> tuple[Repo, str]:
    return initialized(env, "app", {"backend/Dockerfile": DOCKERFILE})


def proven(env: Env) -> tuple[Repo, str]:
    extra = PROVEN | {"frontend/app/BindingListTable.tsx": TABLE, "AGENTS.md": OWN_ROUTING}
    return initialized(env, "app", extra)


def small(env: Env) -> tuple[Repo, str]:
    extra = {".github/workflows/ci.yml": "on: push\njobs: {}\n"}
    return initialized(env, "small-unset", extra)


@case("I1", "No backend proven where only an image runs the one FastAPI app", "[backend] is written", "#541 round")
def image_backend(env: Env) -> str | None:
    repo, said = image(env)
    if "backend" in config(repo):
        return None
    return f"left out: {said[said.find('backend') :][:200]}"


@case("I2", "The refusal does not say which instruction of the image it cannot read", "it names that line", "")
def image_line(env: Env) -> str | None:
    repo, said = image(env)
    if "backend" in config(repo):
        return None
    run_line = next(n for n, line in enumerate(DOCKERFILE.splitlines(), 1) if line.startswith("CMD "))
    named = {int(n) for n in re.findall(r"Dockerfile:(\d+)", said)}
    return None if named - {run_line} else f"names only the run command's line {sorted(named)}"


@case("I3", "No backend proven where a demo creates a second app", "the app the README starts is proposed", "")
def second_app(env: Env) -> str | None:
    repo, said = initialized(env, "mono")
    if config(repo).get("backend", {}).get("app") == "api.main:app":
        return None
    return f"left out: {said[said.find('backend') :][:200]}"


@case("I4", "No registries are proposed for Protocols keyed by a string", "[[registries]] is proposed or written", "")
def registries(env: Env) -> str | None:
    repo, said = initialized(env, "mono")
    if config(repo).get("registries") or "[[registries]]" in said:
        return None
    return "init says nothing of registries"


@case("I5", "No client written for a wrapper that passes its parameter on", "apiFetch is a client", "")
def wrapper_clients(env: Env) -> str | None:
    repo, _said = small(env)
    return None if "apiFetch" in exports(repo) else f"clients: {exports(repo) or 'none'}"


@case("I6", "The helper most calls use is not proposed", "apiJson is a client", "")
def used_helper(env: Env) -> str | None:
    repo, _ = small(env)
    return None if "apiJson" in exports(repo) else f"clients: {exports(repo) or 'none'}"


@case("I7", "init says to add the wrapper's own inner fetch", "it does not", "")
def inner_fetch(env: Env) -> str | None:
    said = small(env)[1]
    return "says: Found fetch ... add it too" if "add it too" in said else None


@case("I8", "The large app's unexported helper is not written as a client", "apiJson is a client", "")
def large_helper(env: Env) -> str | None:
    repo, _ = proven(env)
    return None if "apiJson" in exports(repo) else f"clients: {exports(repo) or 'none'}"


@case("I9", "A download helper that takes its URL in an object needs a client written by hand", "an options client", "")
def options_client(env: Env) -> str | None:
    repo, _ = proven(env)
    return None if "downloadExport" in exports(repo) else f"clients: {exports(repo) or 'none'}"


@case("I10", "A local function named fetch is reported as a client's request", "it is not named", "")
def local_fetch(env: Env) -> str | None:
    said = proven(env)[1]
    found = re.search(r"Found fetch in [^\n]*BindingListTable[^\n]*", said)
    return f"says: {found[0]}" if found else None


@case("I11", "A routing section is added beside the repository's own", "init keeps one, or says so", "#687 (open)")
def second_section(env: Env) -> str | None:
    repo, _said = proven(env)
    return f"added {ROUTING!r} beside '## Code intelligence'" if ROUTING in repo.read("AGENTS.md") else None


@case("I12", "A docs-only scope leaves skills, rules and READMEs unchecked", "doc-check reports the broken link", "")
def agent_scope(env: Env) -> str | None:
    repo, _said = initialized(env, "agents", {".claude/pr-watch/README.md": "# Watch\n\n[gone](nowhere.md)\n"})
    if any(f["file"] == ".claude/pr-watch/README.md" for f in repo.findings()):
        return None
    return "a broken link in .claude/pr-watch/README.md is not checked"


@case("I13", "The .mcp.json entry is too long to review", "a short entry", "#448")
def short_entry(env: Env) -> str | None:
    repo, _ = small(env)
    length = len(json.dumps(json.loads(repo.read(".mcp.json"))["mcpServers"]["stack-intel"]))
    return f"{length} characters" if length > 300 else None


@case("I14", "A `mcp*.*` ignore rule hides .stack-intel/mcp.sh", "it is committed, or the command said", "#683 (open)")
def ignored_script(env: Env) -> str | None:
    repo, said = initialized(env, "small-unset", {".gitignore": "mcp*.*\n"})
    git(repo.root, "add", "-A")
    if git(repo.root, "ls-files", ".stack-intel/mcp.sh").strip() or "git add -f" in said:
        return None
    return "mcp.sh stays untracked and no command is given"


@case(
    "I15",
    "A second run leaves the old routing block and does not say why (never reproduced)",
    "the block is the new release's",
    "",
)
def refreshed(env: Env) -> str | None:
    repo = clone_of(env, "small-unset", {})
    old = Repo(env.older(), repo.root)
    init(old)
    old.commit("init under the older release")
    repo.replace(".stack-intel/config.toml", "[docs]", '[symbols]\nprimary_prefixes = ["backend/"]\n\n[docs]')
    said = init(repo)
    fresh, _ = small(env)
    block = re.compile(rf"{ROUTING}\n.*?(?=\n## |\Z)", re.DOTALL)
    have = block.search(repo.read("AGENTS.md"))
    want = block.search(fresh.read("AGENTS.md"))
    if have and want and have[0].strip() == want[0].strip():
        return None
    return "routing block is not the new release's and init does not say why" if "AGENTS.md" not in said else None


@case("I16", "--skip git-hooks,ci leaves the earlier hooks and CI job without a word", "it says they stay", "")
def skipped_pieces(env: Env) -> str | None:
    repo, _ = small(env)
    target = repo.root.parent / "skip"
    git(repo.root.parent, "clone", "--quiet", str(repo.root), str(target))
    again = Repo(env.side, target)
    said = init(again, "--skip", "git-hooks,ci")
    if "lefthook" in said or "stack-intel.yml" in said:
        return None
    return "says nothing of the earlier CI job or git hooks"
