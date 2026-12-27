"""Cases on what the Stop hook says on the small app, where it has time to finish."""

from __future__ import annotations

from collections.abc import Callable

from accept_case import Env, case
from accept_lib import Broken, Repo, Session

MAIN = "server/apiary/main.py"
OLD_FOLDER = "samples/scale-readings"
NEW_FOLDER = "shared/weighings"
REFILL = "/smoker/refill/log"


def stop_after(env: Env, edit: Callable[[Repo], None]) -> tuple[Repo, str, Session]:
    """What the client is told after the edit, made as a shell command makes it: no PostToolUse sees it."""
    repo = env.repo("small")
    session = env.session(repo)
    edit(repo)
    return repo, session.stop(), session


def names(said: str, *wanted: str) -> str | None:
    missing = [w for w in wanted if w not in said]
    return f"Stop does not say {missing}; it said: {said[:200] or 'nothing'}" if missing else None


@case(
    "H1",
    "Nobody is told that a renamed route broke the screen calling it",
    "Stop gives the old call and where the route went",
    alone=True,
)
def renamed_route(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, REFILL, "/smoker/refill/entry"))[1]
    return names(said, f"/rest/v2{REFILL}", "/rest/v2/smoker/refill/entry")


@case("H2", "Nobody is told that a route now wants another method", "Stop names the outdated call", alone=True)
def changed_method(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, '@router.get("/frames', '@router.post("/frames'))[1]
    return names(said, "frames", "POST")


@case("H3", "Nobody is told that a new router prefix cut off the calls", "Stop gives the calls new paths", alone=True)
def moved_prefix(env: Env) -> str | None:
    said = stop_after(env, lambda r: r.replace(MAIN, 'prefix="/rest/v2"', 'prefix="/rest/apiary/v2"'))[1]
    return names(said, f"/rest/apiary/v2{REFILL}", "/rest/apiary/v2/frames")


def move_folder(env: Env) -> tuple[Repo, str, Session]:
    return env.once("moved folder", lambda: stop_after(env, lambda r: r.move(OLD_FOLDER, NEW_FOLDER)))


@case("H4", "A folder that only moved is announced as deleted", "Stop says where it went", "#684", alone=True)
def moved_folder(env: Env) -> str | None:
    repo, said, _ = move_folder(env)
    line = f"README.md:{repo.line('README.md', f']({OLD_FOLDER}/)')}"
    if line not in said:
        return f"Stop does not name {line}: {said[:200] or 'nothing'}"
    about = said[said.index(line) :]
    if "deleted" in said or NEW_FOLDER not in about:
        return f"says: {about[:200]}"
    return None


@case(
    "H5",
    "The line of a directory drawing that names a moved folder's parent is never looked at",
    "Stop points at that line",
    "#701",
    alone=True,
)
def tree_line(env: Env) -> str | None:
    repo, said, _ = move_folder(env)
    line = f"README.md:{repo.line('README.md', 'samples/    logged')}"
    return None if line in said else f"Stop does not name {line}"


@case(
    "H6",
    "The hook speaks up about an edit that breaks nothing",
    "no word to anyone for the comment, in a session that then hears of a real break",
    alone=True,
)
def harmless(env: Env) -> str | None:
    repo, _, session = stop_after(
        env,
        lambda r: r.replace(MAIN, "def keeper_badge():\n", "def keeper_badge():\n    # Worn on the veil.\n"),
    )
    if session.raw.strip():
        return f"says: {session.raw[:200]}"
    # The same session then has to speak of a real break, or its silence proved nothing.
    repo.replace(MAIN, REFILL, "/smoker/refill/entry")
    if f"/rest/v2{REFILL}" not in session.stop():
        raise Broken("the hook is silent about a real break too")
    return None
