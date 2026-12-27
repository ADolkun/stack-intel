"""Cases on doc references after a change: what goes stale, and what must not be said."""

from __future__ import annotations

import re

from accept_case import Env, case
from accept_lib import Repo, named

LOCATIONS = "backend/app_backend/api/routes/locations.py"
NOTES = "backend/app_backend/api/routes/notes.py"
ONBOARDING = "backend/app_backend/api/routes/onboarding.py"
PLAN = "docs/plans/2026-01-01-locations.md"
API = "docs/api-reference.md"
MODULES = "docs/backend-modules.md"
SKILL = ".claude/skills/crm-integration/SKILL.md"


def lines(rows: list[dict[str, object]], key: str, repo: Repo, path: str, holds: str) -> list[dict[str, object]]:
    line = repo.line(path, holds)
    return [r for r in rows if r[key] == path and r["line"] == line]


def plan_doc() -> dict[str, str]:
    return {PLAN: "# Locations plan\n\nRework `update_location` so that it takes a body.\n"}


def patch_to_put(env: Env) -> Repo:
    def make() -> Repo:
        repo = env.repo("app", plan_doc())
        repo.replace(LOCATIONS, "router.patch(", "router.put(")
        return repo

    return env.once("patch to put", make)


def moved(env: Env) -> Repo:
    """The script and the guard module moved, nothing else updated."""

    def make() -> Repo:
        repo = env.repo("app")
        repo.move("backend/scripts/sync_crm_users.py", "backend/scripts/crm/sync_users.py")
        core = "backend/app_backend/core"
        repo.move(f"{core}/policy_dependencies.py", f"{core}/policies.py")
        return repo

    return env.once("moved", make)


def impacts(env: Env, repo: Repo) -> list[dict[str, object]]:
    return env.once(f"impacts {repo.root}", repo.impacts)


def missed(env: Env, repo: Repo, path: str, holds: str) -> str | None:
    """None when doc-impact lists the line."""
    if lines(impacts(env, repo), "doc", repo, path, holds):
        return None
    return f"doc-impact lists {named(impacts(env, repo)) or 'nothing'}, not {path}:{repo.line(path, holds)}"


@case(
    "D1",
    "A stale route heading after PATCH to PUT is reported by neither doc-check nor doc-impact, behind one opaque call",
    "doc-check lists the heading",
    "rc12 (opaque cover)",
)
def stale_heading(env: Env) -> str | None:
    repo = patch_to_put(env)
    return None if repo.found(API, "PATCH /locations/") else "doc-check says nothing about the PATCH heading"


@case(
    "D2",
    "doc-check reports complete while route mentions are left unchecked",
    "complete is false and names the references not checked",
    "rc12",
)
def complete_flag(env: Env) -> str | None:
    reply = env.repo("app").cli("doc-check", "--json").json()
    return "complete is true with routes unchecked" if reply["complete"] else None


@case(
    "D3",
    "doc-impact says a signature changed when only the route decorator did",
    "no impact claims a signature change",
    "#445",
)
def wrong_cause(env: Env) -> str | None:
    repo = patch_to_put(env)
    wrong = [r for r in impacts(env, repo) if "signature" in str(r["cause"])]
    return f"says: {named(wrong)}" if wrong else None


@case(
    "D4",
    "A route renamed under an opaque router call is never reported by the docs check",
    "doc-check lists the old path once the rename is committed",
    "#370 (doc-impact only)",
)
def renamed_under_opaque(env: Env) -> str | None:
    repo = env.repo("app")
    repo.replace(ONBOARDING, '"/onboarding/status"', '"/onboarding/state"')
    repo.commit("rename the route")
    if repo.found(API, "GET /onboarding/status"):
        return None
    return "doc-check says nothing about the renamed path"


@case(
    "D5",
    "doc-impact misses the fenced `from … import` lines of a renamed module",
    "the import line is listed",
    "",
)
def fenced_import(env: Env) -> str | None:
    return missed(env, moved(env), MODULES, "from app_backend.core.policy_dependencies import")


@case("D6", "A Mermaid node label with a moved path is not read", "the label's line is listed", "#686 (open)")
def mermaid_label(env: Env) -> str | None:
    return missed(env, moved(env), MODULES, 'SC["scripts/sync_crm_users.py')


@case(
    "D7",
    "A path in the repository's own skill file is not checked after the file moves",
    "the skill's line is listed",
    "#686 (open)",
)
def skill_path(env: Env) -> str | None:
    return missed(env, moved(env), SKILL, "scripts/sync_crm_users.py")


@case(
    "D8",
    "A common word such as `router` is tied to the one module whose variable changed",
    "no skill line is listed for `router`",
    "#696",
)
def common_word(env: Env) -> str | None:
    repo = env.repo("app")
    repo.replace(
        "backend/app_backend/api/routes/analytics_vehicles.py", 'prefix="/analytics/', 'prefix="/admin/analytics/'
    )
    wrong = [r for r in repo.impacts() if str(r["doc"]).endswith("code-intel-reference/SKILL.md")]
    return f"lists {named(wrong)}" if wrong else None


@case(
    "D9",
    "The summary's doc and checked counts cannot be told from the scope or from --json",
    "the line counts the docs in scope, or says what else it counts, and --json holds the checked count",
    "#697",
)
def counts(env: Env) -> str | None:
    repo = env.repo("app")
    done = repo.cli("doc-check")
    said = done.err + done.out
    found = re.search(r"in (\d+) docs? \((\d+) references, (\d+) checked", said)
    if found is None:
        return f"no summary line: {said[:200]}"
    docs, checked = int(found[1]), int(found[3])
    scope = 1 + len(list((repo.root / "docs").glob("**/*.md")))
    reply = repo.cli("doc-check", "--json").json()
    wrong = []
    if docs != scope and "including" not in said:
        wrong.append(f"says {docs} docs where the scope has {scope}")
    if checked not in [v for v in reply.values() if isinstance(v, int)]:
        wrong.append(f"--json holds no count of the {checked} checked")
    return "; ".join(wrong) or None
