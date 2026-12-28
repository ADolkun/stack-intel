"""Cases on `init`, each on a fresh clone with no config, run as a person first runs it."""

from __future__ import annotations

import json
import re
import textwrap
import tomllib
from typing import Any

from accept_case import Env, case, clone_of, init, initialized
from accept_fixtures import text
from accept_lib import Broken, Repo, git, run

ROUTING = "## Which tool answers what"
OWN_HEADING = "Code navigation"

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

# A line that offers the browser's `fetch` as a client to configure, in prose or as TOML.
OFFERS_FETCH = re.compile(
    r'\bfetch in web/src/net/client\.ts(?!.*(?:not proposed|no calls of its own))|name = "fetch"|\b[Aa]dd\b.*\bfetch\b'
)


def config(repo: Repo) -> dict[str, Any]:
    return tomllib.loads(repo.read(".stack-intel/config.toml"))


def exports(repo: Repo) -> list[str]:
    return [str(c.get("export", c.get("name"))) for c in config(repo).get("frontend", {}).get("clients", [])]


def has_client(repo: Repo, name: str) -> str | None:
    return None if name in exports(repo) else f"clients: {exports(repo) or 'none'}"


def read_clients(repo: Repo, said: str) -> None:
    """A case that looks for what init does not say proves nothing where init never read the clients."""
    if "sendHive" not in said and "sendHive" not in exports(repo):
        raise Broken(f"init does not show that it read the clients: {said[said.find('clients') :][:200]}")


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
    repo, said = small(env)
    read_clients(repo, said)
    offers = [line.strip() for line in said.splitlines() if OFFERS_FETCH.search(line)]
    return f"says: {offers[0]}" if offers else None


def pasted_entries(said: str) -> str:
    """The entries with an empty ``base_path`` that ``init`` prints to paste, as they stand but for the indentation."""
    printed = re.findall(r"^ *\[\[frontend\.clients\]\]\n(?: *[a-z_]+ = .*\n)+", said, re.MULTILINE)
    return "".join(f"\n{textwrap.dedent(entry)}" for entry in printed if 'base_path = ""' in entry)


def pasted_block(said: str, export: str) -> str:
    """The block ``init`` prints to paste that lists ``export``, whole and as it stands but for the indentation."""
    blocks = re.findall(r"^(( +)\[\[frontend\..*\n(?:(?:\2.*)?\n)+)", said, re.MULTILINE)
    return "".join(f"\n{textwrap.dedent(block)}" for block, _pad in blocks if f'export = "{export}"' in block)


def client_calls(repo: Repo, entries: str, client: str) -> list[tuple[str, str | None]]:
    """Each call read as ``client``'s with ``entries`` pasted, as ``(method, how its route matches)``."""
    if entries:
        path = ".stack-intel/config.toml"
        repo.write({path: repo.read(path) + entries})
    done = run([str(repo.side.command), "dump", "routes", "--json"], repo.root, repo.side.env(None))
    # Exit 2: some call cannot be read.
    if done.code not in (0, 1, 2):
        raise Broken(f"dump routes exited {done.code}: {done.err[-600:]}")
    routes = done.json()
    matched = {(m["frontend"]["file"], m["frontend"]["line"]): m["confidence"] for m in routes["matches"]}
    return [
        (c["method"], matched.get((c["file"], c["line"]))) for c in routes["frontend_calls"] if c["client"] == client
    ]


@case(
    "I8",
    "In the bigger app, the helper that is not exported gets no client entry",
    "the config lists it, or init hands over an entry that makes its calls match",
)
def large_helper(env: Env) -> str | None:
    repo = clone_of(env, "app", PROVEN | {"web/app/FrameGrid.tsx": GRID, "AGENTS.md": OWN_ROUTING})
    said = init(repo)
    missing = has_client(repo, "readHive")
    entries = pasted_entries(said)
    if missing is None or not entries:
        return missing
    calls = client_calls(repo, entries, "readHive")
    lost = [method for method, confidence in calls if confidence != "exact"]
    if not calls or lost:
        return f"the pasted entry leaves {len(lost)} of {len(calls)} readHive calls without a route"
    return None


@case(
    "I9",
    "A helper handed `{endpoint: ...}` is left for a person to configure",
    "the config lists it, or init hands over an entry that reads its GET and does not read its POST as one",
)
def options_client(env: Env) -> str | None:
    repo = clone_of(env, "app", PROVEN | {"web/app/FrameGrid.tsx": GRID, "AGENTS.md": OWN_ROUTING})
    said = init(repo)
    missing = has_client(repo, "saveSheet")
    block = pasted_block(said, "saveSheet") if missing else ""
    if missing and not block:
        return missing
    calls = sorted(client_calls(repo, block, "saveSheet"))
    # The POST's method sits inside `send`, where an entry cannot point: unknown is right, GET is not.
    if calls in ([("GET", "exact"), ("POST", "exact")], [("GET", "exact"), ("UNKNOWN", "possible")]):
        return None
    return f"its calls read as {calls}"


@case("I10", "A component's own function called fetch is announced as a network request", "init does not mention it")
def local_fetch(env: Env) -> str | None:
    repo, said = proven(env)
    read_clients(repo, said)
    lines = (said + repo.read(".stack-intel/config.toml")).splitlines()
    mentions = [line.strip() for line in lines if "FrameGrid" in line]
    return f"says: {mentions[0]}" if mentions else None


@case(
    "I11",
    "init appends its tool guide to a file that already has one under another heading",
    "one guide, or a word about the other",
    "",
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
    "the block matches the one the new release writes from the same config",
)
def refreshed(env: Env) -> str | None:
    repo = clone_of(env, "small-unset", {})
    init(Repo(env.older(), repo.root))
    repo.commit("init under the older release")
    repo.replace(".stack-intel/config.toml", "[docs]", '[symbols]\nprimary_prefixes = ["server/"]\n\n[docs]')
    # A later run leaves the config alone, so the block to compare with is the one that config gives.
    fresh = clone_of(env, "small-unset", {".stack-intel/config.toml": repo.read(".stack-intel/config.toml")})
    said = init(repo)
    init(fresh)
    block = re.compile(rf"{ROUTING}\n.*?(?=\n## |\Z)", re.DOTALL)
    have = block.search(repo.read("AGENTS.md"))
    want = block.search(fresh.read("AGENTS.md"))
    if have and want and have[0].strip() == want[0].strip():
        return None
    return f"the routing block is not the new release's; init said: {said[:200]}"


@case(
    "I16",
    "Skipping the git hooks and CI on a later run says nothing about the copies already committed",
    "the run names the hook file and the workflow file that stay",
    "",
)
def skipped_pieces(env: Env) -> str | None:
    repo = clone_of(env, "small-unset", SMALL_EXTRA)
    init(repo)
    repo.commit("init")
    hooks = re.findall(r"^  - (\S+)$", repo.read("lefthook.yml"), re.MULTILINE)
    added = ("show", "--name-only", "--diff-filter=A", "--format=", "HEAD", "--", ".github/workflows")
    workflows = git(repo.root, *added).split()
    if not hooks or not workflows:
        raise Broken(f"the first init wrote hook files {hooks} and workflows {workflows}")
    said = init(repo, "--skip", "git-hooks,ci")
    unnamed = [path for path in (*hooks, *workflows) if path not in said]
    if not unnamed:
        return None
    left = said.partition("\nLeft as it is\n")[2].partition("\n\n")[0]
    return f"does not name {' or '.join(unnamed)}: {left or 'no section on what is left'}"
