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
OWN_HEADING = "Finding your way around"

# Both installs read their index from a build argument, so init cannot read what they install.
DOCKERFILE = text("""
    FROM python:3.14-slim AS builder
    ARG UV_INDEX_URL
    WORKDIR /opt/honey
    COPY uv.lock pyproject.toml ./
    RUN uv sync --no-dev --locked
    COPY . ./
    RUN uv sync --no-dev --locked

    FROM python:3.14-slim
    COPY --from=builder /opt/honey/.venv /opt/honey/.venv
    COPY --from=builder /opt/honey /srv/honey
    WORKDIR /srv/honey
    ENV PATH="/opt/honey/.venv/bin:${PATH}"
    EXPOSE 8812
    CMD ["uvicorn", "honeyhouse.main:app", "--port", "8812"]
""")

PROVEN = {"Makefile": "serve:\n\tcd service && uv run uvicorn honeyhouse.main:app --port 8812 --reload\n"}

# A function of the component's own that only shares the name of the browser's.
GRID = text("""
    "use client";

    import { useEffect, useMemo, useState } from "react";

    export function FrameGrid({ count }: { count: number }) {
      const [cells, setCells] = useState<number[]>([]);
      const fetch = useMemo(() => () => setCells(Array.from({ length: count }, (_, cell) => cell)), [count]);
      useEffect(() => {
        fetch();
      }, [fetch]);
      return <ol>{cells.length}</ol>;
    }
""")

OWN_ROUTING = text(f"""
    # Notes for agents

    ## {OWN_HEADING}

    Before grepping, ask `route_match` who calls an endpoint and `doc_refs` which pages talk about a module.
""")

SMALL_EXTRA = {".github/workflows/checks.yml": "on: pull_request\njobs: {}\n"}


def config(repo: Repo) -> dict[str, Any]:
    return tomllib.loads(repo.read(".stack-intel/config.toml"))


def exports(repo: Repo) -> list[str]:
    return [str(c.get("export", c.get("name"))) for c in config(repo).get("frontend", {}).get("clients", [])]


def has_client(repo: Repo, name: str) -> str | None:
    return None if name in exports(repo) else f"clients: {exports(repo) or 'none'}"


def image(env: Env) -> tuple[Repo, str]:
    return initialized(env, "app", {"service/Dockerfile": DOCKERFILE})


def proven(env: Env) -> tuple[Repo, str]:
    extra = PROVEN | {"web/app/FrameGrid.tsx": GRID, "AGENTS.md": OWN_ROUTING}
    return initialized(env, "app", extra)


def small(env: Env) -> tuple[Repo, str]:
    return initialized(env, "small-unset", SMALL_EXTRA)


@case(
    "I1",
    "An image installing from a build argument makes init drop the only app",
    "the config gets its [backend] table",
    "#347",
)
def image_backend(env: Env) -> str | None:
    repo, said = image(env)
    if "backend" in config(repo):
        return None
    return f"left out: {said[said.find('backend') :][:200]}"


@case(
    "I2",
    "init's reason for dropping the app points at the start command, not at what it could not read",
    "the reason cites the line at fault",
)
def image_line(env: Env) -> str | None:
    repo, said = image(env)
    if "backend" in config(repo):
        return None
    command = next(n for n, line in enumerate(DOCKERFILE.splitlines(), 1) if line.startswith("CMD "))
    cited = {int(n) for n in re.findall(r"Dockerfile:(\d+)", said)}
    return None if cited - {command} else f"names only the run command's line {sorted(cited)}"


@case(
    "I3",
    "A helper script with an app of its own stops init choosing the one the README runs",
    "[backend] names the README's app",
)
def second_app(env: Env) -> str | None:
    repo, said = initialized(env, "mono")
    if config(repo).get("backend", {}).get("app") == "kiosk.main:app":
        return None
    return f"left out: {said[said.find('backend') :][:200]}"


@case("I4", "Protocols told apart by a name string get no registry entry from init", "[[registries]] is offered")
def registries(env: Env) -> str | None:
    repo, said = initialized(env, "mono")
    if config(repo).get("registries") or "[[registries]]" in said:
        return None
    return "init says nothing of registries"


@case("I5", "A function that hands its argument to fetch is not made a client", "the config lists sendHive")
def wrapper_clients(env: Env) -> str | None:
    return has_client(small(env)[0], "sendHive")


