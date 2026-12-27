"""Cases on findings that are no fault of the doc, and on fixes that would make a doc worse.

The noise is measured as the reports measured it: under the config of the repository, hand edits included.
"""

from __future__ import annotations

from typing import Any

from accept_case import Env, case
from accept_fixtures import mono_converted
from accept_lib import Broken, Repo, named

VENDORED = "docs/vendor/tallykit/sessions.md"
RECORD = "docs/plans/2025-09-17-bait-boxes.md"
MANUAL = "docs/from-word/hive-manual.md"
NOTES = "docs/meeting-notes.md"
LINKS = "docs/broken-links.md"
CONTROL = "docs/canary.md"
NO_PAGE = "[a page nobody wrote](no-such-canary.md)"
# One letter off a class the repository holds: a fix for names of other systems still has to report it.
NO_SYMBOL = "`DroneCombRegistr`"
NO_ROUTE = "`GET /stock/combs`"
# Findings every run has to make, so that a quiet line is a checked one and not a check that did not run.
CONTROLS = {"app": (NO_PAGE, NO_SYMBOL), "mono": (NO_PAGE, NO_SYMBOL, NO_ROUTE), "agents": (NO_PAGE, NO_SYMBOL)}


def app_noise() -> dict[str, str]:
    return {
        VENDORED: (
            "# Sessions\n\nTallyKit counts in a `CloudTallySheet`; offline it takes a `DiskTallySheet`, and both"
            " report to an `EventRelay`.\n"
        ),
        RECORD: (
            "# Bait boxes\n\nThe roster was to live in `service/honeyhouse/bait_roster.py`, as a"
            " `SwarmTrapRoster` that keepers sign.\n"
        ),
        LINKS: (
            "# Links\n\n- [label printing](../labels/print_run.py)\n"
            "- [the colour column](../service/migrations/0027_hive_colour.py)\n"
        ),
        "service/honeyhouse/tally.py": "class TallySheet:\n    pass\n",
        "service/migrations/0028_hive_colour.py": "def paint_lids():\n    return 'amber'\n",
    }


def failing(finding: dict[str, Any]) -> bool:
    """A finding can be listed without failing the check."""
    return finding.get("fails", True)


def fresh(env: Env, name: str) -> tuple[Repo, list[dict[str, Any]]]:
    planted: dict[str, dict[str, str]] = {"app": app_noise(), "mono": mono_converted(), "agents": {}}
    extra = planted[name] | {
        CONTROL: "\n\n".join(("# Canary", *CONTROLS[name])) + "\n",
        "canary/combs.py": "class DroneCombRegister:\n    pass\n",
    }

    def make() -> tuple[Repo, list[dict[str, Any]]]:
        repo = env.repo(name, extra)
        reply = repo.cli("doc-check", "--json").json()
        # The app's candle shop leaves routes unchecked by design; only where a route control is planted must none be.
        if NO_ROUTE in CONTROLS[name] and (unread := reply.get("routes_not_checked")):
            raise Broken(f"routes went unchecked in {name}: {unread}")
        findings = reply["findings"]
        for control in CONTROLS[name]:
            line = repo.line(CONTROL, control)
            if not any(f["file"] == CONTROL and f["line"] == line and failing(f) for f in findings):
                raise Broken(f"no failing finding for {control} in {CONTROL} of {name}")
        return repo, findings

    return env.once(f"findings {name}", make)


def on_line(env: Env, name: str, path: str, holds: str) -> list[dict[str, Any]]:
    repo, findings = fresh(env, name)
    line = repo.line(path, holds)
    return [f for f in findings if f["file"] == path and f["line"] == line]


def quiet(env: Env, name: str, path: str, holds: str) -> str | None:
    """None when no finding names the line."""
    wrong = on_line(env, name, path, holds)
    return f"fails: {named(wrong)}" if wrong else None


@case("N1", "Another product's manual, copied into the docs, fails on its own class names", "it passes", "#574")
def vendored(env: Env) -> str | None:
    return passes(env, "app", VENDORED, "CloudTallySheet")


