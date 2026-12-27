"""Cases on the monorepo of protocols and registries, and on the repository of agent files."""

from __future__ import annotations

import json

from accept_case import Env, case
from accept_lib import Broken, Repo, mcp

BASE = "packages/core/src/connector/base.py"
BUILTIN = "packages/core/src/connector/builtin.py"


@case("A1", "Python under dot directories is not indexed", "refs finds the definition and its caller", "rc12")
def dot_directories(env: Env) -> str | None:
    said = env.repo("agents").cli("refs", "module_cmd", "--callers").out
    if "No definition" in said or "precompact_notes.py" not in said:
        return f"refs says: {said[:200]}"
    return None


def renamed_script(env: Env) -> Repo:
    repo = env.repo("agents")
    folder = ".agents/skills/pr-fix"
    repo.move(f"{folder}/scratch_worktree.sh", f"{folder}/worktree.sh")
    return repo


@case(
    "A2",
    "A sentence heuristic skips a broken path an agent is told to run",
    "doc-check names the agent's line after the rename",
    "rc12",
)
def agent_line(env: Env) -> str | None:
    repo = renamed_script(env)
    lines = (".claude/agents/reviewer.md", ".agents/skills/ticket/SKILL.md")
    silent = [path for path in lines if not repo.found(path, "scratch_worktree.sh")]
    return f"doc-check says nothing about {', '.join(silent)}" if silent else None


@case("M1", "A registry id held in a constant of its module is unresolved", "it resolves to the literal", "rc12")
def registry_constant(env: Env) -> str | None:
    said = env.repo("mono").cli("registry-lookup", "--registry", "audit", "--json").out
    reply = json.loads(said)
    if "fastener_completeness" not in said or reply.get("unresolved"):
        return f"unresolved: {reply.get('unresolved')}"
    return None


@case("M2", "doc_refs on a file buries its own mentions under every symbol's", "the file's mentions come first", "#465")
def file_first(env: Env) -> str | None:
    repo = env.repo("mono")
    said = mcp(repo, "doc_refs", {"file": BASE})
    mentions = [line.split() for line in said.splitlines() if line.startswith("  ") and ".md:" in line]
    if not any(BASE in words for words in mentions):
        raise Broken(f"doc_refs lists no mention of the file's path: {said[:200]}")
    return None if BASE in mentions[0] else f"first comes {' '.join(mentions[0])}"


def changed_members(env: Env) -> tuple[Repo, str, str]:
    """Two members of the Protocol change their signatures, in it and its implementers, the docs left as they
    were: what the model is told at Stop, and everything Stop says, the user's part included.
    """

    def make() -> tuple[Repo, str, str]:
        repo = env.repo("mono")
        session = env.session(repo)
        for path in (BASE, BUILTIN):
            body = repo.read(path).replace("def healthcheck(self)", "def healthcheck(self, timeout: float)")
            repo.write({path: body.replace("def name(self) -> str:", "def name(self) -> str | None:")})
        told = session.stop()
        return repo, told, session.raw

    return env.once("changed members", make)


@case(
    "M3",
    "Stop does not tell the model of the docs that describe a Protocol's changed members",
    "the README and the guide that list them are named to the model",
    "#614",
)
def member_lists(env: Env) -> str | None:
    said = changed_members(env)[1]
    missing = [p for p in ("packages/core/README.md", "docs/guides/core-sdk.md") if p not in said]
    return f"not named: {', '.join(missing)}; said: {said[:200] or 'nothing'}" if missing else None


@case("M4", "Stop lists mentions that need no change", "the rules doc is listed to nobody", "#614")
def needless_mentions(env: Env) -> str | None:
    said = changed_members(env)[2]
    return f"lists docs/rules.md: {said[:200]}" if "docs/rules.md" in said else None