@case("I6", "The function nearly every screen calls is not made a client", "the config lists readHive")
def used_helper(env: Env) -> str | None:
    return has_client(small(env)[0], "readHive")


@case("I7", "init asks for a client entry for the send inside the wrapper itself", "it makes no such request")
def inner_fetch(env: Env) -> str | None:
    said = small(env)[1]
    return "says: Found fetch ... add it too" if "add it too" in said else None


@case("I8", "In the bigger app, the helper that is not exported gets no client entry", "the config lists it")
def large_helper(env: Env) -> str | None:
    return has_client(proven(env)[0], "readHive")


@case("I9", "A helper handed `{endpoint: ...}` is left for a person to configure", "init writes an options client")
def options_client(env: Env) -> str | None:
    return has_client(proven(env)[0], "saveSheet")


@case("I10", "A component's own function called fetch is announced as a network request", "init does not mention it")
def local_fetch(env: Env) -> str | None:
    said = proven(env)[1]
    found = re.search(r"Found fetch in [^\n]*FrameGrid[^\n]*", said)
    return f"says: {found[0]}" if found else None


@case(
    "I11",
    "init appends its tool guide to a file that already has one under another heading",
    "one guide, or a word about the other",
    "#685",
)
def second_section(env: Env) -> str | None:
    repo, said = proven(env)
    if ROUTING not in repo.read("AGENTS.md") or OWN_HEADING in said:
        return None
    return f"added {ROUTING!r} beside '## {OWN_HEADING}' and says nothing of it"


@case("I12", "With docs alone in scope, a broken link in an agent folder's README goes unseen", "doc-check fails it")
def agent_scope(env: Env) -> str | None:
    readme = ".claude/swarm-alerts/README.md"
    repo, _said = initialized(env, "agents", {readme: "# Swarm alerts\n\n[the old flight map](lost-map.md)\n"})
    if any(f["file"] == readme for f in repo.findings()):
        return None
    return f"a broken link in {readme} is not checked"


@case("I13", "The server entry written to .mcp.json cannot be read at a glance", "it fits in 300 characters")
def short_entry(env: Env) -> str | None:
    repo, _ = small(env)
    length = len(json.dumps(json.loads(repo.read(".mcp.json"))["mcpServers"]["stack-intel"]))
    return f"{length} characters" if length > 300 else None


@case(
    "I14",
    "An ignore rule for MCP settings swallows the start script without a word",
    "git tracks the script, or init gives the command",
    "#682",
)
def ignored_script(env: Env) -> str | None:
    repo, said = initialized(env, "small-unset", {".gitignore": "mcp.*\n"})
    git(repo.root, "add", "-A")
    if git(repo.root, "ls-files", ".stack-intel/mcp.sh").strip() or "git add -f" in said:
        return None
    return "mcp.sh stays untracked and no command is given"


@case(
    "I15",
    "Running init again keeps the previous release's routing block (never seen reproduced)",
    "the block matches a fresh init of the new release",
)
def refreshed(env: Env) -> str | None:
    repo = clone_of(env, "small-unset", {})
    init(Repo(env.older(), repo.root))
    repo.commit("init under the older release")
    repo.replace(".stack-intel/config.toml", "[docs]", '[symbols]\nprimary_prefixes = ["server/"]\n\n[docs]')
    said = init(repo)
    fresh, _ = small(env)
    block = re.compile(rf"{ROUTING}\n.*?(?=\n## |\Z)", re.DOTALL)
    have = block.search(repo.read("AGENTS.md"))
    want = block.search(fresh.read("AGENTS.md"))
    if have and want and have[0].strip() == want[0].strip():
        return None
    return f"the routing block is not the new release's; init said: {said[:200]}"


@case(
    "I16",
    "Skipping the git hooks and CI on a later run says nothing about the copies already committed",
    "both are named as left in place",
)
def skipped_pieces(env: Env) -> str | None:
    repo = clone_of(env, "small-unset", SMALL_EXTRA)
    init(repo)
    repo.commit("init")
    said = init(repo, "--skip", "git-hooks,ci")
    left = said.partition("\nLeft as it is\n")[2].partition("\n\n")[0]
    if all(n in left for n in ("git hooks", "CI workflow")) or all(n in said for n in ("lefthook", "stack-intel.yml")):
        return None
    return f"does not say both the earlier CI job and git hooks stay: {left or 'no such section'}"
