"""Cases on doc references after a change: what goes stale, and what must not be said."""

from __future__ import annotations

import re

from accept_case import Env, case
from accept_lib import Repo, named

YARDS = "service/honeyhouse/web/yards.py"
ENROLMENT = "service/honeyhouse/web/enrolment.py"
YIELDS = "service/honeyhouse/web/yields.py"
PLAN = "docs/plans/2026-03-08-yard-fences.md"
API = "docs/hive-endpoints.md"
LAYOUT = "docs/service-layout.md"
SKILL = ".claude/skills/scale-backfill/SKILL.md"
HANDLERS = ".claude/skills/find-handlers/SKILL.md"
STALE_HEADING = "PATCH /yards/"
# The candle shop's two routes: the only mentions whose route an unread package may serve.
UNREAD_MENTIONS = 2


def lines(rows: list[dict[str, object]], key: str, repo: Repo, path: str, holds: str) -> list[dict[str, object]]:
    line = repo.line(path, holds)
    return [r for r in rows if r[key] == path and r["line"] == line]


def plan_doc() -> dict[str, str]:
    return {PLAN: "# Yard fences\n\nNext spring `redraw_boundary` should take a list of corners.\n"}


def patch_to_put(env: Env) -> Repo:
    def make() -> Repo:
        repo = env.repo("app", plan_doc())
        repo.replace(YARDS, "router.patch(", "router.put(")
        return repo

    return env.once("patch to put", make)


def moved(env: Env) -> Repo:
    """The script and the guard module moved, nothing else updated."""

    def make() -> Repo:
        repo = env.repo("app")
        repo.move("service/tools/pull_scales.py", "service/tools/scales/pull.py")
        access = "service/honeyhouse/access"
        repo.move(f"{access}/gatekeeping.py", f"{access}/roles.py")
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
    "Behind a mount it cannot read, a heading that still says PATCH for a PUT route passes the docs commands",
    "doc-check fails the heading",
)
def stale_heading(env: Env) -> str | None:
    repo = patch_to_put(env)
    return None if repo.found(API, STALE_HEADING) else "doc-check says nothing about the PATCH heading"


@case(
    "D2",
    "The report calls itself complete after skipping route references",
    "complete is false, and the reply says how many references went unchecked and why",
)
def complete_flag(env: Env) -> str | None:
    reply = env.repo("app").cli("doc-check", "--json").json()
    if reply["complete"]:
        return "complete is true with routes unchecked"
    left = reply.get("routes_not_checked") or {}
    if left.get("references") != UNREAD_MENTIONS or not left.get("reasons"):
        return f"complete is false, and the unchecked references read {left or 'nothing'}"
    return None


@case(
    "D3",
    "Editing only a route decorator is announced as a change of signature",
    "the stale heading is listed, and nothing is said of a signature",
)
def wrong_cause(env: Env) -> str | None:
    repo = patch_to_put(env)
    wrong = [r for r in impacts(env, repo) if "signature" in str(r["cause"])]
    return f"says: {named(wrong)}" if wrong else missed(env, repo, API, STALE_HEADING)


# Nothing is committed: doc-check leaves a path an unread mount may serve unchecked, which its docs say.
@case(
    "D4",
    "Behind a mount it cannot read, renaming a route leaves the docs with the old path unreported",
    "before any commit, Stop and doc-impact both name the line with the old path",
    alone=True,
)
def renamed_under_opaque(env: Env) -> str | None:
    repo = env.repo("app")
    session = env.session(repo)
    repo.replace(ENROLMENT, '"/enrol/progress"', '"/enrol/standing"')
    old = "GET /enrol/progress"
    silent = []
    if f"{API}:{repo.line(API, old)}:" not in session.stop():
        silent.append("Stop")
    if not lines(repo.impacts(), "doc", repo, API, old):
        silent.append("doc-impact")
    return f"nothing from {' or '.join(silent)} about the line with the old path" if silent else None


@case(
    "D5",
    "After a module rename, the `import` line inside a Python code block is passed over",
    "doc-impact lists that line",
    "#718",
)
def fenced_import(env: Env) -> str | None:
    return missed(env, moved(env), LAYOUT, "from honeyhouse.access.gatekeeping import")


@case("D6", "A moved file stays unnoticed where a diagram writes its path in a box", "the line is listed", "#701")
def mermaid_label(env: Env) -> str | None:
    return missed(env, moved(env), LAYOUT, 'PS["tools/pull_scales.py')


@case("D7", "A skill keeps pointing at a script that has moved, and nothing says so", "the skill is listed", "#690")
def skill_path(env: Env) -> str | None:
    return missed(env, moved(env), SKILL, "tools/pull_scales.py")


@case(
    "D8",
    "An everyday word in a skill is taken for the one variable of that name that happened to change",
    "the skill is left alone, and the stale heading is still listed",
    "#696",
)
def common_word(env: Env) -> str | None:
    repo = env.repo("app")
    repo.replace(YIELDS, 'prefix="/harvest/', 'prefix="/seasons/')
    rows = repo.impacts()
    if not lines(rows, "doc", repo, API, "GET /harvest/nectar/flow/digest"):
        return f"doc-impact does not list the moved route's line: {named(rows) or 'nothing'}"
    wrong = [r for r in rows if r["doc"] == HANDLERS]
    return f"lists {named(wrong)}" if wrong else None


def holds_count(value: object, count: int, keys: str = "") -> bool:
    """Whether ``count`` sits anywhere in the reply under keys that say it counts what was checked."""
    if isinstance(value, dict):
        return any(holds_count(inner, count, f"{keys}.{name}") for name, inner in value.items())
    if isinstance(value, list):
        return any(holds_count(inner, count, keys) for inner in value)
    means_checked = "checked" in keys and "not_checked" not in keys and "unchecked" not in keys
    return means_checked and value == count


@case(
    "D9",
    "The counts on the summary line match neither the scope nor anything in the JSON",
    "docs counted are those in scope or the line says what else, and the JSON carries the checked total",
    "#697",
)
def counts(env: Env) -> str | None:
    repo = env.repo("app")
    done = repo.cli("doc-check")
    said = done.err + done.out
    found = re.search(r"in (\d+) docs?(?: and \d+ agent files?)? \((\d+) references, (\d+) checked", said)
    if found is None:
        return f"no summary line: {said[:200]}"
    docs, checked = int(found[1]), int(found[3])
    scope = 1 + len(list((repo.root / "docs").glob("**/*.md")))
    reply = repo.cli("doc-check", "--json").json()
    wrong = []
    if docs != scope and "including" not in said:
        wrong.append(f"says {docs} docs where the scope has {scope}")
    if not holds_count(reply, checked):
        wrong.append(f"--json holds no count of the {checked} checked")
    return "; ".join(wrong) or None
