"""Cases on the monorepo of protocols and registries, and on the repository of agent files."""

from __future__ import annotations

import json

from accept_case import Env, case
from accept_fixtures import EXTRACTOR
from accept_lib import Broken, Repo, mcp

BASE = "packages/extraction/src/extraction/base.py"
MACHINES = "packages/extraction/src/extraction/machines.py"
MEMBER_DOCS = ("packages/extraction/README.md", "docs/guides/extractor-kit.md")
RULES = "docs/house-rules.md"
SPINNING = "docs/guides/spinning.md"
# PostToolUse reports what the edited file itself broke, so the control of M3 is a name that file defines.
SPEED_LIMIT = {
    BASE: EXTRACTOR + "\n\ndef rim_speed_limit() -> int:\n    return 900\n",
    SPINNING: "# Spinning\n\nNever spin past what `rim_speed_limit()` allows.\n",
}


@case("A1", "Code in hidden folders is invisible to the symbol search", "refs shows the definition and who calls it")
def dot_directories(env: Env) -> str | None:
    said = env.repo("agents").cli("refs", "puff_command", "--callers").out
    if "No definition" in said or "session_wrap.py" not in said:
        return f"refs says: {said[:200]}"
    return None


def renamed_script(env: Env) -> Repo:
    repo = env.repo("agents")
    folder = ".agents/skills/frame-count"
    repo.move(f"{folder}/copy_logbook.sh", f"{folder}/snapshot_logbook.sh")
    return repo


@case(
    "A2",
    "Wording around a command excuses its dead path in an agent file",
    "after the rename, both instruction lines fail",
)
def agent_line(env: Env) -> str | None:
    repo = renamed_script(env)
    files = (".claude/agents/inspector.md", ".agents/skills/harvest-day/SKILL.md")
    silent = [path for path in files if not repo.found(path, "copy_logbook.sh")]
    return f"doc-check says nothing about {', '.join(silent)}" if silent else None


@case(
    "M1",
    "A registry key is given up on when a test passes its module around, or when a method builds it from a field",
    "the constant resolves and the built key is listed as a pattern",
)
def registry_keys(env: Env) -> str | None:
    said = env.repo("mono").cli("registry-lookup", "--registry", "hive-test", "--json").out
    reply = json.loads(said)
    if "brood_pattern" not in said or reply.get("unresolved"):
        return f"unresolved: {reply.get('unresolved')}"
    return None if "stores-{self.box}" in said else f"no pattern for the f-string key: {said[:200]}"


@case("M2", "Asking what mentions a file answers with its classes first", "mentions of the file lead the reply")
def file_first(env: Env) -> str | None:
    repo = env.repo("mono")
    said = mcp(repo, "doc_refs", {"file": BASE})
    mentions = [line.split() for line in said.splitlines() if line.startswith("  ") and ".md:" in line]
    if not any(BASE in words for words in mentions):
        raise Broken(f"doc_refs lists no mention of the file's path: {said[:200]}")
    return None if BASE in mentions[0] else f"first comes {' '.join(mentions[0])}"


def change_signatures(repo: Repo) -> None:
    """Signatures change in the Protocol and its implementers, which leaves every list of members true."""
    for path in (BASE, MACHINES):
        body = repo.read(path).replace("def spin_ready(self)", "def spin_ready(self, rpm: int)")
        repo.write({path: body.replace("def label(self) -> str:", "def label(self) -> str | None:")})


@case(
    "M3",
    "Hooks meant to speak only of broken references name true member lists after a signature change",
    "the hooks speak only of broken references, so neither says a word of those pages",
    alone=True,
)
def member_lists(env: Env) -> str | None:
    repo = env.repo("mono", SPEED_LIMIT)
    session = env.session(repo)
    change_signatures(repo)
    repo.replace(BASE, "def rim_speed_limit", "def basket_speed_limit")
    edits = [session.edited(BASE), session.edited(MACHINES)]
    session.stop()
    # Both hooks have to speak of the broken name, or their silence on the pages proved nothing.
    for hook, said in (("PostToolUse", edits[0]), ("Stop", session.raw)):
        if SPINNING not in said:
            raise Broken(f"{hook} does not speak of the broken name: {said[:200] or 'nothing'}")
    answers = [*edits, session.raw]
    named = [page for page in MEMBER_DOCS if any(page in said for said in answers)]
    return f"the hooks name {', '.join(named)}" if named else None


@case(
    "M4",
    "A changed signature makes Stop list pages that are still true",
    "the house rules stay out of what Stop says",
    alone=True,
)
def needless_mentions(env: Env) -> str | None:
    repo = env.repo("mono")
    session = env.session(repo)
    change_signatures(repo)
    repo.move("docs/guides/rinse-list.md", "docs/guides/wash-list.md")
    session.stop()
    said = session.raw
    # The same answer has to speak of the broken link, or leaving the rules out proved nothing.
    if "docs/guides/cleaning.md" not in said:
        raise Broken(f"the hook does not speak of the broken link: {said[:200] or 'nothing'}")
    return f"lists {RULES}: {said[:200]}" if RULES in said else None
