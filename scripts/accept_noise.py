"""Cases on findings that are no fault of the doc, and on fixes that would make a doc worse.

The noise is measured as the reports measured it: under the config of the repository, hand edits included.
"""

from __future__ import annotations

from typing import Any

from accept_case import Env, case
from accept_fixtures import mono_converted
from accept_lib import Broken, Repo, named

VENDORED = "docs/vendor-sdk/checkpointing.md"
RECORD = "docs/plans/2025-12-01-old.md"
SPEC = "docs/extracted-text/spec.md"
REVIEWS = "docs/reviews.md"
WRONG_FIXES = "docs/fixes.md"
# A finding every run has to make, so that a quiet line is a checked one and not a check that did not run.
CONTROL = "docs/control.md"


def app_noise() -> dict[str, str]:
    return {
        VENDORED: "# Checkpointing\n\nUse `RedisCheckpointStore` or `FileSystemStore` with a `FeedStream`.\n",
        RECORD: "# Old plan\n\nAdd `LegacyImportJob` in `backend/app_backend/legacy_import.py`.\n",
        WRONG_FIXES: (
            "# Fixes\n\n[the example](../sample/never.py)\n\n"
            "[the migration](../backend/alembic/versions/0113_add_widget.py)\n\n"
        ),
        "backend/app_backend/core/checkpoints.py": "class CheckpointStore:\n    pass\n",
        "backend/alembic/versions/0114_add_widget.py": "def upgrade():\n    return None\n",
    }


def fresh(env: Env, name: str) -> tuple[Repo, list[dict[str, Any]]]:
    planted: dict[str, dict[str, str]] = {"app": app_noise(), "mono": mono_converted(), "agents": {}}
    extra = planted[name] | {CONTROL: "# Control\n\n[gone](nowhere-control.md)\n"}

    def make() -> tuple[Repo, list[dict[str, Any]]]:
        repo = env.repo(name, extra)
        findings = repo.findings()
        if not any(f["file"] == CONTROL for f in findings):
            raise Broken(f"the config of {name} does not check {CONTROL}")
        return repo, findings

    return env.once(f"findings {name}", make)


def quiet(env: Env, name: str, path: str, holds: str) -> str | None:
    """None when no finding names the line."""
    repo, findings = fresh(env, name)
    line = repo.line(path, holds)
    wrong = [f for f in findings if f["file"] == path and f["line"] == line]
    return f"fails: {named(wrong)}" if wrong else None


@case("N1", "Copied SDK docs of another product fail the check", "no finding there", "#527, #543")
def vendored(env: Env) -> str | None:
    return quiet(env, "app", VENDORED, "RedisCheckpointStore")


@case("N2", "A plan's removed names fail the check", "a record of past work fails on links only", "#653")
def records(env: Env) -> str | None:
    return quiet(env, "app", RECORD, "LegacyImportJob")


@case("N3", "Word bookmarks kept in a converted archive are broken anchors", "no finding", "#573 (open)")
def bookmarks(env: Env) -> str | None:
    return quiet(env, "mono", SPEC, "#_Toc104357913")


@case("N4", "Another system's CamelCase names are missing symbols", "no finding", "#574 (open), #680 (order only)")
def upstream_names(env: Env) -> str | None:
    return quiet(env, "mono", "docs/upstream.md", "CombinationNotReqd")


@case("N5", "A route of the second app is `not mounted`", "no finding", "#550")
def second_app_route(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "The `POST /chat` demo")


@case("N6", "Prose with `WS / SS` is read as a route", "no finding", "#545")
def prose_ws(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "Fit is checked for WS / SS")


@case("N7", "A table row with `&WS / 0.04` is read as the route `WS /`", "no finding", "#545 (prose only)")
def table_ws(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "BOLT&WS")


@case("N8", "`no such route exists today` still fails on that route", "no finding", "#664 (#580)")
def says_not_there(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "no such route exists today")


@case("N9", "`proposed but never implemented` fails, with a fix that makes the doc false", "no finding", "#664")
def never_built(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "proposed but never implemented")


@case("N10", "`POST`/`PATCH /x`, shorthand for two methods, fails on the one never served", "no finding", "")
def shorthand(env: Env) -> str | None:
    return quiet(env, "mono", REVIEWS, "`POST`/`PATCH /locations`")


@case("N11", "launchd plist keys are missing symbols", "no finding", "")
def plist_keys(env: Env) -> str | None:
    return quiet(env, "agents", ".claude/pr-watch/launchd.md", "StartInterval")


@case("N12", "A marker file that exists only while paused is a stale path", "no finding", "")
def runtime_marker(env: Env) -> str | None:
    return quiet(env, "agents", ".claude/pr-watch/README.md", "PAUSE")


@case("N13", "A memory note on another repository fails on its names", "no finding", "")
def memory_note(env: Env) -> str | None:
    return quiet(env, "agents", ".claude/memory/other-project.md", "reconcile_ledger")


def fix_of(env: Env, holds: str) -> str | None:
    repo, findings = fresh(env, "app")
    line = repo.line(WRONG_FIXES, holds)
    found = [f for f in findings if f["file"] == WRONG_FIXES and f["line"] == line]
    return str(found[0]["fix"]) if found else None


@case(
    "N14",
    "A path that never existed gets the fix `restore` it",
    "no fix says to restore a file git never held",
    "#675 (claim only what was looked for)",
)
def restore_never_existed(env: Env) -> str | None:
    fix = fix_of(env, "../sample/never.py")
    return f"fix: {fix}" if fix and "restore" in fix else None


@case("N15", "A file that exists under the next number is told to be restored", "the fix names the file", "")
def next_number(env: Env) -> str | None:
    fix = fix_of(env, "0113_add_widget.py")
    return f"fix: {fix}" if fix and "0114_add_widget" not in fix else None


@case("N16", "`did you mean` on an external name proposes an unrelated symbol", "no such suggestion", "#454")
def did_you_mean(env: Env) -> str | None:
    repo, findings = fresh(env, "app")
    line = repo.line(VENDORED, "RedisCheckpointStore")
    fixes = [str(f["fix"]) for f in findings if f["file"] == VENDORED and f["line"] == line]
    wrong = [fix for fix in fixes if "did you mean" in fix]
    return f"fix: {wrong[0]}" if wrong else None