@case("N2", "A dated plan fails for code it only planned", "a record of past work is held to its links alone")
def records(env: Env) -> str | None:
    return passes(env, "app", RECORD, "SwarmTrapRoster")


@case("N3", "Anchors a Word converter left behind count as broken", "no finding for a _Toc bookmark", "#573")
def bookmarks(env: Env) -> str | None:
    return quiet(env, "mono", MANUAL, "#_Toc55820341")


@case("N4", "A vendor's status codes are reported as symbols that do not exist", "their names pass", "#574")
def vendor_names(env: Env) -> str | None:
    return passes(env, "mono", "docs/scale-vendor.md", "TareNotEstablished")


@case("N5", "A route only the second app serves is called unmounted", "the mention passes")
def second_app_route(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "`POST /queries`")


@case("N6", "Two abbreviations with a slash between them are read as the root route", "prose is not read as a route")
def prose_slash(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "Stands marked WS / NE")


@case("N7", "A slash-separated table cell ending in WS is checked as a websocket route", "the cell passes", "#698")
def table_slash(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "CAP&WS")


@case(
    "N8",
    "A sentence saying an endpoint is not there yet fails for that endpoint being missing",
    "the sentence passes",
    "#698",
)
def says_not_there(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "there is no such endpoint yet")


@case(
    "N9",
    "A dropped proposal is reported as using the wrong method, and the fix would rewrite history",
    "the sentence passes",
    "#698",
)
def never_built(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "nobody ever built it")


@case("N10", "`POST`/`PATCH` before one path fails for whichever is not served", "the shorthand passes", "#698")
def shorthand(env: Env) -> str | None:
    return quiet(env, "mono", NOTES, "`POST`/`PATCH /stock/jars`")


@case("N11", "Keys that macOS defines for a launchd job are reported as missing code", "the keys pass", "#574")
def plist_keys(env: Env) -> str | None:
    return passes(env, "agents", ".claude/swarm-alerts/job-file.md", "ThrottleInterval")


@case("N12", "A flag file that is there only while alerts are muted counts as a dead path", "the path passes", "#719")
def runtime_marker(env: Env) -> str | None:
    return quiet(env, "agents", ".claude/swarm-alerts/README.md", "SNOOZE")


@case("N13", "Notes an agent remembered about another project are checked against this one", "the note passes", "#719")
def memory_note(env: Env) -> str | None:
    return passes(env, "agents", ".claude/memory/orchard-bot.md", "prune_schedule")


def passes(env: Env, name: str, path: str, holds: str) -> str | None:
    """None when no finding on the line fails the check."""
    wrong = [f for f in on_line(env, name, path, holds) if failing(f)]
    return f"fails: {named(wrong)}" if wrong else None


def fix_of(env: Env, holds: str) -> str | None:
    """The fix of the finding on the broken link's line; None when the link is not reported."""
    found = on_line(env, "app", LINKS, holds)
    return str(found[0]["fix"]) if found else None


@case(
    "N14",
    "The fix offers to restore a file that was never there",
    "the link is reported, with no offer to restore",
    "#715",
)
def restore_never_existed(env: Env) -> str | None:
    fix = fix_of(env, "../labels/print_run.py")
    if fix is None:
        return "the broken link is not reported"
    return f"fix: {fix}" if "restore" in fix else None


@case(
    "N15",
    "A mistyped migration number is answered with restoring it, though its neighbour is on disk",
    "the link is reported, and the fix points at the file that is there",
    "#715",
)
def next_number(env: Env) -> str | None:
    fix = fix_of(env, "0027_hive_colour.py")
    if fix is None:
        return "the broken link is not reported"
    return None if "0028_hive_colour" in fix else f"fix: {fix}"


@case("N16", "A name from someone else's library is answered with a guess at one of ours", "no `did you mean` for it")
def did_you_mean(env: Env) -> str | None:
    fixes = [str(f["fix"]) for f in on_line(env, "app", VENDORED, "CloudTallySheet")]
    wrong = [fix for fix in fixes if "did you mean" in fix]
    return f"fix: {wrong[0]}" if wrong else None
